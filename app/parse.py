"""Turns the text the agents return into numbers and dates that ordinary code can compare."""
import re
from datetime import date

from .fields import FIELDS


def number(text):
    m = re.search(r"-?\d[\d,]*\.?\d*|-?\.\d+", str(text))
    if not m:
        return None
    value = float(m.group().replace(",", ""))
    after = str(text)[m.end():].strip().lower()
    if re.match(r"(m|mm|million)\b", after):
        value *= 1_000_000
    elif re.match(r"(k|thousand)\b", after):
        value *= 1_000
    return int(value) if value == int(value) else value


def parse(kind, text):
    """The comparable form of a value, or None if it can't be understood."""
    t = str(text or "").strip()
    if not t:
        return None
    if kind in ("money", "number", "percent"):
        if t.lower() in ("none", "nil", "no"):
            return 0
        return number(t)
    if kind == "year":
        m = re.search(r"\b(1[6-9]\d\d|20\d\d)\b", t)
        return int(m.group()) if m else None
    if kind == "date":
        m = re.search(r"(\d{4})-(\d\d?)-(\d\d?)", t)
        try:
            return date(*map(int, m.groups())) if m else None
        except ValueError:
            return None
    if kind == "yesno":
        low = t.lower()
        if low.startswith(("not app", "n/a", "na")):
            return "n/a"
        if low.startswith(("yes", "y", "true", "full", "partial")):
            return True
        if low.startswith(("no", "n", "false", "0")):
            return False
        return None
    return t


def value_of(field, text):
    return parse(FIELDS[field].kind, text)


def same(field, a, b):
    """Do two readings of one fact agree?"""
    kind = FIELDS[field].kind
    x, y = parse(kind, a), parse(kind, b)
    if x is None or y is None:
        return True   # nothing to compare
    if kind != "text":
        return x == y
    if field == "tax_id":
        return re.sub(r"\D", "", x) == re.sub(r"\D", "", y)
    return simple(x) == simple(y)


SUFFIXES = r"\b(llc|inc|incorporated|corp|corporation|co|company|ltd|limited|lp|llp|the)\b"
STREET = {"avenue": "ave", "road": "rd", "street": "st", "lane": "ln", "drive": "dr", "boulevard": "blvd", "court": "ct"}


def simple(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def simple_name(name):
    return re.sub(r"\s+", " ", re.sub(SUFFIXES, " ", simple(name))).strip()


def simple_address(address):
    """'310 Elmsgate Avenue, Columbus' and '310 Elmsgate Ave' both become '310 elmsgate ave'."""
    words = [STREET.get(w, w) for w in simple(str(address).split(",")[0]).split()]
    return " ".join(words[:3])


def show(field, text):
    """A value written the way people read it."""
    kind, value = FIELDS[field].kind, value_of(field, text)
    if value is None:
        return str(text)
    if kind == "money":
        return money(value)
    if kind == "percent":
        return f"{value}%"
    if kind == "date":
        return day(value)
    if kind == "yesno":
        return {True: "Yes", False: "No"}.get(value, "Not applicable")
    if kind == "number":
        return f"{value:,}"
    return str(text)


def money(value):
    return "Not known" if value is None else f"${value:,.0f}"


def short_money(value):
    if value is None:
        return "Not known"
    value = float(value)
    return f"${value / 1e6:.1f}M".replace(".0M", "M") if value >= 1e6 else f"${value / 1e3:,.0f}K"


def day(value):
    return f"{value:%B} {value.day}, {value.year}"
