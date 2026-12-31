"""Every sample from email to decision, through the real web pages. Only the AI is replaced."""
import psycopg
import pytest

from app import db

REASON = "A clear reason for the record"


@pytest.mark.parametrize("sample,outcome,level", [("1-clothing-retailer", "Quote", 1), ("3-electrical-wholesaler", "Quote", 2), ("5-building-contractor", "Refer", 2),
                                                  ("6-coastal-hotels", "Refer", 3), ("7-fireworks-distributor", "Decline", 1)])
def test_reaches_the_expected_recommendation(app, sample, outcome, level):
    sid = app.receive(sample)
    assert app.run(sid)["status"] == "ready", app.record(sid)["findings"]
    advice = app.record(sid)["recommendations"][-1]
    assert (advice["outcome"], advice["level"]) == (outcome, level), advice["rules"]


def test_two_values_stop_until_a_person_settles_them(app):
    sid = app.receive("2-metal-parts-maker")
    assert app.run(sid)["stop"] == "value"
    assert "exactly the value of 84 Foundry Road" in app.http.get(f"/submissions/{sid}").text
    app.do(sid, "value", value=11_200_000, reason=REASON)
    assert app.run(sid)["status"] == "ready", [f["title"] for f in app.record(sid)["findings"] if f["blocks"]]
    advice = app.record(sid)["recommendations"][-1]
    assert (advice["outcome"], advice["level"], advice["insured_value"]) == ("Quote", 2, 11_200_000)


def test_missing_items_are_asked_for_and_the_reply_continues_the_same_submission(app):
    sid = app.receive("4-restaurant-group")
    assert app.run(sid)["stop"] == "missing"
    missing = {f["item"] for f in app.record(sid)["findings"] if f["blocks"]}
    assert missing == {"claims_report", "claim|2026-11-28"}
    app.do(sid, "message", subject="Claims report", body="Please send a new one.")
    assert app.record(sid)["submission"]["status"] == "waiting"
    assert app.receive("4-restaurant-group-reply") == sid
    assert app.run(sid)["status"] == "ready"
    r = app.record(sid)
    assert r["submission"]["version"] == 2
    assert "2 claims, $62,400" in str(r["recommendations"][-1]["rules"])     # the fire is counted once


def test_going_on_without_an_item_is_an_exception(app):
    sid = app.receive("4-restaurant-group")
    app.run(sid)
    for item in ("claims_report", "claim|2026-11-28"):
        app.do(sid, "without", item=item, reason=REASON)
    app.run(sid)
    assert "A4" in [x["rule"] for x in app.record(sid)["recommendations"][-1]["rules"]]


def test_two_brokers_stop_both_until_one_is_chosen(app):
    first = app.receive("1-clothing-retailer")
    app.run(first)
    second = app.receive("8-same-retailer-second-broker")
    assert app.run(second)["stop"] == "broker"
    assert app.record(first)["submission"]["stop"] == "broker"
    app.do(second, "broker", chosen=first, reason=REASON)
    assert app.run(first)["status"] == "ready"
    closed = app.record(second)
    assert closed["submission"]["status"] == "closed"
    assert closed["messages"][-1]["status"] == "draft"
    assert closed["submission"]["broker_company"] not in str(app.record(first)["messages"])


def test_same_email_twice_is_one_submission(app):
    assert app.receive("1-clothing-retailer") == app.receive("1-clothing-retailer")


def test_returning_business_is_recognised(app):
    sid = app.receive("5-building-contractor")
    app.run(sid)
    assert any(f["kind"] == "history" for f in app.record(sid)["findings"])


def test_link_in_an_email_is_reported_not_opened(app):
    sid = app.receive("6-coastal-hotels")
    app.run(sid)
    assert any(f["kind"] == "link" for f in app.record(sid)["findings"])


def test_authority_limits(app):
    sid = app.receive("3-electrical-wholesaler")      # $38M, for a senior underwriter
    app.run(sid)
    advice = app.record(sid)["recommendations"][-1]["id"]
    for person in ("priya", "daniel", "grace"):
        app.be(person)
        app.do(sid, "decide", action="Quote", advice_id=advice, reason=REASON)
        assert app.record(sid)["decisions"] == []
    app.do(sid, "decide", action="Refer", advice_id=advice, reason=REASON)
    assert app.record(sid)["submission"]["level"] == 2
    app.be("owen")
    app.do(sid, "decide", action="Quote", advice_id=advice, reason=REASON)
    r = app.record(sid)
    assert [d["action"] for d in r["decisions"]] == ["Refer", "Quote"]
    assert "Corrigan Vale" in app.http.get("/policy-system").text


def test_a_correction_keeps_the_old_reading_and_asks_for_new_advice(app):
    sid = app.receive("1-clothing-retailer")
    app.run(sid)
    app.do(sid, "fact", field="year_started", value="2025", note="The owner confirmed it by phone")
    app.do(sid, "fact", field="owner_experience", value="1", note="The owner confirmed it by phone")
    app.run(sid)
    r = app.record(sid)
    assert r["recommendations"][-1]["outcome"] == "Decline", r["recommendations"][-1]["rules"]
    assert [f["replaced_by"] for f in r["facts"] if f["field"] == "year_started"][0] == "Priya Raman"


def test_compliance_cannot_change_anything(app):
    sid = app.receive("2-metal-parts-maker")
    app.run(sid)
    app.be("daniel")
    app.do(sid, "value", value=11_200_000, reason=REASON)
    assert app.record(sid)["submission"]["settled_value"] is None
    assert app.http.post(f"/submissions/{sid}/run").status_code == 403


def test_the_timeline_cannot_be_rewritten(app):
    app.receive("1-clothing-retailer")
    with pytest.raises(psycopg.errors.RaiseException), db.connect() as c:
        c.execute("DELETE FROM event")


def test_nothing_opens_without_signing_in(app):
    sid = app.receive("1-clothing-retailer")
    app.http.post("/sign-out")
    for path in ("/", "/inbox", f"/submissions/{sid}", f"/submissions/{sid}/record.json", "/pages/1/image", "/files/1", "/policy-system"):
        assert app.http.get(path, follow_redirects=False).status_code == 303, path
    app.http.post("/sign-in", data=dict(person="miriam", password="wrong"))
    assert app.http.get("/", follow_redirects=False).status_code == 303


def test_a_failed_step_can_run_again(app, monkeypatch):
    from app import llm
    from app.agents import checking
    good = checking.run
    sid = app.receive("1-clothing-retailer")
    monkeypatch.setattr(checking, "run", lambda *a: (_ for _ in ()).throw(llm.AgentError("Gemini's usage limit was reached.")))
    assert app.run(sid)["status"] == "failed"
    assert "usage limit" in app.http.get(f"/submissions/{sid}").text
    monkeypatch.setattr(checking, "run", good)
    app.do(sid, "again")
    assert app.run(sid)["status"] == "ready"


def test_every_page_opens(app):
    app.http.post("/inbox/sample", data=dict(id="all"))
    for sid in [f"S-{n}" for n in range(2050, 2058)]:
        app.run(sid)
        for path in (f"/submissions/{sid}", f"/submissions/{sid}/record"):
            assert app.http.get(path).status_code == 200
    for path in ("/", "/?sort=broker", "/?sort=start", "/inbox", "/guide", "/accuracy", "/policy-system", "/businesses/B-0411", "/api/keep-alive"):
        assert app.http.get(path).status_code == 200, path
    app.http.post("/demo/reset")
    assert "The queue is empty" in app.http.get("/").text
