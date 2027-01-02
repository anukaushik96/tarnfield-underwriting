"""The whole journey, on real files and a real database. Only Gemini is scripted."""
import re

import psycopg
import pytest
from conftest import person, run_all
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from app import actions, agents, inbox, pipeline
from app.actions import NotAllowed
from app.db import must, one, q
from app.main import app

REASON = "Within appetite and the file is complete."


def load(*keys):
    inbox.load_samples(list(keys), person("Sam"))
    run_all()


def sub(key):
    return must("select * from submissions where sample_key=%s order by id desc", [key])


def recommended(sid):
    return must("select * from recommendations where submission_id=%s order by id desc", [sid])["outcome"]


def test_every_sample_gives_the_expected_result(world):
    load(*[x["key"] for x in inbox.samples()])
    for x in inbox.samples():
        want, e = x["expect"], must("select * from emails where sample_key=%s", [x["key"]])
        if want.get("verdict") == "held":
            assert e["verdict"] == "held" and e["submission_id"] is None, x["key"]
            assert not q("select 1 from document_pages p join documents d on d.id=p.document_id where d.email_id=%s", [e["id"]]), "held files must not be opened"
            continue
        s = sub(x["key"])
        if x["key"] == "07-duplicate":  # read, then held: a person chooses between the brokers before the Analyst runs
            assert (s["stage"], s["status"], s["tiv"]) == ("hold", "assistant", want["tiv"])
            continue
        assert (s["stage"], s["status"]) == ("done", "assistant"), (x["key"], s["last_error"])
        if x["key"] != "09-poor-scan":  # the scripted reader cannot see pictures
            assert s["tiv"] == want["tiv"], x["key"]
            assert recommended(s["id"]) in want["outcome"], x["key"]
        kinds = {f["kind"] for f in q("select kind from findings where submission_id=%s", [s["id"]])}
        assert set(want["kinds"]) <= kinds, x["key"]
    scan = must("select prompt from agent_runs where agent='Reader' and submission_id=%s", [sub("09-poor-scan")["id"]])["prompt"]
    assert "[attached file: application/pdf]" in scan
    prompts = "".join(r["prompt"] for r in q("select prompt from agent_runs where submission_id=%s", [sub("10-hidden-instructions")["id"]]))
    assert "pre-approved" not in prompts


def test_full_path_to_a_quote_and_the_policy_system(world):
    load("01-clean-manufacturer")
    s = sub("01-clean-manufacturer")
    maya, tom = person("Maya"), person("Tom")
    with pytest.raises(NotAllowed):
        actions.decide(tom, s["ref"], "quote", REASON)  # still with the assistant
    actions.hand_over(maya, s["ref"], tom["id"], "")
    assert must("select * from policy_system_full.submissions where external_ref=%s", [s["ref"]])["status"] == "Under review"
    with pytest.raises(NotAllowed):
        actions.decide(tom, s["ref"], "quote", "ok")  # no real reason
    with pytest.raises(NotAllowed):
        actions.decide(person("Elena"), s["ref"], "quote", REASON)  # not assigned to her
    actions.decide(tom, s["ref"], "quote", REASON)
    d = must("select * from decisions where submission_id=%s", [s["id"]])
    assert d["agreed"] and d["limit_at_time"] == 10_000_000 and d["tiv_at_time"] == 8_600_000 and d["snapshot"]["values"]
    p = must("select * from policy_system_full.submissions where external_ref=%s", [s["ref"]])
    assert (p["status"], p["decided_by"]) == ("Approved to quote", "Tom Reyes")


def test_authority_limit_and_referral(world):
    load("05-above-authority")
    s, tom, victor = sub("05-above-authority"), person("Tom"), person("Victor")
    actions.hand_over(person("Maya"), s["ref"], tom["id"], "Returning client.")
    with pytest.raises(NotAllowed):
        actions.decide(tom, s["ref"], "quote", REASON)
    with pytest.raises(psycopg.errors.RaiseException):  # and the database refuses it too
        q("insert into decisions(submission_id,user_id,role,outcome,reason,snapshot) values (%s,%s,'','quote','long enough reason','{}')", [s["id"], tom["id"]])
    with pytest.raises(NotAllowed):
        actions.decide(victor, s["ref"], "quote", REASON)  # not referred yet
    actions.decide(tom, s["ref"], "refer", "Above my limit of 10 million.")
    actions.decide(victor, s["ref"], "quote", REASON)
    assert sub("05-above-authority")["status"] == "quoted"


def test_super_user_and_agents_cannot_decide(world):
    load("01-clean-manufacturer")
    s, sam = sub("01-clean-manufacturer"), person("Sam")
    actions.hand_over(person("Maya"), s["ref"], person("Tom")["id"], "")
    with pytest.raises(NotAllowed):
        actions.decide(sam, s["ref"], "quote", REASON)
    with pytest.raises(psycopg.errors.RaiseException):
        q("insert into decisions(submission_id,user_id,role,outcome,reason,snapshot) values (%s,%s,'','quote','long enough reason','{}')", [s["id"], sam["id"]])


def test_history_cannot_be_changed(world):
    for sql in ("update audit_events set actor='x'", "delete from audit_events", "update guide_versions set note='x'"):
        with pytest.raises(psycopg.errors.RaiseException):
            q(sql)


def test_open_points_block_a_quote_until_settled(world):
    load("03-values-disagree")
    s, elena = sub("03-values-disagree"), person("Elena")
    with pytest.raises(NotAllowed):
        actions.hand_over(person("Maya"), s["ref"], elena["id"], "")  # an open stop needs a note
    actions.hand_over(person("Maya"), s["ref"], elena["id"], "Broker is away, please look.")
    with pytest.raises(NotAllowed):
        actions.decide(elena, s["ref"], "quote", REASON)
    f = must("select id from findings where submission_id=%s and severity='stop'", [s["id"]])
    actions.settle(elena, s["ref"], f["id"], "Broker confirmed the schedule by phone.")
    actions.decide(elena, s["ref"], "quote", REASON)
    assert must("select agreed from decisions where submission_id=%s", [s["id"]])["agreed"] is False


def test_insights_compare_people_with_what_the_agents_really_said(world):
    load("05-above-authority", "08-large-explained-loss")
    maya, elena, tom, victor = (person(n) for n in ("Maya", "Elena", "Tom", "Victor"))
    cold, loss = sub("05-above-authority"), sub("08-large-explained-loss")
    page = lambda: signed_in("Victor").get("/insights").text
    actions.hand_over(maya, cold["ref"], elena["id"], "")
    actions.decide(elena, cold["ref"], "refer", REASON)
    assert must("select outcome from recommendations where submission_id=%s", [cold["id"]])["outcome"] == "refer" and "1 of 1" in page()
    actions.decide(victor, cold["ref"], "quote", REASON)  # the agents never said how the referred file should end
    assert "1 of 1" in page() and "No disagreements yet" in page()
    record = signed_in("Victor").get(f"/s/{cold['ref']}/record").text
    assert "Agreed with the agents" in record and "Differed from the agents" not in record
    rows = signed_in("Victor").get("/records.csv").text.splitlines()
    assert ",refer,True," in rows[1] and ",refer,," in rows[2]
    assert must("select outcome from recommendations where submission_id=%s order by id desc", [loss["id"]])["outcome"] != "decline"
    actions.hand_over(maya, loss["ref"], tom["id"], "")
    actions.decide(tom, loss["ref"], "decline", REASON)  # a real disagreement still counts
    opened = "".join(signed_in("Victor").get(f"/insights?show={x}").text for x in ("lenient", "cautious", "other"))
    assert "1 of 2" in page() and loss["ref"] in opened and cold["ref"] not in opened


def test_insights_show_how_each_agent_is_doing(world):
    page = lambda: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", signed_in("Victor").get("/insights").text))
    assert page().count("– 0 of 0") == 4
    load("01-clean-manufacturer", "02-missing-loss-runs", "11-phishing-lookalike")
    a, b = sub("01-clean-manufacturer"), sub("02-missing-loss-runs")
    q("delete from extracted_values")
    add = lambda s, field, check, n=1: [q("insert into extracted_values(submission_id,round,field,value,check_result) values (%s,1,%s,%s,%s)", [s["id"], field, None if check == "missing" else "5", check]) for _ in range(n)]
    add(a, "revenue", "verified", 6), add(a, "payroll", "image", 1), add(b, "employees", "unverified", 1)
    add(a, "signed_by", "missing", 2), add(b, "signed_by", "missing"), add(a, "need_by", "missing")
    text = page()
    assert "Tokens read" not in text and "Tokens read" in signed_in("Sam").get("/insights").text  # only for whoever runs the system
    assert "75% 6 of 8" in text and "1 of them from scans" in text and "Who signed the application 100% 0%" in text
    assert "Date the broker needs" not in text  # not every broker gives one
    assert "rejected – 0 of 0" in text  # nobody has judged the stopped email yet
    actions.reject(person("Sam"), must("select id from emails where verdict='held'")["id"], "A copy of a broker's portal")
    assert "rejected 100% 1 of 1" in page()
    q("insert into recommendations(submission_id,round,outcome,summary,reasons_for,reasons_against,revised,guide_version) select submission_id,round,outcome,summary,reasons_for,reasons_against,true,guide_version from recommendations where submission_id=%s", [a["id"]])
    assert "sent back to the Analyst 50% 1 of 2" in page()
    actions.take(person("Maya"), b["ref"])
    actions.correct(person("Maya"), b["ref"], "payroll", "900000", "Newer figure from the broker")
    assert "Annual payroll 0% 50%" in page() and "75% 6 of 8" in page()
    add(a, "revenue", "verified", 400)
    assert "over 99% 406 of 408" in page()


def test_insights_time_people_until_the_broker_hears_from_us(world):
    page = lambda: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", signed_in("Victor").get("/insights").text))
    load("01-clean-manufacturer")
    s, maya, tom = sub("01-clean-manufacturer"), person("Maya"), person("Tom")
    assert "answer the broker –" in page() and "3 working days 0 of 1" in page()
    q("update submissions set received_at=now()-interval '8 days' where id=%s", [s["id"]])
    assert "3 working days 1 of 1" in page()
    actions.hand_over(maya, s["ref"], tom["id"], "Please decide this one")
    assert "answer the broker –" in page() and "3 working days 1 of 1" in page()  # the broker still knows nothing
    actions.decide(tom, s["ref"], "quote", REASON)
    assert re.search(r"answer the broker \d+ s", page()) and "3 working days 1 of 1" in page()  # answered, but late
    q("update submissions set received_at=now() where id=%s", [s["id"]])
    assert "3 working days 0 of 1" in page()


@pytest.mark.parametrize("came, answered, late", [
    ("2026-06-01 10:00", "2026-06-04 23:00", 0),  # Monday to Thursday: three working days
    ("2026-06-01 10:00", "2026-06-05 01:00", 1),  # Friday
    ("2026-06-04 10:00", "2026-06-09 10:00", 0),  # Thursday to Tuesday, over a weekend
    ("2026-06-06 10:00", "2026-06-10 10:00", 0),  # came on a Saturday, so Monday is the first day
    ("2026-06-06 10:00", "2026-06-11 10:00", 1),
])
def test_late_answers_are_counted_in_working_days(world, came, answered, late):
    load("01-clean-manufacturer")
    s = sub("01-clean-manufacturer")
    q("update submissions set received_at=%s::timestamp at time zone 'America/New_York' where id=%s", [came, s["id"]])
    q("insert into broker_requests(submission_id,round,draft_subject,draft_body,status,sent_at) values (%s,1,'','','sent',%s::timestamp at time zone 'America/New_York')", [s["id"], answered])
    assert f"<dd>{late}<small>of 1</small></dd>" in signed_in("Victor").get("/insights").text


def test_disagreements_are_sorted_by_which_way_the_agents_were_wrong(world):
    load("08-large-explained-loss", "05-above-authority", "04-excluded-operations", "02-missing-loss-runs", "03-values-disagree", "09-poor-scan")
    maya, tom, elena, victor = (person(n) for n in ("Maya", "Tom", "Elena", "Victor"))

    def decided(key, said, who, outcome, tiv=None):
        s = sub(key)
        q("update submissions set tiv=coalesce(%s,tiv) where id=%s", [tiv, s["id"]])
        q("update recommendations set outcome=%s where submission_id=%s", [said, s["id"]])
        q("update findings set resolved_at=now(), resolved_by=%s, resolution='Settled for this test' where submission_id=%s and resolved_at is null", [maya["id"], s["id"]])
        actions.hand_over(maya, s["ref"], who["id"], "Please decide this one")
        actions.decide(who, s["ref"], outcome, REASON)
        return s["ref"]
    view = lambda show="": signed_in("Victor").get(f"/insights?show={show}").text
    listed = lambda show="": {r for r in refs.values() if f'href="/s/{r}"' in view(show)}
    refs = {"lenient": decided("08-large-explained-loss", "quote", tom, "decline"), "cautious": decided("04-excluded-operations", "decline", tom, "quote"), "other": decided("02-missing-loss-runs", "quote", tom, "return")}
    for show, ref in refs.items():
        assert listed(show) == {ref} and f'href="?show={show}#page"' in view()
    assert listed() == set() == listed("made-up") and view().count("1 of 3") == 3 and "0 of 3" in view()  # the files show only once a row is chosen
    # Above Tom's limit he has to refer, whatever he thinks. That says nothing about the agents, but what Victor then decides does.
    big = decided("03-values-disagree", "quote", tom, "refer")
    assert "0 of 3" in view()
    actions.decide(victor, big, "decline", REASON)
    refs["big"] = big
    assert "0 of 4" in view() and listed("lenient") == {refs["lenient"], big}
    # Referring a file within your limit, when the agents said quote, is a real disagreement.
    decided("05-above-authority", "quote", elena, "refer")
    assert "0 of 5" in view()
    # Above his limit Tom can still send a file back, so referring it when the agents said to ask the broker is his choice.
    refs["asked"] = decided("09-poor-scan", "ask_broker", tom, "refer", tiv=20_000_000)
    assert "0 of 6" in view() and listed("other") == {refs["other"], refs["asked"]}


def test_cleared_mail_is_not_counted_as_rightly_stopped(world):
    stopped = lambda: re.search(r"also rejected</td>.*?<small>(.*?)</small>", signed_in("Victor").get("/insights").text, re.S).group(1)  # type: ignore
    load("12-phishing-payment", "01-clean-manufacturer")
    actions.reject(person("Sam"), must("select id from emails where verdict='held'")["id"], "A fake request for payment")
    assert stopped() == "1 of 1"
    q("insert into emails(source,provider_id,from_addr,verdict,checked_at) values ('email','old-1','someone@gmail.com','clear',now())")
    actions.reset_demo(person("Sam"))
    assert must("select verdict from emails where provider_id='old-1'")["verdict"] == "rejected"  # kept, so it is not fetched again
    assert stopped() == "0 of 0"


def test_correction_reruns_the_rules_and_is_kept(world):
    load("03-values-disagree")
    s = sub("03-values-disagree")
    actions.correct(person("Maya"), s["ref"], "application_tiv", "$17,900,000", "Broker confirmed by phone")
    assert not q("select 1 from findings where submission_id=%s and title='Insured values disagree'", [s["id"]])
    actions.rerun(person("Maya"), s["ref"])
    run_all()
    v = must("select * from extracted_values where submission_id=%s and field='application_tiv' and current", [s["id"]])
    assert (v["value"], v["check_result"]) == ("17900000", "person")


def test_reply_from_the_broker_joins_and_starts_a_new_round(world):
    load("02-missing-loss-runs")
    s = sub("02-missing-loss-runs")
    r = actions.ask_broker(person("Maya"), s["ref"], "Loss runs please", "Hello, please send five years of loss runs. Thank you.")
    assert r["sent"] is False and "sample broker" in r["note"]
    lossrun = (inbox.SAMPLES / "01-clean-manufacturer/loss_runs.pdf").read_bytes()
    ok = {"spf": "pass", "dkim": "pass", "dmarc": "pass"}
    stranger = inbox.store(provider_id="t:1", source="email", from_addr="x@gmail.com", subject=f"Re: [{s['ref']}] files", body="Here you go", auth=ok, files=[("loss_runs.pdf", lossrun)])
    reply = inbox.store(provider_id="t:2", source="email", from_addr=s["broker_email"], subject=f"Re: [{s['ref']}] files", body="Here you go", auth=ok, files=[("loss_runs.pdf", lossrun)])
    run_all()
    assert must("select verdict from emails where id=%s", [stranger])["verdict"] == "held"
    assert must("select submission_id from emails where id=%s", [reply])["submission_id"] == s["id"]
    now = sub("02-missing-loss-runs")
    assert (now["round"], now["status"], recommended(s["id"])) == (2, "assistant", "quote")


def test_hand_added_submissions_never_cause_mail(world, monkeypatch):
    monkeypatch.setattr(inbox, "send", lambda *a: pytest.fail("must not send"))
    pdf = (inbox.SAMPLES / "01-clean-manufacturer/application.pdf").read_bytes()
    inbox.store(provider_id="up:1", source="upload", from_addr="victim@somewhere.com", files=[("application.pdf", pdf)])
    run_all()
    r = actions.ask_broker(person("Maya"), must("select ref from submissions")["ref"], "Hi", "Hello, please send five years of loss runs.")
    assert r["sent"] is False


def test_reader_must_fix_a_value_that_is_not_in_the_document(world):
    import scripted
    agents.test_models = scripted.models(invent_until=1)
    load("01-clean-manufacturer")
    s = sub("01-clean-manufacturer")
    assert must("select value from extracted_values where submission_id=%s and field='revenue'", [s["id"]])["value"] != "99000000"
    steps = must("select steps from agent_runs where submission_id=%s and agent='Reader'", [s["id"]])["steps"]
    assert any(x["type"] == "sent_back" for x in steps)
    agents.test_models = scripted.models(invent_until=99)  # never corrects itself: kept, but marked for a person
    load("08-large-explained-loss")
    v = must("select check_result from extracted_values where submission_id=%s and field='revenue'", [sub("08-large-explained-loss")["id"]])
    assert v["check_result"] == "unverified"


def test_reviewer_challenge_makes_the_analyst_revise(world):
    import scripted
    agents.test_models = scripted.models(challenge=True)
    load("01-clean-manufacturer")
    sid = sub("01-clean-manufacturer")["id"]
    assert [r["revised"] for r in q("select revised from recommendations where submission_id=%s order by id", [sid])] == [False, True]
    assert one("select 1 from findings where submission_id=%s and source='reviewer'", [sid])


def test_a_case_stays_with_the_assistant_who_took_it(world):
    load("08-large-explained-loss")
    s, maya, sam, tom = sub("08-large-explained-loss"), person("Maya"), person("Sam"), person("Tom")
    if not one("select 1 from users where email='nina@tarnfield.example'"):  # people outlive a demo reset
        actions.add_user(sam, "Nina Patel", "Underwriting assistant", "nina@tarnfield.example", "assistant", "long-enough-password")
    nina = must("select * from users where email='nina@tarnfield.example'")
    holder = lambda: must("select claimed_by from submissions where id=%s", [s["id"]])["claimed_by"]
    actions.take(maya, s["ref"])
    for blocked in (lambda: actions.take(nina, s["ref"]), lambda: actions.hand_over(nina, s["ref"], tom["id"], ""), lambda: actions.correct(nina, s["ref"], "revenue", "1", "From the form"),
                    lambda: actions.add_files(nina, s["ref"], [], "A note for the file"), lambda: actions.ask_broker(nina, s["ref"], "Hello", "Please send the loss runs again.")):
        with pytest.raises(NotAllowed, match="Maya Okafor has this case"):
            blocked()
    with pytest.raises(NotAllowed):  # only the super user moves a case
        actions.reassign(nina, s["ref"], nina["id"], "I would like to have it")
    for wrong in (tom["id"], maya["id"], 10**6):
        with pytest.raises(NotAllowed):
            actions.reassign(sam, s["ref"], wrong, "Maya is on leave today")
    actions.reassign(sam, s["ref"], nina["id"], "Maya is on leave today")
    assert holder() == nina["id"]
    with pytest.raises(NotAllowed, match="Nina Patel has this case"):
        actions.hand_over(maya, s["ref"], tom["id"], "")
    actions.reassign(sam, s["ref"], None, "Nina has too many cases")
    assert holder() is None
    actions.hand_over(maya, s["ref"], tom["id"], "")  # working on a free case takes it
    actions.decide(tom, s["ref"], "return", "Please confirm the fryer line was removed.")
    assert holder() == maya["id"]  # it comes back to the same person
    assert [(e["action"], e["detail"].get("to")) for e in q("select action, detail from audit_events where submission_id=%s and action in ('Took the case','Moved the case') order by id", [s["id"]])] \
        == [("Took the case", None), ("Moved the case", "Nina Patel"), ("Moved the case", "nobody"), ("Took the case", None)]


def test_two_people_at_the_same_moment_never_both_get_a_case(world):
    from concurrent.futures import ThreadPoolExecutor
    load("08-large-explained-loss")
    s, sam = sub("08-large-explained-loss"), person("Sam")
    people = [person("Maya")]
    for n in range(4):
        if not one("select 1 from users where email=%s", [f"rush{n}@tarnfield.example"]):
            actions.add_user(sam, f"Rush {n}", "Underwriting assistant", f"rush{n}@tarnfield.example", "assistant", "long-enough-password")
        people.append(must("select * from users where email=%s", [f"rush{n}@tarnfield.example"]))

    def grab(p):
        try:
            actions.take(p, s["ref"])
            return p["id"]
        except NotAllowed:
            return None
    for _ in range(15):
        q("update submissions set claimed_by=null where id=%s", [s["id"]])
        with ThreadPoolExecutor(5) as pool:
            got = [x for x in pool.map(grab, people) if x]
        assert got == [must("select claimed_by from submissions where id=%s", [s["id"]])["claimed_by"]]
    q("update users set active=false where email like 'rush%%'")
    assert must("select count(*) n from audit_events where submission_id=%s and action='Took the case'", [s["id"]])["n"] == 15


def test_a_case_someone_has_shows_colleagues_no_buttons(world):
    load("08-large-explained-loss", "13-word-and-shared-link")
    s, sam = sub("13-word-and-shared-link"), signed_in("Sam")
    q("update submissions set receipt=%s, broker_email='someone@gmail.com', business_id=null, business_link=null where id=%s", [Jsonb({"sent": False, "subject": "Receipt", "body": "x", "note": "Not sent", "tries": 9, "retry": False}), s["id"]])
    q("update extracted_values set value=null, check_result='missing' where submission_id=%s and field='tax_id'", [s["id"]])
    maya = signed_in("Maya")
    forms = lambda c: set(re.findall(rf'action="/s/{s["ref"]}/([a-z-]+)"', c.get(f"/s/{s['ref']}").text))
    assert forms(maya) == {"take"} and forms(sam) == {"reassign"}
    assert maya.post(f"/s/{s['ref']}/take").status_code == 303
    assert {"ask", "hand-over", "files", "correct", "settle", "business", "reference"} <= forms(maya) and "take" not in forms(maya)
    nina = one("select id from users where email='nina@tarnfield.example'") or {"id": actions.add_user(person("Sam"), "Nina Patel", "Underwriting assistant", "nina@tarnfield.example", "assistant", "long-enough-password")}
    for bad in ("", "x", "99999999999999999999", "\u00b2", str(person("Tom")["id"])):
        sam.post(f"/s/{s['ref']}/reassign", data={"to": bad, "note": "Maya is on leave today"})
        assert must("select claimed_by from submissions where id=%s", [s["id"]])["claimed_by"] == person("Maya")["id"], bad
    sam.post(f"/s/{s['ref']}/reassign", data={"to": str(nina["id"]), "note": "Maya is on leave today"})
    assert forms(maya) == set() and "With assistant, Nina Patel" in maya.get(f"/s/{s['ref']}").text
    for path, data in (("ask", {"subject": "Hi", "body": "Please send the loss runs."}), ("hand-over", {"underwriter_id": person("Tom")["id"], "note": "Please decide this one"}), ("correct", {"field": "revenue", "value": "5", "note": "On the form"}),
                       ("rerun", {}), ("reference", {}), ("take", {}), ("reassign", {"to": "nobody", "note": "Giving it back now"})):
        maya.post(f"/s/{s['ref']}/{path}", data=data)
    now = must("select * from submissions where id=%s", [s["id"]])
    assert (now["status"], now["stage"], now["claimed_by"], now["round"]) == (s["status"], s["stage"], nina["id"], s["round"])
    titles = re.findall(r"<h2>([^<]+?) <span", maya.get("/work").text)
    assert "With other assistants" in titles and "Your cases" not in titles


def test_reviewer_sees_what_our_own_systems_returned(world):
    load("06-class-code-conflict", "01-clean-manufacturer")
    def prompt(key):
        return must("select prompt from agent_runs where submission_id=%s and agent='Reviewer' and status='ok' order by id desc", [sub(key)["id"]])["prompt"]
    assert "TCG-198220" in prompt("06-class-code-conflict") and "unreported subcontracted roofing work" in prompt("06-class-code-conflict")
    assert "TCG-198220" not in prompt("01-clean-manufacturer")


def test_reviewer_cannot_call_a_policy_on_record_invented(world, monkeypatch):
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    import scripted
    notes = ["The file contains hallucinated history (policy TCG-198220).", "Declining is right: the broker describes roofing."]
    usual, tries = scripted.models(), []

    def reviewer(messages, info):
        tries.append(messages)
        return ModelResponse(parts=[ToolCallPart("submit_review", {"verdict": "agree", "note": notes[min(len(tries), 2) - 1], "challenges": []})])
    monkeypatch.setattr(agents, "test_models", lambda name: FunctionModel(reviewer) if name == "Reviewer" else usual(name))
    load("06-class-code-conflict")
    assert len(tries) == 2
    assert must("select review_note from recommendations where submission_id=%s order by id desc", [sub("06-class-code-conflict")["id"]])["review_note"] == notes[1]
    # A policy number that no system returned may still be challenged.
    assert not agents.doubts_a_record("Policy TCG-999999 is invented.", [{"tool": "look_up_policies", "result": {"policies": [{"policy_no": "TCG-198220"}]}}])
    assert not agents.doubts_a_record("Policy TCG-198220 is invented.", [{"tool": "look_up_policies", "result": {"error": "No answer"}}])


def test_nothing_gets_through_when_an_agent_fails(world):
    import scripted
    agents.test_models = scripted.models(fail="Security")
    load("01-clean-manufacturer")
    e = must("select * from emails where sample_key='01-clean-manufacturer'")
    assert e["verdict"] == "held" and e["submission_id"] is None
    agents.test_models = scripted.models(fail="Analyst")
    actions.release(person("Maya"), e["id"], "Known broker, phoned to confirm.")
    run_all()
    s = must("select * from submissions where email_id=%s", [e["id"]])
    assert (s["stage"], s["status"]) == ("failed", "assistant") and s["insured"].startswith("Larkfield")


def test_no_key_means_mail_waits(world):
    agents.test_models = None
    load("01-clean-manufacturer")
    assert must("select verdict from emails")["verdict"] == "pending"


def test_critical_mail_needs_the_super_user(world):
    load("11-phishing-lookalike")
    e = must("select * from emails where sample_key='11-phishing-lookalike'")
    with pytest.raises(NotAllowed):
        actions.release(person("Maya"), e["id"], "Looks fine to me I think.")
    actions.reject(person("Maya"), e["id"], "Fake broker portal.")
    with pytest.raises(NotAllowed):
        actions.release(person("Sam"), e["id"], "Too late, already rejected.")


def signed_in(name):
    from app.seed import DEMO_LOGINS
    c = TestClient(app, follow_redirects=False)
    email = person(name)["email"]
    assert c.post("/signin", data={"email": email, "password": DEMO_LOGINS[email]}).status_code == 303
    return c


def test_pages_open_for_the_right_people(world):
    load("01-clean-manufacturer", "03-values-disagree", "06-class-code-conflict", "09-poor-scan", "10-hidden-instructions", "11-phishing-lookalike")
    maya, tom, victor, sam = map(signed_in, ("Maya", "Tom", "Victor", "Sam"))
    ref = sub("01-clean-manufacturer")["ref"]
    held = must("select id from emails where verdict='held'")["id"]
    refs = [r["ref"] for r in q("select ref from submissions")]
    for c, paths in ((maya, ["/work", "/new", "/held", f"/held/{held}", *[f"/s/{r}" for r in refs]]), (tom, ["/work", f"/s/{ref}"]),
                     (victor, ["/work", "/insights", "/records", "/records.csv", "/admin/quality", f"/s/{ref}/record", f"/s/{ref}/record.json"]), (sam, ["/work", "/admin", "/admin/quality", "/held", "/records?find=lark&status=assistant"])):
        for p in paths:
            assert c.get(p).status_code == 200, p
    for c, p in ((tom, "/admin"), (tom, "/held"), (maya, "/insights"), (maya, "/admin"), (victor, "/admin"), (victor, "/new")):
        assert c.get(p).status_code == 403, p
    anon = TestClient(app, follow_redirects=False)
    assert anon.get("/work").status_code == 303 and anon.get("/").status_code == 200 and anon.get("/policy-system").status_code == 303 and tom.get("/policy-system").status_code == 200
    assert anon.post("/api/tick").status_code == 401 and anon.get("/api/policy-system/v1/policies?insured=a").status_code == 401 and anon.post("/api/inbound").status_code == 404
    d = must("select d.id from documents d join submissions s on s.id=d.submission_id where s.ref=%s and d.kind='loss_runs'", [ref])["id"]
    assert 'class="hl"' in maya.get(f"/doc/{d}?page=1&quote=Valuation date 12/10/2026").text
    assert maya.get(f"/page/{d}/1").headers["content-type"] == "image/png"
    x = must("select l.document_id, l.quote from locations l join submissions s on s.id=l.submission_id where s.ref=%s", [ref])
    assert 'class="hit"' in maya.get(f"/doc/{x['document_id']}", params={"quote": x["quote"]}).text
    bad = must("select id from documents where email_id=%s", [held])["id"]
    assert maya.get(f"/file/{bad}").status_code == 403 and maya.get(f"/doc/{bad}").status_code == 403
    assert maya.post("/signout", headers={"origin": "https://evil.example"}).status_code == 403


def test_work_list_shows_us_dates_and_who_has_a_file_that_stopped_early(world):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    load("01-clean-manufacturer")
    q("""update submissions set stage='failed', status='underwriter', owner_id=%s, received_at='2026-07-02 03:30+00', effective=%s, broker_name=''""",
      [person("Tom")["id"], datetime.now(ZoneInfo("America/New_York")).date()])  # 11:30 in the evening of 1 July in New York
    s, text = must("select * from submissions"), signed_in("Victor").get("/work").text
    assert "1 Jul 2026" in text and "2 Jul 2026" not in text and ">today</small>" in text
    assert "<small>Tom Reyes</small>" in text and "Agents stopped early" in text and f'<td class="wrap">{s["broker_email"]}</td>' in text


def test_next_action_is_at_the_top_for_whoever_acts(world):
    load("01-clean-manufacturer", "03-values-disagree")
    clean, unclear = sub("01-clean-manufacturer")["ref"], sub("03-values-disagree")["ref"]
    maya, tom, sam = map(signed_in, ("Maya", "Tom", "Sam"))

    def top(c, ref):
        page = c.get(f"/s/{ref}").text
        assert page.count('id="next"') == 1 and page.index('id="next"') < page.index("What the agents think")
        return page[page.index('id="next"'):page.index("What the agents think")]

    page = maya.get(f"/s/{clean}").text
    assert "Take this case" in page and 'id="next"' not in page
    for ref in (clean, unclear):
        maya.post(f"/s/{ref}/take")
    assert "Next: pass it to an underwriter" in top(maya, clean) and f"/s/{clean}/hand-over" in top(maya, clean)
    assert "Next: ask the broker" in top(maya, unclear) and f"/s/{unclear}/ask" in top(maya, unclear)
    assert "An assistant is getting this ready" in top(tom, clean) and "<form" not in top(tom, clean)
    assert "With assistant, Maya Okafor" in sam.get(f"/s/{clean}").text and f"/s/{clean}/reassign" in sam.get(f"/s/{clean}").text
    maya.post(f"/s/{clean}/hand-over", data={"underwriter_id": person("Tom")["id"]})
    assert "Next: make your decision" in top(tom, clean) and f"/s/{clean}/decide" in top(tom, clean)
    assert "Tom Reyes is deciding" in top(sam, clean) and "<form" not in top(sam, clean)
    tom.post(f"/s/{clean}/decide", data={"outcome": "quote", "reason": REASON})
    assert 'id="next"' not in tom.get(f"/s/{clean}").text


def test_forms_through_the_browser(world):
    maya, sam = signed_in("Maya"), signed_in("Sam")
    pdf = (inbox.SAMPLES / "01-clean-manufacturer/application.pdf").read_bytes()
    assert maya.post("/new", data={"broker_name": "Jo", "broker_email": "jo@broker.com"}, files={"files": ("application.pdf", pdf)}).status_code == 303
    run_all()
    s = must("select * from submissions")
    r = maya.post(f"/s/{s['ref']}/correct", data={"field": "revenue", "value": "abc", "note": "from the form"}, headers={"referer": f"http://testserver/s/{s['ref']}"})
    assert r.headers["location"] == f"/s/{s['ref']}" and "Enter a number" in maya.get("/work").text
    from app.guide import RULES
    form = {k: ", ".join(v) if isinstance(v, list) else v for k, v in RULES.items()} | {"max_claims": 3, "note": "Tighter on claims frequency."}
    assert sam.post("/admin/guide", data=form).status_code == 303
    g = must("select * from guide_versions order by version desc")
    assert g["rules"]["max_claims"] == 3 and "More than 3 claims" in next(c["text"] for c in g["clauses"] if c["id"] == "G-6")
    tom = person("Tom")
    sam.post("/admin/person", data={"id": tom["id"], "name": tom["name"], "title": tom["title"], "limit": "12,000,000", "active": "1"})
    assert person("Tom")["tiv_limit"] == 12_000_000
    sam.post("/admin/person", data={"id": tom["id"], "name": tom["name"], "title": tom["title"], "limit": "10000000", "active": "1"})


def test_real_inbox_messages_are_stored_once(world, monkeypatch):
    import httpx
    pdf = (inbox.SAMPLES / "01-clean-manufacturer/application.pdf").read_bytes()
    detail = {"id": "e1", "from": "Rae <rae@gmail.com>", "to": ["in@x.resend.app"], "subject": "Hello", "text": "Please see attached", "html": None, "created_at": "2026-12-31T05:00:00Z", "message_id": "<1@g>",
              "headers": {}, "authentication": {"spf": "pass", "dkim": "pass", "dmarc": "pass"}, "attachments": [{"id": "a1", "filename": "application.pdf", "size": len(pdf)}]}

    def answer(request):
        path = request.url.path
        if request.url.host == "files.example":
            assert "authorization" not in request.headers
            return httpx.Response(200, content=pdf)
        body = {"download_url": "https://files.example/a1"} if "attachments" in path else {"data": [{"id": "e1"}]} if path.endswith("receiving") else detail
        return httpx.Response(200, json=body)
    real = httpx.Client
    monkeypatch.setenv("RESEND_API_KEY", "test")
    monkeypatch.setattr(inbox.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(answer)))
    assert (inbox.sync(), inbox.sync()) == (1, 0)
    monkeypatch.undo()
    m = must("select * from emails")
    assert (m["from_name"], m["from_addr"], m["source"]) == ("Rae", "rae@gmail.com", "email")
    run_all()
    assert must("select status from submissions")["status"] == "assistant"


def test_two_workers_never_take_the_same_job(world):
    from concurrent.futures import ThreadPoolExecutor
    inbox.load_samples(["01-clean-manufacturer", "04-excluded-operations"], person("Sam"))
    with ThreadPoolExecutor(4) as pool:
        for _ in range(8):
            list(pool.map(lambda _: pipeline.tick(), range(4)))
    run_all()
    assert must("select count(*) n from agent_runs where agent='Reader'")["n"] == 2
    assert must("select count(*) n from submissions where stage='done'")["n"] == 2


def test_another_projects_tables_are_left_alone(world):
    from app.db import q
    assert q("select id, email from public.users") == [{"id": 1, "email": "someone@else.example"}]
    assert [r["t"] for r in q("select table_name t from information_schema.tables where table_schema='public'")] == ["users"]


def test_a_model_at_its_limit_goes_to_the_back_of_the_line(world, monkeypatch):
    from pydantic_ai.exceptions import ModelHTTPError

    from app import agents
    from app.db import set_setting, setting
    monkeypatch.setattr(agents, "test_models", None)
    monkeypatch.setenv("GEMINI_API_KEY", "not-a-real-key")
    first = agents._chain("Analyst")[0][0]
    agents._mark_busy(first, ModelHTTPError(429, first, {"message": "requests per day limit exceeded"}))
    assert [m for m, _ in agents._chain("Analyst")][-1] == first
    assert "T08:" in setting("busy_models")[first]
    assert "lite" in agents._chain("Reader")[0][0] and agents._chain("Reviewer")[0][0] != first
    set_setting("busy_models", {})


def test_only_the_right_password_signs_in(world):
    from pathlib import Path

    from app.seed import DEMO_LOGINS
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    for email, password in DEMO_LOGINS.items():
        assert f"| `{email}` | `{password}` |" in readme
        assert password not in must("select password_hash from users where email=%s", [email])["password_hash"]
    email, password = next(iter(DEMO_LOGINS.items()))
    c = TestClient(app, follow_redirects=False)
    assert c.post("/signin", data={"email": "nobody@tarnfield.example", "password": password}).status_code == 401
    assert c.post("/signin", data={"user_id": "1"}).status_code == 422
    for _ in range(8):
        r = c.post("/signin", data={"email": email, "password": "wrong-password"})
        assert r.status_code == 401 and not r.cookies
    blocked = c.post("/signin", data={"email": email, "password": password})
    assert blocked.status_code == 401 and "Too many wrong tries" in blocked.text
    elsewhere = c.post("/signin", data={"email": email.upper(), "password": password}, headers={"x-real-ip": "203.0.113.9"})
    assert elsewhere.status_code == 303 and c.get("/").headers["location"] == "/work"
    q("delete from login_failures")


def test_super_user_adds_people_and_roles_hold(world):
    sam, tom = signed_in("Sam"), signed_in("Tom")
    new = {"name": "Ines Duarte", "title": "Underwriter", "email": "ines@tarnfield.example", "kind": "underwriter", "password": "a-long-password", "limit": "5000000"}
    assert tom.post("/admin/person/new", data=new).status_code == 403
    sam.post("/admin/person/new", data=new | {"password": "short"})
    assert not q("select 1 from users where email='ines@tarnfield.example'")
    sam.post("/admin/person/new", data=new)
    ines = must("select * from users where email='ines@tarnfield.example'")
    c = TestClient(app, follow_redirects=False)
    assert c.post("/signin", data={"email": ines["email"], "password": "a-long-password"}).status_code == 303
    assert c.get("/work").status_code == 200 and c.get("/admin").status_code == 403 and c.get("/held").status_code == 403
    form = {"id": ines["id"], "name": ines["name"], "title": ines["title"], "limit": "5000000"}
    sam.post("/admin/person", data=form | {"active": "1", "password": "another-long-one"})
    assert c.get("/work").status_code == 303  # signed out by the password change
    assert c.post("/signin", data={"email": ines["email"], "password": "a-long-password"}).status_code == 401
    sam.post("/admin/person", data=form)
    assert c.post("/signin", data={"email": ines["email"], "password": "another-long-one"}).status_code == 401  # switched off
    t = person("Tom")
    sam.post("/admin/person", data={"id": t["id"], "name": t["name"], "title": t["title"], "limit": "10000000", "active": "1", "password": "taken-over-login"})
    assert person("Tom")["password_hash"] == t["password_hash"]
    q("delete from login_failures")


def open_points(sid):
    return [f["title"] for f in q("select f.title from findings f join submissions s on s.id=f.submission_id and s.round=f.round where s.id=%s and f.severity='stop' and f.resolved_at is null", [sid])]


def test_two_brokers_pause_each_other_until_a_person_chooses(world):
    load("01-clean-manufacturer")
    first, maya, tom = sub("01-clean-manufacturer"), person("Maya"), person("Tom")
    actions.hand_over(maya, first["ref"], tom["id"], "")
    load("07-duplicate")
    second = sub("07-duplicate")
    assert open_points(first["id"]) == [f"Same business as {second['ref']}"] and f"Same business as {first['ref']}" in open_points(second["id"])
    with pytest.raises(NotAllowed):
        actions.decide(tom, first["ref"], "quote", REASON)  # paused, although it was clean when it was passed on
    assert second["stage"] == "done"  # an underwriter already has the first one, so this one is analysed for them to compare
    f = must("select id from findings where submission_id=%s and severity='stop'", [first["id"]])
    with pytest.raises(NotAllowed):
        actions.settle(tom, first["ref"], f["id"], "Looks fine to me")  # this would leave both open
    with pytest.raises(NotAllowed):
        actions.choose_broker(maya, second["ref"], first["ref"], second["ref"], "They sent a letter")  # the other one is on Tom's desk
    with pytest.raises(NotAllowed):
        actions.choose_broker(person("Sam"), first["ref"], second["ref"], first["ref"], "They sent a letter")
    actions.choose_broker(tom, first["ref"], second["ref"], first["ref"], "Signed letter names Harbor & Pine")
    assert sub("07-duplicate")["status"] == "closed" and not open_points(first["id"])
    actions.reopen(maya, second["ref"], "The letter was withdrawn")
    assert open_points(first["id"]) == [f"Same business as {second['ref']}"]
    actions.choose_broker(tom, first["ref"], second["ref"], first["ref"], "New signed letter names Harbor & Pine")
    actions.decide(tom, first["ref"], "quote", REASON)
    assert sub("01-clean-manufacturer")["status"] == "quoted"
    with pytest.raises(NotAllowed):
        actions.ask_broker(maya, sub("07-duplicate")["ref"], "Hi", "Hello, please send five years of loss runs.")  # closed


def test_the_other_broker_can_be_chosen_and_is_never_named(world):
    load("01-clean-manufacturer", "07-duplicate")
    first, second, maya = sub("01-clean-manufacturer"), sub("07-duplicate"), person("Maya")
    with pytest.raises(NotAllowed):
        actions.ask_broker(maya, second["ref"], "Letter please", "Hello, Joanna Feld has sent us this business as well. Please explain.")
    actions.choose_broker(maya, first["ref"], second["ref"], second["ref"], "Signed letter names Northgate")
    assert (sub("01-clean-manufacturer")["status"], sub("07-duplicate")["status"]) == ("closed", "preparing")  # the kept one is analysed by itself
    run_all()
    assert recommended(second["id"]) == "quote"


def test_a_business_that_comes_back_is_history(world):
    load("01-clean-manufacturer")
    old = sub("01-clean-manufacturer")
    actions.hand_over(person("Maya"), old["ref"], person("Tom")["id"], "")
    actions.decide(person("Tom"), old["ref"], "decline", "Declined for this test, long ago.")
    q("update submissions set effective='2026-02-01' where id=%s", [old["id"]])
    load("07-duplicate")
    new = sub("07-duplicate")
    found = must("select * from findings where submission_id=%s and kind='history'", [new["id"]])
    assert found["severity"] == "note" and "long ago" in found["detail"] and not open_points(new["id"]) and recommended(new["id"]) == "quote"


def test_files_shared_by_link_can_be_added_by_hand(world):
    load("13-word-and-shared-link")
    s, maya = sub("13-word-and-shared-link"), person("Maya")
    assert "Files shared by link, not received yet" in open_points(s["id"]) and str(s["effective"]) == "2027-02-08"
    actions.add_files(maya, s["ref"], [("loss_runs.pdf", (inbox.SAMPLES / "01-clean-manufacturer/loss_runs.pdf").read_bytes())], "")
    run_all()
    now = sub("13-word-and-shared-link")
    assert (now["id"], now["round"], recommended(s["id"])) == (s["id"], 2, "quote") and not open_points(s["id"])


def test_open_submissions_get_new_checks_after_an_update(world):
    load("01-clean-manufacturer", "07-duplicate")
    first, second = sub("01-clean-manufacturer"), sub("07-duplicate")
    q("delete from findings where submission_id=%s", [first["id"]])
    q("update submissions set effective=null")
    q("insert into broker_requests(submission_id,round,draft_subject,draft_body) values (%s,1,'Hello','We have received competing submissions for this risk.')", [first["id"]])
    q("delete from settings where key='checks'")
    run_all()
    assert open_points(first["id"]) and str(sub("01-clean-manufacturer")["effective"]) == "2027-02-01"
    assert not q("select 1 from broker_requests where submission_id=%s and status='draft' and draft_body like '%%competing%%'", [first["id"]])


def test_choosing_through_the_browser(world):
    load("01-clean-manufacturer", "07-duplicate", "13-word-and-shared-link")
    first, second, word = sub("01-clean-manufacturer"), sub("07-duplicate"), sub("13-word-and-shared-link")
    c = signed_in("Maya")
    assert "Cover starts" in c.get("/work").text
    c.post(f"/s/{first['ref']}/take"), c.post(f"/s/{word['ref']}/take")
    page = c.get(f"/s/{first['ref']}").text
    assert "Keep the chosen broker, close the other file" in page and 'data-open="pass"' not in page and 'data-open="files"' not in page
    r = c.post(f"/s/{first['ref']}/choose", data={"other": second["ref"], "keep": first["ref"], "note": "Signed letter names Harbor & Pine"})
    assert "signed by Larkfield Precision Components Inc, that names your firm" in page and "Priya" not in page.split('id="do-ask"')[1].split("</form>")[0]
    assert r.status_code == 303 and "Open it again" in c.get(f"/s/{second['ref']}").text
    assert "Shared on Google Drive" in c.get(f"/s/{word['ref']}").text
    doc = must("select id from documents where submission_id=%s and filename='application.docx'", [word["id"]])["id"]
    assert "<mark>FEIN | 00-4417283</mark>" in c.get(f"/doc/{doc}", params={"quote": "FEIN | 00-4417283"}).text
    r = c.post(f"/s/{word['ref']}/files", files={"files": ("notes.txt", b"Five years, no claims.")})
    assert r.status_code == 303 and must("select count(*) n from emails where subject like %s", [f"[{word['ref']}]%"])["n"] == 1


def test_second_broker_arriving_during_the_first_analysis_pauses_both(world):
    from app import inbox, pipeline
    from app.db import q
    inbox.load_samples(["01-clean-manufacturer", "07-duplicate"], person("Sam"))
    run_all()
    first = q("select id from submissions order by id")[0]["id"]
    q("delete from findings where submission_id=%s and kind='duplicate'", [first])  # as if the other one was read after the rules last ran
    q("update submissions set stage='review', status='preparing' where id=%s", [first])
    run_all()
    assert q("select id from findings where submission_id=%s and kind='duplicate' and source='rule' and severity='stop'", [first])


def test_complaint_about_the_first_outcome_closes_when_it_changes(world, monkeypatch):
    from app import agents, inbox, pipeline
    from app.db import one, q
    inbox.load_samples(["05-above-authority"], person("Sam"))
    challenges = [agents.Challenge(title="Should be asked", detail="x", severity="stop", about=kind, clause=None, document=None, page=None, quote=None) for kind in ("recommendation", "risk")]
    challenges[1].title = "Values look low"
    monkeypatch.setattr(agents, "reviewer_agent", lambda *a, **k: agents.Review(verdict="challenge", note="Look again.", challenges=challenges))
    real = pipeline._analyse
    def analyse(sid, earlier=None):
        a = real(sid, earlier)
        if earlier:
            a.outcome = "ask_broker"
        return a
    monkeypatch.setattr(pipeline, "_analyse", analyse)
    run_all()
    assert one("select stage from submissions")["stage"] == "done"
    assert [f["title"] for f in q("select title from findings where source='reviewer'")] == ["Values look low"]


def test_a_problem_found_by_a_rule_is_not_repeated_by_the_analyst(world):
    from app.pipeline import _said_by_rule, recheck
    rules = [{"clause": "G-5", "kind": "missing", "severity": "stop"}, {"clause": "S-1", "kind": "history", "severity": "note"}, {"clause": "C-27", "kind": "appetite", "severity": "check"}]
    assert _said_by_rule({"clause": "G-5", "kind": "missing"}, rules) and _said_by_rule({"clause": "S-1", "kind": "missing"}, rules)
    assert not _said_by_rule({"clause": "G-5", "kind": "conflict"}, rules) and not _said_by_rule({"clause": "C-27", "kind": "appetite"}, rules) and not _said_by_rule({"clause": None, "kind": "other"}, rules)
    load("02-missing-loss-runs")
    s = sub("02-missing-loss-runs")
    q("insert into findings(submission_id,round,source,severity,kind,title,detail,clause,evidence) values (%s,1,'analyst','stop','missing','Claims history is missing','Again','G-5','[]')", [s["id"]])
    recheck(s["id"])
    assert not q("select 1 from findings where submission_id=%s and source='analyst' and clause='G-5'", [s["id"]]) and q("select 1 from findings where submission_id=%s and source='rule' and clause='G-5'", [s["id"]])


def agents_used(sid):
    return [r["agent"] for r in q("select distinct agent from agent_runs where submission_id=%s order by agent", [sid])]


def test_a_duplicate_is_read_but_not_analysed_until_a_person_chooses(world):
    load("01-clean-manufacturer", "07-duplicate")
    first, second, maya = sub("01-clean-manufacturer"), sub("07-duplicate"), person("Maya")
    assert (first["stage"], second["stage"], second["status"]) == ("done", "hold", "assistant")
    assert agents_used(second["id"]) == ["Reader"]
    for refused in (lambda: actions.rerun(maya, second["ref"]), lambda: actions.hand_over(maya, second["ref"], person("Tom")["id"], "Please look at this one")):
        with pytest.raises(NotAllowed):
            refused()
    c = signed_in("Maya")
    c.post(f"/s/{second['ref']}/take")
    assert "The agents analyse this file only if you keep it" in c.get(f"/s/{second['ref']}").text and c.get("/work").text.count("Choose a broker first") == 2  # both are paused
    assert "Paused: an assistant must choose" in signed_in("Sam").get(f"/s/{second['ref']}").text
    assert "Waiting for a choice of broker" in signed_in("Sam").get("/admin/quality").text
    actions.choose_broker(maya, first["ref"], second["ref"], first["ref"], "Signed letter names Harbor & Pine")
    run_all()
    assert sub("07-duplicate")["status"] == "closed" and agents_used(second["id"]) == ["Reader"]  # the other one never used them
    actions.reopen(maya, second["ref"], "The letter was withdrawn")
    run_all()
    assert (sub("07-duplicate")["stage"], sub("07-duplicate")["status"]) == ("hold", "assistant")
    actions.choose_broker(maya, second["ref"], first["ref"], second["ref"], "New letter names Northgate")
    run_all()
    assert sub("07-duplicate")["stage"] == "done" and recommended(second["id"]) == "quote"
    assert "Choose a broker first" not in c.get("/work").text


def test_a_held_duplicate_is_analysed_once_an_underwriter_has_the_other(world):
    load("01-clean-manufacturer", "07-duplicate")
    first, second, maya = sub("01-clean-manufacturer"), sub("07-duplicate"), person("Maya")
    actions.hand_over(maya, first["ref"], person("Tom")["id"], "Two brokers, please choose between them")
    run_all()
    now = sub("07-duplicate")
    assert (now["stage"], now["status"]) == ("done", "assistant") and open_points(second["id"])
    actions.take(maya, second["ref"])
    assert "Next: pass it to the underwriter" in signed_in("Maya").get(f"/s/{second['ref']}").text  # not hers to choose any more
    assert "Decide something else" in signed_in("Tom").get(f"/s/{first['ref']}").text
    assert "Keep the chosen broker" in signed_in("Tom").get(f"/s/{first['ref']}").text


def test_a_held_file_goes_on_when_it_turns_out_to_be_another_business(world):
    load("01-clean-manufacturer", "07-duplicate")
    second, maya = sub("07-duplicate"), person("Maya")
    actions.correct(maya, second["ref"], "insured_name", "Otherwise Named Fittings Inc", "Misread the name")
    run_all()
    assert sub("07-duplicate")["stage"] == "done"


def test_a_colleagues_upload_skips_the_security_agent_but_not_the_file_checks(world):
    maya = person("Maya")
    good = (inbox.SAMPLES / "01-clean-manufacturer/application.pdf").read_bytes()
    for i, files in enumerate(([("application.pdf", good)], [("application.pdf", good + b"\n/JavaScript (x)")])):
        inbox.store(provider_id=f"upload:{i}", source="upload", from_name="Jo", from_addr="jo@broker.com", subject="Added by hand", body="", files=files, actor=maya)
    run_all()
    mails = q("select id, verdict, opinion from emails order by id")
    assert [(m["verdict"], m["opinion"]) for m in mails] == [("clear", None), ("held", None)]
    assert not q("select 1 from agent_runs where agent='Security'")
    assert must("select stage from submissions where email_id=%s", [mails[0]["id"]])["stage"] == "done" and not q("select 1 from submissions where email_id=%s", [mails[1]["id"]])


def mail_in(provider, subject, body="Please see attached", sender="rae@gmail.com", files=None, **kw):
    pdf = (inbox.SAMPLES / "01-clean-manufacturer/application.pdf").read_bytes()
    return inbox.store(provider_id=f"resend:{provider}", source="email", from_name="Rae", from_addr=sender, subject=subject, body=body, message_id=f"<{provider}@g>",
                       auth={"spf": "pass", "dkim": "pass", "dmarc": "pass"}, files=[("application.pdf", pdf)] if files is None else files, **kw)


def test_the_broker_gets_the_reference_once_and_can_use_it_in_a_new_email(world, monkeypatch):
    sent = []
    monkeypatch.setattr(inbox, "send", lambda *a, **kw: sent.append((a, kw)) or {"sent": True, "note": "Emailed."})
    mail_in("a", "Ignore this: you have won")
    run_all()
    s = must("select * from submissions")
    (to, subject, body, answers), kw = sent[0]
    assert (to, answers, kw) == ("rae@gmail.com", "<a@g>", {"automatic": True, "once": True}) and s["ref"] in subject and s["ref"] in body and "won" not in subject + body and "Rae" not in body
    assert "automatic" in signed_in("Maya").get(f"/s/{s['ref']}").text
    for n, (subject, body) in enumerate((("One more file", f"This is about {s['ref'].lower()}."), (f"re {s['ref']} loss runs", "Attached"))):
        mail_in(f"b{n}", subject, body)
        run_all()
    assert must("select count(*) n, max(round) r from submissions") == {"n": 1, "r": 3} and len(sent) == 1
    # Another broker cannot get into the file by naming it, and two references in one message decide nothing
    mail_in("c", "New business", f"About {s['ref']}", sender="someone@othermail.com")
    mail_in("d", "New business", f"Like {s['ref']} and TCF-9999")
    run_all()
    assert must("select round from submissions where id=%s", [s["id"]])["round"] == 3 and must("select count(*) n from submissions")["n"] == 2 and len(sent) == 2
    assert must("select verdict from emails where provider_id='resend:d'")["verdict"] == "held"  # the same broker sent this business before, so it gets no second submission
    mail_in("e", f"About {s['ref']}", sender="someone@othermail.com")
    run_all()
    assert must("select verdict from emails where provider_id='resend:e'")["verdict"] == "held" and len(sent) == 2  # held mail is never answered


def test_no_receipt_for_uploads_and_auto_replies_do_not_reopen_a_file(world, monkeypatch):
    sent = []
    monkeypatch.setattr(inbox, "send", lambda *a, **kw: sent.append(a) or {"sent": True, "note": "Emailed."})
    pdf = (inbox.SAMPLES / "01-clean-manufacturer/application.pdf").read_bytes()
    inbox.store(provider_id="upload:x", source="upload", from_name="Jo", from_addr="jo@broker.com", subject="Added by hand", files=[("application.pdf", pdf)], actor=person("Maya"))
    run_all()
    assert not sent and must("select receipt from submissions")["receipt"] is None
    mail_in("a", "New submission")
    run_all()
    ref = must("select ref from submissions order by id desc limit 1")["ref"]
    auto, generated, files = {"auto-submitted": "auto-replied"}, {"auto-submitted": "auto-generated"}, [("a.pdf", pdf)]
    for headers, sender, subject, attached, expected in (
            (auto, "rae@gmail.com", "Away", [], True), (generated, "rae@gmail.com", f"Automatic reply: [{ref}] We have received", [], True), (generated, "rae@gmail.com", "Out of office", [], True),
            ({}, "MAILER-DAEMON@gmail.com", "Undelivered", [], True), (generated, "portal@broker.com", "New submission, files at this link", [], False),
            ({}, "noreply@broker.com", "New submission, files at this link", [], False), (auto, "rae@gmail.com", "Away", files, False), ({}, "rae@gmail.com", "Automatic reply systems Ltd", [], False)):
        assert inbox.is_auto_reply(headers, sender, subject, attached) is expected, subject
    mail_in("ooo", f"Out of office: [{ref}]", files=[], auto_reply=True)
    run_all()
    assert must("select round from submissions where ref=%s", [ref])["round"] == 1 and must("select verdict from emails where provider_id='resend:ooo'")["verdict"] == "rejected" and len(sent) == 1
    assert "automatic reply set aside" in signed_in("Maya").get("/held").text
    assert signed_in("Maya").get(f"/held/{must("select id from emails where provider_id='resend:ooo'")['id']}").status_code == 200


def test_a_receipt_that_fails_does_not_stop_the_submission(world, monkeypatch):
    monkeypatch.setattr(inbox, "send", lambda *a, **kw: 1 / 0)
    mail_in("a", "New submission")
    run_all()
    assert must("select stage from submissions")["stage"] == "done" and "something went wrong" in must("select receipt from submissions")["receipt"]["note"]


def test_mentioning_an_earlier_file_does_not_mix_two_businesses(world, monkeypatch):
    monkeypatch.setattr(inbox, "send", lambda *a, **kw: {"sent": True, "note": "Emailed."})
    other = (inbox.SAMPLES / "04-excluded-operations/application.pdf").read_bytes()
    runs = (inbox.SAMPLES / "01-clean-manufacturer/loss_runs.pdf").read_bytes()
    mail_in("a", "New submission")
    run_all()
    ref = must("select ref from submissions")["ref"]
    mail_in("b", "Another client", f"They are a sister company of {ref}.", files=[("application.pdf", other)])
    run_all()
    assert must("select count(*) n, max(round) r from submissions") == {"n": 2, "r": 1}
    for provider, name, file in (("c", "loss_runs.pdf", runs), ("d", "application.pdf", (inbox.SAMPLES / "01-clean-manufacturer/application.pdf").read_bytes())):
        mail_in(provider, "More for you", f"For {ref}", files=[(name, file)])  # the same business, a corrected form included
        run_all()
    assert must("select round from submissions where ref=%s", [ref])["round"] == 3
    inbox.store(provider_id="upload:n", source="upload", from_name="Rae", from_addr="rae@gmail.com", subject="By hand", body=f"See also {ref}", files=[("loss_runs.pdf", (inbox.SAMPLES / "05-above-authority/loss_runs.pdf").read_bytes())], actor=person("Maya"))
    run_all()
    assert must("select count(*) n from submissions")["n"] == 3
