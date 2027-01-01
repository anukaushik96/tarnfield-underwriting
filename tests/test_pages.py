"""Nothing is lost or hidden because there is a lot of it: collecting a long backlog of mail, and turning the pages of long lists."""
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from conftest import person
from psycopg.types.json import Jsonb

from app import actions, inbox, pipeline
from app.db import audit, must, one, q, set_setting, setting
from test_app import signed_in as login

OK = {"spf": "pass", "dkim": "pass", "dmarc": "pass"}


@pytest.fixture
def service(world, monkeypatch):
    """A stand-in for the email service, with its real way of listing: newest first, at most 100 at once, "after" for the next page."""
    s = SimpleNamespace(ids=[], lists=0, reads=[], clock=0.0, read_takes=0.0, list_takes=0.0, busy=0, slept=[], break_page=None, bad=set(), new_while_listing=None)

    def answer(request):
        path, ask = request.url.path, request.url.params
        if s.busy:
            s.busy -= 1
            return httpx.Response(429, json={"message": "Too many requests"}, headers={"retry-after": "1"})
        if path.endswith("/receiving"):
            s.lists += 1
            s.clock += s.list_takes
            if s.break_page and "after" in ask:
                return httpx.Response(500, json={})
            newest = s.ids[::-1]
            at = newest.index(ask["after"]) + 1 if "after" in ask else 0
            size = int(ask["limit"])
            assert size <= 100
            if s.new_while_listing:
                s.ids.append(s.new_while_listing)
                s.new_while_listing = None
            return httpx.Response(200, json={"object": "list", "has_more": at + size < len(newest), "data": [{"id": i, "from": "Rae <rae@harborpine.com>", "subject": i} for i in newest[at:at + size]]})
        i = path.rsplit("/", 1)[-1]
        s.reads.append(i)
        s.clock += s.read_takes
        if i in s.bad:
            return httpx.Response(500, json={})
        return httpx.Response(200, json={"from": "Rae <rae@harborpine.com>", "subject": i, "text": "Hello", "authentication": OK, "attachments": []})
    real = httpx.Client
    monkeypatch.setenv("RESEND_API_KEY", "test")
    monkeypatch.setattr(inbox, "httpx", SimpleNamespace(Client=lambda **kw: real(transport=httpx.MockTransport(answer)), HTTPError=httpx.HTTPError, post=httpx.post))
    monkeypatch.setattr(inbox, "time", SimpleNamespace(monotonic=lambda: s.clock, sleep=s.slept.append))
    q("delete from settings where key in ('inbox_upto','inbox_failing','inbox_checked','inbox_sync')")
    yield s
    q("delete from settings where key in ('inbox_upto','inbox_failing','inbox_checked','inbox_sync')")


def names(n, start=1):
    return [f"m{i:04}" for i in range(start, start + n)]


def stored():
    return [e["subject"] for e in q("select subject from emails where source='email' order by id")]


# --- collecting mail ---------------------------------------------------------------------------------------------------

def test_every_waiting_email_is_collected_once_and_oldest_first(service):
    service.ids = names(260)
    assert inbox.sync() == 260 and stored() == names(260)
    assert setting("inbox_checked") == {"ok": True, "new": 260}
    service.lists, service.reads = 0, []
    assert inbox.sync() == 0 and (service.lists, service.reads) == (1, [])  # nothing new costs one question, however much came before
    service.ids += names(3, 261)
    assert inbox.sync() == 3 and service.lists == 2 and stored() == names(263)


def test_a_backlog_too_long_for_one_request_goes_on_in_the_next(service):
    service.ids, service.read_takes = names(150), 1.0
    assert 40 <= inbox.sync() <= 46
    first = len(stored())
    checked = setting("inbox_checked")
    assert checked["ok"] and checked["why"] == f"Collecting mail. {150 - first} still to come."
    service.ids += names(30, 151)  # more arrives meanwhile
    for _ in range(5):
        began = service.clock
        inbox.sync()
        assert service.clock - began <= inbox.SYNC_SECONDS + 1
    assert stored() == names(180) and len(service.reads) == 180 and "why" not in setting("inbox_checked")


def test_mail_missed_before_this_fix_is_found(service):
    service.ids = names(60)
    for i in names(25, 36):  # the newest 25 were read, the 35 before them never were
        inbox.store(provider_id=f"resend:{i}", source="email", from_addr="rae@harborpine.com", subject=i, files=[])
    assert inbox.sync() == 35 and sorted(stored()) == names(60)


def test_mail_that_the_webhook_brought_first_hides_nothing_older(service):
    service.ids = names(130)
    inbox.sync()
    service.ids += names(130, 131)
    inbox.fetch("m0260")
    assert inbox.sync() == 129 and sorted(stored()) == names(260)


def test_mail_that_arrives_while_the_list_is_read(service):
    service.ids, service.new_while_listing = names(150), "m0151"
    assert inbox.sync() == 150 and inbox.sync() == 1 and stored() == names(151)


def test_mail_listed_a_moment_late_is_still_found(service):
    service.ids = names(130)
    inbox.sync()
    service.ids.insert(128, "late")  # it came in before the newest two, but the list shows it only now
    assert inbox.sync() == 1 and inbox.sync() == 0
    assert setting("inbox_upto") == "m0130"


def test_nobody_gives_up_on_an_email_while_the_list_is_cut_short(service):
    service.ids, service.bad = names(3), {"m0001"}
    inbox.sync()
    set_setting("inbox_failing", {"m0001": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()})
    service.ids, service.break_page = names(150), True
    inbox.sync()
    assert "m0001" not in stored()  # its sender and subject are on a page that could not be read
    service.break_page = None
    inbox.sync()
    assert must("select from_addr from emails where provider_id='resend:m0001'")["from_addr"] == "rae@harborpine.com"


def test_a_page_that_cannot_be_read_leaves_nothing_behind(service):
    service.ids, service.break_page = names(150), True
    assert inbox.sync() == 100 and setting("inbox_upto") is None
    assert setting("inbox_checked")["why"] == "Collecting mail. There is more to come."
    service.break_page = None
    assert inbox.sync() == 50 and sorted(stored()) == names(150) and setting("inbox_upto") == "m0150"


def test_a_busy_service_makes_no_email_count_as_failed(service):
    service.ids, service.busy = names(5), 2
    assert inbox.sync() == 5 and service.slept == [1, 1]
    service.ids += names(5, 6)
    real = inbox.fetch

    def fetch(i, *a):
        if i == "m0008":
            service.busy = 4
        return real(i, *a)
    inbox.fetch = fetch
    try:
        assert inbox.sync() == 2
    finally:
        inbox.fetch = real
    assert not setting("inbox_failing") and "busy" in setting("inbox_checked")["why"] and "3 still to come" in setting("inbox_checked")["why"]
    assert inbox.sync() == 3 and stored() == names(10)


def test_a_failing_email_is_kept_in_sight_until_it_is_settled(service):
    service.ids, service.bad = names(3), {"m0002"}
    assert inbox.sync() == 2 and setting("inbox_upto") == "m0001"
    service.ids += names(140, 4)
    assert inbox.sync() == 140
    set_setting("inbox_failing", {"m0002": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()})
    assert inbox.sync() == 1  # a person gets what the list says about it, although 140 came after it
    m = must("select * from emails where provider_id='resend:m0002'")
    assert m["from_addr"] == "rae@harborpine.com" and m["subject"] == "m0002" and "could not be read" in str(m["signals"])
    assert setting("inbox_upto") == "m0143"


def test_clearing_the_demo_brings_no_old_mail_back(service):
    service.ids = names(130)
    inbox.sync()
    actions.reset_demo(one("select * from users where role='super'"))
    assert inbox.sync() == 0
    q("delete from settings where key='inbox_upto'")  # even if the place was lost
    assert inbox.sync() == 0 and must("select count(*) n from emails")["n"] == 130
    service.ids += names(1, 131)
    assert inbox.sync() == 1


def test_only_one_page_collects_mail_at_a_time(service, monkeypatch):
    seen = []

    def sync():
        seen.append(1)
        pipeline._sync_if_due()  # another open page asks while this one is busy
        return 0
    monkeypatch.setattr(inbox, "sync", sync)
    pipeline._sync_if_due()
    pipeline._sync_if_due()
    assert len(seen) == 1
    q("update settings set updated_at=now() - interval '16 seconds' where key='inbox_sync'")
    pipeline._sync_if_due()
    assert len(seen) == 2


# --- turning pages -----------------------------------------------------------------------------------------------------

def fill(n, status="assistant", **more):
    """n small submissions, all with the same dates, so that only the order without ties keeps the pages apart."""
    for i in range(n):
        e = must("insert into emails(provider_id,source,from_addr,subject,verdict) values (gen_random_uuid()::text,'upload','a@b.com','x','clear') returning id")["id"]
        s = {"email_id": e, "broker_email": "a@b.com", "broker_name": "Ann", "insured": f"Firm {i:03}", "status": status, "stage": "done", "guide_version": must("select max(version) v from guide_versions")["v"], "received_at": "2026-12-30T10:00:00Z"} | more
        s["ref"] = f"TCF-{90000 + e}"
        q(f"insert into submissions({','.join(s)}) values ({','.join(['%s'] * len(s))})", list(s.values()))


def turn(client, url, want):
    """Follow Next to the end. -> what each page shows"""
    pages = []
    while url:
        t = client.get(url).text
        pages.append(re.findall(want, t))
        m = re.search(r'<a class="button" href="([^"]+)">Next</a>', t)
        url = url.split("?")[0] + m[1].replace("&amp;", "&").split("#")[0] if m else None
    return pages


def test_short_lists_look_as_before(world):
    fill(25)
    assert 'class="pages"' not in login("Maya").get("/work").text


def test_work_list_pages_hold_every_submission_once(world):
    fill(60)
    fill(12, "quoted")
    maya = login("Maya")
    t = maya.get("/work").text
    assert '<h2>Ready for you <span class="n">60</span>' in t and '<h2>Passed on or closed <span class="n">12</span>' in t
    assert "1 to 25 of 60" in t and "1 to 10 of 12" in t
    pages = [re.findall(r"TCF-\d+(?=</small>)", maya.get(f"/work?ready={n}").text.split('id="done"')[0]) for n in (1, 2, 3)]
    assert [len(p) for p in pages] == [25, 25, 10] and len({r for p in pages for r in p}) == 60
    t = maya.get("/work?ready=2&done=2").text  # each list turns on its own
    assert "26 to 50 of 60" in t and "11 to 12 of 12" in t and "?ready=3&amp;done=2#ready" in t.replace("done=2&amp;ready=3", "ready=3&amp;done=2")
    for odd in ("0", "-1", "999", "x", "²", "9" * 5000, ""):
        assert maya.get("/work", params={"ready": odd}).status_code == 200
    assert "51 to 60 of 60" in maya.get("/work?ready=999").text  # that page is gone, so the last one shows


def test_most_urgent_first_goes_on_across_pages(world):
    fill(30)
    fill(1, effective="2026-12-31", insured="Urgent one")
    maya = login("Maya")
    assert "Urgent one" in maya.get("/work").text and "Urgent one" not in maya.get("/work?ready=2").text


def test_every_role_can_turn_the_work_list(world):
    tom = person("Tom")
    fill(30, "underwriter", owner_id=tom["id"])
    fill(30, "referred")
    for who, key, n in (("Tom", "ready", 30), ("Victor", "ready", 30), ("Victor", "waiting", 30), ("Sam", "all", 60)):
        assert sum(map(len, [re.findall(r"<small>TCF-\d+", login(who).get(f"/work?{key}={p}").text.split(f'id="{key}"')[1].split("</section>")[0]) for p in range(1, -(-n // 25) + 1)])) == n


def test_records_keep_the_search_across_pages(world):
    fill(60)
    fill(30, "quoted")
    fill(3, "quoted", insured="Other & Sons")
    victor = login("Victor")
    pages = turn(victor, "/records?find=Firm&status=quoted", r'<a href="/s/(TCF-\d+)">Firm')
    assert [len(p) for p in pages] == [25, 5] and len({r for p in pages for r in p}) == 30
    assert "Nothing matches" in victor.get("/records?find=zzz&page=4").text
    assert "1 to 25 of 93" in victor.get("/records").text
    for i in range(120):
        audit("System", f"Test {i}")
    n = must("select count(*) n from audit_events")["n"]
    t = login("Victor").get("/records?events=2&find=Firm").text
    assert "51 to 100 of " in t and n > 120 and "find=Firm" in t


def test_held_email_pages_and_counts(world):
    maya = person("Maya")
    for i in range(30):
        q("insert into emails(provider_id,source,from_addr,subject,verdict,score) values (%s,'email','a@b.com',%s,'held',60)", [f"h{i}", f"Held {i}"])
        q("insert into emails(provider_id,source,from_addr,subject,verdict,reviewed_reason) values (%s,'email','a@b.com',%s,'rejected',%s)", [f"a{i}", f"Auto {i}", inbox.AUTOMATIC])
    for i in range(20):
        q("insert into emails(provider_id,source,from_addr,subject,verdict,reviewed_by,reviewed_at) values (%s,'email','a@b.com',%s,'rejected',%s,now())", [f"d{i}", f"Dealt {i}", maya["id"]])
    c = login("Maya")
    t = c.get("/held").text
    assert '<b class="count">30</b>' in t and "1 to 25 of 30" in t and "1 to 15 of 20" in t and "30 automatic replies set aside" in t
    assert '<details class="fold" id="automatic">' in t
    for key, word, size, n in (("held", "Held", 25, 30), ("done", "Dealt", 15, 20), ("automatic", "Auto", 25, 30)):
        seen = [x for p in (1, 2) for x in re.findall(rf">({word} \d+)<|<td>({word} \d+)</td>", c.get(f"/held?{key}={p}").text)]
        assert len(seen) == n and len(set(seen)) == n, key
    assert '<details class="fold" id="automatic" open>' in c.get("/held?automatic=2").text


def test_businesses_insights_and_policy_system_have_pages(world):
    before = must("select count(*) n from businesses")["n"]
    q("insert into businesses(tax_id,name) select lpad(n::text,9,'7'), 'Paged firm '||n from generate_series(1,30) n")
    for i in range(30):
        q("insert into policy_system_full.submissions(external_ref,insured,status,details) values (%s,'Firm','open',%s)", [f"P-{i}", Jsonb({"total_insured_value": 5})])
    try:
        sam = login("Sam")
        assert f"1 to 25 of {before + 30}" in sam.get("/businesses").text
        pages = turn(sam, "/businesses?find=paged", r"<b>(Paged firm \d+)</b>")
        assert [len(p) for p in pages] == [25, 5] and len({r for p in pages for r in p}) == 30
        pages = turn(sam, "/policy-system", r"<td>(P-\d+)</td>")
        assert [len(p) for p in pages] == [25, 5] and len({r for p in pages for r in p}) == 30
        assert sam.get("/insights?page=2").status_code == 200
    finally:
        q("delete from businesses where name ~ '^Paged firm'")
