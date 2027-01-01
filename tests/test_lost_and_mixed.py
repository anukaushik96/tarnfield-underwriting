"""Email that must not get lost, mixed up between businesses, or make the agents start again for nothing."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from conftest import person, run_all
from test_app import load, signed_in, sub

from app import actions, agents, documents, inbox, pipeline, replies
from app.actions import NotAllowed
from app.db import must, one, q, set_setting, setting

OK = {"spf": "pass", "dkim": "pass", "dmarc": "pass"}


def sample(key, name):
    return name, (inbox.SAMPLES / key / name).read_bytes()


APPLICATION, LOSS_RUNS = sample("01-clean-manufacturer", "application.pdf"), sample("01-clean-manufacturer", "loss_runs.pdf")
ANOTHER_BUSINESS = sample("04-excluded-operations", "application.pdf")


def mail(name, subject, body="Please see attached", files=(), sender="rae@harborpine.com", **kw):
    return inbox.store(provider_id=f"resend:{name}", source="email", from_name="Rae Lind", from_addr=sender, subject=subject, body=body, message_id=f"<{name}@h>", auth=OK, files=list(files), **kw)


def verdict(email_id):
    return must("select verdict from emails where id=%s", [email_id])["verdict"]


def agents_run():
    return must("select count(*) n from agent_runs where submission_id is not null")["n"]


# --- 1. an approved email always has a submission ----------------------------------------------------------------------

def test_an_email_is_not_lost_when_its_submission_cannot_be_saved(world, monkeypatch):
    real, tries = pipeline.docs.parse, []

    def breaks_once(*a):
        tries.append(1)
        if len(tries) == 1:
            raise OSError("the database did not answer")
        return real(*a)
    monkeypatch.setattr(pipeline.docs, "parse", breaks_once)
    e = mail("a", "New submission", files=[APPLICATION])
    pipeline.tick()
    assert verdict(e) == "pending"  # still in line, so it is tried again
    run_all()
    assert verdict(e) == "clear" and must("select stage from submissions where email_id=%s", [e])["stage"] == "done"
    assert must("select count(*) n from agent_runs where agent='Security'")["n"] == 1  # its first answer still stands


@pytest.mark.parametrize("source", ["email", "upload"])
def test_an_email_that_never_saves_goes_to_a_person_and_can_be_released(world, monkeypatch, source):
    real = pipeline.docs.parse
    monkeypatch.setattr(pipeline.docs, "parse", lambda *a: 1 / 0)
    e = mail("a", "New submission", files=[APPLICATION]) if source == "email" else inbox.store(provider_id="upload:a", source="upload", from_addr="jo@broker.com", files=[APPLICATION], actor=person("Maya"))
    run_all()
    assert verdict(e) == "held" and "Could not be opened as a submission" in signed_in("Maya").get("/held").text
    with pytest.raises(NotAllowed, match="still held"):
        actions.release(person("Maya"), e, "Known broker, please open")
    assert verdict(e) == "held"  # a failed release changes nothing
    monkeypatch.setattr(pipeline.docs, "parse", real)
    actions.release(person("Maya"), e, "Known broker, please open")
    run_all()
    assert verdict(e) == "released" and one("select 1 from submissions where email_id=%s and stage='done'", [e])


def test_emails_lost_before_this_was_fixed_come_back(world):
    clear, released, working = mail("a", "One", files=[APPLICATION]), mail("b", "Two"), mail("c", "Three")
    q("update emails set verdict='clear' where id = any(%s)", [[clear, working]])
    q("update emails set verdict='released' where id=%s", [released])
    q("update emails set lease_until=now()+interval '1 minute' where id=%s", [working])
    pipeline._put_back_stranded()
    assert (verdict(clear), verdict(released), verdict(working)) == ("pending", "held", "clear")
    run_all()
    assert one("select 1 from submissions where email_id=%s", [clear])


def test_a_spreadsheet_saved_as_unicode_text_is_read():
    page = documents.parse("Location,Value\n1180 Foundry Rd,500\n".encode("utf-16"), documents.CSV)["pages"][0]
    assert "1180 Foundry Rd" in page["text"] and [c["value"] for c in page["cells"]][:2] == ["Location", "Value"]
    assert "\x00" not in str(documents.parse(b"a\x00b,c", documents.CSV)) and "\x00" not in documents.parse(b"a\x00b", documents.TEXT)["pages"][0]["text"]


# --- 2. files that arrive while an agent works -------------------------------------------------------------------------

@pytest.mark.parametrize("agent", ["reader_agent", "analyst_agent", "reviewer_agent"])
def test_files_that_arrive_while_an_agent_works_are_read(world, monkeypatch, agent):
    real, sent = getattr(agents, agent), []
    mail("a", "New submission", files=[APPLICATION])

    def slow(*a, **kw):
        answer = real(*a, **kw)
        if not sent:
            sent.append(1)
            pipeline.screen(mail("b", f"Re: [{must('select ref from submissions')['ref']}] files", files=[LOSS_RUNS]))
        return answer
    monkeypatch.setattr(agents, agent, slow)
    run_all()
    s = must("select * from submissions")
    assert (s["round"], s["stage"], s["status"], s["lease_until"], s["attempts"]) == (2, "done", "assistant", None, 0)
    assert must("select kind from documents where filename='loss_runs.pdf'")["kind"] == "loss_runs"
    assert [r["agent"] for r in q("select agent from agent_runs where submission_id=%s and round=2 order by id", [s["id"]])] == ["Reader", "Analyst", "Reviewer"]
    assert q("select distinct round from recommendations order by 1")[-1]["round"] == 2
    assert one("select 1 from audit_events where action='Step stopped: more files arrived'")


def test_a_step_that_was_overtaken_does_not_free_or_fail_the_new_round(world, monkeypatch):
    mail("a", "New submission", files=[APPLICATION])
    pipeline.tick()
    s = must("select id from submissions")

    def overtaken_then_breaks(*a, **kw):
        q("update submissions set round=2, attempts=1, lease_until=now()+interval '4 minutes' where id=%s", [s["id"]])  # a reply came, and another worker took it
        raise RuntimeError("the model failed")
    q("update submissions set attempts=2 where id=%s", [s["id"]])
    monkeypatch.setattr(agents, "reader_agent", overtaken_then_breaks)
    pipeline.tick()
    now = must("select * from submissions")
    assert (now["stage"], now["status"], now["attempts"]) == ("read", "preparing", 1) and now["lease_until"] is not None


# --- 3. a plain thank-you ----------------------------------------------------------------------------------------------

def test_a_thank_you_leaves_the_file_where_it_is(world):
    load("01-clean-manufacturer")
    s, maya, tom = sub("01-clean-manufacturer"), person("Maya"), person("Tom")
    note = must("select id from findings where submission_id=%s and resolved_at is null limit 1", [s["id"]])
    actions.settle(maya, s["ref"], note["id"], "Looked at it, fine")
    actions.hand_over(maya, s["ref"], tom["id"], "Ready for you")
    before, runs = sub("01-clean-manufacturer"), agents_run()
    thanks = mail("t", f"Re: [{s['ref']}] files", "Hi team,\n\nThank you!\n\nKind regards,\nRae Lind\nHarbor & Pine Insurance\n(614) 555-0142\n\nOn Fri, Jan 1, 2027 at 9:00 AM Submissions <in@x.app> wrote:\n> Please send five years of loss runs.", sender=s["broker_email"])
    run_all()
    assert sub("01-clean-manufacturer") == before and agents_run() == runs
    assert must("select submission_id from emails where id=%s", [thanks])["submission_id"] == s["id"]  # kept with the file
    assert must("select resolved_at from findings where id=%s", [note["id"]])["resolved_at"]
    actions.decide(tom, s["ref"], "decline", "Not one for us at the moment")
    mail("t2", f"Re: [{s['ref']}] files", "Many thanks", sender=s["broker_email"])
    run_all()
    assert must("select count(*) n from submissions")["n"] == 1 and sub("01-clean-manufacturer")["status"] == "declined"  # no empty new file either


def test_a_reply_that_may_hold_an_answer_is_still_read(world):
    load("02-missing-loss-runs")
    s = sub("02-missing-loss-runs")
    actions.ask_broker(person("Maya"), s["ref"], "One question", "Hello, were the sprinklers serviced this year? Thank you.")
    mail("a", f"Re: [{s['ref']}] One question", "Yes, thanks", sender=s["broker_email"])
    run_all()
    now = sub("02-missing-loss-runs")
    assert (now["round"], now["status"]) == (2, "assistant")


QUOTED = "Hello, please tell us when the roof was replaced, and send five years of loss runs. Thank you."


@pytest.mark.parametrize("body,asked,expected", [
    ("Thank you!", True, True), ("Thanks so much for the quick reply.\nBest,\nRae", True, True), ("Got it, thanks", False, True), ("Noted", False, True),
    ("Thanks 👍\n\nSent from my iPhone", True, True), ("Thank you\n\nRae Lind | Account Executive\nwww.harborpine.com | rae@harborpine.com\nOffice: +1 614 555 0142 x 12", True, True),
    (f"Thanks!\n\n-----Original Message-----\nFrom: Submissions\nSent: Friday\nTo: Rae\nSubject: Files\n\n{QUOTED}", True, True),
    ("Ok, thanks", True, False), ("Received", True, False), ("Yes, thank you", True, False), ("Thanks. The roof was replaced in 2019.", False, False), ("Thanks, 2019", False, False),
    ("Thank you, we no longer need this", False, False), ("Thanks, answers below\n\n> When was the roof replaced?\n2019", False, False),
    (f"Thanks\n\n-----Original Message-----\nFrom: Submissions\nSent: Friday\n\n{QUOTED}\nIt was replaced in 2019", False, False), ("", False, False), ("Kind regards\nRae", False, False),
    ("Thanks, files are at https://drive.google.com/x", False, False),
])
def test_what_counts_as_only_a_thank_you(body, asked, expected):
    m = {"from_name": "Rae Lind", "from_addr": "rae@harborpine.com", "subject": "Re: [TCF-1001] Files", "body": body, "html": "", "files": []}
    assert replies.only_thanks(m, asked, QUOTED) is expected
    if expected:
        logo = {"filename": "image001.png", "mime": "image/png", "content": b"x" * 900}
        assert replies.only_thanks({**m, "files": [logo]}, asked, QUOTED)
        assert not replies.only_thanks({**m, "files": [{**logo, "filename": "roof.png"}]}, asked, QUOTED) and not replies.only_thanks({**m, "subject": "[TCF-1001] Roof is new"}, asked, QUOTED)


# --- 4. one file, one business -----------------------------------------------------------------------------------------

def test_another_clients_application_gets_its_own_file(world):
    mail("a", "New submission", files=[APPLICATION])
    run_all()
    first = must("select * from submissions")
    mail("b", f"Re: [{first['ref']}] files", "Here is another client", files=[ANOTHER_BUSINESS])
    run_all()
    assert [(s["insured"], s["round"]) for s in q("select insured, round from submissions order by id")] == [("Larkfield Precision Components Inc", 1), ("Starling Display Company", 1)]
    assert must("select detail from audit_events where action='Submission opened' order by id desc limit 1")["detail"]["why"].endswith("Starling Display Company")
    mail("c", f"Re: [{first['ref']}] files", files=[sample("07-duplicate", "application.pdf")])  # the same business, its name written a little differently
    mail("d", f"Re: [{first['ref']}] files", files=[sample("09-poor-scan", "application.pdf")])  # a scan, so code cannot tell: the reference decides
    run_all()
    assert must("select count(*) n from submissions")["n"] == 2 and must("select round from submissions where id=%s", [first["id"]])["round"] == 3


# --- 5. one bad email --------------------------------------------------------------------------------------------------

def test_one_bad_email_does_not_hold_up_the_others(world, monkeypatch):
    state = {"bad": 404, "refuse": False}

    def answer(request):
        path = request.url.path
        if state["refuse"]:
            return httpx.Response(401, json={})
        if path.endswith("/receiving"):
            return httpx.Response(200, json={"data": [{"id": "new2"}, {"id": "new1"}, {"id": "bad"}]})
        if "attachments" in path:
            return httpx.Response(state["bad"], json={"message": "gone"})
        name = path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"from": "Rae <rae@harborpine.com>", "subject": name, "text": "Hello", "authentication": OK, "attachments": [{"id": "x", "filename": "a.pdf", "size": 5}] if name == "bad" else []})
    real = httpx.Client
    monkeypatch.setenv("RESEND_API_KEY", "test")
    monkeypatch.setattr(inbox.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(answer)))
    subjects = lambda: [e["subject"] for e in q("select subject from emails order by id")]
    assert (inbox.sync(), inbox.sync()) == (2, 0) and subjects() == ["new1", "new2"]
    checked = setting("inbox_checked")
    assert checked["ok"] is False and "Other mail is not affected" in checked["why"]
    set_setting("inbox_failing", {"bad": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()})
    assert inbox.sync() == 1 and subjects() == ["new1", "new2", "bad"]  # after a while a person gets what there is
    assert "Attachment could not be checked" in str(must("select signals from emails where subject='bad'")["signals"])
    assert setting("inbox_checked")["ok"] and setting("inbox_failing") == {}
    state["refuse"] = True
    with pytest.raises(RuntimeError, match="refused the key"):
        inbox.sync()
    assert setting("inbox_failing") == {}  # a refused key says nothing about one email


# --- 6. one broker writes twice ----------------------------------------------------------------------------------------

def test_the_same_broker_sending_twice_is_not_two_brokers(world, monkeypatch):
    monkeypatch.setattr(pipeline.docs, "applicant", lambda *a: "")  # a form that only the Reader can read, so the second email cannot be held
    mail("a", "New submission", files=[APPLICATION])
    mail("b", "Again, now with loss runs", files=[(APPLICATION[0], APPLICATION[1] + b"\n"), LOSS_RUNS])
    run_all()
    first, second = q("select * from submissions order by id")
    assert (first["stage"], second["stage"]) == ("done", "done")  # the second one may hold what was missing, so it does not wait
    c = signed_in("Maya")
    text = c.get(f"/s/{second['ref']}").text
    assert "The same broker sent this business twice" in text and "Two brokers" not in text and "signed letter" not in text and "Another broker" not in text
    assert c.get("/work").text.count("Sent twice: choose one") == 2
    actions.choose_broker(person("Maya"), first["ref"], second["ref"], first["ref"], "Same request, more files")
    run_all()
    now = must("select * from submissions where id=%s", [first["id"]])
    assert [d["filename"] for d in q("select filename from documents where submission_id=%s order by id", [first["id"]])] == ["application.pdf", "application.pdf", "loss_runs.pdf"]  # brought over
    assert (now["round"], now["stage"]) == (2, "done") and one("select 1 from extracted_values where submission_id=%s and field='loss_run_years' and current and value is not null", [first["id"]])
    assert must("select count(*) n from documents where submission_id=%s", [second["id"]])["n"] == 2  # the closed one keeps its own
    assert must("select status from submissions where id=%s", [second["id"]])["status"] == "closed"


# --- 7. a second email for a business this broker already sent is held -------------------------------------------------

def held_ref(email_id):
    m = must("select * from emails where id=%s", [email_id])
    assert m["verdict"] == "held" and m["submission_id"] is None
    return next(x["ref"] for x in m["signals"] if x["id"] == "repeat")


def only_one():
    return must("select count(*) n from submissions")["n"] == 1


def test_a_second_email_is_held_and_the_first_file_is_left_alone(world):
    mail("a", "New submission", files=[APPLICATION])
    run_all()
    first, before = must("select * from submissions"), agents_run()
    e = mail("b", "Larkfield again, with loss runs", files=[APPLICATION, LOSS_RUNS])
    run_all()
    assert held_ref(e) == first["ref"] and only_one() and must("select * from submissions") == first and agents_run() == before
    doc = must("select id from documents where email_id=%s and filename='loss_runs.pdf'", [e])["id"]
    maya, tom = signed_in("Maya"), signed_in("Tom")
    page = maya.get(f"/held/{e}").text
    assert first["ref"] in page and f"/file/{doc}" in page and "Add files" in page and "Risk" not in page
    assert f"Same business as {first['ref']}" in maya.get("/held").text
    got = maya.get(f"/file/{doc}")
    assert got.status_code == 200 and got.content == LOSS_RUNS[1] and "attachment" in got.headers["content-disposition"]
    assert tom.get(f"/file/{doc}").status_code == 403 and maya.get(f"/doc/{doc}").status_code == 403  # the person who handles it can save it, and no more
    actions.add_files(maya_ := person("Maya"), first["ref"], [LOSS_RUNS], "From the second email")  # what Anu asked for: download, then add it by hand
    run_all()
    assert only_one() and [d["filename"] for d in q("select filename from documents where submission_id=%s order by id", [first["id"]])] == ["application.pdf", "loss_runs.pdf"]
    actions.reject(maya_, e, "The loss runs are in the file now")
    assert verdict(e) == "rejected" and "another email held" in maya.get(f"/s/{first['ref']}").text


def test_a_second_email_is_held_before_the_first_one_has_been_read(world):
    a, b = mail("a", "New submission", files=[APPLICATION]), mail("b", "New submission", files=[sample("07-duplicate", "application.pdf")], sender="sam@harborpine.com")  # a colleague at the same broker
    pipeline.tick(), pipeline.tick()
    first = must("select * from submissions")
    assert (first["email_id"], first["insured"]) == (a, "Reading…") and held_ref(b) == first["ref"]
    assert "still reading" in signed_in("Maya").get(f"/held/{b}").text
    run_all()
    assert only_one() and must("select stage from submissions")["stage"] == "done"


def test_two_at_the_same_moment_open_one_submission(world):
    from concurrent.futures import ThreadPoolExecutor
    ids = [mail(x, "New submission", files=[APPLICATION]) for x in "ab"]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(pipeline.screen, ids))
    assert only_one() and sorted(map(verdict, ids)) == ["clear", "held"]


def test_the_same_scan_again_is_held_but_another_scan_is_not(world):
    scan = sample("09-poor-scan", "application.pdf")
    mail("a", "New submission", files=[scan])
    run_all()
    e = mail("b", "Once more", files=[scan, LOSS_RUNS])
    other = mail("c", "A new scan", files=[(scan[0], scan[1] + b"\n")])
    run_all()
    assert held_ref(e) and verdict(other) == "clear" and must("select count(*) n from submissions")["n"] == 2  # only the Reader can tell, so a person chooses as before


def test_another_broker_business_or_year_is_not_held(world):
    mail("a", "New submission", files=[APPLICATION])
    run_all()
    q("update submissions set effective='2026-02-01'")
    ids = [mail("renewal", "Next year", files=[APPLICATION])]
    q("update submissions set effective='2027-02-01'")
    ids += [mail("broker", "New submission", files=[APPLICATION], sender="jo@caldwellrisk.com"), mail("business", "New client", files=[ANOTHER_BUSINESS]), mail("none", "A question", files=[])]
    first = must("select id from submissions order by id limit 1")["id"]
    q("update submissions set effective='2026-02-01' where id=%s", [first])
    run_all()
    assert [verdict(i) for i in ids] == ["clear"] * 4 and must("select count(*) n from submissions")["n"] == 5


def test_releasing_opens_its_own_submission(world):
    mail("a", "New submission", files=[APPLICATION])
    run_all()
    e = mail("b", "A separate request", files=[APPLICATION, LOSS_RUNS])
    run_all()
    r = signed_in("Maya").post(f"/held/{e}", data={"do": "release", "reason": "The broker confirmed it is separate"})
    run_all()
    assert r.status_code in (200, 303) and verdict(e) == "released" and must("select stage from submissions where email_id=%s", [e])["stage"] == "done"


def test_a_suspicious_email_stays_shut_and_is_held_again_once_marked_safe(world):
    mail("a", "New submission", files=[APPLICATION])
    run_all()
    e = mail("b", "New submission", files=[APPLICATION, ("notes.html", b"<html><body>hello</body></html>")])
    run_all()
    c, doc = signed_in("Maya"), must("select id from documents where email_id=%s order by id limit 1", [e])["id"]
    m = must("select * from emails where id=%s", [e])
    assert m["verdict"] == "held" and not pipeline.is_repeat(m) and c.get(f"/file/{doc}").status_code == 403 and "Download" not in c.get(f"/held/{e}").text
    actions.release(person("Sam"), e, "Checked with the broker by phone")
    assert held_ref(e) and only_one()
    page = signed_in("Sam").get(f"/held/{e}").text
    assert "Risk" in page and "Download" in page


@pytest.mark.parametrize("status,says", [("declined", "is finished (declined)"), ("closed", "is finished (closed"), ("quoted", "is finished (approved to quote)"), ("underwriter", "they have to return it")])
def test_a_second_email_is_held_whatever_happened_to_the_first(world, status, says):
    mail("a", "New submission", files=[APPLICATION])
    run_all()
    q("update submissions set status=%s", [status])
    again = mail("b", "New submission", files=[APPLICATION])
    run_all()
    assert held_ref(again) and only_one() and says in signed_in("Maya").get(f"/held/{again}").text
    reply = mail("c", f"Re: [{must('select ref from submissions')['ref']}] one more thing", body="The client has a question about the sprinklers.")
    run_all()
    assert only_one()
    if status != "underwriter":
        assert held_ref(reply)  # its reference says which business it is
    else:
        assert verdict(reply) == "clear"  # joins the open file, as before


def test_loading_a_sample_twice_does_not_spoil_the_quality_page(world):
    load("01-clean-manufacturer")
    load("01-clean-manufacturer")
    c = signed_in("Sam")
    assert only_one() and "Held by mistake" not in c.get("/admin/quality").text
    assert "0 of 2" in signed_in("Victor").get("/insights").text  # no email was stopped as unsafe
