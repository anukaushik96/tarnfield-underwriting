"""Stand-ins for the four agents, used only by the tests, so they run without a Gemini key and cost nothing.

They answer from the sample definitions. The app itself never imports this file.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "samples"))
from definitions import REPLY, SAMPLES, total_insured_value  # noqa: E402

from app import llm  # noqa: E402
from app.agents import advising, checking, intake, reading  # noqa: E402
from app.db import connect, one  # noqa: E402
from app.fields import FIELDS  # noqa: E402

ACTIVITY = {"1": "I22", "2": "I48", "3": "I36", "4": "I67", "5": "I77", "6": "I69", "7": "I47", "8": "I22"}
KINDS = {"1": "retail", "2": "manufacturing", "3": "wholesale", "4": "restaurant", "5": "contractor", "6": "hotel", "7": "wholesale", "8": "retail"}


def answer(data):
    return llm.Answer(data, "stand-in for tests", 0.1, 1000, 100)


def sample_for(email_address):
    return next(s for s in SAMPLES if s["email"]["address"] == email_address)


def label_of(page):
    name, text = page["file_name"].lower(), json.dumps(page["content"]).lower()
    if name == "scan0031.pdf" or ("fax" in name and page["number"] == 4):
        return "Claims history"
    if page["file_name"] == "Email":
        return "Broker email"
    if "claims report" in text or "loss run" in name or "claims" in name:
        return "Claims history"
    if page["form"] == "table" or "schedule" in text or "schedule" in name or "locations" in name:
        return "Schedule of locations and values"
    return "Application form"


def fake_intake(email, pages):
    s = sample_for(email["address"])
    return answer(intake.Intake(business_name=s["business"]["business_name"], business_address="", tax_id="", broker_company=s["email"]["company"],
                                broker_contact=s["email"]["sender"], business_kind=KINDS[s["id"][0]],
                                pages=[intake.PageLabel(page=p["id"], label=label_of(p), why="Test") for p in pages]))


def fake_reading(pages):
    with connect() as c:        # a file alone doesn't say which sample it belongs to
        row = one(c, "SELECT s.broker_email FROM submission s JOIN file f ON f.submission_id = s.id JOIN page p ON p.file_id = f.id WHERE p.id = %s", pages[0]["id"])
    s, facts, claims = sample_for(row["broker_email"]), [], []
    own_schedule = any(kind in f for f in s["files"] for kind in ("schedule", "csv", "rows", "titled", "sheets"))

    def fact(page, field, value, building=""):
        facts.append(reading.Fact(field=field, building=building, value=str(value), quote=str(value), page=page["id"], place="", box_2d=[100, 100, 130, 300], confidence="high"))

    def claim(page, date, kind, what, paid, reserved, status, storm=False):
        claims.append(reading.Claim(date=date, kind=kind, what_happened=what, paid=paid, reserved=reserved, status=status, catastrophe=storm, quote=what, page=page["id"], place="", box_2d=[0] * 4))

    for p in pages:
        label = label_of(p)
        if label == "Application form" and p is pages[0]:
            for k, v in {**s["business"], **s["form"], **s.get("cooking", {})}.items():
                if k in FIELDS and v is not None:
                    fact(p, k, v)
            fact(p, "total_insured_value", total_insured_value(s, True))
        if p is pages[0] and (label.startswith("Schedule") or (label == "Application form" and not own_schedule)):
            for b in s["buildings"]:
                for k, v in b.items():
                    if k in FIELDS and v is not None:
                        fact(p, k, v, b["address"])
        if label == "Broker email":
            for k, v in s.get("email_facts", {}).items():
                fact(p, k, v)
            if e := s.get("email_only_claim"):
                claim(p, e["date"], "Property", e["what"], 0, e["amount"], "Open")
        if label == "Claims history":
            report = REPLY["claims"] if "December" in p["file_name"] else s["claims"]
            fact(p, "claims_report_date", report["report_date"])
            fact(p, "claims_period_start", report["start"])
            for r in report["rows"]:
                claim(p, r["date"], r["kind"], r["what"], r["paid"], r["reserved"], r["status"], r.get("catastrophe", False))
    return answer(reading.Reading(facts=facts, claims=claims, instructions_found=[]))


def fake_checking(facts_text, findings, pages):
    needs = [f for f in findings if f["blocks"]]
    body = "Hello,\n\nCould you send:\n" + "\n".join(f["title"] for f in needs) if needs else ""
    return answer(checking.Checking(explanations=[checking.Explanation(problem=f["id"], explanation="A test explanation.") for f in needs], corrections=[], missed_facts=[], new_findings=[],
                                    message_subject="A few things we need" if needs else "", message_body=body))


def fake_advising(case, facts_text, findings, received):
    rule = ACTIVITY[sample_for(case.submission["broker_email"])["id"][0]]
    r = advising.guide.RULES[rule]
    result = advising.apply(case, [dict(rule=rule, activity=r["what"], property=r["property"], liability=r["liability"], reason="Test.")], [], received)
    return answer(advising.Advice(headline=f"{result['outcome']} because of the main test reason.", main_result=result["outcome"], open_doubts=["A test doubt."],
                                  reasons=[advising.Reason(text="A test reason.", facts=[case.facts[0]["id"]], rules=[result["rules"][0]["rule"]])])), result


def install(patch):
    """patch(module, name, function) is pytest's monkeypatch.setattr, or plain setattr for a local demo."""
    for module, function in ((intake, fake_intake), (reading, fake_reading), (checking, fake_checking), (advising, fake_advising)):
        patch(module, "run", function)
