"""The checks that ordinary code does: sums, dates, disagreements and missing items.

Each finding names the facts behind it. A finding that blocks stops the submission until a person deals with it.
"""
from datetime import timedelta

from . import config, parse
from .case import cost
from .fields import FIELDS

COMPARE_TEXT = {"tax_id", "business_name", "state", "construction"}


def finding(kind, title, detail="", blocks=False, rule=None, item=None, facts=()):
    return dict(kind=kind, title=title, detail=detail, blocks=blocks, rule=rule, item=item, fact_ids=list(facts), found_by="Code")


def run(case, received):
    """received: the date the submission arrived. Report ages are measured from it, so a result never changes with time."""
    return [*_value(case), *_disagreements(case), *_sums(case), *_missing(case, received), *_claims(case, received), *_unmatched(case)]


def _value(case):
    options = case.insured_values()
    if len(options) < 2 or case.submission["settled_value"] is not None:
        return []
    said = " and ".join(f"{parse.money(o['value'])} ({', '.join(o['sources']).lower()})" for o in options)
    gap = options[-1]["value"] - options[0]["value"]
    extra = [case.name(b) for b in options[-1]["buildings"] if b not in options[0]["buildings"]]
    why = f" The gap of {parse.money(gap)} is exactly the value of {' and '.join(extra)}." if extra and options[0]["buildings"] else f" They are {parse.money(gap)} apart."
    return [finding("value", "The insured value isn't settled", f"The file gives {said}.{why}", True, "S6", facts=[i for o in options for i in o["fact_ids"]])]


def _disagreements(case):
    out = []

    def compare(field, readings, where=""):
        spec = FIELDS[field]
        if field in ("total_insured_value", "building_count") or (spec.kind == "text" and field not in COMPARE_TEXT) or any(f["entered_by"] for f in readings):
            return
        different = [readings[0]]
        for f in readings[1:]:
            same = _same_name(f["value"], readings[0]["value"]) if field == "business_name" else parse.same(field, f["value"], readings[0]["value"])
            if not same:
                different.append(f)
        if len(different) > 1:
            said = "; ".join(f"{parse.show(field, f['value'])} ({(f['label'] or 'entered by hand').lower()})" for f in different)
            out.append(finding("conflict", f"{spec.label}{where} differs between documents", said + ".", facts=[f["id"] for f in different]))

    for field, readings in case.business.items():
        compare(field, readings)
    for key, b in case.buildings.items():
        for field, readings in b.items():
            if field != "_name":
                compare(field, readings, f" at {b['_name']}")
    count = case.value("building_count")
    if count is not None and case.buildings and count != len(case.buildings):
        out.append(finding("conflict", "The number of buildings differs", f"One document says {count}, but the file describes {len(case.buildings)}: "
                           + ", ".join(b["_name"] for b in case.buildings.values()) + ".", facts=case.ids("building_count")))
    stated = case.value("claims_count")
    if stated is not None and case.value("claims_report_date") and stated != len(case.reported_claims()):
        out.append(finding("conflict", "The number of claims differs", f"A document states {stated}, but the claims report lists {len(case.reported_claims())}.", facts=case.ids("claims_count")))
    return out


def _same_name(a, b):
    """'Redfern & Daughters' is the short form of 'Redfern & Daughters Builders, Inc.'"""
    a, b = sorted((parse.simple_name(a), parse.simple_name(b)), key=len)
    return b.startswith(a)


def _sums(case):
    out = []
    for b in case.buildings:
        parts = [case.value(k, b) for k in ("building_value", "contents_value", "income_value")]
        total = case.value("location_total", b)
        if total is not None and None not in parts and sum(parts) != total:
            out.append(finding("sum", f"The values for {case.name(b)} don't add up", f"The parts come to {parse.money(sum(parts))}, but the stated total is {parse.money(total)}.",
                               facts=case.ids("building_value", "contents_value", "income_value", "location_total", building=b)))
    return out


BUSINESS_NEEDS = [("S1", k) for k in ("business_name", "tax_id", "activity", "year_started", "cover_wanted", "start_date", "signed_date")] + [("S4", "subcontracted_share"), ("S4", "products")]
BUILDING_NEEDS = [("S2", k) for k in ("use", "construction", "year_built", "stories", "floor_area", "sprinklers", "burglar_alarm", "occupancy")] + [("S3", "roof_type"), ("S3", "roof_year"), ("S2", "protection_grade")]


def _missing(case, received):
    out = []

    def need(rule, item, title, detail="", facts=()):
        waived = item in case.submission["waived"]
        out.append(finding("waived" if waived else "missing", title, detail, not waived, rule, item, facts))

    for rule, field in BUSINESS_NEEDS:
        if case.value(field) is None:
            need(rule, field, f"{FIELDS[field].label} is missing")
    if case.value("annual_sales") is None and case.value("payroll") is None:
        need("S4", "annual_sales", "Yearly sales or payroll is missing")
    if not case.buildings:
        need("S2", "buildings", "There is no list of buildings and values")
    for b in case.buildings:
        gaps = [(r, k) for r, k in BUILDING_NEEDS if case.value(k, b) is None]
        if received.year - (case.value("year_built", b) or received.year) > 30:
            gaps += [("S3", k) for k in ("wiring_year", "plumbing_year", "heating_year") if case.value(k, b) is None]
        for rule, field in gaps:
            need(rule, f"{field}|{b}", f"{FIELDS[field].label} is missing for {case.name(b)}")
    if case.buildings and not case.insured_values():
        need("S6", "total_insured_value", "The insured value is missing")

    kind = case.submission["business_kind"]
    if kind == "restaurant":
        for k in ("extinguishing_system", "cleaning_months"):
            if case.value(k) is None:
                need("S7", k, f"{FIELDS[k].label} is missing")
    if (case.value("subcontracted_share") or 0) > 0 and case.value("subcontractor_insurance") is None:
        need("S7", "subcontractor_insurance", "Proof that subcontractors are insured is missing")
    if kind == "manufacturing" and case.value("products_use") is None:
        need("S7", "products_use", "What the products are used for is missing")

    report = case.value("claims_report_date")
    if report is None:
        need("S5", "claims_report", "There is no claims history", "Tarnfield needs five years of claims in reports issued within the last 90 days.")
    else:
        age = (received - report).days
        if age > config.CLAIMS_REPORT_DAYS:
            need("S5", "claims_report", f"The claims report is {age} days old", f"It is dated {parse.day(report)}. Reports must be issued within the last {config.CLAIMS_REPORT_DAYS} days.", case.ids("claims_report_date"))
        begins, start = case.value("claims_period_start"), case.value("start_date") or received
        if begins and begins > start.replace(year=start.year - config.CLAIMS_YEARS, day=min(start.day, 28)) + timedelta(days=45):
            need("S5", "claims_years", "The claims report covers less than five years", f"It starts on {parse.day(begins)}.")
    return out


def _claims(case, received):
    out = []
    for f in case.claims_only_mentioned():
        d = f["data"]
        if case.value("claims_report_date") is None:
            continue        # already on hold for the whole report
        item = f"claim|{d['date']}"
        waived = item in case.submission["waived"]
        out.append(finding("waived" if waived else "missing", "A claim is missing from the claims report",
                           f"The {(f['label'] or 'file').lower()} mentions “{d['what_happened']}” on {parse.show('start_date', d['date'])}"
                           + (f", about {parse.money(cost(d))}" if cost(d) else "") + ". The insurer's report doesn't show it.", not waived, "C11", item, [f["id"]]))
    return out


def _unmatched(case):
    lost = [f for f in case.facts if f["matched"] == "missing" and not f["entered_by"]]
    if not lost:
        return []
    names = sorted({FIELDS[f["field"]].label if f["field"] in FIELDS else "A claim" for f in lost})
    return [finding("doubt", f"{len(lost)} {'figure' if len(lost) == 1 else 'figures'} couldn't be matched to the page", "Check these by eye before relying on them: " + ", ".join(names) + ".", facts=[f["id"] for f in lost])]
