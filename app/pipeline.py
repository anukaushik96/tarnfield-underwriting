"""Moves a submission from email to recommendation, one step at a time.

    intake -> reading -> checking -> (a person answers what's open) -> advising -> (an underwriter decides)

Each step runs in its own web request, because Vercel stops a request after five minutes. A step does
its slow agent work first and then saves everything at once, so a step that fails can simply run again.
"""
import logging
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pypdfium2

from . import case as cases
from . import checks, documents, files, parse, policy_system
from .agents import advising, checking, intake, reading
from .config import LEVEL_NAMES
from .db import connect, insert, log, many, one, update
from .fields import FIELDS
from .llm import AgentError

PAGE_CODE = re.compile(r"\b(?:page )?P(\d+)\b")
OPEN = ("working", "stopped", "waiting", "ready", "referred", "failed")
CODE_KINDS = ("value", "conflict", "sum", "missing", "waived", "doubt")      # worked out again after every change


# ---------- receiving ----------
def receive(raw):
    """Stores an email and its attachments. Returns the submission's number."""
    mail = files.open_email(raw)
    with connect() as c:
        if mail["message_id"] and (seen := one(c, "SELECT submission_id FROM file WHERE message_id = %s", mail["message_id"])):
            return seen["submission_id"]        # the same email twice is one submission
        if mail["reply_to"] and (first := one(c, "SELECT s.* FROM submission s JOIN file f ON f.submission_id = s.id WHERE f.message_id = %s AND s.status = ANY(%s)", mail["reply_to"], list(OPEN))):
            return add_files(c, first, mail, raw)
        s = insert(c, "submission", subject=mail["subject"], broker_contact=mail["name"], broker_email=mail["address"], received_at=mail["date"] or datetime.now(timezone.utc))
        _store(c, s["id"], 1, mail, raw)
        return s["id"]


def receive_files(attachments, text, sender):
    """Files put in by hand, without an email around them."""
    mail = dict(message_id=None, name=sender, address="", subject="Files added by hand", body=text.strip(), attachments=attachments)
    with connect() as c:
        s = insert(c, "submission", subject=mail["subject"], broker_contact=sender, broker_email="", received_at=datetime.now(timezone.utc))
        _store(c, s["id"], 1, mail, None)
        return s["id"]


def add_files(c, s, mail, raw=None):
    """A reply or extra files make a new version of the same submission. Only the new files are read."""
    version = s["version"] + 1
    _store(c, s["id"], version, mail, raw)
    update(c, "submission", s["id"], version=version, status="working", step="intake", stop=None, error=None)
    return s["id"]


def _store(c, sid, version, mail, raw):
    if mail["body"]:
        f = insert(c, "file", submission_id=sid, version=version, name="Email", kind="email", data=raw, message_id=mail["message_id"])
        insert(c, "page", file_id=f["id"], label="Broker email", why="The email itself", **documents.email_page(mail["body"]))
    rows = [r for name, data in mail["attachments"] for r in files.unpack(name, data)]
    for r in rows:
        insert(c, "file", submission_id=sid, version=version, **r)
        if r["set_aside"]:
            insert(c, "finding", submission_id=sid, version=version, kind="file", title=f"{r['name']} was set aside", detail=f"{r['set_aside']}.", found_by="Code")
    for link in dict.fromkeys(files.links(mail["body"])):
        insert(c, "finding", submission_id=sid, version=version, kind="link", title="A file was sent as a link, not received", detail=f"The email links to {link}. Links are never opened. Ask the broker to attach the file.", found_by="Code")
    good = [r["name"] for r in rows if not r["set_aside"]]
    log(c, sid, "Code", "Mail intake", f"Stored the {'reply' if version > 1 else 'email'} and checked {_n(len(rows), 'file')}. {len(good)} can be read"
        + (f", {len(rows) - len(good)} set aside." if len(good) < len(rows) else "."), received=f"“{mail['subject'] or 'Files added by hand'}” from {mail['name'] or mail['address'] or 'Tarnfield'}", passed_on=", ".join(good) or "The email text")


# ---------- running ----------
def run_next(sid):
    """Runs the next step if nobody else is running it. Returns the submission as it now stands."""
    with connect() as c:
        s = one(c, """UPDATE submission SET lease = now() + interval '310 seconds' WHERE id = %s AND status = 'working'
                      AND (lease IS NULL OR lease < now()) RETURNING *""", sid)
    if s:
        try:
            STEPS[s["step"]](s)
        except Exception as error:
            logging.exception("Step %s failed for %s", s["step"], sid)
            text = str(error) if isinstance(error, AgentError) else f"Something went wrong in the {s['step']} step ({type(error).__name__})."
            with connect() as c:
                update(c, "submission", sid, status="failed", error=text)
                log(c, sid, "Code", "Pipeline", f"The {s['step']} step stopped. {text}")
        finally:
            with connect() as c:
                update(c, "submission", sid, lease=None)
    with connect() as c:
        return one(c, "SELECT id, status, step, stop, lease IS NOT NULL AS busy FROM submission WHERE id = %s", sid)


def _pages(c, sid, version=None):
    return many(c, """SELECT p.*, f.name AS file_name, f.kind AS file_kind FROM page p JOIN file f ON f.id = p.file_id
                      WHERE f.submission_id = %s AND (%s::int IS NULL OR f.version = %s) ORDER BY f.id, p.number""", sid, version, version)


def _intake(s):
    sid = s["id"]
    with connect() as c:        # split the new files into pages, once
        for f in many(c, "SELECT * FROM file f WHERE submission_id = %s AND version = %s AND set_aside IS NULL AND kind <> 'email' AND NOT EXISTS (SELECT 1 FROM page WHERE file_id = f.id)", sid, s["version"]):
            try:
                for p in documents.make_pages(f["kind"], bytes(f["data"])):
                    insert(c, "page", file_id=f["id"], **p)
            except Exception as error:
                logging.warning("Could not open %s: %s", f["name"], error)
                update(c, "file", f["id"], set_aside="The file is damaged and couldn't be opened")
                insert(c, "finding", submission_id=sid, version=s["version"], kind="file", title=f"{f['name']} was set aside", detail="The file is damaged and couldn't be opened.", found_by="Code")
    with connect() as c:
        pages = _pages(c, sid, s["version"])
    answer = intake.run(dict(name=s["broker_contact"], address=s["broker_email"], subject=s["subject"]), pages)
    found, known = answer.data, {p["id"]: p for p in pages}
    with connect() as c:
        for label in found.pages:
            if label.page in known and known[label.page]["file_kind"] != "email":
                update(c, "page", label.page, label=label.label, why=label.why)
        c.execute("UPDATE page SET label = 'Unclear', why = 'The agent gave no label' WHERE label IS NULL AND id = ANY(%s)", [list(known)])
        if s["version"] == 1:
            update(c, "submission", sid, business_kind=found.business_kind, business_name=found.business_name or None,
                   broker_company=found.broker_company or s["broker_company"], broker_contact=found.broker_contact or s["broker_contact"])
        update(c, "submission", sid, step="reading")
        counts = Counter(p.label.lower() for p in found.pages)
        log(c, sid, "Agent", "Intake agent", f"Labelled {_n(len(found.pages), 'page')} by what they hold" + (f". The business is {found.business_name}, sent by {found.broker_company}." if s["version"] == 1 else "."),
            received=_n(len(pages), "page"), passed_on=", ".join(f"{n} {k}" for k, n in counts.items()), **answer.usage())


def _reading(s):
    sid = s["id"]
    with connect() as c:
        todo = many(c, "SELECT * FROM file WHERE submission_id = %s AND set_aside IS NULL AND read_at IS NULL ORDER BY id", sid)
        pages = _pages(c, sid)
    by_file = {f["id"]: [p for p in pages if p["file_id"] == f["id"]] for f in todo}
    with ThreadPoolExecutor(4) as pool:         # files are read side by side, each by its own agent call
        jobs = [(f, pool.submit(reading.run, by_file[f["id"]])) for f in todo]
        errors = []
        for f, job in jobs:
            try:
                _save_reading(s, f, by_file[f["id"]], job.result())
            except AgentError as error:
                errors.append(error)        # the other files are still saved, and only this one is read again
    if errors:
        raise errors[0]
    with connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(42)")       # one at a time, so two emails can't both register the same business
        s = one(c, "SELECT * FROM submission WHERE id = %s", sid)
        case = cases.load(c, s)
        _link_business(c, s, case)
        if any(f["version"] == s["version"] and f["field"] in ("total_insured_value", "location_total") for f in case.facts):
            update(c, "submission", sid, settled_value=None, settled_buildings=None)      # new values need a fresh look
        _remember(c, s, case)
        update(c, "submission", sid, step="checking")


def _save_reading(s, f, pages, answer):
    found, known = answer.data, {p["id"]: p for p in pages}
    rows = []
    with documents.PDF_LOCK:
        pdf = pypdfium2.PdfDocument(bytes(f["data"])) if f["kind"] == "pdf" else None
        for x in [*found.facts, *found.claims]:
            page = known.get(x.page) or pages[0]
            box = x.box_2d if len(x.box_2d) == 4 and any(x.box_2d) else None
            place, box, matched = documents.locate(page, x.place, x.quote, box, pdf)
            row = dict(page_id=page["id"], place=place, quote=x.quote, box=box, matched=matched)
            if hasattr(x, "field"):
                rows.append(dict(row, field=x.field, building=x.building if FIELDS[x.field].scope == "building" else "", value=x.value, confidence=x.confidence))
            else:
                data = x.model_dump(include={"date", "kind", "what_happened", "paid", "reserved", "status", "catastrophe"})
                rows.append(dict(row, field="claim", value=x.what_happened, data=data))
    with connect() as c:
        for r in rows:
            insert(c, "fact", submission_id=s["id"], version=f["version"], **{k: v for k, v in r.items() if v is not None})
        orders = {i.text: i for i in found.instructions_found if i.aimed_at == "whoever reviews the submission"}
        for i in orders.values():
            insert(c, "finding", submission_id=s["id"], version=f["version"], kind="hidden", title="Text in a file tries to steer the decision",
                   detail=f"{f['name']} contains: “{i.text[:400]}” The agents ignored it.", found_by="Agent")
        update(c, "file", f["id"], read_at=datetime.now(timezone.utc))
        matched = sum(r["matched"] == "text" for r in rows)
        seen = sum(r["matched"] == "image" for r in rows)
        proof = f"Code found {matched} of the quotes in the file's own text" if matched or not seen else "It is a picture, so each figure is marked on the image"
        log(c, s["id"], "Agent", "Reading agent", f"Read {_n(len(found.facts), 'fact')} and {_n(len(found.claims), 'claim')}. {proof}.",
            received=f["name"], passed_on="Every fact with its page and exact place", **answer.usage())


def _remember(c, s, case):
    """Copies the few facts the queue shows onto the submission itself."""
    value = case.insured_value()
    update(c, "submission", s["id"], start_date=case.value("start_date"), insured_value=value, business_name=case.text("business_name") or s["business_name"])


# ---------- the same business or the same submission twice ----------
def _link_business(c, s, case):
    if s["business_id"]:
        return
    name, tax_id, address = case.text("business_name") or s["business_name"] or "Unknown business", case.text("tax_id"), case.text("business_address")
    match, possible = None, []
    for b in many(c, "SELECT * FROM business ORDER BY created_at"):
        why = policy_system.match(dict(tax_id=b["tax_id"], business_name=b["name"], address=b["address"]), tax_id, name, address)
        if "tax ID" in why or len(why) == 2:
            match = b
            break
        if why:
            possible.append((b, why))
    if match is None:
        match = insert(c, "business", name=name, tax_id=tax_id or None, address=address or None)
        for b, why in possible:
            _note(c, s, "possible", "This may be a business we already know", f"{b['name']} ({b['id']}) has the same {' and '.join(why)}, but not the same tax ID. Nothing was merged.")
    update(c, "submission", s["id"], business_id=match["id"])
    for r in policy_system.read(c, tax_id, name, address):
        if "tax ID" in r["why"] or len(r["why"]) == 2:
            when = f"Policy start {parse.day(r['start_date'])}. " if r["start_date"] else ""
            title = "Tarnfield already insures this business" if r["status"] == "Active policy" else "Tarnfield has seen this business before"
            _note(c, s, "history", title, f"{when}{r['decision'] or r['status']}. {r['note'] or ''}".strip())
    other = one(c, "SELECT * FROM submission WHERE business_id = %s AND id <> %s AND status = ANY(%s) ORDER BY received_at LIMIT 1 FOR UPDATE", match["id"], s["id"], list(OPEN))
    if other is None:
        log(c, s["id"], "Code", "Duplicate check", f"Linked to business {match['id']}. No other open submission for it.", received=name)
        return
    update(c, "submission", s["id"], linked_to=other["id"])
    if same_broker(s, other):
        log(c, s["id"], "Code", "Duplicate check", f"{other['id']} from the same broker is already open for this business.", received=name, passed_on="A person chooses: add to it, or keep both")
        return
    update(c, "submission", other["id"], linked_to=s["id"], broker_settled=False, **({} if other["status"] == "working" else dict(status="stopped", stop="broker")))
    for a, b in ((s, other), (other, s)):
        log(c, a["id"], "Code", "Duplicate check", f"Two brokers have sent this business. It is linked to {b['id']}, and both stop until a person chooses.", received=name, passed_on="A person chooses the broker")


def same_broker(a, b):
    domain = lambda s: (s["broker_email"] or "").rsplit("@", 1)[-1].lower()  # noqa: E731
    return domain(a) == domain(b) != "" or parse.simple_name(a["broker_company"] or "a") == parse.simple_name(b["broker_company"] or "b")


def _note(c, s, kind, title, detail):
    insert(c, "finding", submission_id=s["id"], version=s["version"], kind=kind, title=title, detail=detail, found_by="Code")


# ---------- checking ----------
def _checking(s):
    sid = s["id"]
    with connect() as c:
        c.execute("DELETE FROM finding WHERE submission_id = %s AND kind = 'agent'", [sid])
        case, listed = recheck(c, s)
        pages = {p["id"]: p for p in _pages(c, sid)}
        log(c, sid, "Code", "Checks", f"Compared {_n(len(case.facts), 'fact')} across the documents, added up the values and looked for gaps. " + (f"{_n(len(listed), 'problem')} found." if listed else "No problems found."),
            received=_n(len(case.facts), "fact"), passed_on="; ".join(f["title"] for f in listed))
        listed = many(c, "SELECT * FROM finding WHERE submission_id = %s ORDER BY blocks DESC, id", sid)

    answer = checking.run(cases.describe(case), listed, pages)
    found, facts = answer.data, {f["id"]: f for f in case.facts}
    corrected, added = 0, 0

    def named(text):
        """Turns page codes such as P12 into words a person knows."""
        words = {i: "the email" if p["file_name"] == "Email" else f"{p['file_name']}, {p['title'].lower() if p['title'].startswith('Page') else p['title']}" for i, p in pages.items()}
        return PAGE_CODE.sub(lambda m: words.get(int(m[1]), m[0]), text)

    with connect() as c:
        for x in found.corrections:
            old = facts.get(x.fact)
            if not old or old["field"] == "claim" or parse.value_of(old["field"], x.value) is None or parse.same(old["field"], x.value, old["value"]):
                continue
            keep = {k: old[k] for k in ("submission_id", "version", "field", "building", "page_id", "place", "box") if old[k] is not None}
            insert(c, "fact", **keep, value=x.value, quote=x.quote, confidence=x.confidence, matched=old["matched"], note=f"Read again: {named(x.what_you_saw)}")
            update(c, "fact", old["id"], replaced_by="Checking agent")
            corrected += 1
        for x in found.missed_facts:
            key = parse.simple_address(x.building) if FIELDS[x.field].scope == "building" else None
            if x.page not in pages or parse.value_of(x.field, x.value) is None or (key is not None and key not in case.buildings) or case.value(x.field, key) is not None:
                continue
            place, box, matched = _locate(c, pages[x.page], x)
            insert(c, "fact", submission_id=sid, version=s["version"], field=x.field, building=case.name(key) if key else "", value=x.value, page_id=x.page, quote=x.quote, matched=matched, confidence="medium",
                   note="Found by the checking agent", **{k: v for k, v in (("place", place), ("box", box)) if v is not None})
            added += 1
        for x in found.explanations:
            c.execute("UPDATE finding SET explanation = %s WHERE id = %s AND submission_id = %s", [named(x.explanation), x.problem, sid])
        listed_facts = [set(f["fact_ids"]) for f in listed if f["fact_ids"]]
        new = [x for x in found.new_findings if set(x.facts) & set(facts) and not any(set(x.facts) & known for known in listed_facts)]      # about something not listed yet
        for x in new:
            insert(c, "finding", submission_id=sid, version=s["version"], kind="agent", title=x.title, detail=named(x.detail), fact_ids=[i for i in x.facts if i in facts], found_by="Agent")
        c.execute("DELETE FROM message WHERE submission_id = %s AND status = 'draft'", [sid])
        if found.message_body.strip():
            insert(c, "message", submission_id=sid, version=s["version"], subject=found.message_subject, body=found.message_body)
        did = [f"Looked into {_n(len(listed), 'problem')}"]
        if answer.tool_calls:
            did.append("used " + ", ".join(f"{t.replace('_', ' ')} ×{n}" for t, n in Counter(x["tool"] for x in answer.tool_calls).items()))
        if corrected:
            did.append(f"corrected {_n(corrected, 'figure')} after a closer look")
        if added:
            did.append(f"found {_n(added, 'fact')} that the reading agent missed")
        if new:
            did.append(f"reported {_n(len(new), 'new finding')}")
        if found.message_body.strip():
            did.append("drafted a message to the broker")
        log(c, sid, "Agent", "Checking agent", ", ".join(did) + ".", received=_n(len(listed), "problem"), passed_on="Explanations" + (" and a draft message" if found.message_body.strip() else ""), tools=answer.tool_calls, **answer.usage())
        carry_on(c, sid)


def _locate(c, page, x):
    f = one(c, "SELECT kind, data FROM file WHERE id = %s", page["file_id"])
    with documents.PDF_LOCK:
        pdf = pypdfium2.PdfDocument(bytes(f["data"])) if f["kind"] == "pdf" else None
        return documents.locate(page, "", x.quote, x.box_2d if len(x.box_2d) == 4 and any(x.box_2d) else None, pdf)


def recheck(c, s):
    """Runs the code checks again and keeps the agent's explanations of problems that are still there."""
    s = one(c, "SELECT * FROM submission WHERE id = %s", s["id"])
    old = {(f["kind"], f["item"], f["title"]): f["explanation"] for f in many(c, "SELECT * FROM finding WHERE submission_id = %s AND kind = ANY(%s)", s["id"], list(CODE_KINDS))}
    c.execute("DELETE FROM finding WHERE submission_id = %s AND kind = ANY(%s)", [s["id"], list(CODE_KINDS)])
    case = cases.load(c, s)
    listed = checks.run(case, s["received_at"].date())
    unclear = many(c, "SELECT p.title, f.name FROM page p JOIN file f ON f.id = p.file_id WHERE f.submission_id = %s AND p.label = 'Unclear'", s["id"])
    if unclear:
        listed.append(checks.finding("doubt", f"{_n(len(unclear), 'page')} couldn't be labelled", "Open it and choose a label: " + ", ".join(f"{u['name']}, {u['title']}" for u in unclear) + "."))
    for f in listed:
        insert(c, "finding", submission_id=s["id"], version=s["version"], explanation=old.get((f["kind"], f["item"], f["title"])), **f)
    _remember(c, s, case)
    return case, listed


def carry_on(c, sid):
    """After checking, or after a person's answer: stop at the first thing that needs a person, or go on to advising."""
    s = one(c, "SELECT * FROM submission WHERE id = %s FOR UPDATE", sid)
    update(c, "submission", sid, revision=s["revision"] + 1)
    case, listed = recheck(c, s)
    kinds = {f["kind"] for f in listed if f["blocks"]}
    stop = None
    if s["linked_to"] and not s["broker_settled"]:
        other = one(c, "SELECT * FROM submission WHERE id = %s", s["linked_to"])
        stop = "duplicate" if same_broker(s, other) else "broker"
    stop = stop or next((k for k in ("value", "missing") if k in kinds), None)
    if stop:
        update(c, "submission", sid, status="stopped", stop=stop, step="checking", level=None)
    else:
        update(c, "submission", sid, status="working", stop=None, step="advising")
    return stop


# ---------- advising ----------
def _advising(s):
    sid = s["id"]
    with connect() as c:
        case = cases.load(c, s)
        findings = many(c, "SELECT * FROM finding WHERE submission_id = %s ORDER BY id", sid)
    answer, result = advising.run(case, cases.describe(case), findings, s["received_at"].date())
    facts, rules = {f["id"] for f in case.facts}, {r["rule"] for r in result["rules"]}
    reasons = [dict(text=r.text, facts=[i for i in r.facts if i in facts], rules=[x for x in r.rules if x in rules]) for r in answer.data.reasons]
    with connect() as c:
        now = one(c, "SELECT * FROM submission WHERE id = %s FOR UPDATE", sid)
        if now["linked_to"] and not now["broker_settled"]:      # a second broker appeared while the agent was working
            carry_on(c, sid)
            return
        if now["revision"] != s["revision"]:        # a person changed something meanwhile, so this step runs again
            return
        insert(c, "advice", submission_id=sid, version=s["version"], headline=answer.data.headline, reasons=reasons, doubts=answer.data.open_doubts, model=answer.model,
               **{k: result[k] for k in ("outcome", "level", "value_level", "insured_value", "rules")})
        update(c, "submission", sid, status="ready", level=result["level"], step="done")
        log(c, sid, "Agent", "Advising agent", answer.data.headline, received=f"{_n(len(case.facts), 'fact')}, {_n(len(findings), 'note')} and the appetite guide", passed_on="Reasons and open doubts", tools=answer.tool_calls, **answer.usage())
        log(c, sid, "Code", "Guide rules", f"Applied {_n(len(result['rules']), 'rule')}. Outcome: {result['outcome']}.", received="The agent's business type and judgments", passed_on=f"To the {LEVEL_NAMES[result['level']].lower()}")


STEPS = {"intake": _intake, "reading": _reading, "checking": _checking, "advising": _advising}


def _n(count, word):
    return f"{count} {word}" if count == 1 else f"{count} {word}s"
