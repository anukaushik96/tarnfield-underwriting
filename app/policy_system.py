"""A working stand-in for Tarnfield's policy system.

Dana said the real one has an API to create and read records and holds free-text decision
notes. This offers the same two things. To connect the real system, replace the two
functions below with calls to its API; nothing else in the app touches this table.
"""
from datetime import date

from .db import insert, many
from .parse import simple_address, simple_name


def read(c, tax_id=None, name=None, address=None):
    """Past records for a business, each with the reasons it matched."""
    found = []
    for r in many(c, "SELECT * FROM policy_record ORDER BY created_at DESC"):
        why = match(r, tax_id, name, address)
        if why:
            found.append({**r, "why": why})
    return found


def create(c, **record):
    return insert(c, "policy_record", **record)


def match(record, tax_id, name, address):
    """Which details two businesses share. A tax ID is strong evidence; a name or address is only a hint."""
    digits = lambda t: "".join(ch for ch in str(t or "") if ch.isdigit())  # noqa: E731
    why = []
    if digits(tax_id) and digits(tax_id) == digits(record["tax_id"]):
        why.append("tax ID")
    if name and simple_name(name) == simple_name(record["business_name"]):
        why.append("name")
    if address and record["address"] and simple_address(address) == simple_address(record["address"]):
        why.append("address")
    return why


def add_old_records(c):
    create(c, business_name="Redfern & Daughters Builders, Inc.", tax_id="00-7741206", address="3301 Quarry Road, Tulsa, OK 74107",
           broker="Demarest Insurance Agency", start_date=date(2026, 2, 15), status="Closed", decision="Quoted, not taken up",
           note="Referred for three claims in five years. Senior underwriter agreed to quote. Owner stayed with Prairie States Indemnity on price.",
           decided_by="Owen Tate, Senior underwriter")
    create(c, business_name="Bellweather Office Interiors, LLC", tax_id="00-2093847", address="77 Weaver Street, Akron, OH 44308",
           broker="Northgate Brokerage", start_date=date(2026, 9, 1), status="Active policy", decision="Quoted and bound",
           note="Clean record. Within the guide.", decided_by="Grace Lind, Underwriter")
