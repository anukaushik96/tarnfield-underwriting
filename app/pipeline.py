"""Moves each email and submission through its stages. Every stage is saved, so a crash or a pause loses nothing.

email:       pending -> clear (becomes a submission) | held (waits for a person: unsafe, unclear which submission it belongs to, or a second email for a business this broker already sent)
submission:  read -> analyse -> review -> done       (or failed, which goes to a person with what there is)
             read -> hold -> analyse ...             (another broker sent the same business: a person chooses first)
"""
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from psycopg.types.json import Jsonb

from . import agents, history, inbox, phishing, policy, replies
from . import documents as docs
from .db import audit, must, one, q, set_setting, setting, tx
from .guide import classify, money, relevant
from .rules import address_key, against_history, allowed_outcomes, check_rules, cover_start, incurred, mentions, more_rules, name_key, relate, same_name, SAME_REQUEST_DAYS, same_request, schedule_total, tax_key, tells_of_others, to_date, total_value

LEASE = "4 minutes 50 seconds"  # just under the longest a request may run
MAX_ATTEMPTS = 3
AGENT_STAGES = ("read", "analyse", "review")


# --- the clock ---------------------------------------------------------------------------------------------------------

def tick() -> dict:
    """Do at most one piece of work. Every open page calls this, and so does the inbox webhook."""
    note = _sync_if_due()
    _put_back_stranded()
    _retry_receipt()
    _apply_new_checks()
    if not agents.ready():
        return {"did": None, "note": "The agents are waiting for a Gemini key. New mail stays unread until it is added."}
    paused = setting("paused")
    if paused and datetime.fromisoformat(paused["until"]) > datetime.now(timezone.utc):
        return {"did": None, "note": f"{paused['why']} Work resumes on its own."}
    if must("select (select count(*) from emails where lease_until > now()) + (select count(*) from submissions where lease_until > now()) n")["n"] >= 2:
        return {"did": None, "note": note}
    email = one(f"""update emails set lease_until=now()+interval '{LEASE}', attempts=attempts+1 where id=(
        select id from emails where verdict='pending' and (lease_until is null or lease_until < now()) order by id limit 1 for update skip locked) returning id, attempts""")
    if email:
        return {"did": _guarded(lambda: screen(email["id"]), "emails", email), "note": note}
    sub = one(f"""update submissions set lease_until=now()+interval '{LEASE}', attempts=attempts+1 where id=(
        select id from submissions where stage = any(%s) and (lease_until is null or lease_until < now()) order by id limit 1 for update skip locked) returning id, attempts, stage, round""", [list(AGENT_STAGES)])
    if sub:
        stage = {"read": read, "analyse": analyse, "review": review}[sub["stage"]]
        return {"did": _guarded(lambda: stage(sub["id"]), "submissions", sub), "note": note}
    return {"did": None, "note": note}


def check_upload(email_id: int) -> dict:
    """Files a colleague adds need no agent to be checked, so it happens at once and the page can say what came of it. -> the email"""
    row = one(f"update emails set lease_until=now()+interval '{LEASE}', attempts=attempts+1 where id=%s and source='upload' and verdict='pending' and (lease_until is null or lease_until < now()) returning id, attempts", [email_id])
    if row:
        _guarded(lambda: screen(email_id), "emails", row)
    return must("select id, verdict, signals from emails where id=%s", [email_id])


def _put_back_stranded():
    """An approved email always has a submission: both are saved together. Ones approved before that was true, whose submission
    could not be saved, go back in line, or back to the person who released them."""
    if os.environ.get("VERCEL_ENV") == "preview":
        return
    for m in q("""update emails set verdict=case verdict when 'clear' then 'pending' else 'held' end, attempts=0, lease_until=null
            where verdict in ('clear','released') and submission_id is null and (lease_until is null or lease_until < now()) returning id"""):
        audit("System", "Email put back in line", email=m["id"], detail={"why": "It was approved, but no submission had been saved for it."})


def _retry_receipt():
    """A receipt that could not be sent, because the email service was busy or a preview opened the submission, goes out later. One at a time."""
    if inbox.is_preview() or not inbox.key():
        return
    late = one("""update submissions set receipt = receipt || jsonb_build_object('at', now(), 'tries', (receipt->>'tries')::int + 1) where id=(
        select id from submissions where receipt->>'retry'='true' and (receipt->>'tries')::int < 5 and (receipt->>'at')::timestamptz < now() - interval '2 minutes' * (receipt->>'tries')::int
        order by id limit 1 for update skip locked) returning id""")
    if late:
        inbox.deliver_receipt(late["id"])


CHECKS = "2027-01-01 each problem once"  # change this when the coded rules change, so that open submissions are checked again


def _apply_new_checks():
    """Runs once after an update: open submissions get the new coded checks without using any agent."""
    if os.environ.get("VERCEL_ENV") == "preview":  # a preview shares the live data, so it must not change it just by being open
        return
    if not one("""insert into settings(key,value) values ('checks',%s) on conflict (key) do update set value=excluded.value, updated_at=now()
        where settings.value is distinct from excluded.value returning key""", [Jsonb(CHECKS)]):
        return
    for s in q("select id,status from submissions where effective is null"):
        v = one("select value from extracted_values where submission_id=%s and field='effective_date' and current", [s["id"]])
        q("update submissions set effective=%s where id=%s", [to_date(v and v["value"]), s["id"]])
    for s in q("select id from submissions where status = any(%s) and stage='done' order by id", [list(OPEN)]):
        recheck(s["id"])
        draft = one("select * from broker_requests where submission_id=%s and status='draft' order by id desc limit 1", [s["id"]])
        others = [o for o in similar(s["id"]) if o["other_broker"]]
        latest = must("select outcome,revised,summary,reasons_for,reasons_against,review_note from recommendations where submission_id=%s order by id desc limit 1", [s["id"]])
        if latest["revised"]:  # the Reviewer's complaint about an outcome that was then changed is no longer open
            q("delete from findings where submission_id=%s and source='reviewer' and resolved_at is null and title ilike '%%outcome%%'", [s["id"]])
        if agents.accuses(" ".join([latest["summary"], latest["review_note"] or "", *(p["text"] for p in latest["reasons_for"] + latest["reasons_against"])])):
            q("update submissions set stage='analyse', status='preparing' where id=%s and status='assistant'", [s["id"]])
            audit("System", "Asked the agents to run again", submission=s["id"], detail={"why": "The analysis accused someone instead of saying what differs"})
        elif latest["outcome"] == "ask_broker" and _only_tax_id(s["id"]):
            q("update submissions set stage='analyse', status='preparing' where id=%s and status='assistant'", [s["id"]])
            audit("System", "Asked the agents to run again", submission=s["id"], detail={"why": "The agents held it for a missing tax ID, which is not a reason on its own"})
        elif draft and (tells_of_others(text := f"{draft['draft_subject']}\n{draft['draft_body']}", others) or history.tells(s["id"], text)):  # written before this rule existed: write it again
            q("update submissions set stage='analyse', status='preparing' where id=%s and status='assistant'", [s["id"]])
            audit("System", "Asked the agents to run again", submission=s["id"], detail={"why": "The drafted request mentioned another broker's submission or our own history"})


def _only_tax_id(sid: int) -> bool:
    """Was the broker asked although no check found anything missing or contradictory, apart from the tax ID?"""
    found = q("select f.* from findings f join submissions s on s.id=f.submission_id and s.round=f.round where s.id=%s", [sid])
    asks = [f for f in found if f["severity"] != "note" and (f["kind"] in ("conflict", "security") or f["source"] == "rule" and f["kind"] in ("missing", "history")) and "tax id" not in f["title"].lower()]
    return not asks and any(f["source"] == "rule" and f["title"].startswith("No tax ID") for f in found)


def _sync_if_due() -> str:
    if not inbox.key():
        return ""
    # The time lies ahead while one page collects the mail, so that a second page does not fetch the same emails. If that page dies, it runs out.
    due = one("""insert into settings(key,value,updated_at) values ('inbox_sync','{}',now() + interval '60 seconds') on conflict (key) do update set updated_at=excluded.updated_at
        where settings.updated_at < now() - interval '15 seconds' returning key""")
    if due:
        try:
            inbox.sync()
        except Exception as e:
            set_setting("inbox_checked", {"ok": False, "why": str(e)[:200] if isinstance(e, RuntimeError) else f"The inbox did not answer ({type(e).__name__}). It is tried again every 15 seconds."})
            return "The inbox could not be checked. It will be tried again."
        finally:
            q("update settings set updated_at=now() where key='inbox_sync'")
    return ""


class Overtaken(Exception):
    """More files arrived while an agent was working, so its answer is about an older set of files and is not saved."""


def _hold_still(c, sid: int, round: int, stage: str):
    """Before a step saves anything: is the submission still where the step started? The row stays locked until the step is saved."""
    if not one("select 1 from submissions where id=%s and round=%s and stage=%s for update", [sid, round, stage], c):
        raise Overtaken


def _guarded(work, table: str, row: dict) -> str:
    where = {"email": row["id"]} if table == "emails" else {"submission": row["id"]}
    # A reply starts a new round, which another worker may already have taken. This job may only let go of its own round.
    mine, me = ("id=%s", [row["id"]]) if table == "emails" else ("id=%s and round=%s", [row["id"], row["round"]])
    try:
        work()
        q(f"update {table} set lease_until=null, attempts=0 where {mine}", me)
        return "worked"
    except Overtaken:
        audit("System", "Step stopped: more files arrived", **where)
        return "worked"
    except agents.Paused as e:
        q(f"update {table} set lease_until=null, attempts=attempts-1 where {mine}", me)
        set_setting("paused", {"until": (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(), "why": str(e)})
        return "paused"
    except Exception as e:
        why = f"{type(e).__name__}: {e}"[:400]
        q(f"update {table} set lease_until=null where {mine}", me)
        audit("System", "Step failed", **where, detail={"attempt": row["attempts"], "why": why})
        if row["attempts"] >= MAX_ATTEMPTS:
            if table == "emails":
                checked = must("select opinion, source from emails where id=%s", [row["id"]])
                _hold(row["id"], checked["opinion"], extra={"level": "high", "id": "not-opened", "title": "Could not be opened as a submission", "detail": "It passed the checks, but saving it failed each time. Release it to try again, or ask the sender to send it again."}
                      if checked["opinion"] or checked["source"] == "upload" else {"level": "high", "id": "agent-failed", "title": "The Security agent could not finish", "detail": "Held because it could not be checked."})
            else:
                if not one("update submissions set stage='failed', status='assistant', last_error=%s, prepared_at=coalesce(prepared_at,now()) where id=%s and round=%s returning id", [why, *me]):
                    return "failed"  # a new round has started, with its own tries
                recheck(row["id"])
                audit("System", "Passed to a person unfinished", submission=row["id"], detail={"why": why})
        return "failed"


# --- email screening ---------------------------------------------------------------------------------------------------

def screen(email_id: int):
    m = inbox.load(email_id)
    if m["source"] == "upload":  # a signed-in colleague wrote the message, so only the files need checking, and code has done that
        if phishing.must_hold(m["signals"]):
            return _hold(email_id, None)
        accept(email_id)
        audit("System", "Files checked", email=email_id, detail={"why": "Added by a colleague, so the Security agent was not needed."})
        return
    if any(s["level"] == "critical" for s in m["signals"]):
        _hold(email_id, None)  # held at once; the agent's opinion below is only extra information for the person
        try:
            opinion = agents.security_agent(m, m["signals"], email_id).model_dump()
            q("update emails set opinion=%s where id=%s", [Jsonb(opinion), email_id])
        except Exception:
            pass
        return
    opinion = m["opinion"]  # already there if the email passed before, but its submission could not be saved
    if not opinion:
        opinion = agents.security_agent(m, m["signals"], email_id).model_dump()
        if opinion["verdict"] != "legitimate" or phishing.must_hold(m["signals"]):
            return _hold(email_id, opinion)
        q("update emails set opinion=%s where id=%s", [Jsonb(opinion), email_id])
        audit("Security agent", "Email cleared", email=email_id, detail={"why": opinion["why"]})
    accept(email_id)


def _hold(email_id: int, opinion: dict | None, extra: dict | None = None):
    m = must("select * from emails where id=%s", [email_id])
    signals = m["signals"] + ([extra] if extra else [])
    points = max(phishing.score(signals), {"phishing": 90, "suspicious": 60}.get((opinion or {}).get("verdict", ""), 0))
    q("update emails set verdict='held', opinion=%s, signals=%s, score=%s, checked_at=now() where id=%s", [Jsonb(opinion) if opinion else None, Jsonb(signals), points, email_id])
    reasons = [s["title"] for s in signals if s["level"] in ("critical", "high")] or [f"Security agent: {(opinion or {}).get('verdict')}"]
    audit("System" if extra or not opinion else "Security agent", "Email held", email=email_id, detail={"reasons": reasons})


def _other_business(thread: dict, parsed: list) -> str:
    """The name on an attached application, if it is clearly for another business than the submission this email answers.
    Brokers reply to an old message to send a new client. Two businesses must never share a file, so then it gets its own."""
    names = [n for f, p in parsed if (n := docs.applicant(p, f["filename"]))]
    known = [thread["insured"]] if thread["insured"] not in UNNAMED else []
    ids = {tax_key(v["value"]) for v in [values_of(thread["id"]).get("tax_id")] if v} - {""}
    for d in q("select id, filename from documents where submission_id=%s", [thread["id"]]):
        pages = q("select text from document_pages where document_id=%s order by page", [d["id"]])
        known += [n] if (n := docs.applicant({"pages": pages}, d["filename"])) else []
    if not names or not known or any(name_key(n) and same_name(n, k) for n in names for k in known):
        return ""
    if ids & {tax_key(x) for _, p in parsed for pg in p["pages"] for x in TAX_ID.findall(pg["text"])}:  # one business under a new name
        return ""
    return names[0]


def _only_thanks(m: dict, thread: dict) -> bool:
    sent = q("select coalesce(final_subject,'') || E'\n' || coalesce(final_body,'') t from broker_requests where submission_id=%s and status<>'draft'", [thread["id"]])
    mails = q("select body, html from emails where submission_id=%s", [thread["id"]])
    receipt = thread["receipt"] or {}
    earlier = "\n".join([x["t"] for x in sent] + [receipt.get("subject", ""), receipt.get("body", "")] + [x["body"].strip() or phishing.html_to_text(x["html"]) for x in mails])
    return replies.only_thanks(m, thread["status"] == "waiting_broker", earlier, thread["broker_name"])


FINISHED = ("quoted", "declined", "closed")
TAX_ID = re.compile(r"\b\d{2}-\d{7}\b")


def _forms(files: list[tuple[str, list[dict]]], sent: date) -> list[dict]:
    """What code can read on the application forms, before any agent does: the business, tax IDs and the cover date."""
    out = []
    for filename, pages in files:
        if name := docs.applicant({"pages": pages}, filename):
            text = "\n".join(p["text"] for p in pages)
            out.append({"insured": name, "name": name_key(name), "tax": {tax_key(x) for x in TAX_ID.findall(text)}, "effective": cover_start(text, sent)})
    return out


ANOTHER = re.compile(r"\b(?:new|another|different|other) (?:client|insured)\b|\b(?:another|different|other|sister) (?:business|company|firm)\b|\bsimilar to\b", re.I)


def _sent_before(c, m: dict, parsed: list) -> dict | None:
    """The submission this broker already has with us for the same business and the same request, if code can tell before an agent reads anything.
    The application form says it best. Without one that code can read, the business may be named in the files, the subject or the message.
    A scan that nobody names opens its own submission, unless it is the very same file again, and the two are compared after the Reader."""
    forms, sent = _forms([(f["filename"], p["pages"]) for f, p in parsed], m["received_at"].date()), {f["sha256"] for f in m["files"]}
    files_say = "\n".join(f"{f['filename']}\n{p['pages'][0]['text'] if p['pages'] else ''}" for f, p in parsed)  # a file says whose it is on its first page
    sender_says = "" if ANOTHER.search(said := f"{m['subject']}\n{replies.typed(m)}") else said  # "a new client, similar to ..." is not about the business it names
    tax_ids = {tax_key(x) for x in TAX_ID.findall(files_say)}
    named: list[tuple[int, int, dict]] = []
    for s in sorted(q("select * from submissions order by id desc", [], c), key=lambda s: s["status"] in FINISHED):  # one that is still open comes first
        if not phishing.same_sender(s["broker_email"], m["from_addr"]):
            continue
        files = q("select id, filename, kind, sha256 from documents where submission_id=%s order by id", [s["id"]], c)
        tax = one("select value from extracted_values where submission_id=%s and field='tax_id' and current order by id desc limit 1", [s["id"]], c)
        known = {"names": [s["insured"]], "tax": tax_key(tax["value"] if tax else ""), "effective": s["effective"]}
        if s["insured"] in UNNAMED:  # not read yet, so its form is compared instead
            theirs = _forms([(d["filename"], q("select text from document_pages where document_id=%s order by page", [d["id"]], c)) for d in files], s["received_at"].date())
            known = {"names": [x["insured"] for x in theirs], "tax": "", "effective": next((x["effective"] for x in theirs if x["effective"]), None)}
        if forms:
            keys = {name_key(n) for n in known["names"]} - {""}
            if all((known["tax"] in x["tax"] if known["tax"] and x["tax"] else x["name"] in keys) and same_request(x["effective"], known["effective"]) for x in forms):
                return s
        elif any(d["kind"] == "application" and d["sha256"] in sent for d in files):
            return s
        elif not known["effective"] or (m["received_at"].date() - known["effective"]).days <= SAME_REQUEST_DAYS:  # cover that began long ago: this is about the next year
            if known["tax"] in tax_ids - {""}:
                return s
            named += [(text is files_say, len(n), s) for text in (files_say, sender_says) for n in known["names"] if mentions(text, n)]
    return max(named, key=lambda x: x[:2])[2] if named else None  # what the files say counts most, then the longest name: "Larkfield Foods" is not "Larkfield"


NEW_IN_TEXT = re.compile(r"\b(?:new|another|different|separate|additional) (?:client|insured|submission|account)\b|\bnew business (?:for you|submission|attached)\b|\bsister (?:company|business|firm)\b", re.I)
NEW = re.compile(r"\bnew (?:submission|client|business|account|insured|risk|application)\b|\b(?:another|different|other) (?:client|business|insured)\b|\bsister\b|\bsimilar to\b", re.I)


def _unclear(m: dict, about: list[dict], parsed: list) -> dict | None:
    """Why a person has to say where this email belongs, if the reference in it does not settle that. Otherwise nothing.
    about: the submissions it names."""
    refs = [s["ref"] for s in about]
    answer = re.match(r"\s*(re|aw|sv|fwd?)\s*:", m["subject"], re.I)
    # In an answer these words can be about the insured's own clients, so there they count only if files came along.
    new = not answer and NEW.search(m["subject"]) or NEW_IN_TEXT.search(replies.typed(m)) and (not answer or replies.brings_files(m))
    if len(refs) > 1:
        title, detail = f"Names {' and '.join(refs)}", "Code cannot tell which one it belongs to."
    elif about[0]["status"] in FINISHED:
        title, detail = f"Answers {refs[0]}, which is finished", "Nothing can be added to a finished submission."
    elif new and not any(docs.applicant(p, f["filename"]) for f, p in parsed):
        title, detail = f"Mentions {refs[0]}, but looks like new business", "No application form that code can read says which business it is."
    else:
        return None
    return {"level": "note", "id": "unclear", "refs": refs, "finished": len(refs) == 1 and about[0]["status"] in FINISHED, "title": title, "detail": detail}


def repeats(email_ids: list[int]) -> list[dict]:
    """The submissions that these emails, still waiting for the Security agent, are a second copy of."""
    found = []
    for i in email_ids:
        m = inbox.load(i)
        if first := _sent_before(None, m, [(f, docs.parse(f["content"], f["mime"])) for f in m["files"]]):
            found.append(first)
    return found


def to_place(m: dict) -> bool:
    """Held only because a person has to say where it belongs, or because this broker already sent the business.
    It passed the security checks, or a person released it."""
    return any(x["id"] in ("unclear", "repeat") for x in m["signals"])


def accept(email_id: int, actor: Any = "System", approve: Callable | None = None) -> int | None:
    """An email that passed (or that a person released) becomes a submission, or joins the one it answers.
    If the reference in it does not settle where it belongs, or this broker already sent the same business, it is held instead.
    Releasing it from there opens a new submission.
    The approval is saved together with the submission, never before it, so an email cannot get lost in between."""
    m = inbox.load(email_id)
    parsed = [(f, docs.parse(f["content"], f["mime"])) for f in m["files"]]
    about = [] if to_place(m) else inbox.named(m)
    mine = [s for s in about if phishing.same_sender(s["broker_email"], m["from_addr"])]
    thread = mine[0] if mine else None
    only_thanks, joins, other, unclear = False, False, "", None
    if thread:
        only_thanks = m["source"] != "upload" and _only_thanks(m, thread)
        others = [_other_business(s, parsed) for s in mine]
        other = others[0] if all(others) else ""
        if not only_thanks and not other and m["source"] != "upload":  # a colleague who adds files by hand has already chosen
            unclear = _unclear(m, about, parsed)
        joins = not other and not unclear and len(about) == 1 and thread["status"] not in FINISHED
    guide = must("select max(version) v from guide_versions")["v"]
    opened = False
    with tx() as c:
        if approve:
            approve(c)
        else:
            q("update emails set verdict='clear', checked_at=now() where id=%s", [email_id], c)
        if unclear:
            q("update emails set verdict='held', signals=%s, reviewed_by=null, reviewed_reason=null, reviewed_at=null, checked_at=now() where id=%s", [Jsonb(m["signals"] + [unclear]), email_id], c)
            audit("System", "Email held: a person decides where it belongs", email=email_id, detail={"reasons": [unclear["title"]]}, c=c)
            return None
        if not only_thanks and not joins and not to_place(m):
            q("select pg_advisory_xact_lock(771002)", [], c)  # two emails at the same moment: the second one must see the first
            if first := _sent_before(c, m, parsed):
                signal = {"level": "note", "id": "repeat", "ref": first["ref"], "title": f"Same business as {first['ref']}", "detail": "The same broker already sent this business, so no second submission was opened."}
                q("update emails set verdict='held', signals=%s, reviewed_by=null, reviewed_reason=null, reviewed_at=null, checked_at=now() where id=%s", [Jsonb(m["signals"] + [signal]), email_id], c)
                audit("System", "Another email held: same broker, same business", submission=first["id"], email=email_id, detail={"from": m["from_addr"], "subject": m["subject"], "files": [f["filename"] for f in m["files"]]}, c=c)
                return None
        if thread and only_thanks:  # kept with the file, whatever its status, but there is nothing for the agents to read
            sid = thread["id"]
        elif thread and joins:
            sid = thread["id"]
            q("update submissions set round=round+1, stage='read', status='preparing', attempts=0, lease_until=null, guide_version=%s where id=%s", [guide, sid], c)
            q("update broker_requests set status='replied' where submission_id=%s and status='sent'", [sid], c)
        else:
            n = must("select nextval(pg_get_serial_sequence('submissions','id')) n", [], c)["n"]
            opened = True
            sid = must("""insert into submissions(id,ref,email_id,broker_name,broker_email,guide_version,received_at,sample_key) values (%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                       [n, f"TCF-{1000 + n}", email_id, m["from_name"], m["from_addr"], guide, m["received_at"], m["sample_key"]], c)["id"]
        q("update emails set submission_id=%s where id=%s", [sid, email_id], c)
        for f, p in parsed:
            q("update documents set submission_id=%s, readable=%s, flags=%s where id=%s", [sid, p["readable"], Jsonb(p["flags"]), f["id"]], c)
            for pg in p["pages"]:
                q("insert into document_pages(document_id,page,label,text,cells) values (%s,%s,%s,%s,%s) on conflict do nothing",
                  [f["id"], pg["page"], pg["label"], pg["text"], Jsonb(pg["cells"]) if pg.get("cells") else None], c)
        audit(actor, "Thank-you note kept: nothing new to read" if only_thanks else "Reply added to submission" if joins else "Submission opened", submission=sid, email=email_id,
              detail={"files": len(parsed)} | ({"why": f"It used the reference {thread['ref']}, but the application is for {other}"} if thread and other else {}), c=c)
    if opened:
        try:
            inbox.send_receipt(sid)
        except Exception as e:  # a receipt must never stop a submission
            q("update submissions set receipt=receipt || %s where id=%s", [Jsonb({"note": "Not sent: something went wrong while sending it.", "retry": False}), sid])
            audit("System", "Reference could not be sent", submission=sid, detail={"why": type(e).__name__})
    return sid


# --- what the agents work from -----------------------------------------------------------------------------------------

def case_files(sid: int, content: bool = False) -> list[dict]:
    files = []
    for n, d in enumerate(q(f"select id,filename,mime,kind,readable,flags,email_id,size,sha256{',content' if content else ''} from documents where submission_id=%s order by id", [sid]), 1):
        hidden = [f["quote"] for f in d["flags"] if f["quote"]]
        pages = q("select page,label,text from document_pages where document_id=%s order by page", [d["id"]])
        files.append({**d, "n": n, "pages": [{**p, "text": docs.mask(_join_hidden(p["text"], hidden), hidden)} for p in pages]})
    return files


def _join_hidden(text: str, hidden: list[str]) -> str:
    """Hidden text can run over several lines. Put it back on one line so all of it is removed."""
    for h in hidden:
        text = re.sub(r"\s+".join(map(re.escape, h.split())), lambda _: h, text)
    return text


def case_email(sid: int) -> str:
    parts = []
    for m in q("select * from emails where submission_id=%s order by id", [sid]):
        body = m["body"].strip() or phishing.html_to_text(m["html"])
        parts.append(f"From: {m['from_name']} <{m['from_addr']}>\nReceived: {m['received_at']:%Y-%m-%d}\nSubject: {m['subject']}\n\n{body}")
    return docs.mask("\n\n--- next email ---\n\n".join(parts))[:40_000]


def values_of(sid: int) -> dict[str, dict]:
    return {v["field"]: v for v in q("select * from extracted_values where submission_id=%s and current order by id", [sid])}


UNNAMED = ("Reading…", "Name not found")


def similar(sid: int) -> list[dict]:
    """Every other submission for the same business: matched by tax ID first, then name, then address."""
    subs = {s["id"]: s for s in q("""select s.id,s.ref,s.insured,s.broker_name,s.broker_email,s.status,s.stage,s.round,s.received_at,s.effective,s.tiv,
        (select value from extracted_values v where v.submission_id=s.id and v.field='tax_id' and v.current order by v.id desc limit 1) tax_id, d.outcome, d.reason
        from submissions s left join lateral (select outcome,reason from decisions where submission_id=s.id order by id desc limit 1) d on true order by s.id""")}
    places: dict[int, set[str]] = {}
    for l in q("select l.submission_id, l.address from locations l join submissions s on s.id=l.submission_id and s.round=l.round where l.address is not null"):
        places.setdefault(l["submission_id"], set()).add(address_key(l["address"]))
    me = subs.pop(sid)
    out = []
    for s in subs.values():
        if s["insured"] == UNNAMED[0]:
            continue
        a, b = tax_key(me["tax_id"]), tax_key(s["tax_id"])
        same_name = me["insured"] not in UNNAMED and name_key(s["insured"]) == name_key(me["insured"]) != ""
        if a and a == b:
            why, sure = "same tax ID", True
        elif same_name:
            why, sure = ("same name, but a different tax ID", False) if a and b else ("same name", True)
        elif places.get(sid, set()) & places.get(s["id"], set()) - {""}:
            why, sure = "same address, different name", False
        else:
            continue
        s["other_broker"] = not phishing.same_sender(s["broker_email"], me["broker_email"])
        s["outcome"] = {"quoted": "approved to quote", "declined": "declined"}.get(s["status"])
        out.append({**s, "why": why, "sure": sure, "relation": relate(me, s)})
    return out


OPEN = ("assistant", "waiting_broker", "underwriter", "referred")


def recheck_linked(sid: int):
    """A new or corrected submission can change what is true about others: pause them too, or lift a pause that no longer applies."""
    ref = must("select ref from submissions where id=%s", [sid])["ref"]
    ids = {s["id"] for s in similar(sid) if s["status"] in OPEN}
    ids |= {r["submission_id"] for r in q("""select f.submission_id from findings f join submissions s on s.id=f.submission_id and s.round=f.round
        where f.source='rule' and f.kind in ('duplicate','history') and f.resolved_at is null and f.title like %s and s.status = any(%s)""", [f"% {ref}", list(OPEN)])}
    for i in ids - {sid}:
        recheck(i)


def waits_for_choice(sid: int) -> bool:
    """Did another broker send the same business, with no choice made yet? If an underwriter already has the other one,
    this one is analysed after all, so that they can compare both. The same broker writing twice is no reason to wait:
    the second email often holds what was missing."""
    return any(o["relation"] == "duplicate" and o["sure"] and o["other_broker"] and o["status"] in ("preparing", "assistant", "waiting_broker") for o in similar(sid))


def unopened_links(sid: int) -> list[str]:
    """File-sharing links in the emails, unless files arrived in a later message."""
    services: list[str] = []
    for m in q("select e.id, e.body, e.html, exists(select 1 from documents d where d.email_id=e.id) files from emails e where e.submission_id=%s order by e.id", [sid]):
        found = phishing.shared_files(m["body"], m["html"])
        services = found or ([] if m["files"] else services)
    return services


def rules_for(sid: int) -> tuple[list[dict], list[str], dict]:
    s = must("select * from submissions where id=%s", [sid])
    values = {k: v["value"] for k, v in values_of(sid).items()}
    locs, claims = _table("locations", sid, s["round"]), _table("claims", sid, s["round"])
    files = case_files(sid)
    guide = must("select * from guide_versions where version=%s", [s["guide_version"]])
    top = must("select max(tiv_limit) m from users where role='underwriter' and active")["m"]
    text = case_email(sid) + "\n" + "\n".join(p["text"] for f in files for p in f["pages"])
    found = check_rules(values, locs, claims, {f["kind"] for f in files}, s["received_at"].date(), guide["rules"], top, text,
                        similar(sid), [f["filename"] for f in files if f["readable"] == "none"], unopened_links(sid))
    received = s["received_at"].date()
    found += more_rules(values, locs, claims, received, guide["rules"]) + against_history(values, claims, history.for_rules(sid), received)
    return found, allowed_outcomes(found), {"total_insured_value": total_value(values, locs), "schedule_total": schedule_total(locs), "claims": len(claims), "claims_cost": incurred(claims)}


def clauses_of(s: dict) -> list[dict]:
    """The guide this submission is judged by. The agents get only the types of business that could apply."""
    clauses = must("select clauses from guide_versions where version=%s", [s["guide_version"]])["clauses"]
    return relevant(clauses, classify({k: v["value"] for k, v in values_of(s["id"]).items()}, _table("locations", s["id"], s["round"])))


def _table(name: str, sid: int, round: int) -> list[dict]:
    return q(f"select * from {name} where submission_id=%s and round=%s order by id", [sid, round])


def record_for(sid: int, round: int) -> dict:
    doc_no = {f["id"]: f["n"] for f in case_files(sid)}
    def slim(r, keys):
        return {**{k: r[k] for k in keys}, "source": f"document {doc_no.get(r['document_id'], 0)}, page {r['page']}", "check": r["check_result"]}
    return {
        "values": {k: {"value": v["value"], "check": v["check_result"], **({"note": v["note"]} if v["note"] else {})} for k, v in values_of(sid).items()},
        "locations": [slim(l, ("n", "address", "state", "construction", "year_built", "occupancy", "sprinklered", "building_value", "contents_value")) | {"business_income_or_other_value": l["other_value"]} for l in _table("locations", sid, round)],
        "claims": [slim(c, ("loss_date", "line", "description", "paid", "reserved", "status")) for c in _table("claims", sid, round)],
    }


def recheck(sid: int):
    """Run the coded rules again after anything changes. Findings a person already settled stay settled."""
    s = must("select * from submissions where id=%s", [sid])
    found, _, totals = rules_for(sid)
    with tx() as c:
        settled = {f["title"] for f in q("select title from findings where submission_id=%s and round=%s and source='rule' and resolved_at is not null", [sid, s["round"]], c)}
        q("delete from findings where submission_id=%s and round=%s and source='rule' and resolved_at is null", [sid, s["round"]], c)
        for f in found:
            if f["title"] not in settled:
                _finding(c, sid, s["round"], "rule", f)
        for f in q("select id,clause,kind from findings where submission_id=%s and round=%s and source='analyst' and resolved_at is null", [sid, s["round"]], c):
            if _said_by_rule(f, found):
                q("delete from findings where id=%s", [f["id"]], c)
        q("update submissions set tiv=%s where id=%s", [totals["total_insured_value"], sid], c)
    if s["stage"] == "hold" and s["status"] in ("assistant", "waiting_broker") and not waits_for_choice(sid):
        if one("update submissions set stage='analyse', status='preparing', attempts=0 where id=%s and stage='hold' and status=%s returning id", [sid, s["status"]]):
            audit("System", "Analysis started: no longer waiting for a choice", submission=sid)


def _said_by_rule(f: dict, rules: list[dict]) -> bool:
    """Does a coded rule already raise this? Then the Analyst's copy only adds clutter. Its words stay in the full record."""
    clause = f["clause"]
    return bool(clause) and not clause.startswith("C-") and any(r.get("clause") == clause and (r["kind"] == f["kind"] and r["severity"] != "note" or clause == "S-1") for r in rules)


def _finding(c, sid: int, round: int, source: str, f: dict, evidence: list | None = None):
    q("insert into findings(submission_id,round,source,severity,kind,title,detail,clause,evidence) values (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
      [sid, round, source, f["severity"], f["kind"], f["title"][:160], f["detail"], f.get("clause"), Jsonb(evidence or [])], c)


# --- the stages --------------------------------------------------------------------------------------------------------

def read(sid: int):
    s = must("select * from submissions where id=%s", [sid])
    files, email = case_files(sid, content=True), case_email(sid)
    d = agents.reader_agent(files, email, sid, s["round"])
    ids = {f["n"]: f["id"] for f in files}
    with tx() as c:
        _hold_still(c, sid, s["round"], "read")
        keep = {r["field"] for r in q("select field from extracted_values where submission_id=%s and current and check_result='person'", [sid], c)}
        q("update extracted_values set current=false where submission_id=%s and current and check_result<>'person'", [sid], c)
        for v in d.values:
            if v.field not in keep:
                keep.add(v.field)
                q("insert into extracted_values(submission_id,round,field,value,document_id,page,quote,check_result) values (%s,%s,%s,%s,%s,%s,%s,%s)",
                  [sid, s["round"], v.field, v.value.strip(), ids.get(v.document), v.page, v.quote, agents.value_check(files, email, v)], c)
        for g in d.not_found:
            if g.field not in keep:
                keep.add(g.field)
                q("insert into extracted_values(submission_id,round,field,check_result,note) values (%s,%s,%s,'missing',%s)", [sid, s["round"], g.field, g.why], c)
        for table in ("locations", "claims"):
            q(f"delete from {table} where submission_id=%s and round=%s", [sid, s["round"]], c)
        for i, l in enumerate(d.locations, 1):
            q("""insert into locations(submission_id,round,n,address,state,construction,year_built,occupancy,sprinklered,building_value,contents_value,other_value,document_id,page,quote,check_result)
                values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", [sid, s["round"], i, l.address, l.state, l.construction, l.year_built, l.occupancy, l.sprinklered, l.building_value, l.contents_value, l.other_value,
                 ids.get(l.document), l.page, l.quote, agents.check_source(files, email, l, [l.building_value, l.contents_value, l.other_value])], c)
        for x in d.claims:
            q("insert into claims(submission_id,round,loss_date,line,description,paid,reserved,status,document_id,page,quote,check_result) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
              [sid, s["round"], x.loss_date, x.line, x.description, x.paid, x.reserved, x.status, ids.get(x.document), x.page, x.quote, agents.check_source(files, email, x, [x.paid, x.reserved])], c)
        for k in d.documents:
            if k.document in ids:
                q("update documents set kind=%s where id=%s", [k.kind, ids[k.document]], c)
        got = {r["field"]: r["value"] for r in q("select field,value from extracted_values where submission_id=%s and current", [sid], c)}
        q("update submissions set insured=%s, state=%s, need_by=%s, effective=%s, stage='analyse' where id=%s", [got.get("insured_name") or UNNAMED[1], got.get("state"), to_date(got.get("need_by")), to_date(got.get("effective_date")), sid], c)
        checks = q("select check_result, count(*) n from extracted_values where submission_id=%s and current group by 1", [sid], c)
        audit("Reader agent", "Documents read", submission=sid, detail={r["check_result"]: r["n"] for r in checks} | {"locations": len(d.locations), "claims": len(d.claims)}, c=c)
    history.link(sid)
    recheck(sid)
    recheck_linked(sid)


def _analyse(sid: int, earlier: tuple[dict, str] | None = None) -> agents.Analysis:
    s = must("select * from submissions where id=%s", [sid])
    stage = "review" if earlier else "analyse"
    if s["stage"] != stage:
        raise Overtaken
    found, allowed, totals = rules_for(sid)
    files, email = case_files(sid, content=True), case_email(sid)
    clauses = clauses_of(s)
    tools = {"rules": lambda: {"findings": found, "allowed": allowed, "totals": totals}, "policies": policy.look_up, "tells": lambda text: history.tells(sid, text), "similar": lambda: [{k: str(v) if hasattr(v, "isoformat") else v for k, v in x.items() if k not in ("id", "stage", "round", "tax_id")} for x in similar(sid)] or "None found."}
    a, overruled = agents.analyst_agent(files, email, record_for(sid, s["round"]), clauses, tools, sid, s["round"], earlier)
    ids = {f["n"]: f["id"] for f in files}

    def point(p) -> dict:
        return {"text": p.text, "clause": p.clause, "document_id": ids.get(p.document or 0), "page": p.page, "quote": p.quote, "email": p.document == 0,
                "check": agents.check_source(files, email, p) if p.quote and p.document is not None else "none"}
    with tx() as c:
        _hold_still(c, sid, s["round"], stage)
        q("delete from findings where submission_id=%s and round=%s and source in ('analyst','security') and resolved_at is null", [sid, s["round"]], c)
        for f in files:
            for flag in f["flags"]:
                if flag["type"] != "unreadable":
                    _finding(c, sid, s["round"], "security", {"severity": "stop", "kind": "security", "title": "Hidden instructions in a document" if flag["type"] == "instructions" else "Hidden text in a document",
                             "detail": f"{f['filename']}, page {flag['page']}. {flag['note']}. It was removed before the agents read the file. Ask the broker where the file came from."},
                             [{"text": flag["quote"], "document_id": f["id"], "page": flag["page"], "quote": flag["quote"], "check": "verified"}])
        for f in a.findings:
            if f.kind == "duplicate" and similar(sid):  # the coded rule raises this one, and lifts it when a person chooses
                continue
            if _said_by_rule(f.model_dump(), found):
                continue
            _finding(c, sid, s["round"], "analyst", {**f.model_dump(), "detail": f.text}, [point(f)] if f.quote else [])
        q("insert into recommendations(submission_id,round,outcome,summary,reasons_for,reasons_against,revised,guide_version,analysis) values (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
          [sid, s["round"], a.outcome, a.summary, Jsonb([point(p) for p in a.reasons_for]), Jsonb([point(p) for p in a.reasons_against]), bool(earlier), s["guide_version"],
           Jsonb({**a.model_dump(), "overruled_by_code": overruled, "allowed": allowed})], c)
        q("update broker_requests set status='dropped' where submission_id=%s and status='draft'", [sid], c)
        if a.broker_request:
            subject = f"[{s['ref']}] {a.broker_request.subject}"
            q("insert into broker_requests(submission_id,round,draft_subject,draft_body) values (%s,%s,%s,%s)", [sid, s["round"], subject, a.broker_request.body], c)
        audit("Analyst agent", "Recommendation revised" if earlier else "Recommendation made", submission=sid, detail={"outcome": a.outcome, "overruled_by_code": overruled}, c=c)
    return a


def analyse(sid: int):
    round = must("select round from submissions where id=%s", [sid])["round"]
    if waits_for_choice(sid):  # only the chosen one is worth the Analyst's and Reviewer's time. The other is closed
        with tx() as c:
            _hold_still(c, sid, round, "analyse")
            q("update broker_requests set status='dropped' where submission_id=%s and status='draft'", [sid], c)
            q("update submissions set stage='hold', status='assistant', prepared_at=now(), last_error=null where id=%s", [sid], c)
            audit("System", "Waiting for a person to choose between two submissions", submission=sid, c=c)
        return
    _analyse(sid)
    if not one("update submissions set stage='review' where id=%s and round=%s and stage='analyse' returning id", [sid, round]):
        raise Overtaken


def _looked_up(sid: int, round: int) -> list[dict]:
    """Exactly what our own systems told the Analyst, so that the Reviewer tests the analysis against the same facts."""
    run = one("select steps from agent_runs where submission_id=%s and round=%s and agent='Analyst' and status='ok' order by id desc limit 1", [sid, round])
    steps: list[dict] = (run["steps"] if run else None) or []
    return [{"tool": x["tool"], "result": x["output"]} for x in steps if x["type"] == "result" and x["tool"] in ("look_up_policies", "find_similar_submissions")]


def review(sid: int):
    s = must("select * from submissions where id=%s", [sid])
    files, email = case_files(sid, content=True), case_email(sid)
    rec = must("select * from recommendations where submission_id=%s order by id desc limit 1", [sid])
    clauses = clauses_of(s)
    found, _, _ = rules_for(sid)
    r = agents.reviewer_agent(files, email, record_for(sid, s["round"]), rec["analysis"], [{k: f[k] for k in ("title", "detail", "clause")} for f in found], clauses, sid, s["round"], _looked_up(sid, s["round"]))
    ids = {f["n"]: f["id"] for f in files}
    with tx() as c:
        _hold_still(c, sid, s["round"], "review")
        q("delete from findings where submission_id=%s and round=%s and source='reviewer' and resolved_at is null", [sid, s["round"]], c)
        for x in r.challenges:
            ev = [{"text": x.quote, "document_id": ids.get(x.document or 0), "page": x.page, "quote": x.quote, "check": agents.check_source(files, email, x)}] if x.quote and x.document is not None else []
            _finding(c, sid, s["round"], "reviewer", {**x.model_dump(), "kind": "other"}, ev)
        audit("Reviewer agent", "Agreed" if r.verdict == "agree" else "Challenged the recommendation", submission=sid, detail={"note": r.note}, c=c)
    if r.verdict == "challenge" and not rec["revised"]:
        again = _analyse(sid, (rec["analysis"], r.note + "\n" + "\n".join(f"- {x.title}: {x.detail}" for x in r.challenges)))
        if again.outcome != rec["outcome"]:  # a complaint about the first outcome has been dealt with. The note and the run keep it on record
            q("delete from findings where submission_id=%s and round=%s and source='reviewer' and resolved_at is null and title = any(%s)", [sid, s["round"], [x.title[:160] for x in r.challenges if x.about == "recommendation"]])
    recheck(sid)  # another submission for the same business may have arrived while the agents were working
    with tx() as c:
        _hold_still(c, sid, s["round"], "review")
        q("update recommendations set review_note=%s where id=(select max(id) from recommendations where submission_id=%s)", [r.note, sid], c)
        q("update submissions set stage='done', status='assistant', prepared_at=now(), last_error=null where id=%s", [sid], c)
    audit("System", "Ready for an underwriting assistant", submission=sid, detail={"tiv": money(must("select tiv from submissions where id=%s", [sid])["tiv"])})
