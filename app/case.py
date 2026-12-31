"""Puts the facts of one submission together, without hiding where they disagree."""
from . import parse
from .db import many
from .fields import CONSTRUCTION, FIELDS, HOME


class Case:
    def __init__(self, submission, facts):
        self.submission = submission
        facts = _newest_per_document(facts)
        self.facts = facts
        self.claims = [f for f in facts if f["field"] == "claim"]
        self.business, self.buildings = {}, {}
        for f in facts:
            spec = FIELDS.get(f["field"])
            if spec and spec.scope == "business":
                self.business.setdefault(f["field"], []).append(f)
        in_buildings = [f for f in facts if FIELDS.get(f["field"]) and FIELDS[f["field"]].scope == "building"]
        for f in in_buildings:
            where = f["building"] or (f["value"] if f["field"] == "address" else "")
            if where:
                b = self.buildings.setdefault(parse.simple_address(where), {"_name": where.split(",")[0].strip()})
                b.setdefault(f["field"], []).append(f)
        if len(self.buildings) == 1:      # a fact with no address can only be about the one building
            only = next(iter(self.buildings.values()))
            for f in in_buildings:
                if not f["building"] and f["field"] != "address":
                    only.setdefault(f["field"], []).append(f)

    # ---------- reading a single value ----------
    def fact(self, field, building=None):
        readings = (self.buildings[building] if building else self.business).get(field)
        return best(readings) if readings else None

    def text(self, field, building=None):
        f = self.fact(field, building)
        return f["value"] if f else ""

    def value(self, field, building=None):
        f = self.fact(field, building)
        return parse.value_of(field, f["value"]) if f else None

    def ids(self, *fields, building=None):
        return [f["id"] for f in (self.fact(k, building) for k in fields) if f]

    def name(self, building):
        return self.buildings[building]["_name"]

    # ---------- insured value ----------
    def building_total(self, building):
        stated = self.value("location_total", building)
        if stated is not None:
            return stated
        parts = [self.value(k, building) for k in ("building_value", "contents_value", "income_value")]
        return sum(p or 0 for p in parts) if parts[0] is not None else None

    def insured_values(self):
        """Every different total insured value on the file, with where each came from and which buildings it covers."""
        options = {}
        for f in self.business.get("total_insured_value", []):
            v = parse.value_of("total_insured_value", f["value"])
            if v:
                o = options.setdefault(v, dict(value=v, sources=[], fact_ids=[]))
                o["sources"].append(f["label"] or f["place"] or "entered by hand")
                o["fact_ids"].append(f["id"])
        totals = {b: self.building_total(b) for b in self.buildings}
        if totals and all(t is not None for t in totals.values()):
            added = sum(totals.values())
            o = options.setdefault(added, dict(value=added, sources=[], fact_ids=[]))
            if not o["sources"]:
                o["sources"].append("the buildings added up")
                o["fact_ids"] += [i for b in totals for i in self.ids("location_total", building=b)]
        for o in options.values():
            o["buildings"] = _which_add_up_to(o["value"], totals)
            o["sources"] = list(dict.fromkeys(o["sources"]))
        return sorted(options.values(), key=lambda o: o["value"])

    def insured_value(self):
        """The value to use, or None while it is in doubt."""
        if self.submission["settled_value"] is not None:
            return int(self.submission["settled_value"])
        options = self.insured_values()
        return options[0]["value"] if len(options) == 1 else None

    def covered(self):
        """The buildings to check against the guide. Fewer than all only when a person settled on a smaller value."""
        chosen = self.submission["settled_buildings"]
        return [b for b in self.buildings if not chosen or b in chosen]

    # ---------- claims ----------
    def reported_claims(self):
        return [f for f in self.claims if f["label"] == "Claims history"]

    def claims_only_mentioned(self):
        """Claims named somewhere else, such as the email, that the insurer's report doesn't show."""
        known = [f["data"] for f in self.reported_claims()]
        return [f for f in self.claims if f["label"] != "Claims history" and not f["entered_by"]
                and not any(k["date"] == f["data"]["date"] or (cost(k) and cost(k) == cost(f["data"])) for k in known)]

    def all_claims(self):
        """Each claim once: the insurer's report, plus any that are only mentioned elsewhere."""
        return self.reported_claims() + self.claims_only_mentioned() + [f for f in self.claims if f["entered_by"]]

    def construction(self, building):
        text = self.text("construction", building).lower()
        if "frame" in text and "non" not in text:
            return "frame"
        return next((c for c in sorted(CONSTRUCTION, key=len, reverse=True) if c in text), text or None)


def cost(claim):
    return (claim.get("paid") or 0) + (claim.get("reserved") or 0)


def best(readings):
    """A person's correction wins, then the newest version, then the document that owns this kind of fact."""
    def rank(f):
        home = HOME[FIELDS[f["field"]].scope]
        return (bool(f["entered_by"]), f["version"], -(home.index(f["label"]) if f["label"] in home else 9), f["confidence"] == "high", f["id"])
    return max(readings, key=rank)


def _newest_per_document(facts):
    """A resent form, schedule or claims report replaces the earlier one. Emails and other documents add to it."""
    replaceable = ("Application form", "Schedule of locations and values", "Claims history")
    newest = {}
    for f in facts:
        if f["label"] in replaceable:
            newest[f["label"]] = max(newest.get(f["label"], 0), f["version"])
    return [f for f in facts if f["label"] not in replaceable or f["version"] == newest[f["label"]]]


def _which_add_up_to(value, totals):
    names = [b for b in totals if totals[b] is not None][:12]
    for mask in range(2 ** len(names) - 1, 0, -1):      # all buildings first
        chosen = [b for i, b in enumerate(names) if mask >> i & 1]
        if sum(totals[b] for b in chosen) == value:
            return chosen
    return []


def load(c, submission):
    facts = many(c, """SELECT f.*, p.label, p.title AS page_title, p.form, fi.name AS file_name FROM fact f
                       LEFT JOIN page p ON p.id = f.page_id LEFT JOIN file fi ON fi.id = p.file_id
                       WHERE f.submission_id = %s AND f.replaced_by IS NULL ORDER BY f.id""", submission["id"])
    return Case(submission, facts)


def source(f):
    """Where a fact came from, in words: 'Values v2.xlsx, SOV, cell G6'."""
    if f["entered_by"]:
        return f"Entered by {f['entered_by']}"
    place = f["place"] or ""
    if f["form"] == "table":
        place = f"{f['page_title']}, cell {place}"
    elif f["form"] == "image" and f["page_title"] == "Photo":
        place = ""
    return ", ".join(x for x in (f["file_name"], place) if x)


def describe(case):
    """The facts as the checking and advising agents receive them, one per line."""
    lines = []
    for f in case.facts:
        if f["field"] == "claim":
            d = f["data"]
            what = f"Claim: {d['date'] or 'no date'}, {d['kind']}, {d['what_happened']}, paid {d['paid']}, reserved {d['reserved']}, {d['status']}" + (", catastrophe" if d.get("catastrophe") else "")
        else:
            spec = FIELDS[f["field"]]
            where = f"{f['building'].split(',')[0]}, " if f["building"] and spec.scope == "building" else ""
            what = f"{where}{spec.label}: {parse.show(f['field'], f['value'])}"
        flags = [f"page {f['page_id']}" if f["page_id"] else "", source(f), f["label"] or "", f"{f['confidence']} confidence" if f["confidence"] else ""]
        if f["matched"] == "missing" and not f["entered_by"]:
            flags.append("quote not found on the page")
        lines.append(f"[fact {f['id']}] {what} ({'; '.join(x for x in flags if x)})")
    return "\n".join(lines)
