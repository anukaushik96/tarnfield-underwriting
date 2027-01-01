"""The real inbox (Resend), uploads and samples. Everything arrives here first and is checked before it goes further."""
import hashlib
import json
import os
import pathlib
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Any

import httpx
from psycopg.types.json import Jsonb

from . import documents as docs
from . import phishing, replies
from .db import audit, must, one, q, set_setting, setting, tx

API = "https://api.resend.com"
SAMPLES = pathlib.Path(__file__).resolve().parent.parent / "samples"


GIVE_UP = timedelta(minutes=30)  # how long one email may fail before a person gets what there is of it
SYNC_SECONDS = 45  # leaves room in one request for the piece of work that follows
LIST_SECONDS = 20  # of those, for finding out what is waiting
PER_PAGE = 100  # the most the email service lists at once


class KeyRefused(RuntimeError):
    """No email can be read until this is fixed, so there is no point in trying the next one."""


class Busy(RuntimeError):
    """We asked too often. That says nothing about one email, so none of them counts as failed."""


def is_preview() -> bool:
    return os.environ.get("VERCEL_ENV") == "preview"


def key() -> str | None:
    return os.environ.get("RESEND_API_KEY")


def address() -> str:
    return setting("inbox_address") or os.environ.get("INBOX_ADDRESS", "")


def _get(c: httpx.Client, path: str, **kw) -> Any:
    for wait in (1, 2, 4, None):  # seconds, unless the service says how long
        r = c.get(API + path, headers={"Authorization": f"Bearer {key()}"}, **kw)
        if r.status_code != 429 or wait is None:
            break
        asked = r.headers.get("retry-after", "")
        time.sleep(min(int(asked), 5) if asked.isdecimal() else wait)
    if r.status_code == 429:
        raise Busy("Resend is busy. The rest of the mail is collected in a moment.")
    if r.status_code in (401, 403):
        raise KeyRefused("Resend refused the key. Reading mail needs a key with Full access, not Sending access.")
    if r.is_error:
        try:
            why = str(r.json().get("message", ""))
        except ValueError:
            why = ""
        raise RuntimeError(f"Resend answered {r.status_code}. {why}"[:200])
    return r.json()


def _waiting(c: httpx.Client, stop: float) -> tuple[dict[str, dict], bool]:
    """What the email service has for us, oldest first, back to the last email that needs nothing more ("inbox_upto").
    It lists the newest first, a page at a time. The page with that last email is looked at to its end: one that came in at almost
    the same moment can show up below it a little later. -> (emails by id, whether we got all the way back)"""
    upto, found, after, whole = setting("inbox_upto"), {}, None, False
    while not whole:
        try:
            got = _get(c, "/emails/receiving", params={"limit": PER_PAGE} | ({"after": after} if after else {}))
        except KeyRefused:
            raise
        except Exception:
            if not found:
                raise
            break  # start with the ones we know of
        page = [m for m in got.get("data") or [] if m["id"] not in found]
        found |= {m["id"]: m for m in page}
        whole = upto in found or not got.get("has_more")
        if not page or time.monotonic() > stop:
            break
        after = page[-1]["id"]
    return dict(reversed(found.items())), whole


def sync() -> int:
    """Fetch new mail. Safe to call at any time: each message is stored once.
    All of it, however much came in while nobody was signed in. What does not fit in the time of one request is fetched by the next one, oldest first.
    An email that cannot be read never holds up the others. It is tried again, and after a while a person gets what there is."""
    if not key():
        return 0
    new, now, start = 0, datetime.now(timezone.utc), time.monotonic()
    busy, stop = "", start + SYNC_SECONDS
    failing: dict[str, str] = setting("inbox_failing") or {}  # email id -> when it first failed
    before = dict(failing)
    with httpx.Client(timeout=25) as c:
        found, whole = _waiting(c, start + LIST_SECONDS)
        ids = [i for i in found if i not in failing] + list(failing)  # the ones that failed go last, also when they are no longer listed
        have = {r["provider_id"] for r in q("select provider_id from emails where provider_id = any(%s)", [[f"resend:{i}" for i in ids]])}
        for i in ids:
            if f"resend:{i}" in have:
                failing.pop(i, None)
                continue
            if time.monotonic() > stop:
                break
            give_up = (i in found or whole) and i in failing and now - datetime.fromisoformat(failing[i]) > GIVE_UP
            try:
                new += fetch(i, c, found.get(i, {}) if give_up else None)
                failing.pop(i, None)
                have.add(f"resend:{i}")
            except KeyRefused:
                raise
            except Busy as e:
                busy = str(e)
                break
            except Exception as e:
                if i not in failing:
                    audit("System", "Email could not be read yet", detail={"why": f"{type(e).__name__}: {e}"[:200], "email": i})
                failing.setdefault(i, now.isoformat())
    if failing != before:
        set_setting("inbox_failing", failing)
    if whole:  # only then is there nothing older that we have not seen
        done = next((n for n, i in enumerate(found) if f"resend:{i}" not in have), len(found))
        if done:
            set_setting("inbox_upto", list(found)[done - 1])
    left = sum(f"resend:{i}" not in have and i not in failing for i in found)
    why = f"{len(failing)} email{' ' if len(failing) == 1 else 's '}could not be read yet. Trying again. Other mail is not affected." if failing else busy
    more = f"Collecting mail. {left} still to come." if left and whole else "Collecting mail. There is more to come." if not whole else ""
    set_setting("inbox_checked", {"ok": not why, "new": new} | ({"why": " ".join(x for x in (why, more) if x)} if why or more else {}))
    return new


def fetch(email_id: str, c: httpx.Client | None = None, last_try: dict | None = None) -> bool:
    """last_try: what the list says about an email that kept failing. It is then stored without the parts that cannot be read, and held."""
    if c is None:
        with httpx.Client(timeout=25) as c2:
            return fetch(email_id, c2)
    unread = False
    try:
        m = _get(c, f"/emails/receiving/{email_id}")
    except (KeyRefused, Busy):
        raise
    except Exception:
        if last_try is None:
            raise
        m, unread = last_try, True
    files = []
    for a in m.get("attachments") or []:
        name = a.get("filename") or "attachment"
        if (a.get("size") or 0) > docs.MAX_FILE_BYTES or len(files) >= 12:
            files.append((name, b""))
            continue
        try:
            link = _get(c, f"/emails/receiving/{email_id}/attachments/{a['id']}")
            r = c.get(link["download_url"])  # a signed link: our key is not sent with it
            r.raise_for_status()
            files.append((name, r.content))
        except (KeyRefused, Busy):
            raise
        except Exception:
            if last_try is None:
                raise
            files.append((name, b""))
    name, addr = parseaddr(m.get("from") or "")
    headers = m.get("headers") or {}
    if isinstance(headers, list):
        headers = {h.get("name", ""): h.get("value", "") for h in headers}
    headers = {k.lower(): v for k, v in headers.items()}
    auth = m.get("authentication") or _auth_from_header(str(headers.get("authentication-results", "")))
    reply = m.get("reply_to")
    if isinstance(reply, list):
        reply = reply[0] if reply else ""
    to = m.get("to") or ""
    return store(provider_id=f"resend:{email_id}", source="email", from_name=name or parseaddr(str(headers.get("from", "")))[0], from_addr=addr,
                 to_addr=", ".join(to) if isinstance(to, list) else to, reply_to=parseaddr(reply or "")[1], subject=m.get("subject") or "",
                 body=m.get("text") or "", html=m.get("html") or "", message_id=m.get("message_id") or "", auth=auth, files=files, received_at=m.get("created_at"), unread=unread, auto_reply=is_auto_reply(headers, addr, m.get("subject") or "", files)) is not None


def _auth_from_header(h: str) -> dict:
    return {k: v[1].lower() for k in ("spf", "dkim", "dmarc") if (v := re.search(rf"\b{k}=(\w+)", h, re.I))}


def store(*, provider_id: str, source: str, from_addr: str, files: list[tuple[str, bytes]], from_name="", to_addr="", reply_to="", subject="", body="", html="", message_id="", auth: dict | None = None, received_at=None, sample_key=None, actor: Any = "System", unread=False, auto_reply=False) -> int | None:
    """Save the message and run the coded checks. Returns nothing if it was already stored."""
    def clean(s):
        return (s or "").replace("\x00", "")
    mail: dict[str, Any] = {"source": source, "from_name": clean(from_name), "from_addr": clean(from_addr).lower(), "reply_to": clean(reply_to), "subject": clean(subject)[:500], "body": clean(body)[:200_000], "html": clean(html)[:400_000], "auth": auth or {},
                            "files": [{"filename": re.sub(r"[\\/\x00-\x1f]", "_", n)[:180], "content": b, "mime": docs.sniff(b, n)} for n, b in files]}
    about = named(mail)
    stranger = about[0]["broker_email"] if about and not any(phishing.same_sender(s["broker_email"], mail["from_addr"]) for s in about) else None
    signals = phishing.check_email(mail, q("select name,domain from brokers"), stranger)
    for f in mail["files"]:
        if not f["content"]:
            signals.append({"level": "high", "id": "file-size", "title": "Attachment could not be checked", "detail": f"{f['filename']} could not be downloaded, is over {docs.MAX_FILE_BYTES // 1024 // 1024} MB, or is beyond the first 12 files. Ask the sender to send it again."})
    if unread:
        signals.append({"level": "high", "id": "unread", "title": "The email could not be read", "detail": "The email service listed it but never handed it over. Only the sender and subject are known. Ask the sender to send it again."})
    with tx() as c:
        row = one("""insert into emails(provider_id,source,sample_key,from_name,from_addr,to_addr,reply_to,subject,body,html,message_id,auth,received_at,score,critical,signals,verdict,reviewed_reason)
            values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,coalesce(%s::timestamptz,now()),%s,%s,%s,%s,%s) on conflict (provider_id) do nothing returning id""",
                  [provider_id, source, sample_key, mail["from_name"], mail["from_addr"], clean(to_addr), mail["reply_to"], mail["subject"], mail["body"], mail["html"], clean(message_id), Jsonb(mail["auth"]), received_at,
                   phishing.score(signals), any(s["level"] == "critical" for s in signals), Jsonb(signals),
                   *(("rejected", AUTOMATIC) if auto_reply else ("pending", None))], c)
        if not row:
            return None
        for f in mail["files"]:
            q("insert into documents(email_id,filename,mime,size,sha256,content) values (%s,%s,%s,%s,%s,%s)", [row["id"], f["filename"], f["mime"], len(f["content"]), docs.sha256(f["content"]), f["content"]], c)
        audit(actor, "Automatic reply set aside" if auto_reply else "Email received" if source == "email" else "Submission added by hand" if source == "upload" else "Sample added", email=row["id"], detail={"from": mail["from_addr"], "subject": mail["subject"], "attachments": len(files)}, c=c)
        return row["id"]


_REF = re.compile(r"(?<![A-Za-z0-9])TCF(?:[ \t\xa0]*(?:ref|no|number)\b)?[ \t\xa0\-\u2010-\u2015_#:./]{0,4}(\d{4,})(?!\d)", re.I)


def refs_in(text: str) -> set[str]:
    """References the way people type them: TCF-1014, TCF 1014, tcf1014, TCF #1014."""
    return {f"TCF-{n}" for n in _REF.findall(text or "")}


def named(mail: dict) -> list[dict]:
    """The submissions a message is about. A reference in the subject always counts, so one used by a stranger is noticed and held.
    In the message it counts only if the sender typed it, it is the only one, and the same broker wrote it: people mention other files too,
    and an old reference in the quoted text below a message says nothing about what is new."""
    refs = refs_in(mail["subject"])
    if refs:
        return q("select * from submissions where ref = any(%s) order by id", [list(refs)])
    if mail["source"] == "upload":  # a colleague starting a new submission may mention another one in the note
        return []
    refs = refs_in(replies.typed(mail))
    found = q("select * from submissions where ref = any(%s)", [list(refs)]) if len(refs) == 1 else []
    return [s for s in found if phishing.same_sender(s["broker_email"], mail["from_addr"])]


MACHINE = re.compile(r"(mailer-daemon|postmaster|no-?reply|do-?not-?reply)@", re.I)  # nobody reads these, so no receipt goes there
BOUNCE = re.compile(r"(mailer-daemon|postmaster)@", re.I)


AUTOMATIC = "Automatic reply, such as an out-of-office note or a bounce. Kept, but not processed."


def is_auto_reply(headers: dict, from_addr: str, subject: str, files: list) -> bool:
    """An out-of-office note or a bounce. Without this, a broker's auto-reply to our receipt would count as their answer.
    It is only set aside: a person can still send it through the checks."""
    if BOUNCE.match(from_addr):  # a bounce brings our own message back as an attachment
        return True
    if any(not replies.small_picture(docs.sniff(b, n), b) for n, b in files):
        return False
    how = str(headers.get("auto-submitted", "")).lower()
    if how.startswith("auto-replied") or any(h in headers for h in ("x-autoreply", "x-autorespond")):
        return True
    # Outlook marks an out-of-office note "auto-generated", but so does a broker's system sending us new business or an answer. The subject tells them apart.
    return how.startswith("auto-") and bool(re.match(r"\s*(automatic reply|auto(matic)?[- ]?(reply|response)|out of (the )?office)\b", subject, re.I))


RECEIPTS_PER_HOUR = 10  # to one address. A mail system that answers every receipt must not keep the two of us going for ever


def send_receipt(sid: int):
    """Tell the broker their reference, once. Fixed words: nothing from the email, the file or an agent goes into it.
    Only for an email that brought something to read: a newsletter or a question is not told that we have received a submission."""
    s = must("select ref, broker_email, email_id from submissions where id=%s", [sid])
    m = load(s["email_id"])
    if m["source"] == "upload" or MACHINE.match(s["broker_email"]) or not replies.brings_files(m):
        return
    receipt = {"subject": f"[{s['ref']}] We have received your submission", "body": f"""Hello,

We have received your submission. Your reference is {s['ref']}.

Please include {s['ref']} in any email about it, even if you start a new one, so that it reaches the right file.

This is an automatic message. It is not a quote or a decision.

Submissions team, Tarnfield Commercial Insurance""", "sent": False, "note": "Being sent.", "retry": True, "tries": 1, "at": datetime.now(timezone.utc).isoformat()}
    lately = must("select count(*) n from submissions where broker_email=%s and id<>%s and (receipt->>'sent')::boolean and (receipt->>'at')::timestamptz > now() - interval '1 hour'", [s["broker_email"], sid])["n"]
    if lately >= RECEIPTS_PER_HOUR:
        receipt |= {"retry": False, "note": f"Not sent: this address already got {lately} references in the last hour, which can mean that a mail system answers them by itself."}
    if one("update submissions set receipt=%s where id=%s and receipt is null returning id", [Jsonb(receipt), sid]) and receipt["retry"]:
        deliver_receipt(sid)


def deliver_receipt(sid: int) -> dict:
    """Send the saved receipt. The key keeps the email service from delivering it twice if an earlier try got through after all."""
    s = must("select s.ref, s.broker_email, s.receipt, e.message_id from submissions s join emails e on e.id=s.email_id where s.id=%s", [sid])
    r = s["receipt"]
    result = send(s["broker_email"], r["subject"], r["body"], s["message_id"], automatic=True, once=True)
    r |= {"retry": False} | result
    q("update submissions set receipt=receipt || %s where id=%s", [Jsonb({k: r[k] for k in ("sent", "note", "retry")}), sid])
    audit("System", "Reference sent to the broker" if r["sent"] else "Reference receipt recorded, not emailed", submission=sid, detail={"to": s["broker_email"], "delivery": r["note"]})
    return r


def load(email_id: int) -> dict:
    m = must("select * from emails where id=%s", [email_id])
    m["files"] = [{**f, "content": bytes(f["content"])} for f in q("select * from documents where email_id=%s order by id", [email_id])]
    return m


def samples() -> list[dict]:
    return json.loads((SAMPLES / "index.json").read_text())


def load_samples(keys: list[str], actor) -> list[int]:
    added = []
    for s in samples():
        if s["key"] not in keys:
            continue
        files = [(f, (SAMPLES / s["key"] / f).read_bytes()) for f in s["files"]]
        count = must("select count(*) n from emails where sample_key=%s", [s["key"]])["n"]
        added.append(store(provider_id=f"sample:{s['key']}:{count + 1}", source="sample", sample_key=s["key"], from_name=s["from_name"], from_addr=s["from_addr"], reply_to=s["reply_to"], subject=s["subject"],
                   body=s["body"], html=s["html"], auth=s["auth"], files=files, to_addr=address(), actor=actor))
    return [i for i in added if i]


def send(to: str, subject: str, body: str, reply_to_message: str = "", automatic=False, once=False) -> dict:
    """Send a message to a broker. Reports plainly when nothing really left the building. retry: it may work later.
    once: the email service sends this same message only one time in 24 hours, however often it is asked."""
    if to.endswith(".example"):
        return {"sent": False, "note": "Recorded only. This is a sample broker with a made-up address."}
    if is_preview():  # a preview shares the live data, so it could write to real brokers
        return {"sent": False, "retry": True, "note": "Not sent yet: previews never send email. The live app sends it."}
    if not key():
        return {"sent": False, "note": "Recorded only. No email service is connected."}
    msg: dict[str, Any] = {"from": os.environ.get("MAIL_FROM") or "Tarnfield Submissions <onboarding@resend.dev>", "to": [to], "subject": subject, "text": body}
    if address():
        msg["reply_to"] = address()
    if reply_to_message:
        msg["headers"] = {"In-Reply-To": reply_to_message, "References": reply_to_message}
    if automatic:  # tells other mail systems not to answer it
        msg["headers"] = msg.get("headers", {}) | {"Auto-Submitted": "auto-replied"}
    try:
        r = httpx.post(f"{API}/emails", headers={"Authorization": f"Bearer {key()}"} | ({"Idempotency-Key": hashlib.sha256(json.dumps(msg, sort_keys=True).encode()).hexdigest()} if once else {}), json=msg, timeout=20)
    except httpx.HTTPError as e:
        return {"sent": False, "retry": True, "note": f"Not sent: the email service did not answer ({type(e).__name__})."}
    if r.is_success:
        return {"sent": True, "id": r.json().get("id"), "note": f"Emailed to {to}."}
    try:
        why = r.json().get("message", "")
    except ValueError:
        why = ""
    return {"sent": False, "retry": r.status_code in (409, 429) or r.status_code >= 500, "note": f"Not sent. The email service said: {str(why or r.status_code).rstrip('. ')}."}
