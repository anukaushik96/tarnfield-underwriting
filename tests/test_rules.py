from datetime import date

import pytest

from app.guide import RULES
from app.rules import address_key, allowed_outcomes, check_rules, cover_start, name_key, num, relate, tells_of_others, to_date, total_value

LOC = {"address": "1 Main St", "state": "OH", "construction": "Masonry", "year_built": 1999, "occupancy": "Office", "sprinklered": True, "building_value": 5e6, "contents_value": 3e6, "other_value": 0}
VALUES = {"insured_name": "A", "operations": "Metal parts", "revenue": "20000000", "subcontracted_cost": "0", "signed_by": "B", "state": "OH", "application_tiv": "8000000", "gl_occurrence_limit": "1000000", "loss_run_valuation_date": "2026-12-01", "loss_run_years": "2022-2026"}
ALL = {"application", "schedule", "loss_runs"}


def run(values={}, locs=None, claims=(), kinds=ALL, **kw):
    return check_rules({**VALUES, **values}, [LOC] if locs is None else locs, list(claims), kinds, date(2026, 12, 31), RULES, 25_000_000, **kw)


def titles(fs):
    return " | ".join(f["title"] for f in fs)


def test_clean_submission_can_be_quoted():
    assert run() == [] and "quote" in allowed_outcomes([])


def test_missing_loss_runs_block_a_quote():
    f = run(kinds={"application", "schedule"})
    assert "claims history" in titles(f) and "quote" not in allowed_outcomes(f)


def test_loss_runs_age_and_years():
    assert "out of date" in titles(run({"loss_run_valuation_date": "2026-09-30"}))
    assert "out of date" not in titles(run({"loss_run_valuation_date": "2026-10-02"}))
    assert "Not enough years" in titles(run({"loss_run_years": "2024-2026"}))


def test_values_tolerance_is_two_percent():
    assert "disagree" not in titles(run({"application_tiv": "8160000"}))
    assert "disagree" in titles(run({"application_tiv": "8200000"}))


def test_excluded_work_and_states_mean_decline():
    assert allowed_outcomes(run({"operations": "Fireworks displays"})) == ["decline"]
    assert allowed_outcomes(run({"state": "LA"})) == ["decline"]


def test_above_every_underwriter_must_be_referred():
    f = run({"application_tiv": "26000000"}, [{**LOC, "building_value": 23e6}])
    assert "Needs higher authority" in titles(f) and "quote" not in allowed_outcomes(f)


def test_one_large_loss_may_still_be_quoted_but_many_may_not():
    big = [{"paid": 600_000, "reserved": 0}]
    assert "quote" in allowed_outcomes(run(claims=big))
    assert "quote" not in allowed_outcomes(run(claims=[{"paid": 1, "reserved": 0}] * 6))


def test_frame_old_and_duplicate():
    assert "frame" in titles(run(locs=[{**LOC, "construction": "Frame", "sprinklered": False}]))
    assert "Older building" in titles(run(locs=[{**LOC, "year_built": 1948}]))
    assert "Older building" not in titles(run(locs=[{**LOC, "year_built": 1948}], other_text="Roof replaced 2019"))
    assert "Same business" in titles(run(related=[{"ref": "TCF-1", "insured": "A", "broker_name": "B", "broker_email": ""}]))


def test_helpers():
    assert (num("$8.6 million"), num("1,200"), num("n/a")) == (8_600_000, 1200, None)
    assert name_key("Larkfield Precision Components, Inc.") == name_key("LARKFIELD PRECISION COMPONENTS")
    assert address_key("1180 Foundry Road, Dayton") == address_key("1180 Foundry Rd Dayton")
    assert total_value({"total_insured_value": "5"}, [LOC]) == 5


def test_a_returning_business_is_not_a_duplicate():
    def other(status="assistant", broker="x@other.example", start=date(2027, 2, 1)):
        return {"status": status, "broker_email": broker, "effective": start}
    me = other(broker="a@mine.example")
    assert relate(me, other()) == relate(me, other(start=None)) == "duplicate"
    assert relate(me, other("declined", start=date(2027, 2, 15))) == "decided"
    assert relate(me, other("declined", start=date(2026, 3, 1))) == "returning"
    assert relate(me, other(broker="b@mine.example", start=date(2027, 9, 1))) == "open_request"
    assert relate(me, other("closed")) == "closed"
    seen = run(related=[{"ref": "TCF-1", "insured": "A", "broker_name": "B", "broker_email": "", "relation": "returning", "outcome": "declined", "reason": "Too many claims"}])
    assert "Too many claims" in seen[0]["detail"] and "quote" in allowed_outcomes(seen)


def test_brokers_never_learn_about_each_other():
    others = [{"ref": "TCF-1001", "broker_name": "Joanna Feld", "broker_email": "j@harborpine.example"}]
    assert tells_of_others("We have received competing submissions for this risk.", [])
    assert tells_of_others("Joanna Feld sent this too.", others)
    assert not tells_of_others("Please send a letter signed by the business naming you as its broker.", others)


def test_shared_links_are_a_gap():
    assert "shared by link" in titles(run(shared=["Google Drive"]))


def test_a_business_is_recognised_by_whole_words():
    from app.rules import mentions
    for text in ("Loss runs for LARKFIELD Precision Components, Inc.", "larkfield_precision_components_runs.pdf", "Insured Larkfield Precision\nComponents"):
        assert mentions(text, "Larkfield Precision Components Inc"), text
    for text, name in (("Joe\u2019s Diner claims", "Joe's Diner LLC"), ("Bramble and Stone", "Bramble & Stone LLC"), ("Crown LLC runs", "Crown LLC"), ("Delmont Cold Storage", "The Delmont Cold Storage LLC")):
        assert mentions(text, name), text
    for text, name in (("Larkfield Foods", "Larkfield Precision Components Inc"), ("The crown of the roof", "Crown LLC"), ("Bluestone Partners", "Stone Partners"), ("Anything", ""), ("Inc", "Inc")):
        assert not mentions(text, name), text


@pytest.mark.parametrize("text", ["2028-02-01", "2028/2/1", "20280201", "02/01/2028", "2/1/2028", "2/1/28", "02-01-2028", "02.01.2028", "02 01 2028", "0201 2028", "02012028", "Feb 1, 2028", "Feb. 1 2028", "FEBRUARY 1, 2028",
    "February 1st, 2028", "February 1 2028", "Tuesday, February 1, 2028", "1 Feb 2028", "1-Feb-28", "01-FEB-2028", "1st of February 2028", "1st day of February, 2028", "2028 Feb 1", "Feb 1 '28", "Feb 1, 28"])
def test_every_way_of_writing_a_date_is_read(text):
    assert to_date(text) == date(2028, 2, 1)
    assert cover_start(f"Business started 1987\nProposed effective date: {text} at 12:01 AM\nSigned 12/01/2026") == date(2028, 2, 1)


def test_dates_that_need_care():
    assert to_date("15/02/2028") == date(2028, 2, 15) and to_date("01/02/2028") == date(2028, 1, 2)  # US order, unless it cannot be
    assert to_date("3/14/98") == date(1998, 3, 14)
    for bad in (None, "", "2028", "02/30/2028", "13/13/2028", "On file", "February 2028", "Feb 1", "2022 to 2026", "about 02/01/2028", "404-555-0123", "Maybe 1 of 2"):
        assert to_date(bad) is None, bad
    sent = date(2026, 12, 20)
    assert cover_start("Effective date February 1", sent) == date(2027, 2, 1) == cover_start("Coverage starts 1 Feb 12:01 AM", sent)
    assert cover_start("Effective date: Dec 15", sent) == date(2026, 12, 15)
    assert cover_start("Current policy effective date 02/01/2026\nProposed effective date | Feb 1, 2027") == date(2027, 2, 1)
    assert cover_start("Effective date of prior policy 02/01/2026\nEffective date 02/01/2027") == date(2027, 2, 1)
    assert cover_start("Proposed effective date\nFebruary 1, 2027") == date(2027, 2, 1)
    assert cover_start("Effective date: to be agreed\nBusiness started 1987\nSigned 12/01/2026") is None
