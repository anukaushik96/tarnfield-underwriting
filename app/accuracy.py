"""Compares what the agents read from the sample emails with the answer key that was used to make them."""
import json
from datetime import date

from . import case as cases
from . import config, parse
from .case import cost
from .config import LEVEL_NAMES
from .db import many, one
from .fields import FIELDS

FREE_TEXT = {"activity", "products", "products_use", "business_address"}     # worded differently each time, so checked by eye


def measure(c):
    key = json.loads((config.ROOT / "samples/answer_key.json").read_text())
    rows = []
    for sample in key:
        s = one(c, "SELECT s.* FROM submission s JOIN file f ON f.submission_id = s.id WHERE f.message_id = %s", f"{sample['id']}@samples.example")
        if s is None or s["step"] in ("intake", "reading"):
            rows.append(dict(sample=sample, s=s, checks=None))
            continue
        # Only what the agents read from the first email. A person's corrections and later replies don't count.
        facts = many(c, """SELECT f.*, p.label, p.title AS page_title, p.form, fi.name AS file_name FROM fact f JOIN page p ON p.id = f.page_id JOIN file fi ON fi.id = p.file_id
                           WHERE f.submission_id = %s AND f.version = 1 AND f.entered_by IS NULL AND (f.replaced_by IS NULL OR f.replaced_by <> 'Checking agent') ORDER BY f.id""", s["id"])
        case = cases.Case(dict(s, settled_value=None, settled_buildings=None), facts)
        checks = list(_compare(case, sample))
        advice = one(c, "SELECT * FROM advice WHERE submission_id = %s ORDER BY id LIMIT 1", s["id"])
        rows.append(dict(sample=sample, s=s, checks=checks, right=sum(x["ok"] for x in checks), wrong=[x for x in checks if not x["ok"]], result=_result(sample, s, advice, c)))
    done = [r for r in rows if r["checks"] is not None]
    return dict(rows=rows, right=sum(r["right"] for r in done), total=sum(len(r["checks"]) for r in done), done=len(done))


def _compare(case, sample):
    def one_fact(where, field, expected, readings):
        got = [parse.value_of(field, f["value"]) for f in readings]
        want = date.fromisoformat(expected) if FIELDS[field].kind == "date" else expected
        if FIELDS[field].kind == "text":
            clean = parse.simple_name if field in ("business_name", "signed_by") else parse.simple
            ok = any(clean(g) == clean(want) for g in got if g) if field != "tax_id" else any(parse.same("tax_id", g, want) for g in got if g)
        else:
            ok = want in got
        return dict(what=f"{where}{FIELDS[field].label}", expected=parse.show(field, str(expected)), got=", ".join(dict.fromkeys(parse.show(field, f["value"]) for f in readings)) or "Not found", ok=ok)

    for field, expected in sample["facts"].items():
        if field in FIELDS and field not in FREE_TEXT:
            yield one_fact("", field, expected, case.business.get(field, []))
    for b in sample["buildings"]:
        found = case.buildings.get(parse.simple_address(b["address"]), {})
        for field, expected in b.items():
            if field != "address":
                yield one_fact(f"{b['address']}: ", field, expected, found.get(field, []))
    for claim in sample["claims"]:
        match = [f for f in case.claims if f["data"]["date"] == claim["date"] and cost(f["data"]) == claim["total"]]
        yield dict(what=f"Claim of {claim['date']}", expected=parse.money(claim["total"]), got=parse.money(claim["total"]) if match else "Not found", ok=bool(match))


def _result(sample, s, advice, c):
    """The first place the submission stopped, or the recommendation, against what the guide says it should be."""
    want = sample["expected"]
    if want["stop"]:
        kinds = {f["kind"] for f in many(c, "SELECT kind FROM finding WHERE submission_id = %s", s["id"])}
        names = {"value": "Stops because two values disagree", "missing": "Stops because something is missing", "broker": "Stops because two brokers sent it"}
        reached = s["linked_to"] is not None if want["stop"] == "broker" else s["settled_value"] is not None or s["stop"] == want["stop"] or want["stop"] in kinds or s["version"] > 1
        return dict(want=names[want["stop"]], got="As expected" if reached else "It didn't stop", ok=reached)
    wanted = f"{want['outcome']}, {want['authority'].lower()}"
    if advice is None:
        return dict(want=wanted, got="No recommendation yet", ok=None)
    got = f"{advice['outcome']}, {LEVEL_NAMES[advice['level']].lower()}"
    return dict(want=wanted, got=got, ok=got == wanted)
