"""Everything a person can do to a submission. Each action checks who is asking and leaves a line in the timeline."""
from datetime import date, datetime, timezone

from . import case as cases
from . import parse, pipeline, policy_system
from .config import LEVEL_NAMES, READ_ONLY, Person
from .db import insert, log, many, one, update
from .fields import FIELDS, LABELS


class NotAllowed(Exception):
    """Shown to the person as a short message."""


def _open(c, sid, person: Person, statuses=("stopped", "waiting", "ready", "referred")):
    if person.id in READ_ONLY:
        raise NotAllowed("Compliance can read everything but can't change a submission.")
    s = one(c, "SELECT * FROM submission WHERE id = %s FOR UPDATE", sid)
    advising = s and s["status"] == "working" and s["step"] == "advising" and "ready" in statuses     # corrections can still be made, and the advice then starts over
    if s is None or (s["status"] not in statuses and not advising):
        raise NotAllowed("This submission has moved on. Look at its current state first.")
    return s


def _reason(text, least=5):
    text = (text or "").strip()
    if len(text) < least:
        raise NotAllowed("Please give a short reason. It becomes part of the record.")
    return text


def _log(c, sid, person, did, received="", passed_on="", **data):
    log(c, sid, "Person", f"{person.name}, {person.role}", did, received, passed_on, **data)


# ---------- facts ----------
def correct_fact(c, sid, person, field, building, value, note):
    """Changes a fact or adds a missing one. The old reading stays in the record."""
    s, note = _open(c, sid, person), _reason(note)
    if field not in FIELDS or parse.value_of(field, value) is None:
        raise NotAllowed(f"That isn't a value this field can hold. Use a format such as {_example(field)}.")
    case = cases.load(c, s)
    key = parse.simple_address(building) if building else None
    old = case.fact(field, key) if key is None or key in case.buildings else None
    readings = (case.buildings.get(key, {}) if key else case.business).get(field, [])
    insert(c, "fact", submission_id=sid, version=s["version"], field=field, building=building or "", value=value.strip(), entered_by=person.name, note=note,
           **({"page_id": old["page_id"], "place": old["place"], "box": old["box"]} if old and old["page_id"] and old["box"] else {}))
    for f in readings:
        update(c, "fact", f["id"], replaced_by=person.name)
    if field in ("total_insured_value", "location_total"):
        update(c, "submission", sid, settled_value=None, settled_buildings=None)
    before = f"from {parse.show(field, old['value'])} " if old else ""
    where = f" for {building.split(',')[0]}" if building else ""
    _log(c, sid, person, f"{'Changed' if old else 'Added'} {FIELDS[field].label.lower()}{where} {before}to {parse.show(field, value)}. {note}", passed_on="The checks run again")
    pipeline.carry_on(c, sid)


def _example(field):
    kind = FIELDS[field].kind if field in FIELDS else "text"
    return {"money": "6400000", "number": "12", "percent": "35%", "year": "2004", "date": "2027-03-01", "yesno": "Yes"}.get(kind, "plain text")


def relabel(c, sid, person, page_id, label):
    _open(c, sid, person)
    page = one(c, "SELECT p.*, f.name FROM page p JOIN file f ON f.id = p.file_id WHERE p.id = %s AND f.submission_id = %s", page_id, sid)
    if page is None or label not in LABELS:
        raise NotAllowed("That page or label doesn't exist.")
    if page["label"] == label:
        return
    update(c, "page", page_id, label=label, why=f"Chosen by {person.name}")
    _log(c, sid, person, f"Changed the label of {page['name']}, {page['title']} from {page['label'].lower()} to {label.lower()}.", passed_on="The checks run again")
    pipeline.carry_on(c, sid)


# ---------- answers to a stop ----------
def settle_value(c, sid, person, value, reason):
    s, reason = _open(c, sid, person), _reason(reason)
    option = next((o for o in cases.load(c, s).insured_values() if o["value"] == value), None)
    if option is None:
        raise NotAllowed("Choose one of the values on the file, or correct a figure first.")
    update(c, "submission", sid, settled_value=value, settled_buildings=option["buildings"] or None)
    _log(c, sid, person, f"Settled the insured value at {parse.money(value)}. {reason}", received="Two different values", passed_on=f"{parse.money(value)} is used from here on")
    pipeline.carry_on(c, sid)


def go_without(c, sid, person, item, reason):
    s, reason = _open(c, sid, person), _reason(reason)
    f = one(c, "SELECT * FROM finding WHERE submission_id = %s AND item = %s AND kind = 'missing'", sid, item)
    if f is None:
        raise NotAllowed("That item is no longer missing.")
    update(c, "submission", sid, waived=[*s["waived"], item])
    _log(c, sid, person, f"Went on without this: {f['title'].lower()}. {reason}", passed_on="Counts as an exception to the guide, rule A4")
    pipeline.carry_on(c, sid)


def rivals(c, s):
    """The open submissions for the same business that wait for the same choice."""
    return many(c, "SELECT * FROM submission WHERE business_id = %s AND status = ANY(%s) AND linked_to IS NOT NULL AND NOT broker_settled ORDER BY received_at", s["business_id"], list(pipeline.OPEN))


def choose_broker(c, sid, person, reason):
    """The person goes on with this submission. The others are closed, and a letter to each other broker is drafted."""
    s, reason = _open(c, sid, person), _reason(reason)
    if s["stop"] != "broker":
        raise NotAllowed("This submission isn't waiting for a choice of broker.")
    for other in rivals(c, s):
        if other["id"] == sid:
            continue
        update(c, "submission", other["id"], status="closed", stop=None, broker_settled=True)
        c.execute("DELETE FROM message WHERE submission_id = %s AND status = 'draft'", [other["id"]])
        insert(c, "message", submission_id=other["id"], version=other["version"], subject=f"Re: {other['subject']}", body=f"""Hello {(other['broker_contact'] or '').split(' ')[0] or 'there'},

Thank you for sending us {other['business_name']}. We are already working on this business through another broker, so we can't offer terms through you at the moment.

If the business would like you to act for it instead, please send us a letter saying so, signed by the business, and we will look at it straight away.

Kind regards,
Tarnfield Commercial Insurance, Submissions team""")
        _log(c, other["id"], person, f"Closed because the business is handled through another broker's submission, {sid}. {reason}")
    update(c, "submission", sid, broker_settled=True)
    _log(c, sid, person, f"Chose {s['broker_company']} as the broker for this business. {reason}", received="Two brokers, one business", passed_on="The other submission is closed, not deleted")
    pipeline.carry_on(c, sid)


def keep_separate(c, sid, person, reason):
    s, reason = _open(c, sid, person), _reason(reason)
    update(c, "submission", sid, broker_settled=True)
    _log(c, sid, person, f"Kept this separate from {s['linked_to']}. {reason}")
    pipeline.carry_on(c, sid)


def join(c, sid, person):
    """Copies the files of a second submission into the first as a new version, then closes the second."""
    s = _open(c, sid, person)
    if s["stop"] != "duplicate":
        raise NotAllowed("This submission isn't waiting for that choice.")
    first = _open(c, s["linked_to"], person)
    version, pages = first["version"] + 1, {}
    for f in many(c, "SELECT * FROM file WHERE submission_id = %s ORDER BY id", sid):
        new = insert(c, "file", **_copy(f, submission_id=first["id"], version=version, message_id=None))
        for p in many(c, "SELECT * FROM page WHERE file_id = %s ORDER BY id", f["id"]):
            pages[p["id"]] = insert(c, "page", **_copy(p, file_id=new["id"]))["id"]
    for f in many(c, "SELECT * FROM fact WHERE submission_id = %s AND replaced_by IS NULL ORDER BY id", sid):
        insert(c, "fact", **_copy(f, submission_id=first["id"], version=version, page_id=pages.get(f["page_id"])))
    update(c, "submission", first["id"], version=version, status="working", step="checking", stop=None, settled_value=None, settled_buildings=None)
    update(c, "submission", sid, status="closed", stop=None)
    _log(c, first["id"], person, f"Added the files from {sid} as version {version}.", passed_on="The checks run again on everything")
    _log(c, sid, person, f"Added to {first['id']} and closed.")
    return first["id"]


def _copy(row, **changes):
    row = {k: v for k, v in {**row, **changes}.items() if k not in ("id", "created_at") and v is not None}
    return row


# ---------- the broker ----------
def send_message(c, sid, person, subject, body):
    s = _open(c, sid, person, ("stopped", "waiting", "closed"))
    m = one(c, "SELECT * FROM message WHERE submission_id = %s AND status = 'draft' ORDER BY id DESC LIMIT 1", sid)
    if m is None or not body.strip():
        raise NotAllowed("There is no message to send.")
    edited = body.strip().replace("\r\n", "\n") != m["body"].strip()
    update(c, "message", m["id"], subject=subject.strip() or m["subject"], body=body.strip(), status="sent", approved_by=person.name, approved_at=datetime.now(timezone.utc))
    if s["status"] == "stopped":
        update(c, "submission", sid, status="waiting")
    _log(c, sid, person, f"Approved the message to {s['broker_contact'] or s['broker_email']}{' after editing it' if edited else ''}.", received="A draft", passed_on="Sending is simulated in this demo")


def add_files(c, sid, person, attachments, text):
    s = _open(c, sid, person, ("stopped", "waiting", "ready", "referred", "failed"))
    pipeline.add_files(c, s, dict(message_id=None, name=person.name, address="", subject="", body=text.strip(), attachments=attachments))


def try_again(c, sid, person):
    _open(c, sid, person, ("failed",))
    update(c, "submission", sid, status="working", error=None, lease=None)
    _log(c, sid, person, "Asked for the failed step to run again.")


# ---------- the decision ----------
def may(person, advice, action):
    """Dana: underwriters quote up to $10M, seniors up to $50M, the chief above. Any exception to the guide goes one level up."""
    if person.level == 0:
        return False
    exception = min(3, advice["value_level"] + 1)
    if action == "Quote":
        return person.level >= (advice["value_level"] if advice["outcome"] == "Quote" else exception)
    if action == "Decline":
        return person.level >= advice["value_level"]
    return person.level < 3


def latest_advice(c, s):
    return one(c, "SELECT * FROM advice WHERE submission_id = %s ORDER BY id DESC LIMIT 1", s["id"])


def decide(c, sid, person, action, reason, advice_id):
    s, reason = _open(c, sid, person, ("ready", "referred")), _reason(reason, 10)
    advice = latest_advice(c, s)
    if s["status"] == "working" or advice is None or advice["id"] != advice_id:
        raise NotAllowed("The recommendation changed while you were reading. Please look at the new one first.")
    if action not in ("Quote", "Decline", "Refer") or not may(person, advice, action):
        raise NotAllowed(f"{person.role} can't {action.lower()} this submission. Refer it instead.")
    insert(c, "decision", submission_id=sid, advice_id=advice["id"], person=person.name, role=person.role, action=action, reason=reason, recommended=advice["outcome"], insured_value=advice["insured_value"])
    if action == "Refer":
        level = min(3, max(person.level + 1, s["level"] or 1))
        update(c, "submission", sid, status="referred", level=level)
        _log(c, sid, person, f"Referred to the {LEVEL_NAMES[level].lower()}. {reason}", received=f"Recommendation: {advice['outcome']}", passed_on=f"The {LEVEL_NAMES[level].lower()} decides")
        return
    update(c, "submission", sid, status="decided")
    b = one(c, "SELECT * FROM business WHERE id = %s", s["business_id"])
    r = policy_system.create(c, business_name=s["business_name"] or b["name"], tax_id=b["tax_id"], address=b["address"], broker=s["broker_company"], start_date=s["start_date"] or date.today(),
                             status="Quoted" if action == "Quote" else "Declined", decision=action, note=reason, decided_by=f"{person.name}, {person.role}", submission_ref=sid)
    _log(c, sid, person, f"Decided: {action.lower()}. {reason}", received=f"Recommendation: {advice['outcome']}", passed_on=f"Written to the policy system as {r['id']}")
