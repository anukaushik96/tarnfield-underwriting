"""The guide's state rules must work however a state is written."""
import time
from datetime import date

import pytest
from test_app import load, person, sub
from test_guide_and_history import PLACE, check
from test_rules import ALL, LOC, VALUES, run

from app import actions
from app.db import must, q
from app.guide import RULES
from app.rules import check_rules
from app.states import _CODE, _NAMES, in_address, state_of

STATES = {code: name for row in _NAMES.replace("\n", "|").split("|") for code, name in [row.strip().split(",")[0].split(" ", 1)]}


def titles(found):
    return [f["title"] for f in found]


def test_every_state_in_every_usual_style():
    assert len(STATES) == 50 + 6  # and DC, Puerto Rico and the islands
    for code, name in STATES.items():
        for text in (code, code.lower(), ".".join(code) + ".", name, name.upper(), name.lower(), f" {name} ", f"{name}.", f"State of {name}", f"{name}, USA", f"{name} ({code})", f"{code} - {name}", f"{name}/{code}",
                     f"US-{code}", f"{code} 33602", f"{name} 33602-1234", f"Springfield, {code}", f"Springfield, {name}", f"Springfield {code} 33602", f"Springfield, {code.lower()}", f"12 Bay St, Springfield, {name} 33602, United States"):
            assert state_of(text) == code, text
        for address in (f"12 Bay St, Springfield, {code}", f"12 Bay St, Springfield, {code} 33602", f"12 Bay St Springfield {name} 33602", f"12 Bay St, Springfield, {name}, U.S.A."):
            assert in_address(address) == code, address


@pytest.mark.parametrize("text,code", [
    ("Fla.", "FL"), ("Hawaiʻi", "HI"), ("Calif.", "CA"), ("N. Carolina", "NC"), ("N.C.", "NC"), ("No. Dakota", "ND"), ("W. Va.", "WV"), ("Tex.", "TX"), ("Washington, D.C.", "DC"), ("Washington", "WA"), ("New  York, NY", "NY"), ("Commonwealth of Virginia", "VA"),
    ("Kansas City, MO", "MO"), ("Arkansas", "AR"), ("Headquartered in Florida", "FL"), ("New York, New York 10001", "NY"), ("Florida\n", "FL"),
    ("Ohio / Florida", None), ("FL and GA", None), ("Ontario", None), ("Flordia", None), ("33602", None), ("", None), (None, None), ("Oklahoma City", None),
    ("Florida, with a second site in Ohio", None), ("FL head office, store in Ohio", None), ("Ohio, also in FL", None), ("1200 Louisiana St, Houston, TX 77002", "TX"), ("Head office in West Virginia", "WV"), ("Florida, NY", None),
    ("Washington County, Oregon", "OR"), ("Tampa,FL33602", "FL"), ("FL OH", None), ("OH FL TX", None), ("FL + OH", None), ("LA OHIO", None), ("TAMPA FL AND OHIO", None), ("FL FL", "FL"), ("FL FLORIDA", "FL"), ("LA CROSSE, WI", "WI"), ("FORT WAYNE IN", "IN"), ("DE SOTO, MO 63020", "MO"), ("Hartford CT 06103", "CT"), ("WASHINGTON DC", "DC")])
def test_state_wording(text, code):
    assert state_of(text) == code


def test_long_text_is_quick():
    started = time.monotonic()
    for text in ("a" + " " * 50_000 + "b", "," * 50_000 + "x", "(" * 50_000 + "z", "FL OH " * 9_000):
        assert state_of(text) is None and in_address(text) in (None, "OH")
    assert in_address("Unit 4, " * 9_000 + "Tampa, FL 33602") == "FL"
    assert time.monotonic() - started < 1


@pytest.mark.parametrize("address", ["1200 Louisiana", "500 Florida Ave", "1200 Louisiana St, Houston", "88 Larch CT", "12 Calle La", "1 Main St", "", None, "Building 4, 1200 Louisiana"])
def test_street_names_are_not_states(address):
    assert in_address(address) is None


@pytest.mark.parametrize("code", RULES["excluded_states"])
def test_excluded_however_written(code):
    for text in (code, STATES[code], STATES[code].upper(), f"{code}.", f"Springfield, {code}"):
        assert "Outside our territory" in titles(run({"state": text})), text
        most = run(locs=[{**LOC, "state": text}])
        assert "Outside our territory" in titles(most), text
        some = run(locs=[LOC, {**LOC, "state": text, "address": "9 Pier Rd", "building_value": 1e5, "contents_value": 0}])
        assert "A location is in an excluded state" in titles(some), text
        assert "State is not clear" not in titles(most + some)
    assert "Outside our territory" in titles(run(locs=[{**LOC, "state": None, "address": f"9 Pier Rd, Springfield, {STATES[code]} 33602"}]))


def test_wind_and_earthquake_however_written():
    for key, title in (("wind_states", "Windstorm area"), ("quake_states", "Earthquake area")):
        for code in RULES[key]:
            assert all(title in titles(check(locations=[{**PLACE, "state": text}])) for text in (code, STATES[code], f"Springfield, {code}"))
    assert not {"Windstorm area", "Earthquake area", "State is not clear"} & set(titles(check(locations=[{**PLACE, "state": "Ohio"}]) + run(locs=[{**LOC, "state": "Ohio"}])))


def test_a_state_nobody_can_read_goes_to_a_person():
    found = run({"state": "Flordia"}, locs=[{**LOC, "state": "FL / GA"}])
    point = next(f for f in found if f["title"] == "State is not clear")
    assert "“Flordia”" in point["detail"] and "1 Main St is in “FL / GA”" in point["detail"] and point["severity"] == "check" and "quote" not in point["allows"]
    for blank in (None, "", "N/A", "Not stated"):
        assert "State is not clear" not in titles(run({"state": blank}, locs=[{**LOC, "state": blank}]))


def test_a_guide_published_earlier_with_full_names_still_works():
    r = {**RULES, "excluded_states": ["FLORIDA"], "wind_states": ["TEXAS"]}
    assert "Outside our territory" in titles(check_rules({**VALUES, "state": "FL"}, [LOC], [], ALL, date(2026, 12, 31), r, 25_000_000))
    assert "Windstorm area" in titles(check(locations=[{**PLACE, "state": "TX"}], numbers=r))


def test_correcting_the_state_by_hand(world):
    load("01-clean-manufacturer")
    s = sub("01-clean-manufacturer")
    with pytest.raises(actions.NotAllowed, match="one US state"):
        actions.correct(person("Maya"), s["ref"], "state", "Ontario", "Typed from the form")
    actions.correct(person("Maya"), s["ref"], "state", "louisiana", "Typed from the form")
    assert must("select value from extracted_values where submission_id=%s and field='state' and current", [s["id"]])["value"] == "LA"
    assert must("select state from submissions where id=%s", [s["id"]])["state"] == "LA"
    assert q("select 1 from findings where submission_id=%s and title='Outside our territory'", [s["id"]])
    actions.correct(person("Maya"), s["ref"], "state", "Ohio", "Read it again")
    assert not q("select 1 from findings where submission_id=%s and title='Outside our territory'", [s["id"]])


def test_states_typed_in_the_guide(world):
    sam = person("Sam")
    form = {k: ", ".join(v) if isinstance(v, list) else str(v) for k, v in RULES.items() if k != "classes"}
    v = actions.publish_guide(sam, {**form, "excluded_states": "Florida, la; Alaska\nFL, Hawai'i"}, "States written in full")
    g = must("select rules, clauses from guide_versions where version=%s", [v])
    assert g["rules"]["excluded_states"] == ["FL", "LA", "AK", "HI"] and "FL, LA, AK, HI" in g["clauses"][0]["text"]
    with pytest.raises(actions.NotAllowed, match="Excluded states: “Flordia” is not a US state"):
        actions.publish_guide(sam, {**form, "excluded_states": "OH, Flordia"}, "A typing mistake")
    assert must("select max(version) v from guide_versions")["v"] == v
