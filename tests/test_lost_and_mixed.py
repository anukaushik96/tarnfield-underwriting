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

def test_the_same_broker_sending_twice_is_not_two_brokers(world):
    mail("a", "New submission", files=[APPLICATION])
    mail("b", "Again, now with loss runs", files=[APPLICATION, LOSS_RUNS])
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
    assert [d["filename"] for d in q("select filename from documents where submission_id=%s order by id", [first["id"]])] == ["application.pdf", "loss_runs.pdf"]  # brought over, and nothing twice
    assert (now["round"], now["stage"]) == (2, "done") and one("select 1 from extracted_values where submission_id=%s and field='loss_run_years' and current and value is not null", [first["id"]])
    assert must("select count(*) n from documents where submission_id=%s", [second["id"]])["n"] == 2  # the closed one keeps its own
    assert must("select status from submissions where id=%s", [second["id"]])["status"] == "closed"


# --- 7. the reference in a broker's email ------------------------------------------------------------------------------

@pytest.fixture
def receipts(monkeypatch):
    sent = []
    monkeypatch.setattr(inbox, "send", lambda *a, **kw: sent.append(a) or {"sent": True, "note": "Emailed."})
    return sent


SCHEDULE_2, LOSS_RUNS_2 = sample("04-excluded-operations", "schedule_of_values.xlsx"), sample("04-excluded-operations", "loss_runs.pdf")


def opened(name="a", files=(APPLICATION,)):
    mail(name, "Property cover", files=files)
    run_all()
    return must("select * from submissions order by id desc limit 1")


def rounds():
    return [s["round"] for s in q("select round from submissions order by id")]


def warning(email_id):
    return next((x["title"] for x in must("select signals from emails where id=%s", [email_id])["signals"] if x["id"] == "unclear"), None)


def test_an_email_that_names_two_submissions_waits_for_a_person(world, receipts):
    a, b = opened(), opened("b", [ANOTHER_BUSINESS])
    e = mail("c", f"Loss runs for {a['ref']} and {b['ref']}", files=[LOSS_RUNS])
    run_all()
    assert (verdict(e), rounds(), len(receipts)) == ("held", [1, 1], 2) and warning(e) == f"Names {a['ref']} and {b['ref']}"
    maya, file = signed_in("Maya"), must("select id from documents where email_id=%s", [e])["id"]
    page = maya.get(f"/held/{e}").text
    assert "Release as a new submission" in page and f"/s/{b['ref']}" in page and "passed the security checks" in page and f"Names {a['ref']}" in maya.get("/held").text
    assert maya.get(f"/file/{file}").content == LOSS_RUNS[1] and signed_in("Tom").get(f"/file/{file}").status_code == 403
    actions.add_files(person("Maya"), a["ref"], [LOSS_RUNS], "From the held email")
    actions.reject(person("Maya"), e, "The loss runs are in the first one")
    run_all()
    assert rounds() == [2, 1] and len(receipts) == 2
    e = mail("d", f"About {a['ref']} and {b['ref']}", files=[LOSS_RUNS_2])
    run_all()
    actions.release(person("Maya"), e, "This is a separate request")
    run_all()
    assert verdict(e) == "released" and len(rounds()) == 3 and len(receipts) == 3  # its own submission, and its own reference


def test_files_of_an_unsafe_email_stay_shut_and_releasing_it_does_not_guess(world, receipts):
    a, b = opened(), opened("b", [ANOTHER_BUSINESS])
    e = inbox.store(provider_id="resend:x", source="email", from_addr="rae@harborpine.com", subject=f"{a['ref']} and {b['ref']}", body="Attached", files=[LOSS_RUNS], auth={})
    run_all()
    file = must("select id from documents where email_id=%s", [e])["id"]
    assert verdict(e) == "held" and warning(e) is None and signed_in("Maya").get(f"/file/{file}").status_code == 403
    assert signed_in("Maya").post(f"/held/{e}", data={"do": "release", "reason": "I phoned Rae, it is real"}).headers["location"] == f"/held/{e}"  # back to the same email, to decide
    assert verdict(e) == "held" and warning(e) and rounds() == [1, 1] and signed_in("Maya").get(f"/file/{file}").status_code == 200


def test_new_business_that_mentions_an_earlier_reference_is_not_mixed_in(world, receipts):
    a = opened()
    scan = sample("09-poor-scan", "application.pdf")
    e = mail("b", f"New submission: Otherco, sister company of {a['ref']}", files=[scan])
    run_all()
    assert (verdict(e), rounds()) == ("held", [1]) and "looks like new business" in warning(e)
    mail("c", f"New submission: Starling, sister company of {a['ref']}", files=[ANOTHER_BUSINESS])  # its form can be read, so nobody has to decide
    mail("d", f"Re: [{a['ref']}] New submission", files=[LOSS_RUNS])  # a plain reply
    run_all()
    assert rounds() == [2, 1] and len(receipts) == 2


RECEIPT = "We have received your submission. Your reference is {ref}.\n\nPlease include {ref} in any email about it."


@pytest.mark.parametrize("body,html", [
    ("Hello, a new client for you\n\n> From: Tarnfield\n> " + RECEIPT, ""),
    ("Hello, a new client for you\n\nOn Fri, Jan 1, 2027 at 9:00 AM Submissions <in@x.app> wrote:\n\nHello,\n\n" + RECEIPT, ""),
    ("Hello, a new client for you\n\nFrom: Submissions\nSent: Friday\nTo: Rae\nSubject: [{ref}] We have received your submission\n\n" + RECEIPT, ""),
    ("Hello, a new client for you\n\nBegin forwarded message:\n\nFrom: Submissions\nSubject: [{ref}] We have received your submission\n\n" + RECEIPT, ""),
    ("Hello, a new client for you\n\nHello,\n\n" + RECEIPT, ""),
    (" \n", "<p>Hello, a new client for you</p><blockquote>About {ref}</blockquote>"),
    ("", '<div>Hello</div><div id="divRplyFwdMsg"><b>From:</b> Submissions</div><p>About {ref}</p>'),
])
def test_an_old_reference_in_quoted_text_does_not_count(world, receipts, body, html):
    a = opened()
    mail("b", "Otherco", body.replace("{ref}", a["ref"]), [SCHEDULE_2, LOSS_RUNS_2], html=html.replace("{ref}", a["ref"]))
    run_all()
    assert rounds() == [1, 1] and must("select count(*) n from documents where submission_id=%s", [a["id"]])["n"] == 1


@pytest.mark.parametrize("first_is_read", [True, False])
def test_a_reference_typed_in_the_message_finds_the_right_file(world, receipts, first_is_read):
    mail("a", "Property cover", files=[APPLICATION])
    run_all() if first_is_read else pipeline.tick()
    ref = must("select ref from submissions")["ref"]
    mail("b", "Signed form", f"For {ref}", [sample("09-poor-scan", "application.pdf")])  # code cannot read a scan
    mail("c", "Corrected form", f"For {ref}\n\n> an older message", [APPLICATION])
    mail("d", "Loss runs", "\r\n ", [LOSS_RUNS], html=f"<p>For {ref}</p>")  # the plain text is there, but blank
    run_all()
    assert rounds() == [4] and len(receipts) == 1


PICTURE = b"\x89PNG\r\n\x1a\n" + b"0" * 5000


def test_an_automatic_reply_with_a_logo_does_not_restart_the_agents(world, receipts):
    auto, generated, real = {"auto-submitted": "auto-replied"}, {"auto-submitted": "auto-generated"}, ("loss_runs.pdf", LOSS_RUNS[1])
    for headers, sender, subject, files, expected in (
            (auto, "rae@broker.com", "Away", [("image001.png", PICTURE), ("logo.png", PICTURE)], True), (generated, "rae@broker.com", "Automatic reply: [TCF-1001] We have received", [("image001.png", PICTURE)], True),
            ({}, "postmaster@broker.com", "Undeliverable: [TCF-1001] We have received", [("original.eml", b"Subject: x"), ("details.txt", b"550")], True),
            (auto, "rae@broker.com", "Away", [("image001.png", PICTURE), real], False), (auto, "rae@broker.com", "Roof", [("roof.png", PICTURE * 100)], False), (auto, "rae@broker.com", "Loss runs", [("loss_runs.pdf", b"")], False),
            ({}, "rae@broker.com", "Re: [TCF-1001] Photos", [("image001.png", PICTURE)], False), (generated, "portal@broker.com", "Re: [TCF-1001] the answers you asked for", [], False)):
        assert inbox.is_auto_reply(headers, sender, subject, files) is expected, subject
    a, runs = opened(), agents_run()
    mail("b", f"Automatic reply: [{a['ref']}] We have received your submission", "I am away", [("image001.png", PICTURE)], auto_reply=True)
    run_all()
    assert rounds() == [1] and agents_run() == runs and len(receipts) == 1


def test_a_real_message_marked_automatic_can_be_sent_through_the_checks(world, receipts):
    a = opened()
    e = mail("b", f"Re: [{a['ref']}] your question", "The roof was replaced in 2019", auto_reply=True)
    run_all()
    assert verdict(e) == "rejected" and rounds() == [1]
    maya = signed_in("Maya")
    assert "Not automatic, check it" in maya.get(f"/held/{e}").text
    with pytest.raises(NotAllowed):
        actions.not_automatic(person("Tom"), e)
    maya.post(f"/held/{e}", data={"do": "check"})
    assert verdict(e) == "pending"  # it skips nothing: the Security agent sees it first
    run_all()
    assert verdict(e) == "clear" and rounds() == [2] and must("select count(*) n from agent_runs where agent='Security'")["n"] == 2
    bad = inbox.store(provider_id="resend:bad", source="email", from_addr="rae@harborpine.com", subject="Away", auth={"spf": "fail", "dkim": "fail", "dmarc": "fail"}, files=[], auto_reply=True)
    actions.not_automatic(person("Maya"), bad)
    run_all()
    assert verdict(bad) == "held"
    actions.reject(person("Maya"), bad, "Not from Rae at all")
    with pytest.raises(NotAllowed):  # what a person rejected stays rejected
        actions.not_automatic(person("Maya"), bad)


def test_an_answer_to_a_finished_submission_opens_no_empty_one(world, receipts):
    a, tom = opened(), person("Tom")
    for f in q("select id from findings where submission_id=%s and resolved_at is null", [a["id"]]):
        actions.settle(person("Maya"), a["ref"], f["id"], "Looked at it, fine")
    actions.hand_over(person("Maya"), a["ref"], tom["id"], "Ready for you")
    actions.decide(tom, a["ref"], "decline", "Not one for us at the moment")
    e = mail("b", f"Re: [{a['ref']}] We have received your submission", "Any news?")
    thanks = mail("c", f"Re: [{a['ref']}] We have received your submission", "Many thanks")
    run_all()
    assert (verdict(e), verdict(thanks), rounds(), len(receipts)) == ("held", "clear", [1], 1)
    assert "which is finished" in warning(e) and "release it. If not, reject it" in signed_in("Maya").get(f"/held/{e}").text
    mail("d", f"Re: [{a['ref']}] We have received your submission", "Another client", [ANOTHER_BUSINESS])
    run_all()
    assert rounds() == [1, 1] and len(receipts) == 2


def test_a_preview_never_sends_email(world, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "test")
    monkeypatch.setenv("VERCEL_ENV", "preview")
    monkeypatch.setattr(inbox.httpx, "post", lambda *a, **kw: pytest.fail("an email was sent"))
    assert inbox.send("rae@harborpine.com", "Hello", "Text")["sent"] is False
