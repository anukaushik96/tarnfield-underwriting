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
    c.post(f"/s/{second['ref']}/take")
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
    ("Hello, a new client for you\n\nOn Friday, January 1, 2027 at 09:00:00 AM EST, Tarnfield Commercial Insurance Submissions Team <submissions@inbound.tarnfield-commercial-insurance.app> wrote:\n\nOne question on {ref}: when was the roof replaced?", ""),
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


# --- 8. found in the second check ---------------------------------------------------------------------------------------

def test_thanks_for_the_receipt_does_not_restart_the_agents(world, receipts):
    a = opened()
    text = must("select receipt from submissions")["receipt"]["body"]
    head = f"From: Tarnfield Submissions <in@x.app>\nSent: Friday, January 1, 2027 9:00 AM\nTo: Rae Lind\nSubject: [{a['ref']}] We have received your submission\n\n"
    runs, subject = agents_run(), f"RE: [{a['ref']}] We have received your submission"
    mail("b", subject, f"Thanks!\n\nRae Lind\n\n{head}{text}")  # Outlook puts no marks in front of what it quotes
    mail("c", subject, f"Thanks!\n\n{head}{text}".replace("so that it reaches the right file", "so that it reaches the\nright\nfile"))  # and may move the line breaks
    mail("d", subject, "", html=f'<div>Thank you</div><div id="divRplyFwdMsg"><b>From:</b> Submissions<br><b>Sent:</b> Friday</div>' + "".join(f"<p>{x}</p>" for x in text.split("\n\n")))
    run_all()
    assert rounds() == [1] and agents_run() == runs
    mail("e", subject, f"Thanks!\n\n{head}{text}\n\nThe roof was replaced in 2019")  # an answer below the quote is still read
    run_all()
    assert rounds() == [2]


@pytest.mark.parametrize("typed", ["TCF-{}", "tcf-{}", "TCF {}", "TCF{}", "TCF #{}", "TCF–{}", "TCF - {}", "TCF-{}_loss_runs", "TCF ref {}", "TCF no. {}"])
def test_a_reference_is_recognised_the_way_people_type_it(world, receipts, typed):
    a = opened()
    named = typed.format(a["ref"][4:])
    mail("b", f"Loss runs {named}", files=[LOSS_RUNS])
    mail("c", "One more", f"This is for {named}, thank you", [LOSS_RUNS])
    run_all()
    assert rounds() == [3] and len(receipts) == 1


def test_other_numbers_are_not_references():
    assert inbox.refs_in("XTCF-1001, TCF, TCF-12, policy 1001, TCF or 1001, tcf@x.com 1001") == set() and inbox.refs_in("TCF-1001 and tcf 1002") == {"TCF-1001", "TCF-1002"}


def test_a_new_client_named_only_in_the_message_is_not_mixed_in(world, receipts):
    a = opened()
    first = mail("b", "Otherco property cover", f"New client for you, a sister company of {a['ref']}. Form to follow.", [LOSS_RUNS_2])
    reply = mail("c", f"Re: [{a['ref']}] We have received your submission", "Here is another client.", [SCHEDULE_2])
    run_all()
    assert (verdict(first), verdict(reply), rounds()) == ("held", "held", [1]) and "looks like new business" in warning(reply)
    mail("d", f"Re: [{a['ref']}] Your question", "Sales went up because they won a new client.")  # an answer about the insured's own clients
    mail("e", "Corrected form", f"New submission form, replaces the one in {a['ref']}", [APPLICATION])  # the form says it is the same business
    run_all()
    assert rounds() == [3] and len(receipts) == 1


def test_a_mail_system_that_answers_every_receipt_does_not_go_on_for_ever(world, receipts, monkeypatch):
    answered = []
    for bring in ([], [("image001.png", PICTURE)], [LOSS_RUNS_2]):  # a plain answer, one with a logo, and one that even attaches a file
        receipts.clear()
        mail(f"start{len(bring)}{len(answered)}", "Property cover", files=[APPLICATION], sender=f"intake{len(answered)}@gmail.com")
        run_all()
        for n in range(15):
            if len(receipts) <= n:
                break
            mail(f"t{len(answered)}-{n}", f"Ticket #{n} opened", "We have received your message.", bring, sender=f"intake{len(answered)}@gmail.com")
            run_all()
        answered.append(len(receipts))
    assert answered == [1, 1, inbox.RECEIPTS_PER_HOUR]
    assert "mail system answers them" in must("select receipt from submissions order by id desc limit 1")["receipt"]["note"]


def test_a_written_answer_can_be_added_from_a_held_email(world, receipts):
    a, b = opened(), opened("b", [ANOTHER_BUSINESS])
    e = mail("c", f"Answers for {a['ref']} and {b['ref']}", f"{a['ref']}: the roof was replaced in 2019.")
    run_all()
    maya = signed_in("Maya")
    page = maya.get(f"/held/{e}").text
    assert verdict(e) == "held" and "put the broker’s answer in the note" in page and "download the files below" not in page
    with pytest.raises(NotAllowed, match="write the broker"):
        actions.add_files(person("Maya"), a["ref"], [], " ")
    assert maya.post(f"/s/{a['ref']}/files", data={"note": "The roof was replaced in 2019."}).status_code == 303
    run_all()
    assert rounds() == [2, 1] and "roof was replaced in 2019" in pipeline.case_email(a["id"])
    q("update submissions set status='underwriter', owner_id=%s where id=%s", [person("Tom")["id"], a["id"]])
    assert f"{a['ref']} is with Tom Reyes, who has to return it" in maya.get(f"/held/{e}").text


@pytest.fixture
def service(monkeypatch):
    """The email service, which can be busy."""
    state = {"status": 200, "sent": []}

    def post(url, headers, json, timeout):
        state["sent"].append((headers.get("Idempotency-Key"), json))
        return httpx.Response(state["status"], json={"id": "1"} if state["status"] == 200 else {"message": "no"})
    monkeypatch.setenv("RESEND_API_KEY", "test")
    monkeypatch.setattr(inbox.httpx, "post", post)
    monkeypatch.setattr(pipeline, "_sync_if_due", lambda: "")
    return state


def receipt():
    return must("select receipt from submissions order by id desc limit 1")["receipt"]


def minutes_pass():
    q("update submissions set receipt=receipt || jsonb_build_object('at', now() - interval '30 minutes')")


@pytest.mark.parametrize("busy", [429, 503])
def test_a_receipt_is_tried_again_when_the_email_service_is_busy(world, service, busy):
    service["status"] = busy
    a = opened()
    run_all()
    assert len(service["sent"]) == 1 and not receipt()["sent"] and "tried again by itself" in signed_in("Maya").get(f"/s/{a['ref']}").text
    minutes_pass()
    service["status"] = 200
    run_all()
    run_all()
    assert receipt()["sent"] and len(service["sent"]) == 2 and service["sent"][0] == service["sent"][1] and service["sent"][0][0]  # the same key, so it cannot arrive twice
    minutes_pass()
    run_all()
    assert len(service["sent"]) == 2 and "Send again" not in signed_in("Maya").get(f"/s/{a['ref']}").text


def test_a_receipt_that_keeps_failing_stops_and_a_person_can_send_it(world, service):
    service["status"] = 503
    a = opened()
    for _ in range(9):
        minutes_pass()
        run_all()
    assert len(service["sent"]) == 5
    service["status"] = 403  # not a passing problem, so it is not tried again
    actions.send_reference(person("Maya"), a["ref"])
    minutes_pass()
    run_all()
    assert len(service["sent"]) == 6 and "Send again" in signed_in("Maya").get(f"/s/{a['ref']}").text and "Send again" not in signed_in("Tom").get(f"/s/{a['ref']}").text
    with pytest.raises(NotAllowed):
        actions.send_reference(person("Tom"), a["ref"])
    service["status"] = 200
    signed_in("Maya").post(f"/s/{a['ref']}/reference")
    assert receipt()["sent"]
    with pytest.raises(NotAllowed, match="no unsent"):
        actions.send_reference(person("Maya"), a["ref"])


def test_what_a_preview_opens_gets_its_receipt_from_the_live_app(world, service, monkeypatch):
    monkeypatch.setenv("VERCEL_ENV", "preview")
    a = opened()
    minutes_pass()
    run_all()
    assert not service["sent"] and "live app sends it" in receipt()["note"]
    with pytest.raises(NotAllowed, match="preview"):  # it would look sent in the live data
        actions.ask_broker(person("Maya"), a["ref"], "One question", "Hello, when was the roof replaced?")
    assert must("select status from submissions")["status"] == "assistant"
    monkeypatch.setenv("VERCEL_ENV", "production")
    run_all()
    assert receipt()["sent"] and len(service["sent"]) == 1


def test_only_an_email_that_brings_something_gets_a_receipt(world, receipts):
    mail("a", "January market update", "Rates are up.", sender="news@insurancetoday.com")
    mail("b", "Hello", "Do you write cover in Ohio?", [("image001.png", PICTURE)], sender="jo@gmail.com")
    run_all()
    assert not receipts and len(rounds()) == 2
    mail("c", "Property cover", "The files are at https://www.dropbox.com/s/abc", sender="jo2@gmail.com")
    run_all()
    assert len(receipts) == 1


@pytest.mark.parametrize("a,b,same", [("jo@aol.com", "al@aol.com", False), ("jo@comcast.net", "al@comcast.net", False), ("jo@me.com", "al@me.com", False), ("jo@aol.com", "Jo@AOL.com", True),
                                      ("jo@one.co.uk", "al@two.co.uk", False), ("jo@one.co.uk", "al@mail.one.co.uk", True), ("jo@broker.com", "al@mail.broker.com", True)])
def test_two_people_on_a_shared_mail_service_are_two_brokers(a, b, same):
    from app.phishing import same_sender
    assert same_sender(a, b) is same


def test_a_stranger_on_the_same_mail_service_cannot_join_a_file(world, receipts):
    mail("a", "Property cover", files=[APPLICATION], sender="jo@aol.com")
    run_all()
    e = mail("b", f"Re: [{must('select ref from submissions')['ref']}] files", files=[LOSS_RUNS], sender="stranger@aol.com")
    run_all()
    assert verdict(e) == "held" and rounds() == [1]


# --- 8. a second email for a business this broker already sent is held -------------------------------------------------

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
    assert m["verdict"] == "held" and not pipeline.to_place(m) and c.get(f"/file/{doc}").status_code == 403 and "Download" not in c.get(f"/held/{e}").text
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
        assert verdict(reply) == "held" and warning(reply)  # held for its reference, as before
    else:
        assert verdict(reply) == "clear"  # joins the open file, as before


def test_loading_a_sample_twice_does_not_spoil_the_quality_page(world):
    load("01-clean-manufacturer")
    load("01-clean-manufacturer")
    c = signed_in("Sam")
    assert only_one() and "Held by mistake" not in c.get("/admin/quality").text
    actions.reject(person("Sam"), must("select id from emails where verdict='held'")["id"], "We already have this one")
    assert "also rejected</td><td class=\"num\"><b>–</b>" in signed_in("Victor").get("/insights").text  # it was never stopped as unsafe


SCHEDULE = sample("01-clean-manufacturer", "schedule_of_values.xlsx")


@pytest.mark.parametrize("subject,body,files", [
    ("One more file", "Please see attached", [LOSS_RUNS]),  # only the file says which business it is
    ("Updated values", "Please see attached", [SCHEDULE]),
    ("Loss runs for Larkfield Precision Components", "As promised", []),
    ("A question", "Any news on Larkfield Precision\nComponents, Inc.?", [])])
def test_a_second_email_without_a_form_is_held_when_it_names_the_business(world, subject, body, files):
    mail("a", "New submission", files=[APPLICATION])
    run_all()
    first, before = must("select * from submissions"), agents_run()
    e = mail("b", subject, body=body, files=files)
    run_all()
    assert held_ref(e) == first["ref"] and only_one() and must("select * from submissions") == first and agents_run() == before
    page = signed_in("Maya").get(f"/held/{e}").text
    assert ("Download" in page) == bool(files) and "put it in the note" in page


def test_an_email_without_a_form_opens_its_own_submission_when_it_is_about_something_else(world):
    mail("a", "New submission", files=[APPLICATION])
    run_all()
    other_runs = sample("04-excluded-operations", "loss_runs.pdf")
    ids = [mail("business", "Loss runs", files=[other_runs]),
           mail("new", "A new client", body="They are similar to Larkfield Precision Components.", files=[other_runs]),
           mail("broker", "Loss runs for Larkfield Precision Components", files=[LOSS_RUNS], sender="jo@caldwellrisk.com"),
           mail("part", "Larkfield Foods", body="Terms please"),
           mail("quoted", "Hello", body="Could you call me?\n\n> Loss runs for Larkfield Precision Components")]
    run_all()
    assert [verdict(i) for i in ids] == ["clear"] * 5 and must("select count(*) n from submissions")["n"] == 6


def test_an_email_about_next_year_is_not_held_for_last_year(world):
    mail("a", "New submission", files=[APPLICATION])
    run_all()
    q("update submissions set effective=current_date - 270, status='quoted'")
    e = mail("b", "Larkfield Precision Components renewal", files=[LOSS_RUNS])
    run_all()
    assert verdict(e) == "clear" and must("select count(*) n from submissions")["n"] == 2


def test_the_files_say_best_which_business_it_is(world):
    mail("a", "New submission", files=[APPLICATION])
    mail("b", "New submission", files=[ANOTHER_BUSINESS])
    run_all()
    e = mail("c", "Starling Display Company, and also this", body="Please see attached", files=[LOSS_RUNS])
    run_all()
    assert held_ref(e) == must("select ref from submissions where insured ilike 'larkfield%%'")["ref"]


@pytest.mark.parametrize("written,held", [("February 1, 2028", False), ("1 Feb 2028", False), ("2/1/28", False), ("February 1, 2027", True), ("Feb 1", True)])
def test_next_years_form_is_not_a_repeat_however_the_date_is_written(world, monkeypatch, written, held):
    mail("a", "New submission", files=[APPLICATION])
    run_all()
    real = pipeline.docs.parse

    def other_date(*a):
        p = real(*a)
        for page in p["pages"]:
            page["text"] = page["text"].replace("02/01/2027", written)
        return p
    monkeypatch.setattr(pipeline.docs, "parse", other_date)
    e = mail("b", "Larkfield", files=[APPLICATION])
    run_all()
    assert verdict(e) == ("held" if held else "clear")


def test_adding_a_business_again_by_hand_says_that_it_is_held(world):
    def add(c, name, files):
        c.post("/new", data={"broker_name": "Rae", "broker_email": "rae@harborpine.com"}, files=[("files", f) for f in files])
        m = must("select id, verdict from emails order by id desc limit 1")
        return m["verdict"], m["id"], c.get("/work").text
    maya = signed_in("Maya")
    now, _, page = add(maya, "first", [APPLICATION])
    first = must("select * from submissions")  # opened at once: no agent is needed to check a colleague's files
    assert now == "clear" and "The agents read it next" in page and 'href="/held/' not in page
    now, i, page = add(maya, "again", [APPLICATION, LOSS_RUNS])
    assert now == "held" and f"already here as {first['ref']}" in page and f'href="/held/{i}">Open it' in page and "agents read it" not in page
    assert "already here as" not in maya.get("/work").text  # said once
    now, i, page = add(maya, "unsafe", [("run.exe", b"MZ\x90")])
    assert now == "held" and "held for a check" in page and f"/held/{i}" in page
    run_all()
    assert only_one() and must("select stage from submissions")["stage"] == "done"


def test_loading_a_sample_again_says_that_it_is_held(world):
    sam = signed_in("Sam")

    def load_again(*keys):
        sam.post("/admin/samples", data={"keys": list(keys)})
        page = sam.get("/admin").text
        run_all()
        return page
    page = load_again("01-clean-manufacturer")
    assert "1 sample added" in page and "The agents work through them" in page and "Open Held email" not in page
    page = load_again("01-clean-manufacturer")
    assert f"already here as {must('select ref from submissions')['ref']}" in page and "Open Held email" in page and "agents work through" not in page
    page = load_again("01-clean-manufacturer", "04-excluded-operations")
    assert "1 of them will be held" in page and "the rest" in page
    assert "will be held as repeats" in load_again("01-clean-manufacturer", "04-excluded-operations")
    assert must("select count(*) n from submissions")["n"] == 2 and must("select count(*) n from emails where verdict='held'")["n"] == 4


@pytest.mark.parametrize("who,status", [("Tom", "underwriter"), ("Victor", "referred")])
def test_whoever_decides_is_told_that_another_email_is_held(world, who, status):
    mail("a", "New submission", files=[APPLICATION])
    run_all()
    first = must("select * from submissions")
    q("update submissions set status=%s, owner_id=%s", [status, person("Tom")["id"]])
    told = "The broker sent another email about this business"
    boss, page = signed_in(who), f"/s/{first['ref']}"
    assert told not in boss.get(page).text
    e = mail("b", "More files", files=[LOSS_RUNS, ("image001.png", PICTURE)])
    mail("other", "New submission", files=[APPLICATION], sender="jo@caldwellrisk.com")
    run_all()
    text = boss.get(page).text
    assert held_ref(e) == first["ref"] and text.count(told) == 1 and "with loss_runs.pdf." in text and "image001.png" not in text and "choose Return" in text
    assert told not in signed_in("Maya").get(page).text and told not in signed_in("Sam").get(page).text  # they have Held email
    actions.decide(person(who), first["ref"], "return", "Please add the loss runs that came in")
    actions.add_files(person("Maya"), first["ref"], [LOSS_RUNS], "From the second email")
    actions.reject(person("Maya"), e, "The loss runs are in the file now")
    run_all()
    q("update submissions set status=%s where id=%s", [status, first["id"]])
    assert told not in boss.get(page).text and "loss_runs.pdf" in boss.get(page).text
