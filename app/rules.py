"""Applies the appetite guide. Code checks every rule that comes down to a number, a date or a yes or no.

The advising agent supplies two things code can't: which business types fit, and the judgment rules.
Its answers can make a result stricter than the guide, never softer.
"""
from . import parse
from .case import cost
from .guide import BY_AGENT, EXCEPTIONS, RULES, STRICTNESS, strictest

CONTIGUOUS = set("AL AZ AR CA CO CT DE FL GA ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())


def level_for(value):
    return 1 if value <= 10_000_000 else 2 if value <= 50_000_000 else 3     # A1 to A3, from Dana


def apply(case, activities, judgments, today):
    """Returns the outcome, who must decide, and one line for every rule that was used."""
    lines = []
    add = lambda rule, result, found, by="Code", facts=(): lines.append(dict(rule=rule, result=result, found=found, by=by, fact_ids=list(facts)))  # noqa: E731
    _industries(case, activities, add)
    used = {a["rule"] for a in activities}
    for b in case.covered():
        _building(case, b, used, today, add)
        _location(case, b, add)
    _liability(case, used, today, add)
    _claims(case, today, add)
    for j in judgments:
        if j["rule"] in BY_AGENT:
            add(j["rule"], strictest([_plain(RULES[j["rule"]]["result"]), j["result"]]) if j["result"] != "Accept" else "Accept", j["reason"], "Agent")
    for item in case.submission["waived"]:
        add("A4", "Refer", f"Going ahead without a required item: {item.split('|')[0].replace('_', ' ')}")
    lines = _merge(lines)
    value = case.insured_value()
    outcome = {"Accept": "Quote"}.get(o := strictest([x["result"] for x in lines]), o)
    value_level = level_for(value)
    level = min(3, value_level + 1) if outcome == "Refer" else value_level        # A5: an exception goes one level up
    who = f"A{value_level}"
    lines.insert(0, dict(rule=who, result="Accept", found=f"{parse.money(value)} in total", by="Code", fact_ids=[]))
    return dict(outcome=outcome, level=level, value_level=value_level, insured_value=value, rules=lines)


def _plain(result):
    return next((w for w in ("Decline", "Refer", "Accept") if result.startswith(w)), "Refer")


def _industries(case, activities, add):
    if not activities:
        add("I81", "Refer", "No business type was matched", "Agent")
    for a in activities:
        r = RULES[a["rule"]]
        got = {}
        for side in ("property", "liability"):
            floor = EXCEPTIONS.get(a["rule"], {}).get(side, r[side])
            asked = a[side]
            got[side] = r[side] if STRICTNESS[asked] < STRICTNESS[floor] else asked
        add(a["rule"], strictest(got.values()), f"{a['activity']}. Property {got['property'].lower()}, liability {got['liability'].lower()}. {a['reason']}".strip(), "Agent")


def _building(case, b, used, today, add):
    name = case.name(b)
    v = lambda k: case.value(k, b)  # noqa: E731
    ids = lambda *k: case.ids(*k, building=b)  # noqa: E731
    kind = case.construction(b)
    restaurant = "I67" in used
    if kind == "frame":
        add("B2", "Refer", f"{name}: wood frame", facts=ids("construction"))
        if restaurant and (case.building_total(b) or 0) > 2_000_000 and v("sprinklers") is False:
            add("B3", "Decline", f"{name}: frame restaurant without sprinklers", facts=ids("construction", "sprinklers"))
    elif kind:
        add("B1", "Accept", f"{name}: {kind}", facts=ids("construction"))
    if (n := v("stories")) and n > 6:
        add("B4", "Refer", f"{name}: {n} stories", facts=ids("stories"))
    roof = case.text("roof_type", b).lower()
    if "shingle" in roof and "wood" in roof or "shake" in roof:
        add("B5", "Decline", f"{name}: wood shingle roof", facts=ids("roof_type"))
    if built := v("year_built"):
        age = today.year - built
        updates = [v(k) for k in ("wiring_year", "plumbing_year", "heating_year")]
        fresh = all(u and today.year - u <= 30 for u in updates)
        rule, result = ("B9", "Refer") if age > 100 else ("B6", "Accept") if age <= 30 else ("B7", "Accept") if fresh else ("B8", "Refer")
        add(rule, result, f"{name}: built {built}, {age} years old", facts=ids("year_built"))
    if put_on := v("roof_year"):
        limit, age = 40 if "metal" in roof else 50 if "tile" in roof or "clay" in roof else 20, today.year - put_on
        add("B10", "Refer" if age > limit else "Accept", f"{name}: {roof or 'roof'}, {age} years old, limit {limit}", facts=ids("roof_type", "roof_year"))
    if grade := v("protection_grade"):
        rule, result = ("B13", "Accept") if grade <= 8 else ("B14", "Refer") if grade == 9 else ("B15", "Decline")
        add(rule, result, f"{name}: grade {grade}", facts=ids("protection_grade"))
    if used & {"I54", "I56", "I59"} and v("sprinklers") is False:
        add("B16", "Decline", f"{name}: no sprinklers", facts=ids("sprinklers"))
    if (share := v("occupancy")) is not None:
        if share < 31:
            add("B20", "Decline", f"{name}: {share}% in use", facts=ids("occupancy"))
        elif share < (60 if "I69" in used else 70):
            add("B19", "Refer", f"{name}: {share}% in use", facts=ids("occupancy"))
    shop = any(22 <= int(r[1:]) <= 35 for r in used)
    if shop and (v("stock_value") or 0) > 500_000:
        central = "central" in case.text("burglar_alarm", b).lower()
        add("B23", "Accept" if central else "Refer", f"{name}: {parse.money(v('stock_value'))} of stock, {'with' if central else 'without'} a central station alarm", facts=ids("stock_value", "burglar_alarm"))


def _location(case, b, add):
    name, state, coast, zone = case.name(b), case.text("state", b).upper().strip(), case.value("miles_to_coast", b), case.text("flood_zone", b).upper()
    if state:
        add(*(("L1", "Accept") if state in CONTIGUOUS else ("L2", "Decline")), f"{name}: {state}", facts=case.ids("state", building=b))
    if state == "FL":
        add("L3", "Refer", f"{name}: Florida", facts=case.ids("state", building=b))
    if coast is not None and coast <= 2 and case.construction(b) == "frame":
        add("L4", "Decline", f"{name}: frame, {coast} miles from the coast", facts=case.ids("miles_to_coast", "construction", building=b))
    if zone:
        risky = zone.replace("ZONE", "").strip()[:1] in ("A", "V")
        add("L5" if risky else "L6", "Refer" if risky else "Accept", f"{name}: zone {zone}", facts=case.ids("flood_zone", building=b))


def _liability(case, used, today, add):
    v, ids = case.value, case.ids
    if v("earthquake_requested") is True:
        add("L8", "Refer", "Earthquake cover is requested", facts=ids("earthquake_requested"))
    if started := v("year_started"):
        years, managers = today.year - started, v("owner_experience") or 0
        rule, result = ("G1", "Accept") if years >= 3 else ("G2", "Refer") if managers >= 5 else ("G3", "Decline")
        add(rule, result, f"In business {years} {'year' if years == 1 else 'years'}", facts=ids("year_started"))
    each, year = v("limit_per_claim"), v("limit_per_year")
    if (each or 0) > 2_000_000 or (year or 0) > 4_000_000:
        add("G4", "Refer", f"{parse.money(each)} per claim, {parse.money(year)} per year", facts=ids("limit_per_claim", "limit_per_year"))
    share = v("subcontracted_share") or 0
    if share > 25:
        add("G5", "Refer", f"{share}% of the work is subcontracted", facts=ids("subcontracted_share"))
    if share > 0 and v("subcontractor_insurance") is False:
        add("G6", "Decline", "Subcontractors used without proof of insurance", facts=ids("subcontractor_insurance"))
    yes = [("work_above_three_stories", "G7", "Refer", "Works above three stories"), ("housing_over_eight", "G8", "Decline", "Housing developments of more than eight homes"),
           ("open_past_midnight", "G10", "Refer", "Open past midnight"), ("products_imported", "G12", "Refer", "Imports products directly"),
           ("recalled_products", "G13", "Refer", "Has recalled or discontinued products"), ("public_recreation", "G16", "Refer", "Pools, playgrounds or courts open to customers"),
           ("cannabis", "G17", "Decline", "Cannabis, hemp or CBD activity"), ("takes_on_liability", "G18", "Refer", "Contracts take on others' liability"),
           ("prior_cancelled", "C6", "Refer", "Cancelled, not renewed or declined in the last three years"), ("cover_gap", "C7", "Refer", "A gap in cover in the last three years")]
    for field, rule, result, words in yes:
        if v(field) is True:
            add(rule, result, words, facts=ids(field))
    if v("live_entertainment") is True and "I67" in used:
        add("G11", "Decline", "A restaurant with a dance floor or live entertainment", facts=ids("live_entertainment"))
    if alcohol := v("alcohol_share"):
        add("G9", "Accept" if alcohol <= 30 else "Refer" if alcohol <= 50 else "Decline", f"{alcohol}% of sales from alcohol", facts=ids("alcohol_share"))
    sells = any(22 <= int(r[1:]) <= 66 for r in used)
    if sells and (v("installation_share") or 0) > 25:
        add("G14", "Refer", f"{v('installation_share')}% of sales from installation or repair", facts=ids("installation_share"))
    if used & {"I67", "I68"}:
        months = v("cleaning_months")
        if v("extinguishing_system") is False or (months is not None and (months == 0 or months > 6)):
            add("B17", "Decline", "Cooking without an extinguishing system or regular cleaning", facts=ids("extinguishing_system", "cleaning_months"))
        if v("wood_cooking") is True:
            add("B18", "Refer", "Wood or charcoal cooking", facts=ids("wood_cooking"))


def _claims(case, today, add):
    since = today.replace(year=today.year - 5, day=min(today.day, 28)).isoformat()
    recent = [f for f in case.all_claims() if f["data"]["date"] >= since or not f["data"]["date"]]
    counted, storms = [f for f in recent if not f["data"].get("catastrophe")], [f for f in recent if f["data"].get("catastrophe")]
    if not case.reported_claims() and not recent and case.value("claims_report_date") is None:
        return
    total, n = sum(cost(f["data"]) for f in counted), len(counted)
    rule, result = ("C3", "Decline") if n >= 5 or total > 500_000 else ("C2", "Refer") if n >= 3 or total >= 100_000 else ("C1", "Accept")
    add(rule, result, f"{n} {'claim' if n == 1 else 'claims'}, {parse.money(total)}", facts=[f["id"] for f in counted])
    if storms:
        add("C5", "Accept", f"{len(storms)} storm {'loss' if len(storms) == 1 else 'losses'}, {parse.money(sum(cost(f['data']) for f in storms))}, shown but not counted", facts=[f["id"] for f in storms])


def _merge(lines):
    """One line per rule and result, joining the buildings it covers."""
    merged = {}
    for x in lines:
        m = merged.setdefault((x["rule"], x["result"]), {**x, "found": [], "fact_ids": []})
        if x["found"] not in m["found"]:
            m["found"].append(x["found"])
        m["fact_ids"] += [i for i in x["fact_ids"] if i not in m["fact_ids"]]
    rows = [{**m, "found": "; ".join(m["found"])} for m in merged.values()]
    return sorted(rows, key=lambda r: -STRICTNESS[r["result"]])
