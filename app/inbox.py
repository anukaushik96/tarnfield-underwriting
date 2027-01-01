"""The real inbox (Resend), uploads and samples. Everything arrives here first and is checked before it goes further."""
import json
import os
import pathlib
import re
from email.utils import parseaddr
from typing import Any

import httpx
from psycopg.types.json import Jsonb

from . import documents as docs
from . import phishing
from .db import audit, must, one, q, set_setting, setting, tx

API = "https://api.resend.com"
SAMPLES = pathlib.Path(__file__).resolve().parent.parent / "samples"


def key() -> str | None:
    return os.environ.get("RESEND_API_KEY")


def address() -> str:
    return setting("inbox_address") or os.environ.get("INBOX_ADDRESS", "")


def _get(c: httpx.Client, path: str, **kw) -> Any:
    r = c.get(API + path, headers={"Authorization": f"Bearer {key()}"}, **kw)
    if r.status_code in (401, 403):
        raise RuntimeError("Resend refused the key. Reading mail needs a key with Full access, not Sending access.")
    if r.is_error:
        try:
            why = str(r.json().get("message", ""))
        except ValueError:
            why = ""
        raise RuntimeError(f"Resend answered {r.status_code}. {why}"[:200])
    return r.json()


def sync() -> int:
    """Fetch new mail. Safe to call at any time: each message is stored once."""
    if not key():
        return 0
    new = 0
    with httpx.Client(timeout=25) as c:
        listed = _get(c, "/emails/receiving", params={"limit": 25}).get("data") or []
        have = {r["provider_id"] for r in q("select provider_id from emails where provider_id = any(%s)", [[f"resend:{m['id']}" for m in listed]])}
        for m in reversed(listed):
            if f"resend:{m['id']}" not in have and fetch(m["id"], c):
                new += 1
    set_setting("inbox_checked", {"ok": True, "new": new})
    return new


def fetch(email_id: str, c: httpx.Client | None = None) -> bool:
    if c is None:
        with httpx.Client(timeout=25) as c2:
            return fetch(email_id, c2)
    m = _get(c, f"/emails/receiving/{email_id}")
    files = []
    for a in m.get("attachments") or []:
        name = a.get("filename") or "attachment"
        if (a.get("size") or 0) > docs.MAX_FILE_BYTES or len(files) >= 12:
            files.append((name, b""))
            continue
        link = _get(c, f"/emails/receiving/{email_id}/attachments/{a['id']}")
        r = c.get(link["download_url"])  # a signed link: our key is not sent with it
        r.raise_for_status()
        files.append((name, r.content))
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
                 body=m.get("text") or "", html=m.get("html") or "", message_id=m.get("message_id") or "", auth=auth, files=files, received_at=m.get("created_at"), auto_reply=is_auto_reply(headers, addr, m.get("subject") or "", files)) is not None


def _auth_from_header(h: str) -> dict:
    return {k: v[1].lower() for k in ("spf", "dkim", "dmarc") if (v := re.search(rf"\b{k}=(\w+)", h, re.I))}


def store(*, provider_id: str, source: str, from_addr: str, files: list[tuple[str, bytes]], from_name="", to_addr="", reply_to="", subject="", body="", html="", message_id="", auth: dict | None = None, received_at=None, sample_key=None, actor: Any = "System", auto_reply=False) -> int | None:
    """Save the message and run the coded checks. Returns nothing if it was already stored."""
    def clean(s):
        return (s or "").replace("\x00", "")
    mail: dict[str, Any] = {"source": source, "from_name": clean(from_name), "from_addr": clean(from_addr).lower(), "reply_to": clean(reply_to), "subject": clean(subject)[:500], "body": clean(body)[:200_000], "html": clean(html)[:400_000], "auth": auth or {},
                            "files": [{"filename": re.sub(r"[\\/\x00-\x1f]", "_", n)[:180], "content": b, "mime": docs.sniff(b, n)} for n, b in files]}
    thread = find_thread(mail)
    signals = phishing.check_email(mail, q("select name,domain from brokers"), thread["broker_email"] if thread else None)
    for f in mail["files"]:
        if not f["content"]:
            signals.append({"level": "high", "id": "file-size", "title": "Attachment too large to check", "detail": f"{f['filename']} is over {docs.MAX_FILE_BYTES // 1024 // 1024} MB or beyond the first 12 files."})
    with tx() as c:
        row = one("""insert into emails(provider_id,source,sample_key,from_name,from_addr,to_addr,reply_to,subject,body,html,message_id,auth,received_at,score,critical,signals,verdict,reviewed_reason)
            values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,coalesce(%s::timestamptz,now()),%s,%s,%s,%s,%s) on conflict (provider_id) do nothing returning id""",
                  [provider_id, source, sample_key, mail["from_name"], mail["from_addr"], clean(to_addr), mail["reply_to"], mail["subject"], mail["body"], mail["html"], clean(message_id), Jsonb(mail["auth"]), received_at,
                   phishing.score(signals), any(s["level"] == "critical" for s in signals), Jsonb(signals),
                   *(("rejected", "Automatic reply, such as an out-of-office note or a bounce. Kept, but not processed.") if auto_reply else ("pending", None))], c)
        if not row:
            return None
        for f in mail["files"]:
            q("insert into documents(email_id,filename,mime,size,sha256,content) values (%s,%s,%s,%s,%s,%s)", [row["id"], f["filename"], f["mime"], len(f["content"]), docs.sha256(f["content"]), f["content"]], c)
        audit(actor, "Automatic reply set aside" if auto_reply else "Email received" if source == "email" else "Submission added by hand" if source == "upload" else "Sample added", email=row["id"], detail={"from": mail["from_addr"], "subject": mail["subject"], "attachments": len(files)}, c=c)
        return row["id"]


REF = re.compile(r"\bTCF-\d{4,}\b", re.I)


def find_thread(mail: dict) -> dict | None:
    """The submission a message is about. A reference in the subject always counts, so one used by a stranger is noticed and held.
    In the message itself it counts only if it is the only one and the same broker wrote it: people mention other files too."""
    in_subject = REF.search(mail["subject"] or "")
    if in_subject:
        return one("select * from submissions where ref=%s", [in_subject[0].upper()])
    if mail["source"] == "upload":  # a colleague starting a new submission may mention another one in the note
        return None
    refs = {x.upper() for x in REF.findall(mail["body"] or phishing.html_to_text(mail["html"] or ""))}
    found = one("select * from submissions where ref=%s", [refs.pop()]) if len(refs) == 1 else None
    return found if found and phishing.same_sender(found["broker_email"], mail["from_addr"]) else None


MACHINE = re.compile(r"(mailer-daemon|postmaster|no-?reply|do-?not-?reply)@", re.I)  # nobody reads these, so no receipt goes there
BOUNCE = re.compile(r"(mailer-daemon|postmaster)@", re.I)


def is_auto_reply(headers: dict, from_addr: str, subject: str, files: list) -> bool:
    """An out-of-office note or a bounce. Without this, a broker's auto-reply to our receipt would count as their answer."""
    if files:
        return False
    how = str(headers.get("auto-submitted", "")).lower()
    if how.startswith("auto-replied") or any(h in headers for h in ("x-autoreply", "x-autorespond")) or BOUNCE.match(from_addr):
        return True
    # Outlook marks an out-of-office note "auto-generated", but so does a broker's system sending us new business. The subject tells them apart.
    return how.startswith("auto-") and bool(REF.search(subject) or re.match(r"\s*(automatic reply|auto(matic)?[- ]?(reply|response)|out of (the )?office)\b", subject, re.I))


def send_receipt(sid: int):
    """Tell the broker their reference, once. Fixed words: nothing from the email, the file or an agent goes into it."""
    s = must("select s.id, s.ref, s.broker_email, e.source, e.message_id from submissions s join emails e on e.id=s.email_id where s.id=%s", [sid])
    if s["source"] == "upload" or MACHINE.match(s["broker_email"]):
        return
    subject = f"[{s['ref']}] We have received your submission"
    body = f"""Hello,

We have received your submission. Your reference is {s['ref']}.

Please include {s['ref']} in any email about it, even if you start a new one, so that it reaches the right file.

This is an automatic message. It is not a quote or a decision.

Submissions team, Tarnfield Commercial Insurance"""
    receipt = {"subject": subject, "body": body, "sent": False, "note": "Being sent."}
    if not one("update submissions set receipt=%s where id=%s and receipt is null returning id", [Jsonb(receipt), sid]):
        return
    receipt |= send(s["broker_email"], subject, body, s["message_id"], automatic=True)
    q("update submissions set receipt=%s where id=%s", [Jsonb(receipt), sid])
    audit("System", "Reference sent to the broker" if receipt["sent"] else "Reference receipt recorded, not emailed", submission=sid, detail={"to": s["broker_email"], "delivery": receipt["note"]})


def load(email_id: int) -> dict:
    m = must("select * from emails where id=%s", [email_id])
    m["files"] = [{**f, "content": bytes(f["content"])} for f in q("select * from documents where email_id=%s order by id", [email_id])]
    return m


def samples() -> list[dict]:
    return json.loads((SAMPLES / "index.json").read_text())


def load_samples(keys: list[str], actor) -> int:
    n = 0
    for s in samples():
        if s["key"] not in keys:
            continue
        files = [(f, (SAMPLES / s["key"] / f).read_bytes()) for f in s["files"]]
        count = must("select count(*) n from emails where sample_key=%s", [s["key"]])["n"]
        n += store(provider_id=f"sample:{s['key']}:{count + 1}", source="sample", sample_key=s["key"], from_name=s["from_name"], from_addr=s["from_addr"], reply_to=s["reply_to"], subject=s["subject"],
                   body=s["body"], html=s["html"], auth=s["auth"], files=files, to_addr=address(), actor=actor) is not None
    return n


def send(to: str, subject: str, body: str, reply_to_message: str = "", automatic=False) -> dict:
    """Send a message to a broker. Reports plainly when nothing really left the building."""
    if to.endswith(".example"):
        return {"sent": False, "note": "Recorded only. This is a sample broker with a made-up address."}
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
        r = httpx.post(f"{API}/emails", headers={"Authorization": f"Bearer {key()}"}, json=msg, timeout=20)
    except httpx.HTTPError as e:
        return {"sent": False, "note": f"Not sent: the email service did not answer ({type(e).__name__})."}
    if r.is_success:
        return {"sent": True, "id": r.json().get("id"), "note": f"Emailed to {to}."}
    try:
        why = r.json().get("message", "")
    except ValueError:
        why = ""
    return {"sent": False, "note": f"Not sent. The email service said: {why or r.status_code}"}
