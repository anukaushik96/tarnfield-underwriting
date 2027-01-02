"""Web pages and routes. Pages are plain HTML from templates; the work happens in pipeline.py and actions.py."""
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import time
from base64 import b64decode, b64encode
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode
from uuid import uuid4

from psycopg.types.json import Jsonb
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import actions, agents, history, inbox, logins, phishing, pipeline, policy_system
from . import documents as docs
from .actions import NotAllowed
from .db import audit, must, one, q, setting, set_setting
from .guide import CLASSES, LABELS, SECTIONS, STANCE, money, stance
from .rules import loc_value

HERE = Path(__file__).parent
app = FastAPI(title="Tarnfield submissions", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(policy_system.router)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
Text = Annotated[str, Form()]
SECURE = bool(os.environ.get("VERCEL"))

STATUS = {"preparing": "Agents reading", "assistant": "With assistant", "waiting_broker": "Waiting for broker", "underwriter": "With underwriter", "referred": "With higher authority", "quoted": "Approved to quote", "declined": "Declined", "closed": "Closed, another one kept"}
OUTCOME = {"quote": "Quote", "decline": "Decline", "refer": "Refer", "ask_broker": "Ask the broker", "return": "Return to assistant"}
ROLE = {"assistant": "Underwriting assistant", "underwriter": "Underwriter", "authority": "Higher authority", "super": "Super user"}
CHECK = {"verified": "Matches the document", "image": "Scan: compare by eye", "unverified": "Not matched: check it", "missing": "Not found", "person": "Corrected by a person"}
KIND = {"application": "Application", "schedule": "Schedule of values", "loss_runs": "Loss runs", "other": "Other"}
STAGE = {"read": "Reader is reading the documents", "analyse": "Analyst is checking it against the guide", "review": "Reviewer is testing the analysis", "hold": "Waiting for a choice of broker", "done": "Finished", "failed": "Stopped early"}


# --- helpers for templates ---------------------------------------------------------------------------------------------

def ago(t) -> str:
    if not t:
        return ""
    s = (datetime.now(timezone.utc) - t).total_seconds()
    return "just now" if s < 60 else f"{int(s // 60)} min ago" if s < 3600 else f"{int(s // 3600)} h ago" if s < 172800 else f"{int(s // 86400)} days ago"


def show(field: str, value) -> str:
    if value in (None, ""):
        return ""
    return money(float(value)) if field in agents.MONEY and re.fullmatch(r"\d+(\.\d+)?", str(value)) else str(value)


templates.env.globals.update(SECTIONS=SECTIONS, STANCE=STANCE, STATUS=STATUS, OUTCOME=OUTCOME, ROLE=ROLE, CHECK=CHECK, KIND=KIND, STAGE=STAGE, FIELDS={**agents.FIELDS, "total_insured_value": "Total insured value used for authority"}, loc_value=loc_value)
templates.env.filters.update(ago=ago, money=money, show=show, pretty=lambda v: json.dumps(v, indent=2, default=str, ensure_ascii=False),
                             when=lambda t: t.strftime("%-d %b %Y, %H:%M UTC") if t else "", iso=lambda s: datetime.fromisoformat(s).strftime("%-d %b %Y, %H:%M UTC") if s else "")


# --- sign-in -----------------------------------------------------------------------------------------------------------

COOKIE = "tarnfield_session_full"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def current(request: Request) -> dict | None:
    token = request.cookies.get(COOKIE)
    return one("select u.*, s.flash from sessions s join users u on u.id=s.user_id where s.token_hash=%s and s.expires_at > now() and u.active", [_hash(token)]) if token else None


class SignIn(Exception):
    pass


def person(request: Request) -> dict:
    user = current(request)
    if not user:
        raise SignIn
    request.state.user = user
    return user


Person = Annotated[dict, Depends(person)]


def role(*roles: str):
    def check(user: Person) -> dict:
        if user["role"] not in roles:
            raise HTTPException(403, "This page is not part of your role.")
        return user
    return Depends(check)


def page(request: Request, name: str, user: dict | None = None, **ctx) -> HTMLResponse:
    flash = (user or {}).get("flash")
    if flash:
        q("update sessions set flash='' where token_hash=%s", [_hash(request.cookies[COOKIE])])
    held = must("select count(*) n from emails where verdict='held'")["n"] if user and user["role"] in ("assistant", "super") else 0
    return templates.TemplateResponse(request, name, {"user": user, "flash": flash, "held_count": held, "path": request.url.path, **ctx})


def flash(request: Request, text: str, held: str = ""):
    """held: a page under Held email to link to, such as /held/12. It is kept on a second line, which base.html shows as a link."""
    text += f"\n{held}" if held else ""
    q("update sessions set flash=%s where token_hash=%s", [text, _hash(request.cookies.get(COOKIE, ""))])


def go(url: str) -> RedirectResponse:
    return RedirectResponse(url, 303)


@app.exception_handler(SignIn)
def _sign_in(request: Request, _):
    return JSONResponse({"error": "Sign in first"}, 401) if request.url.path.startswith("/api/") else go("/")


@app.exception_handler(NotAllowed)
def _not_allowed(request: Request, e: NotAllowed):
    flash(request, "!" + str(e))
    back = request.headers.get("referer", "")
    same = back.split("/")[2:3] == [request.headers.get("host")]
    return RedirectResponse("/" + "/".join(back.split("/")[3:]), 303) if same else go("/work")


@app.exception_handler(LookupError)
def _missing(request: Request, _):
    return templates.TemplateResponse(request, "error.html", {"user": None, "title": "Not found", "text": "There is nothing at this address. It may have been cleared by a demo reset."}, 404)


@app.exception_handler(StarletteHTTPException)
def _http_error(request: Request, e: StarletteHTTPException):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": e.detail}, e.status_code)
    text = "There is nothing at this address." if e.status_code == 404 else str(e.detail)
    return templates.TemplateResponse(request, "error.html", {"user": None, "title": "Not found" if e.status_code == 404 else "Not available", "text": text}, e.status_code)


@app.exception_handler(RuntimeError)
def _setup_error(request: Request, e: RuntimeError):
    if "DATABASE_URL" not in str(e):
        raise e
    return templates.TemplateResponse(request, "error.html", {"user": None, "title": "Almost there", "text": str(e)}, 503)


@app.exception_handler(Exception)
def _broke(request: Request, e: Exception):
    """The full error goes to the server log. The page shows only what kind it was, never values or addresses."""
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": f"Something went wrong ({type(e).__name__})."}, 500)
    detail = getattr(getattr(e, "diag", None), "message_primary", None)
    return templates.TemplateResponse(request, "error.html", {"user": None, "title": "Something went wrong", "text": f"Nothing was saved from that step. Try again in a moment. ({type(e).__name__}{': ' + detail if detail else ''})"}, 500)


@app.middleware("http")
async def headers(request: Request, call_next):
    if request.method == "POST" and not request.url.path.startswith("/api/inbound"):
        origin = request.headers.get("origin")
        if origin and origin.split("//")[-1] != request.headers.get("host"):
            return JSONResponse({"error": "Request came from another site"}, 403)
    r = await call_next(request)
    r.headers.setdefault("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "same-origin"
    if not request.url.path.startswith(("/static", "/page/")):
        r.headers["Cache-Control"] = "no-store"
    return r


@app.get("/")
def home(request: Request):
    if current(request):
        return go("/work")
    return templates.TemplateResponse(request, "signin.html", {"user": None})


def _new_session(user: dict) -> str:
    token = secrets.token_urlsafe(32)
    q("insert into sessions(token_hash,user_id,expires_at) values (%s,%s,%s)", [_hash(token), user["id"], datetime.now(timezone.utc) + timedelta(hours=12)])
    audit(user, "Signed in")
    return token


def _signed_in(token: str) -> RedirectResponse:
    r = go("/work")
    r.set_cookie(COOKIE, token, max_age=43200, httponly=True, samesite="lax", secure=SECURE)
    return r


@app.post("/signin")
def signin(request: Request, email: Text, password: Text):
    # On Vercel this header is set by the platform, so a visitor cannot choose its value.
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
    user, why = logins.check(email, password, ip)
    if not user:
        return templates.TemplateResponse(request, "signin.html", {"user": None, "why": why, "email": email}, 401)
    old = request.cookies.get(COOKIE)
    if old:
        q("delete from sessions where token_hash=%s", [_hash(old)])
    token = _new_session(user)
    return _signed_in(token)


@app.post("/signout")
def signout(request: Request):
    if request.cookies.get(COOKIE):
        q("delete from sessions where token_hash=%s", [_hash(request.cookies[COOKIE])])
    r = go("/")
    r.delete_cookie(COOKIE)
    return r


# --- queues ------------------------------------------------------------------------------------------------------------

ANSWER_DAYS = 3  # working days in which a broker should have a first answer
# Did the person decide what the agents suggested? Two decisions are not compared, because neither is an opinion about the agents:
# what higher authority does with a file the agents only said to refer, and a file an underwriter had to refer because they may not quote or decline it above their limit.
# Select it after d.*, so that it replaces d.agreed.
SAID = "(select outcome from recommendations where id=d.recommendation_id)"
MATCH = f"""case when d.role='authority' and {SAID}='refer' then null
    when d.outcome='refer' and {SAID} in ('quote','decline') and d.limit_at_time is not null and coalesce(d.tiv_at_time > d.limit_at_time, true) then null else d.agreed end agreed"""
# Which way were the agents wrong? The first could mean a bad risk, the second lost business.
WRONG = f"""case when {SAID}='quote' and d.outcome in ('decline','refer') then 'lenient' when {SAID} in ('decline','refer') and d.outcome='quote' then 'cautious' else 'other' end"""

QUEUE = """select s.*, (s.received_at at time zone 'America/New_York')::date received_on, s.effective - (now() at time zone 'America/New_York')::date starts_in, u.name owner, h.name claimer, r.outcome recommended, r.summary,
    (select count(*) from findings f where f.submission_id=s.id and f.round=s.round and f.severity='stop' and f.resolved_at is null) stops,
    (select count(*) from findings f where f.submission_id=s.id and f.round=s.round and f.severity='check' and f.resolved_at is null) checks,
    exists (select 1 from findings f where f.submission_id=s.id and f.round=s.round and f.source='rule' and f.kind='duplicate' and starts_with(f.title, 'Same business as') and f.resolved_at is null) must_choose,
    exists (select 1 from findings f where f.submission_id=s.id and f.round=s.round and f.source='rule' and f.kind='duplicate' and starts_with(f.title, 'Same business as') and not starts_with(f.detail, 'The same broker') and f.resolved_at is null) two_brokers,
    (select d.outcome from decisions d where d.submission_id=s.id order by d.id desc limit 1) decided,
    (select d.created_at from decisions d where d.submission_id=s.id order by d.id desc limit 1) decided_at
  from submissions s left join users u on u.id=s.owner_id left join users h on h.id=s.claimed_by
  left join lateral (select outcome,summary from recommendations where submission_id=s.id order by id desc limit 1) r on true"""


def part(request: Request, key: str, total: int, fetch, size: int = 25) -> dict:
    """One page of a list that can grow long. key: its name in the address (?key=2), so every list on a screen turns on its own and a search stays as it is.
    fetch(limit, offset) -> rows. They need an order without ties, or a row could be on two pages or on none."""
    pages = max(1, -(-total // size))
    asked = request.query_params.get(key, "")
    n = min(max(int(asked) if re.fullmatch(r"[0-9]{1,9}", asked) else 1, 1), pages)  # the last page may be gone since someone opened it

    def to(x: int) -> str:
        rest = [(k, v) for k, v in request.query_params.multi_items() if k != key]
        return f"?{urlencode([*rest, (key, x)])}#{key}"
    return {"key": key, "rows": fetch(size, (n - 1) * size), "total": total, "first": (n - 1) * size + 1, "last": min(n * size, total), "many": pages > 1,
            "back": to(n - 1) if n > 1 else None, "on": to(n + 1) if n < pages else None}


def part_of(request: Request, key: str, rows: list, size: int = 25) -> dict:
    return part(request, key, len(rows), lambda limit, offset: rows[offset:offset + limit], size)


def queue(request: Request, key: str, where: str, params: list = [], order: str = "least(s.need_by, s.effective) nulls last, s.received_at, s.id", size: int = 25) -> dict:
    total = must(f"select count(*) n from submissions s where {where}", params)["n"]
    return part(request, key, total, lambda limit, offset: q(f"{QUEUE} where {where} order by {order} limit %s offset %s", [*params, limit, offset]), size)


@app.get("/work")
def work(request: Request, user: Person):
    def group(key: str, where: str, params: list = [], **kw) -> dict:
        return queue(request, key, where, params, **kw)
    if user["role"] == "assistant":
        mine = group("mine", "s.status='assistant' and s.claimed_by=%s", [user["id"]])
        groups = [("Your cases", "", mine)] if mine["total"] else []
        groups += [("Ready for you", "Most urgent first.", group("ready", "s.status='assistant' and s.claimed_by is null")),
                  ("With other assistants", "", group("theirs", "s.status='assistant' and s.claimed_by<>%s", [user["id"]])),
                  ("Agents are reading", "", group("reading", "s.status='preparing'")),
                  ("Waiting for the broker", "Replies are added automatically.", group("waiting", "s.status='waiting_broker'")),
                  ("Passed on or closed", "", group("done", "s.status in ('underwriter','referred','quoted','declined','closed')", order="s.id desc", size=10))]
    elif user["role"] == "underwriter":
        groups = [("For your decision", f"You can quote up to {money(user['tiv_limit'])}. Refer anything above that.", group("ready", "s.status='underwriter' and s.owner_id=%s", [user["id"]])),
                  ("You decided", "", group("done", "s.status<>'underwriter' and exists (select 1 from decisions d where d.submission_id=s.id and d.user_id=%s)", [user["id"]], order="s.id desc", size=15))]
    elif user["role"] == "authority":
        groups = [("Referred to you", "Above an underwriter's limit, or needs your judgement.", group("ready", "s.status='referred'")),
                  ("With underwriters", "", group("waiting", "s.status='underwriter'")),
                  ("Decided", "", group("done", "s.status in ('quoted','declined')", order="s.id desc", size=15))]
    else:
        groups = [("Every submission", "You can view everything, but not decide.", group("all", "true", order="s.id desc"))]
    return page(request, "work.html", user, groups=groups, address=inbox.address())


def health() -> list[dict]:
    checked = setting("inbox_checked") or {}
    paused = setting("paused")
    is_paused = paused and datetime.fromisoformat(paused["until"]) > datetime.now(timezone.utc)
    runs = must("select count(*) n from agent_runs where status<>'failed' and started_at > now() - interval '24 hours'")["n"]
    return [
        {"name": "Agents", "ok": agents.ready() and not is_paused, "text": paused["why"] if is_paused else f"Gemini connected. {runs} of {agents.DAILY_RUN_CAP} runs used in 24 hours." if agents.ready() else "No Gemini key. Add GOOGLE_GENERATIVE_AI_API_KEY."},
        {"name": "Inbox", "ok": bool(inbox.key()) and checked.get("ok", True), "text": "No email service. Add RESEND_API_KEY. Uploads and samples still work." if not inbox.key() else checked.get("why") or f"Connected. {inbox.address() or 'Address not entered yet: add it under Admin.'}"},
        {"name": "Policy system", "ok": not q("select 1 from submissions where policy_sync->>'ok'='false' limit 1"), "text": "Stand-in connected over its API."},
    ]


# --- one submission ----------------------------------------------------------------------------------------------------

def case(ref: str) -> dict:
    s = must("select s.*, u.name owner from submissions s left join users u on u.id=s.owner_id where ref=%s", [ref])
    sid = s["id"]
    who = {u["id"]: u["name"] for u in q("select id,name from users")}
    values = pipeline.values_of(sid)
    docs_ = q("select id,filename,mime,kind,readable,flags,size,sha256 from documents where submission_id=%s order by id", [sid])
    guide = must("select * from guide_versions where version=%s", [s["guide_version"]])
    return {
        "s": s, "who": who, "values": values, "docs": docs_, "doc": {d["id"]: d for d in docs_}, "guide": guide, "clauses": {c["id"]: c for c in guide["clauses"]},
        "locations": q("select * from locations where submission_id=%s and round=%s order by n", [sid, s["round"]]),
        "claims": q("select * from claims where submission_id=%s and round=%s order by id", [sid, s["round"]]),
        "findings": q("select * from findings where submission_id=%s and round=%s order by resolved_at is not null, array_position(array['stop','check','note'],severity), id", [sid, s["round"]]),
        "rec": one("select * from recommendations where submission_id=%s order by id desc limit 1", [sid]),
        "first_rec": one("select * from recommendations where submission_id=%s and round=%s order by id limit 1", [sid, s["round"]]),
        "requests": q("select * from broker_requests where submission_id=%s order by id", [sid]),
        "decisions": q(f"select d.*, {MATCH}, u.name from decisions d join users u on u.id=d.user_id where submission_id=%s order by d.id", [sid]),
        "events": q("select * from audit_events where submission_id=%s or (email_id in (select id from emails where submission_id=%s)) order by id", [sid, sid]),
        "emails": q("select * from emails where submission_id=%s order by id", [sid]),
        "runs": q("select * from agent_runs where submission_id=%s or (email_id in (select id from emails where submission_id=%s)) order by id", [sid, sid]),
        "changed_since": must("select exists(select 1 from extracted_values v where v.submission_id=%s and v.check_result='person' and v.created_at > coalesce((select max(created_at) from recommendations where submission_id=%s), now())) x", [sid, sid])["x"],
    }


@app.get("/s/{ref}")
def submission(request: Request, ref: str, user: Person):
    c = case(ref)
    uws = q("select * from users where role='underwriter' and active order by tiv_limit")
    fit = next((u["id"] for u in uws if c["s"]["tiv"] is not None and u["tiv_limit"] >= c["s"]["tiv"]), uws[-1]["id"] if uws else None)
    s = c["s"]
    early = s["status"] in ("assistant", "waiting_broker")
    can = {"assistant": user["role"] == "assistant" and early and s["claimed_by"] == user["id"],
           "take": user["role"] == "assistant" and early and not s["claimed_by"],
           "assign": user["role"] == "super" and (early or s["status"] == "preparing"),
           "decide": (user["role"] == "underwriter" and s["status"] == "underwriter" and s["owner_id"] == user["id"]) or (user["role"] == "authority" and s["status"] == "referred")}
    can["choose"] = can["assistant"] or can["decide"]
    over = user["role"] == "underwriter" and user["tiv_limit"] is not None and (s["tiv"] is None or s["tiv"] > user["tiv_limit"])
    extra = {"assistants": q("select id,name from users where role='assistant' and active order by name") if can["assign"] else [], "business": one("select * from businesses where id=%s", [s["business_id"]]), "maybe": history.maybe(s["id"])}
    same, links = same_business(c), pipeline.unopened_links(s["id"])
    stops = [f for f in c["findings"] if f["severity"] == "stop" and not f["resolved_at"]]
    draft = next((r for r in reversed(c["requests"]) if r["status"] == "draft"), None)
    step = next_step(user, c, can, over, same, links, stops, draft)
    # An underwriter cannot open held email, so the page says that something came in for the file in front of them.
    waiting = q("""select e.id, (e.received_at at time zone 'America/New_York')::date received_on, (select string_agg(filename, ', ' order by id) from documents where email_id=e.id and not (mime like 'image/%%' and size <= 100000)) files
        from emails e where verdict='held' and signals @> %s order by id""", [Jsonb([{"id": "repeat", "ref": ref}])]) if can["decide"] else []
    checking = one("select 1 from emails where source='upload' and verdict='pending' and starts_with(subject, %s)", [f"[{ref}] "])  # added by hand, and the first check did not finish
    return page(request, "case.html", user, **c, **extra, waiting=waiting, checking=checking, underwriters=uws, fit=fit, can=can, over=over, same=same, links=links, stops=stops, draft=draft, next=step)


MEANS = {"quote": "The agents suggest Quote: it fits the guide.", "refer": "The agents suggest Refer: someone more senior may need to look at it.",
         "decline": "The agents suggest Decline: it looks outside what we write.", "ask_broker": "The agents suggest asking the broker first."}


def next_step(user: dict, c: dict, can: dict, over: bool, same: list, links: list, stops: list, draft: dict | None) -> dict | None:
    """What this person should do now, in one line, shown at the top of the page. It suggests; the person still chooses."""
    s, rec = c["s"], c["rec"]
    suggest = MEANS[rec["outcome"]] if rec and s["stage"] != "failed" else ""
    red = "the red point" if len(stops) == 1 else f"the {len(stops)} red points"
    pair = [r for r in same if r["relation"] == "duplicate" and r["sure"] and r["status"] != "preparing"]
    two = any(r["other_broker"] for r in pair)  # otherwise one broker sent the same business twice
    theirs = next((r for r in pair if r["status"] in ("underwriter", "referred")), None) if user["role"] == "assistant" else None  # then it is not the assistant's choice
    if can["choose"]:
        actions_ = [("decide", "Decide")] if can["decide"] else [("ask", "Ask the broker"), ("pass", "Pass to an underwriter"), ("files", "Add files")]
        if s["status"] == "waiting_broker":
            actions_ = actions_[1:]
        if theirs:
            text, why, main = "Next: pass it to the underwriter", f"{'Another broker sent this business too' if theirs['other_broker'] else 'The same broker sent this business before'}, and {theirs['ref']} is already with {'an underwriter' if theirs['status'] == 'underwriter' else 'higher authority'}, so they choose.", "pass"
        elif pair:  # one thing to do here, so nothing else competes with it
            names = {"ask": "Not sure? Ask the broker for a signed letter" if two else "Not sure? Ask the broker", "decide": "Decide something else"}
            actions_ = [(k, names[k]) for k, _ in actions_ if k in names]
            if not two:
                text, why, main = "Next: choose which file to go on with", "The same broker sent this business twice. Files that are only in the other one are copied to the file you keep, and the agents read them.", "choose"
            else:
                text, why, main = "Next: choose a broker", "Two brokers sent this business. Both files are paused until you keep one." + (" The agents analyse this file only if you keep it." if s["stage"] == "hold" else ""), "choose"
        elif can["decide"]:
            main = "decide"
            if over:
                text, why = "Next: refer it to higher authority, or return it", "It is above your limit, so you cannot approve or decline it."
            elif stops:
                text, why = f"Next: settle {red}, then decide", "You can decline, refer or return it without settling them." if user["role"] == "underwriter" else "You can decline or return it without settling them."
            else:
                text, why = "Next: make your decision", suggest if user["role"] == "underwriter" else "An underwriter referred this to you. Their reason is below."
        elif s["status"] == "waiting_broker":
            text, why, main = "Next: wait for the broker's reply", "The agents read it when it arrives. If the files reached you another way, add them.", None
        elif links:
            text, why, main = "Next: add the files the broker shared", f"Shared on {', '.join(links)}, not received yet.", "files"
        elif s["stage"] == "hold":
            text, why, main = "Next: wait for the other submission", "Another broker sent this business too. The agents are still reading that one. Then you can choose.", None
        elif s["stage"] == "failed" or not rec:
            text, why, main = "Next: read the documents yourself", "The agents could not finish. You can also run them again.", None
        elif rec["outcome"] == "ask_broker":
            text, why, main = "Next: ask the broker", "The message is drafted. Nothing is sent until you approve it." if draft else "Something is missing or does not add up.", "ask"
        else:
            text, why, main = "Next: pass it to an underwriter", f"{suggest} An underwriter decides.", "pass"
        return {"text": text, "why": why, "main": main, "actions": actions_, "pair": pair, "two": two}
    if user["role"] == "assistant" and s["status"] in ("assistant", "waiting_broker"):
        return None  # free, with a button to take it, or a colleague has it and the status says who
    wait = {"assistant": "An assistant is getting this ready", "waiting_broker": "Waiting for the broker's reply", "underwriter": f"{s['owner']} is deciding", "referred": "A higher authority is deciding"}.get(s["status"])
    if wait and s["stage"] == "hold" and s["status"] == "assistant":
        return {"text": "Paused: an assistant must choose between two brokers", "why": "Both sent this business. The agents analyse only the one that is kept.", "main": None, "actions": []}
    return {"text": wait, "why": "Nothing for you to do here now.", "main": None, "actions": []} if wait else None


def same_business(c: dict) -> list[dict]:
    """This submission and every other one for the same business, side by side."""
    others = pipeline.similar(c["s"]["id"])
    if not others:
        return []
    rows = [{**c["s"], "relation": "this", "why": "", "sure": True}, *others]
    for r in rows:
        r["claims"] = must("select count(*) n from claims where submission_id=%s and round=%s", [r["id"], r["round"]])["n"]
        r["open"] = [f["title"] for f in q("select title from findings where submission_id=%s and round=%s and severity='stop' and kind<>'duplicate' and resolved_at is null order by id", [r["id"], r["round"]])]
        r["has_loss_runs"] = bool(q("select 1 from documents where submission_id=%s and kind='loss_runs' limit 1", [r["id"]]))
    return rows


@app.get("/s/{ref}/record")
def record(request: Request, ref: str, user: Person):
    return page(request, "record.html", user, **case(ref))


@app.get("/s/{ref}/record.json")
def record_json(ref: str, user: Person):
    c = case(ref)
    for k in ("who", "doc", "clauses", "first_rec", "changed_since"):
        c.pop(k)
    audit(user, "Record exported", submission=c["s"]["id"])
    return Response(json.dumps(c, indent=2, default=str, ensure_ascii=False), media_type="application/json", headers={"Content-Disposition": f'attachment; filename="{c["s"]["ref"]}-record.json"'})




@app.post("/s/{ref}/take")
def do_take(request: Request, ref: str, user: Person):
    actions.take(user, ref)
    flash(request, f"{ref} is yours now.")
    return go(f"/s/{ref}")


@app.post("/s/{ref}/reassign")
def do_reassign(request: Request, ref: str, user: Person, to: Text = "", note: Text = ""):
    if to != "nobody" and not re.fullmatch(r"[0-9]{1,9}", to):
        raise NotAllowed("Choose an assistant.")
    actions.reassign(user, ref, None if to == "nobody" else int(to), note)
    flash(request, f"{ref} was moved.")
    return go(f"/s/{ref}")


@app.post("/s/{ref}/correct")
def do_correct(request: Request, ref: str, user: Person, field: Text, value: Text, note: Text = ""):
    actions.correct(user, ref, field, value, note)
    flash(request, "Corrected. The coded rules were run again.")
    return go(f"/s/{ref}#details")


@app.post("/s/{ref}/settle")
def do_settle(ref: str, user: Person, finding_id: Annotated[int, Form()], note: Text = ""):
    actions.settle(user, ref, finding_id, note)
    return go(f"/s/{ref}#findings")


@app.post("/s/{ref}/choose")
def do_choose(request: Request, ref: str, user: Person, other: Text, keep: Text = "", note: Text = ""):
    kept = actions.choose_broker(user, ref, other, keep, note)
    flash(request, f"{kept} goes on. {other if kept == ref else ref} is closed and stays on record.")
    return go(f"/s/{kept if user['role'] == 'assistant' else ref}")


@app.post("/s/{ref}/reopen")
def do_reopen(request: Request, ref: str, user: Person, note: Text = ""):
    actions.reopen(user, ref, note)
    flash(request, f"{ref} is open again.")
    return go(f"/s/{ref}")


@app.post("/s/{ref}/files")
def do_files(request: Request, ref: str, user: Person, note: Text = "", files: Annotated[list[UploadFile], File()] = []):
    m = pipeline.check_upload(actions.add_files(user, ref, [(f.filename or "file", f.file.read()) for f in files if f.filename], note))  # at once, so that the page that opens next shows it
    joined = one("select s.ref from submissions s join emails e on e.submission_id=s.id where e.id=%s", [m["id"]])
    if m["verdict"] == "held":
        first = next((x["ref"] for x in m["signals"] if x["id"] == "repeat"), None)
        flash(request, f"Not added to {ref}. The form is for another business, already here as {first}, so it is held as a repeat." if first else f"Not added to {ref} yet. It is held for a check first.", f"/held/{m['id']}")
    elif joined and joined["ref"] != ref:
        flash(request, f"Not added to {ref}. The form is for another business, so it opened its own submission, {joined['ref']}.")
    elif joined:
        flash(request, "Added. The agents are reading the whole submission again.")
    else:
        flash(request, "Saved. It is checked first, then the agents read the whole submission again.")
    return go(f"/s/{ref}")


@app.post("/s/{ref}/reference")
def do_reference(request: Request, ref: str, user: Person):
    flash(request, actions.send_reference(user, ref)["note"])
    return go(f"/s/{ref}")


@app.post("/s/{ref}/rerun")
def do_rerun(ref: str, user: Person):
    actions.rerun(user, ref)
    return go(f"/s/{ref}")


@app.post("/s/{ref}/ask")
def do_ask(request: Request, ref: str, user: Person, subject: Text, body: Text):
    d = actions.ask_broker(user, ref, subject, body)
    flash(request, d["note"])
    return go(f"/s/{ref}")


@app.post("/s/{ref}/hand-over")
def do_hand_over(request: Request, ref: str, user: Person, underwriter_id: Annotated[int, Form()], note: Text = ""):
    actions.hand_over(user, ref, underwriter_id, note)
    flash(request, f"{ref} is now with the underwriter.")
    return go("/work")


@app.post("/s/{ref}/decide")
def do_decide(request: Request, ref: str, user: Person, outcome: Text = "", reason: Text = ""):
    actions.decide(user, ref, outcome, reason)
    flash(request, f"{ref}: your decision is recorded.")
    return go(f"/s/{ref}")


@app.post("/s/{ref}/policy")
def do_policy(ref: str, user: Person):
    actions.resend_policy(user, ref)
    return go(f"/s/{ref}")


# --- one history per business ---------------------------------------------------------------------------

@app.get("/businesses")
def businesses(request: Request, user: Person, find: str = ""):
    return page(request, "businesses.html", user, rows=part_of(request, "page", history.every(find)), find=find, tax=history.show_tax)


@app.get("/business/{bid}")
def business(request: Request, bid: int, user: Person):
    return page(request, "business.html", user, **history.business(bid), tax=history.show_tax)


@app.post("/s/{ref}/business")
def do_business(request: Request, ref: str, user: Person, business_id: Annotated[int, Form()], note: Text = ""):
    actions.same_as_business(user, ref, business_id, note)
    flash(request, "Added to this business's history.")
    return go(f"/s/{ref}")


@app.get("/guide")
def guide_page(request: Request, user: Person, find: str = ""):
    return page(request, "guide.html", user, g=must("select * from guide_versions order by version desc limit 1"), find=find)


# --- documents ---------------------------------------------------------------------------------------------------------

def open_doc(doc_id: int) -> dict:
    d = must("select * from documents where id=%s", [doc_id])
    if d["submission_id"] is None:
        raise HTTPException(403, "Files from held email cannot be opened.")
    return d


def may_download(d: dict, user: dict) -> bool:
    """Files of a held email stay shut, except when it passed the security checks and only waits for a person to say where it belongs, or is a second email for the same business."""
    return d["submission_id"] is not None or user["role"] in ("assistant", "super") and pipeline.to_place(must("select signals from emails where id=%s", [d["email_id"]]))


@app.get("/doc/{doc_id}")
def view_doc(request: Request, doc_id: int, user: Person, page: int = 1, quote: str = ""):
    d = open_doc(doc_id)
    pages = q("select * from document_pages where document_id=%s order by page", [doc_id])
    p = next((x for x in pages if x["page"] == page), pages[0] if pages else None)
    boxes, cells, marks = [], set(), None
    if p and quote:
        if d["mime"] == docs.PDF and d["readable"] == "text":
            boxes = docs.highlight_boxes(bytes(d["content"]), p["page"], quote)
        elif p["cells"]:
            refs = set(re.findall(r"\b([A-Z]{1,2}\d+)=", quote))
            cells = refs or {c["ref"] for c in p["cells"] if docs.squash(c["value"]) in docs.squash(quote)}
        else:
            marks = _mark(p["text"], quote)
    grid = _grid(p["cells"]) if p and p["cells"] else None
    return templates.TemplateResponse(request, "doc.html", {"d": d, "pages": pages, "p": p, "boxes": boxes, "cells": cells, "grid": grid, "marks": marks, "quote": quote, "found": bool(boxes or cells or marks)})


def _grid(cells: list[dict]) -> dict:
    cols = max(c["col"] for c in cells)
    by = {(c["row"], c["col"]): c for c in cells}
    return {"cols": range(1, cols + 1), "rows": sorted({c["row"] for c in cells}), "at": by}


def _mark(text: str, quote: str) -> tuple[str, str, str] | None:
    m = re.search(r"\s+".join(map(re.escape, quote.split())), text, re.I) if quote.strip() else None
    return (text[:m.start()], m[0], text[m.end():]) if m else None


@app.get("/mail/{ref}")
def view_mail(request: Request, ref: str, user: Person, quote: str = ""):
    s = must("select id from submissions where ref=%s", [ref])
    mails = q("select * from emails where submission_id=%s order by id", [s["id"]])
    for m in mails:
        m["text"] = m["body"].strip() or phishing.html_to_text(m["html"])
        m["marks"] = _mark(m["text"], quote)
    return templates.TemplateResponse(request, "mail.html", {"mails": mails, "quote": quote, "found": any(m["marks"] for m in mails)})


@app.get("/page/{doc_id}/{n}")
def page_image(doc_id: int, n: int, user: Person):
    d = open_doc(doc_id)
    b = bytes(d["content"])
    if d["mime"] in ("image/png", "image/jpeg"):
        return Response(b, media_type=d["mime"], headers={"Cache-Control": "private, max-age=3600"})
    if d["mime"] != docs.PDF:
        raise HTTPException(404)
    return Response(docs.render_page(b, max(1, n)), media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


@app.get("/file/{doc_id}")
def file(doc_id: int, user: Person):
    d = must("select * from documents where id=%s", [doc_id])
    if not may_download(d, user):
        raise HTTPException(403, "Files from held email cannot be opened.")
    safe = re.sub(r"[^\w.\- ]", "_", d["filename"])
    return Response(bytes(d["content"]), media_type="application/octet-stream", headers={"Content-Disposition": f'attachment; filename="{safe}"', "Content-Security-Policy": "sandbox"})


# --- held email and new submissions ------------------------------------------------------------------------------------

@app.get("/held")
def held(request: Request, user: Annotated[dict, role("assistant", "super")]):
    def mails(key: str, where: str, params: list = [], order: str = "e.id desc", size: int = 25) -> dict:
        total = must(f"select count(*) n from emails e left join users u on u.id=e.reviewed_by where {where}", params)["n"]
        return part(request, key, total, lambda limit, offset: q(f"select e.*, u.name reviewer from emails e left join users u on u.id=e.reviewed_by where {where} order by {order} limit %s offset %s", [*params, limit, offset]), size)
    return page(request, "held.html", user, mails=mails("held", "e.verdict='held'"), waiting=must("select count(*) n from emails where verdict='pending'")["n"],
                done=mails("done", "e.verdict in ('released','rejected') and e.reviewed_by is not null", order="e.reviewed_at desc, e.id desc", size=15),
                automatic=mails("automatic", "e.verdict='rejected' and e.reviewed_by is null and e.reviewed_reason=%s", [inbox.AUTOMATIC]))


@app.get("/held/{email_id}")
def held_one(request: Request, email_id: int, user: Annotated[dict, role("assistant", "super")]):
    m = must("select e.*, u.name reviewer from emails e left join users u on u.id=e.reviewed_by where e.id=%s", [email_id])
    unclear = next((x for x in m["signals"] if x["id"] == "unclear"), None)
    repeat = next((x["ref"] for x in m["signals"] if x["id"] == "repeat"), None)
    first = one("select s.*, u.name owner from submissions s left join users u on u.id=s.owner_id where s.ref=%s", [repeat]) if repeat else None
    return page(request, "held_one.html", user, m=m, text=m["body"].strip() or phishing.html_to_text(m["html"]), links=phishing.links_in(m["body"], m["html"]), files=q("select id,filename,mime,size from documents where email_id=%s order by id", [email_id]),
                unclear=unclear, first=first, about=q("select s.ref, s.status, u.name owner from submissions s left join users u on u.id=s.owner_id where s.ref = any(%s) order by s.id", [unclear["refs"]]) if unclear else [], automatic=m["verdict"] == "rejected" and not m["reviewed_by"] and m["reviewed_reason"] == inbox.AUTOMATIC)


@app.post("/held/{email_id}")
def held_act(request: Request, email_id: int, user: Person, do: Text, reason: Text = ""):
    if do == "check":
        actions.not_automatic(user, email_id)
        flash(request, "It goes through the checks now, like any other email.")
        return go("/held")
    opened = (actions.release if do == "release" else actions.reject)(user, email_id, reason)
    if do == "release" and not opened:
        again = any(x["id"] == "repeat" for x in must("select signals from emails where id=%s", [email_id])["signals"])
        flash(request, "Marked as safe. It is still held, because " + ("the same broker already sent this business." if again else "someone has to say where it belongs."))
        return go(f"/held/{email_id}")
    flash(request, "Released. The agents will read it next." if do == "release" else "Rejected. No agent will read it.")
    return go("/held")


@app.get("/new")
def new(request: Request, user: Annotated[dict, role("assistant")]):
    return page(request, "new.html", user)


@app.post("/new")
def new_post(request: Request, user: Annotated[dict, role("assistant")], broker_name: Text, broker_email: Text, subject: Text = "", note: Text = "", files: Annotated[list[UploadFile], File()] = []):
    got = [(f.filename or "file", f.file.read()) for f in files if f.filename]
    if not got:
        raise NotAllowed("Add at least one file.")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", broker_email.strip()):
        raise NotAllowed("Enter the broker's email address.")
    i = inbox.store(provider_id=f"upload:{uuid4()}", source="upload", from_name=broker_name.strip(), from_addr=broker_email.strip(), subject=subject or "Added by hand", body=note, files=got, actor=user)
    m = pipeline.check_upload(i) if i else None
    if m and m["verdict"] == "held":
        first = next((x["ref"] for x in m["signals"] if x["id"] == "repeat"), None)
        flash(request, f"This business is already here as {first}, so this is held as a repeat." if first else "Added, but it is held for a check first.", f"/held/{m['id']}")
    else:
        flash(request, "Added. The agents read it next.")
    return go("/work")


# --- oversight ---------------------------------------------------------------------------------------------------------

@app.get("/insights")
def insights(request: Request, user: Annotated[dict, role("authority", "super")], show: str = ""):
    judged = must(f"select count(*) n, count(*) filter (where agreed) agreed from (select {MATCH} from decisions d) x where agreed is not null")
    apart = f"(select d.*, {MATCH.removesuffix(' agreed')} matched, {WRONG} wrong, {SAID} recommended from decisions d) d"
    wrong = {r["wrong"]: r["n"] for r in q(f"select wrong, count(*) n from {apart} where not matched group by 1")}
    show = show if show in wrong else ""
    diff = part(request, "page", wrong.get(show, 0), lambda limit, offset: q(f"""select d.*, u.name, s.ref, s.insured from {apart} join users u on u.id=d.user_id join submissions s on s.id=d.submission_id
              where not matched and wrong=%s order by d.id desc limit %s offset %s""", [show, limit, offset]))
    # Agents: from arriving until the first time the file is ready. People: from then until the broker first gets an answer, which is a question from us or the decision.
    # The automatic receipt and passing the file to an underwriter are not answers. Late: answered, or still waiting, more than this many working days in New York after the day it arrived. Public holidays are not known here.
    time = must("""with seen as (select submission_id, min(at) created, min(at) filter (where action='Ready for an underwriting assistant') ready from audit_events where submission_id is not null group by 1),
                        answers as (select submission_id, min(at) answered from (select submission_id, sent_at at from broker_requests where sent_at is not null
                                    union all select submission_id, created_at from decisions where outcome in ('quote','decline')) x group by 1),
                        cases as (select e.ready-e.created agents, a.answered-e.ready people, (s.received_at at time zone 'America/New_York')::date came, (coalesce(a.answered, now()) at time zone 'America/New_York')::date heard,
                                         a.answered is not null or s.status<>'closed' counts from submissions s left join seen e on e.submission_id=s.id left join answers a on a.submission_id=s.id)
                   select percentile_cont(0.5) within group (order by extract(epoch from agents)) agents, percentile_cont(0.5) within group (order by extract(epoch from people)) filter (where people>=interval '0') people,
                          count(*) filter (where counts) n, count(*) filter (where counts and (select count(*) from generate_series(came + 1, heard, interval '1 day') d where extract(isodow from d) < 6) > %s) late from cases""", [ANSWER_DAYS])
    return page(request, "insights.html", user, judged=judged, diff=diff, wrong=wrong, show=show, time=time, days=ANSWER_DAYS,
                mail=must("""select count(*) n, count(*) filter (where verdict='rejected') right_to, count(*) filter (where verdict='held') waiting from emails where checked_at is not null and verdict in ('held','released','rejected') and coalesce(reviewed_reason,'')<>%s
                             and not (score < 50 and (signals @> '[{"id": "unclear"}]' or signals @> '[{"id": "repeat"}]'))""", [actions.CLEARED]),
                # Answers the Reader gave. A detail it did not find is not an answer, so it is counted by field below.
                read=must("""select count(*) n, count(*) filter (where check_result='verified') found, count(*) filter (where check_result='image') scan
                             from extracted_values where set_by is null and check_result<>'missing'"""),
                review=must("select count(*) filter (where not revised) n, count(*) filter (where revised) back from recommendations"),
                # Only for the super user, who runs the system.
                runs=q("select agent, count(*) n, round(avg(extract(epoch from finished_at-started_at))) secs, sum(tokens_in) tin, sum(tokens_out) tout from agent_runs group by 1 order by min(id)") if user["role"] == "super" else None,
                files=must("select count(distinct submission_id) n from extracted_values")["n"],
                # In files, not rows, because a file can be read more than once. As on the case page, these two are fine to leave out.
                fixes=q("""select field, count(distinct submission_id) filter (where set_by is null) missing, count(distinct submission_id) filter (where set_by is not null) corrected
                           from extracted_values where set_by is not null or check_result='missing' and field not in ('need_by','tax_id')
                           group by 1 order by count(distinct submission_id) desc, 1 limit 5"""))


@app.get("/records")
def records(request: Request, user: Annotated[dict, role("authority", "super")], find: str = "", status: str = ""):
    where, params = ["true"], []
    if find:
        where.append("(s.insured ilike %s or s.ref ilike %s or s.broker_name ilike %s)")
        params += [f"%{find}%"] * 3
    if status in STATUS:
        where.append("s.status=%s")
        params.append(status)
    return page(request, "records.html", user, rows=queue(request, "page", " and ".join(where), params, "s.id desc"), find=find, status=status)


@app.get("/records.csv")
def records_csv(user: Annotated[dict, role("authority", "super")]):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["reference", "insured", "decision", "decided by", "role", "limit then", "insured value then", "agents recommended", "agreed", "reason", "guide version", "time (UTC)"])
    for d in q(f"select d.*, {MATCH}, u.name, s.ref, s.insured, r.outcome rec from decisions d join users u on u.id=d.user_id join submissions s on s.id=d.submission_id left join recommendations r on r.id=d.recommendation_id order by d.id"):
        row = [d["ref"], d["insured"], d["outcome"], d["name"], d["role"], d["limit_at_time"], d["tiv_at_time"], d["rec"], d["agreed"], d["reason"], d["guide_version"], d["created_at"].isoformat()]
        w.writerow(["'" + str(x) if str(x)[:1] in "=+-@" and str(x) else x for x in row])  # stop spreadsheets running text as formulas
    audit(user, "Decisions exported")
    return Response(out.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="decisions.csv"'})


@app.get("/admin")
def admin(request: Request, user: Annotated[dict, role("super")]):
    counts = {r["sample_key"]: r["n"] for r in q("select sample_key, count(*) n from emails where sample_key is not null group by 1")}
    return page(request, "admin.html", user, people=q("select * from users order by id"), LABELS=LABELS, classes=CLASSES, stance=stance, guides=q("select g.*, u.name by from guide_versions g left join users u on u.id=g.published_by order by version desc"),
                samples=inbox.samples(), counts=counts, address=inbox.address(), health=health(), brokers=q("select * from brokers order by name"))


@app.post("/admin/samples")
def admin_samples(request: Request, user: Annotated[dict, role("super")], keys: Annotated[list[str], Form()] = []):
    added = inbox.load_samples(keys, user)
    n, firsts = len(added), pipeline.repeats(added)
    if not n:
        flash(request, "!Choose at least one sample.")
        return go("/admin")
    text = f"{n} sample{'' if n == 1 else 's'} added to the inbox. "
    if len(firsts) < n:
        text += f"{len(firsts)} of them will be held, because the business is already here. The agents work through the rest one or two at a time." if firsts else "The agents work through them one or two at a time."
    else:
        text += f"This business is already here as {firsts[0]['ref']}, so it will be held as a repeat." if n == 1 else "These businesses are already here, so they will be held as repeats."
    flash(request, text, "/held" if firsts else "")
    return go("/admin")


@app.post("/admin/person")
def admin_person(request: Request, user: Annotated[dict, role("super")], id: Annotated[int, Form()], name: Text, title: Text, active: Text = "", limit: Text = "", password: Text = ""):
    actions.save_user(user, id, bool(active), limit, name, title, password)
    flash(request, "Saved.")
    return go("/admin#people")


@app.post("/admin/person/new")
def admin_new_person(request: Request, user: Annotated[dict, role("super")], name: Text, title: Text, email: Text, kind: Text, password: Text, limit: Text = ""):
    actions.add_user(user, name, title, email, kind, password, limit)
    flash(request, f"{name.strip()} can now sign in as {ROLE[kind].lower()}.")
    return go("/admin#people")


@app.post("/admin/guide")
async def admin_guide(request: Request, user: Annotated[dict, role("super")]):
    from starlette.concurrency import run_in_threadpool
    form = await request.form()
    v = await run_in_threadpool(actions.publish_guide, user, dict(form), str(form.get("note", "")))
    await run_in_threadpool(flash, request, f"Version {v} is published. New submissions use it. Earlier decisions keep the version they were made under.")
    return go("/admin#guide")


@app.post("/admin/broker")
def admin_broker(request: Request, user: Annotated[dict, role("super")], name: Text, domain: Text):
    domain = domain.strip().lower().lstrip("@")
    if not name.strip() or not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", domain) or domain in phishing.PERSONAL:
        raise NotAllowed("Enter a name and the broker's own domain. Personal mail services cannot be a known broker.")
    q("insert into brokers(name,domain) values (%s,%s) on conflict (domain) do update set name=excluded.name", [name.strip(), domain])
    audit(user, "Broker added", detail={"name": name, "domain": domain})
    return go("/admin#inbox")


@app.post("/admin/inbox")
def admin_inbox(request: Request, user: Annotated[dict, role("super")], address: Text = ""):
    address = address.strip()
    if address and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address):
        raise NotAllowed("Enter a full email address.")
    set_setting("inbox_address", address)
    audit(user, "Inbox address changed", detail={"address": address})
    flash(request, "Saved.")
    return go("/admin#inbox")


@app.post("/admin/reset")
def admin_reset(request: Request, user: Annotated[dict, role("super")], sure: Text = ""):
    if sure.strip().lower() != "clear":
        raise NotAllowed('Type "clear" to confirm.')
    actions.reset_demo(user)
    flash(request, "Cleared. People, limits, brokers and guides were kept.")
    return go("/admin")


@app.get("/admin/quality")
def quality(request: Request, user: Annotated[dict, role("super", "authority")]):
    rows = []
    for x in inbox.samples():
        e = one("""select * from emails where sample_key=%s and (submission_id is not null or not signals @> '[{"id": "repeat"}]') order by id desc limit 1""", [x["key"]])  # loaded twice: the first one counts
        r: dict[str, Any] = {"x": x, "tests": [], "ref": None, "state": "Not loaded"}
        if e:
            want = x["expect"]
            if want.get("verdict") == "held":
                r["state"] = "Waiting" if e["verdict"] == "pending" else "Checked"
                if e["verdict"] != "pending":
                    r["tests"].append(("Held before any agent opened it", e["checked_at"] is not None and e["submission_id"] is None or e["verdict"] == "released", e["verdict"]))
            else:
                s = one("select * from submissions where email_id=%s", [e["id"]])
                r["state"] = "Held by mistake" if e["verdict"] == "held" else "Waiting" if not s or s["stage"] in pipeline.AGENT_STAGES else "Stopped early" if s["stage"] == "failed" else "Waiting for a choice of broker" if s["stage"] == "hold" else "Checked"
                if e["verdict"] == "held":
                    r["tests"].append(("Email let through", False, "held"))
                if s and r["state"] in ("Checked", "Stopped early", "Waiting for a choice of broker"):
                    r["ref"] = s["ref"]
                    rec = one("select outcome from recommendations where submission_id=%s order by id desc limit 1", [s["id"]])
                    kinds = {f["kind"] for f in q("select kind from findings where submission_id=%s", [s["id"]])}
                    got = rec["outcome"] if rec else "none"
                    if s["stage"] != "hold":  # no recommendation yet, on purpose
                        r["tests"].append((f"Recommends {' or '.join(OUTCOME[o].lower() for o in want['outcome'])}", got in want["outcome"], OUTCOME.get(got, got)))
                    for k in want["kinds"]:
                        r["tests"].append((f"Raises a finding about: {k}", k in kinds, "yes" if k in kinds else "no"))
                    r["tests"].append((f"Insured value is {money(want['tiv'])}", s["tiv"] == want["tiv"], money(s["tiv"])))
                    bad = must("select count(*) n from extracted_values where submission_id=%s and check_result='unverified'", [s["id"]])["n"]
                    r["tests"].append(("Every value has a matching source", bad == 0, f"{bad} unmatched"))
        rows.append(r)
    tests = [t for r in rows for t in r["tests"]]
    return page(request, "quality.html", user, rows=rows, passed=sum(bool(t[1]) for t in tests), total=len(tests))


@app.get("/policy-system")
def policy_page(request: Request, user: Person):
    return templates.TemplateResponse(request, "policy_system.html", {"policies": q("select * from policy_system_full.policies order by effective desc"), "rows": part(request, "page", must("select count(*) n from policy_system_full.submissions")["n"], lambda limit, offset: q("select * from policy_system_full.submissions order by updated_at desc, record_no desc limit %s offset %s", [limit, offset]))})


# --- background work ---------------------------------------------------------------------------------------------------

@app.post("/api/tick")
def tick(user: Person):
    result = pipeline.tick()
    return {**result, "version": must("select coalesce(max(id),0) v from audit_events")["v"]}


@app.get("/api/version")
def version(user: Person):
    return {"version": must("select coalesce(max(id),0) v from audit_events")["v"]}


@app.post("/api/inbound")
async def inbound(request: Request):
    """Optional Resend webhook, so mail is read even when nobody has the site open."""
    from starlette.concurrency import run_in_threadpool
    secret, body = os.environ.get("RESEND_WEBHOOK_SECRET"), await request.body()
    if not secret:
        raise HTTPException(404)
    mid, ts, sigs = (request.headers.get(f"svix-{h}", "") for h in ("id", "timestamp", "signature"))
    want = b64encode(hmac.new(b64decode(secret.removeprefix("whsec_")), f"{mid}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
    fresh = ts.isdigit() and abs(time.time() - int(ts)) < 300
    if not fresh or not any(hmac.compare_digest(want, s.split(",", 1)[-1]) for s in sigs.split()):
        raise HTTPException(401, "Bad signature")
    event = json.loads(body)
    if event.get("type") == "email.received":
        await run_in_threadpool(inbox.fetch, event["data"]["email_id"])
        await run_in_threadpool(pipeline.tick)
    return {"ok": True}


@app.api_route("/full", methods=["GET", "POST"])
@app.api_route("/full/{path:path}", methods=["GET", "POST"])
def old_address(path: str = ""):
    """The site used to live at /full. Links from then still work."""
    return RedirectResponse("/" + path.lstrip("/"), 307)
