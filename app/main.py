"""The web app: pages people see, and the actions behind their buttons."""
import json
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from starlette.middleware.sessions import SessionMiddleware

from . import accuracy, actions, config, db, files, guide, parse, pipeline
from . import case as cases
from .config import LEVEL_NAMES, PEOPLE, Person
from .db import connect, many, one
from .fields import FIELDS, GROUPS, LABELS

HERE = Path(__file__).parent
SAMPLES = config.ROOT / "samples"


@asynccontextmanager
async def start(app):
    if config.ON_VERCEL and not (config.DEMO_PASSWORD and config.SESSION_SECRET):
        raise RuntimeError("Set DEMO_PASSWORD and SESSION_SECRET in Vercel's environment variables.")
    db.set_up()
    yield


app = FastAPI(title="Tarnfield submissions", lifespan=start, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=config.SESSION_SECRET or secrets.token_hex(32), same_site="lax", https_only=config.ON_VERCEL, max_age=60 * 60 * 24 * 14)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters |= dict(money=parse.money, short_money=parse.short_money, day=parse.day, source=cases.source,
                              when=lambda t: Markup(f'<time datetime="{t.isoformat()}">{t.astimezone(timezone.utc):%b %d, %H:%M} UTC</time>'))     # app.js shows it in the reader's time zone
templates.env.globals |= dict(source=cases.source, PEOPLE=PEOPLE, LEVEL_NAMES=LEVEL_NAMES, FIELDS=FIELDS, LABELS=LABELS, RULES=guide.RULES, show=parse.show)


# ---------- signing in ----------
class SignIn(Exception):
    pass


def signed_in(request: Request) -> Person:
    person = PEOPLE.get(request.session.get("person"))
    if person is None:
        raise SignIn()
    return person


Me = Annotated[Person, Depends(signed_in)]


def came_from(request):
    """The page the person was on, as a path on this site only."""
    path = urlsplit(request.headers.get("referer", "")).path
    return path if path.startswith("/") and not path.startswith("//") and path != "/sign-in" else "/"


@app.exception_handler(SignIn)
def to_sign_in(request, _):
    return RedirectResponse("/sign-in", 303)


@app.exception_handler(actions.NotAllowed)
def refused(request, error):
    request.session["notice"] = str(error)
    return RedirectResponse(came_from(request), 303)


@app.exception_handler(404)
def not_found(request, _):
    return page(request, "message.html", None, title="Not found", text="There is nothing at this address.", status_code=404)


def page(request, name, person, status_code=200, **context):
    with connect() as c:
        working = [r["id"] for r in many(c, "SELECT id FROM submission WHERE status = 'working' ORDER BY received_at LIMIT 10")] if person and person.id not in config.READ_ONLY else []
    return templates.TemplateResponse(request, name, dict(context, me=person, working=working, notice=request.session.pop("notice", None), path=request.url.path), status_code=status_code)


@app.get("/sign-in", response_class=HTMLResponse)
def sign_in_page(request: Request):
    return page(request, "sign_in.html", None, needs_password=bool(config.DEMO_PASSWORD))


@app.post("/sign-in")
def sign_in(request: Request, person: Annotated[str, Form()], password: Annotated[str, Form()] = ""):
    if config.DEMO_PASSWORD and not request.session.get("person") and not secrets.compare_digest(password.encode(), config.DEMO_PASSWORD.encode()):
        request.session["notice"] = "That password isn't right."
        return RedirectResponse("/sign-in", 303)
    if person in PEOPLE:
        request.session["person"] = person
    return RedirectResponse(came_from(request), 303)


@app.post("/sign-out")
def sign_out(request: Request):
    request.session.clear()
    return RedirectResponse("/sign-in", 303)


# ---------- the queue ----------
SECTIONS = [("decide", "Needs a decision", "The agents are done. An underwriter decides."),
            ("answer", "Needs an answer", "Something is missing or doesn't agree. An assistant or underwriter deals with it."),
            ("broker", "Waiting for the broker", "A message was sent. The reply reopens the submission."),
            ("agents", "Agents are working", "Nothing to do yet."),
            ("done", "Finished", "Decided or closed.")]
WHERE = {"ready": "decide", "referred": "decide", "stopped": "answer", "failed": "answer", "waiting": "broker", "working": "agents", "decided": "done", "closed": "done"}
SORTS = {"oldest": ("Oldest first", lambda s: s["received_at"]), "start": ("Policy start date", lambda s: (s["start_date"] or date.max, s["received_at"])),
         "broker": ("Broker", lambda s: ((s["broker_company"] or "~").lower(), s["received_at"]))}


@app.get("/", response_class=HTMLResponse)
def queue(request: Request, me: Me, sort: str = "oldest"):
    sort = sort if sort in SORTS else "oldest"
    with connect() as c:
        rows = many(c, """SELECT s.*, (SELECT outcome FROM advice a WHERE a.submission_id = s.id ORDER BY id DESC LIMIT 1) AS outcome,
                          (SELECT action FROM decision d WHERE d.submission_id = s.id ORDER BY id DESC LIMIT 1) AS decided,
                          (SELECT count(*) FROM finding f WHERE f.submission_id = s.id AND f.blocks) AS open_items FROM submission s""")
    today = datetime.now(timezone.utc).date()
    for r in rows:
        r["days_left"] = (r["start_date"] - today).days if r["start_date"] else None
        r["urgent"] = r["days_left"] is not None and r["days_left"] <= config.URGENT_DAYS and WHERE[r["status"]] != "done"
        r["mine"] = WHERE[r["status"]] == "decide" and me.level > 0 and r["level"] == me.level
        r["what"] = what_next(r)
    rows.sort(key=SORTS[sort][1])
    groups = [(key, title, text, [r for r in rows if WHERE[r["status"]] == key]) for key, title, text in SECTIONS]
    return page(request, "queue.html", me, groups=groups, sort=sort, sorts=SORTS, empty=not rows)


STEP_WORDS = {"intake": "Labelling the pages", "reading": "Reading the documents", "checking": "Checking the facts", "advising": "Writing the recommendation"}


def what_next(s):
    if s["status"] == "working":
        return STEP_WORDS.get(s["step"], "Working")
    if s["status"] == "stopped":
        return {"broker": "Two brokers sent this business", "duplicate": "May already be in the queue", "value": "Two insured values disagree",
                "missing": "Something is missing"}[s["stop"]] + (f" ({s['open_items']} open)" if s["open_items"] > 1 else "")
    return {"waiting": "Asked the broker", "ready": f"Recommendation: {(s['outcome'] or '').lower()}", "referred": f"Referred to the {LEVEL_NAMES.get(s['level'], 'next level').lower()}",
            "decided": {"Quote": "Quoted", "Decline": "Declined"}.get(s["decided"], "Decided"), "closed": "Closed", "failed": "A step failed"}[s["status"]]


# ---------- the inbox stand-in ----------
def sample_emails():
    key = {s["id"]: s for s in json.loads((SAMPLES / "answer_key.json").read_text())}
    out = []
    for path in sorted((SAMPLES / "emails").glob("*.eml"), key=lambda p: p.stem):
        info, mail = key.get(path.stem), files.open_email(path.read_bytes())
        out.append(dict(id=path.stem, title=info["title"] if info else "Restaurant group: the broker's reply", shows=info["shows"] if info else "Sends the new claims report that Tarnfield asks for",
                        sender=mail["name"], subject=mail["subject"], message_id=mail["message_id"], reply_to=mail["reply_to"], files=[n for n, _ in mail["attachments"]]))
    return out


@app.get("/inbox", response_class=HTMLResponse)
def inbox(request: Request, me: Me):
    with connect() as c:
        received = {r["message_id"]: r["submission_id"] for r in many(c, "SELECT message_id, submission_id FROM file WHERE message_id IS NOT NULL")}
    return page(request, "inbox.html", me, samples=sample_emails(), received=received)


def _can_receive(me):
    if me.id in config.READ_ONLY:
        raise actions.NotAllowed("Compliance can read everything but can't add submissions.")


@app.post("/inbox/sample")
def receive_sample(me: Me, id: Annotated[str, Form()]):
    _can_receive(me)
    ids = [s["id"] for s in sample_emails()] if id == "all" else [id]
    known = {s["id"]: s for s in sample_emails()}
    for i in ids:
        if i in known and not (id == "all" and known[i]["reply_to"]):
            sid = pipeline.receive((SAMPLES / "emails" / f"{i}.eml").read_bytes())
    return RedirectResponse("/" if id == "all" else f"/submissions/{sid}" if id in known else "/inbox", 303)


@app.post("/inbox/upload")
def receive_upload(me: Me, uploads: list[UploadFile], text: Annotated[str, Form()] = "", sender: Annotated[str, Form()] = ""):
    _can_receive(me)
    attachments = _read_uploads(uploads)
    if not attachments and not text.strip():
        raise actions.NotAllowed("Choose at least one file.")
    if len(attachments) == 1 and attachments[0][0].lower().endswith(".eml"):
        sid = pipeline.receive(attachments[0][1])
    else:
        sid = pipeline.receive_files(attachments, text, sender or me.name)
    return RedirectResponse(f"/submissions/{sid}", 303)


def _read_uploads(uploads):
    out = [(u.filename, u.file.read()) for u in uploads if u.filename]
    if sum(len(d) for _, d in out) > config.MAX_UPLOAD:
        raise actions.NotAllowed("These files are over 4 MB together, which is the most this demo's host accepts at once.")
    return out


@app.post("/demo/reset")
def reset(request: Request, me: Me):
    _can_receive(me)
    with connect() as c:
        c.execute("TRUNCATE submission, business, file, page, fact, finding, advice, message, decision, event, policy_record RESTART IDENTITY CASCADE")
        for name, first in (("submission_number", 2050), ("business_number", 411), ("policy_record_number", 7001)):
            c.execute(f"ALTER SEQUENCE {name} RESTART WITH {first}")
        from . import policy_system
        policy_system.add_old_records(c)
    request.session["notice"] = "The demo is empty again. Receive the sample emails to start over."
    return RedirectResponse("/inbox", 303)


# ---------- one submission ----------
def load(c, sid):
    """Everything the submission page and the record show."""
    s = one(c, "SELECT * FROM submission WHERE id = %s", sid)
    if s is None:
        raise HTTPException(404)
    get = lambda sql: many(c, sql, sid)  # noqa: E731
    pages = get("""SELECT p.id, p.file_id, p.number, p.title, p.form, p.label, p.why, p.content, p.width, p.height, f.name AS file_name, f.version
                   FROM page p JOIN file f ON f.id = p.file_id WHERE f.submission_id = %s ORDER BY f.id, p.number""")
    return dict(s=s, case=cases.load(c, s), pages=pages,
                files=get("SELECT id, version, name, kind, inside, set_aside, read_at, length(data) AS size FROM file WHERE submission_id = %s ORDER BY id"),
                findings=get("SELECT * FROM finding WHERE submission_id = %s ORDER BY blocks DESC, id"),
                history=get("SELECT f.*, p.label, p.title AS page_title, p.form, fi.name AS file_name FROM fact f LEFT JOIN page p ON p.id = f.page_id LEFT JOIN file fi ON fi.id = p.file_id WHERE f.submission_id = %s ORDER BY f.id"),
                advice=actions.latest_advice(c, s), all_advice=get("SELECT * FROM advice WHERE submission_id = %s ORDER BY id"),
                messages=get("SELECT * FROM message WHERE submission_id = %s ORDER BY id"), decisions=get("SELECT * FROM decision WHERE submission_id = %s ORDER BY id"),
                events=get("SELECT * FROM event WHERE submission_id = %s ORDER BY id"),
                business=one(c, "SELECT * FROM business WHERE id = %s", s["business_id"]) if s["business_id"] else None)


@app.get("/submissions/{sid}", response_class=HTMLResponse)
def submission(request: Request, me: Me, sid: str):
    with connect() as c:
        d = load(c, sid)
        s = d["s"]
        others = [o for o in actions.rivals(c, s) if o["id"] != sid] if s["stop"] == "broker" else [one(c, "SELECT * FROM submission WHERE id = %s", s["linked_to"])] if s["stop"] == "duplicate" else []
        compare = []
        if others:
            for o in [s, *others]:
                k = cases.load(c, o)
                compare.append(dict(s=o, value=k.insured_value(), start=k.value("start_date"), signed=k.value("signed_date"), claims=k.value("claims_report_date"),
                                    documents=[f["name"] for f in many(c, "SELECT name FROM file WHERE submission_id = %s AND kind <> 'email' ORDER BY id", o["id"])],
                                    missing=one(c, "SELECT count(*) AS n FROM finding WHERE submission_id = %s AND kind = 'missing'", o["id"])["n"]))
    case, advice = d["case"], d["advice"]
    current = advice and s["status"] in ("ready", "referred", "decided")
    can = {a: actions.may(me, advice, a) for a in ("Quote", "Decline", "Refer")} if current else {}
    spots = {f["id"]: dict(page=f["page_id"], place=f["place"], box=f["box"], quote=f["quote"], source=cases.source(f), matched=f["matched"]) for f in d["history"] if f["page_id"]}
    editable = me.id not in config.READ_ONLY and (s["status"] in ("stopped", "waiting", "ready", "referred") or (s["status"], s["step"]) == ("working", "advising"))
    today = datetime.now(timezone.utc).date()
    return page(request, "submission.html", me, **d, can=can, current=current, compare=compare, spots=spots, editable=editable, facts={f["id"]: f for f in d["history"]},
                options=case.insured_values(), business_groups=business_groups(case), building_rows=building_rows(case), days_left=(s["start_date"] - today).days if s["start_date"] else None,
                draft=next((m for m in reversed(d["messages"]) if m["status"] == "draft"), None), what=what_next(dict(s, outcome=advice["outcome"] if advice else "", decided=d["decisions"][-1]["action"] if d["decisions"] else None,
                                                                                                                open_items=sum(f["blocks"] for f in d["findings"]))), steps=progress(s))


def progress(s):
    names = [("intake", "Label"), ("reading", "Read"), ("checking", "Check"), ("answer", "Answer"), ("advising", "Advise"), ("decide", "Decide")]
    if s["status"] in ("decided", "closed"):
        at = len(names)
    elif s["status"] in ("ready", "referred"):
        at = 5
    elif s["status"] in ("stopped", "waiting"):
        at = 3
    else:
        at = {"intake": 0, "reading": 1, "checking": 2, "advising": 4}.get(s["step"], 0)
    who = {"answer": "Person", "decide": "Person"}
    return [dict(name=n, who=who.get(k, "Agent"), state="done" if i < at else "now" if i == at else "next") for i, (k, n) in enumerate(names)]


def business_groups(case):
    out = []
    for g in GROUPS:
        rows = [(spec, case.fact(k), len(case.business.get(k, []))) for k, spec in FIELDS.items() if spec.group == g and k in case.business]
        if rows:
            out.append((g, rows))
    return out


def building_rows(case):
    return [(spec, [case.fact(k, b) for b in case.buildings]) for k, spec in FIELDS.items() if spec.scope == "building" and k != "address" and any(k in b for b in case.buildings.values())]


@app.post("/submissions/{sid}/run")
def run(me: Me, sid: str):
    if me.id in config.READ_ONLY:
        raise HTTPException(403)
    s = pipeline.run_next(sid)
    if s is None:
        raise HTTPException(404)
    return s


@app.get("/pages/{page_id}/image")
def page_image(me: Me, page_id: int):
    with connect() as c:
        p = one(c, "SELECT image FROM page WHERE id = %s", page_id)
    if p is None or p["image"] is None:
        raise HTTPException(404)
    return Response(bytes(p["image"]), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/files/{file_id}")
def original(me: Me, file_id: int):
    with connect() as c:
        f = one(c, "SELECT name, data, kind FROM file WHERE id = %s", file_id)
    if f is None or f["data"] is None:
        raise HTTPException(404)
    if len(f["data"]) > 4_300_000:
        raise actions.NotAllowed("That file is too large for this demo's host to send back. Its pages are shown here.")
    name = f["name"] + (".eml" if f["kind"] == "email" else "")
    return Response(bytes(f["data"]), media_type="application/octet-stream", headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}", "X-Content-Type-Options": "nosniff"})


# ---------- what people do ----------
Text = Annotated[str, Form()]


def back(sid, anchor=""):
    return RedirectResponse(f"/submissions/{sid}{anchor}", 303)


@app.post("/submissions/{sid}/fact")
def fact(me: Me, sid: str, field: Text, value: Text, note: Text, building: Text = ""):
    with connect() as c:
        actions.correct_fact(c, sid, me, field, building, value, note)
    return back(sid)


@app.post("/submissions/{sid}/label")
def label(me: Me, sid: str, page_id: Annotated[int, Form()], label: Text):
    with connect() as c:
        actions.relabel(c, sid, me, page_id, label)
    return back(sid)


@app.post("/submissions/{sid}/value")
def settle(me: Me, sid: str, value: Annotated[int, Form()], reason: Text = ""):
    with connect() as c:
        actions.settle_value(c, sid, me, value, reason)
    return back(sid)


@app.post("/submissions/{sid}/without")
def without(me: Me, sid: str, item: Text, reason: Text = ""):
    with connect() as c:
        actions.go_without(c, sid, me, item, reason)
    return back(sid)


@app.post("/submissions/{sid}/broker")
def broker(me: Me, sid: str, chosen: Text, reason: Text = ""):
    with connect() as c:
        s = one(c, "SELECT * FROM submission WHERE id = %s", sid)
        if s is None or chosen not in [r["id"] for r in actions.rivals(c, s)]:
            raise actions.NotAllowed("Choose one of the brokers.")
        actions.choose_broker(c, chosen, me, reason)
    return back(chosen)


@app.post("/submissions/{sid}/duplicate")
def duplicate(me: Me, sid: str, choice: Text, reason: Text = ""):
    with connect() as c:
        target = actions.join(c, sid, me) if choice == "join" else actions.keep_separate(c, sid, me, reason) or sid
    return back(target)


@app.post("/submissions/{sid}/message")
def message(me: Me, sid: str, subject: Text, body: Text):
    with connect() as c:
        actions.send_message(c, sid, me, subject, body)
    return back(sid)


@app.post("/submissions/{sid}/files")
def more_files(me: Me, sid: str, uploads: list[UploadFile], text: Text = ""):
    attachments = _read_uploads(uploads)
    if not attachments and not text.strip():
        raise actions.NotAllowed("Choose a file or paste the broker's reply.")
    with connect() as c:
        actions.add_files(c, sid, me, attachments, text)
    return back(sid)


@app.post("/submissions/{sid}/again")
def again(me: Me, sid: str):
    with connect() as c:
        actions.try_again(c, sid, me)
    return back(sid)


@app.post("/submissions/{sid}/decide")
def decide(me: Me, sid: str, action: Text, advice_id: Annotated[int, Form()], reason: Text = ""):
    with connect() as c:
        actions.decide(c, sid, me, action, reason, advice_id)
    return back(sid)


# ---------- the record ----------
@app.get("/submissions/{sid}/record", response_class=HTMLResponse)
def record(request: Request, me: Me, sid: str):
    with connect() as c:
        d = load(c, sid)
    return page(request, "record.html", me, **d, business_groups=business_groups(d["case"]), building_rows=building_rows(d["case"]), facts={f["id"]: f for f in d["history"]})


@app.get("/submissions/{sid}/record.json")
def record_json(me: Me, sid: str):
    with connect() as c:
        d = load(c, sid)
    case = d.pop("case")
    d.pop("advice")
    d["submission"], d["insured_values_found"], d["recommendations"], d["facts"] = d.pop("s"), case.insured_values(), d.pop("all_advice"), d.pop("history")
    body = json.dumps(d, default=lambda v: float(v) if type(v).__name__ == "Decimal" else str(v), indent=2, ensure_ascii=False)
    return Response(body, media_type="application/json", headers={"Content-Disposition": f'attachment; filename="{sid}-record.json"'})


# ---------- other pages ----------
@app.get("/businesses/{bid}", response_class=HTMLResponse)
def business(request: Request, me: Me, bid: str):
    from . import policy_system
    with connect() as c:
        b = one(c, "SELECT * FROM business WHERE id = %s", bid)
        if b is None:
            raise HTTPException(404)
        rows = many(c, "SELECT s.*, (SELECT action FROM decision d WHERE d.submission_id = s.id ORDER BY id DESC LIMIT 1) AS decided, '' AS outcome, 0 AS open_items FROM submission s WHERE business_id = %s ORDER BY received_at DESC", bid)
        records = [r for r in policy_system.read(c, b["tax_id"], b["name"], b["address"]) if "tax ID" in r["why"] or len(r["why"]) == 2]
    return page(request, "business.html", me, b=b, rows=[dict(r, what=what_next(r)) for r in rows], records=records)


@app.get("/policy-system", response_class=HTMLResponse)
def policy_page(request: Request, me: Me):
    with connect() as c:
        return page(request, "policy.html", me, records=many(c, "SELECT * FROM policy_record ORDER BY created_at DESC, id DESC"))


@app.get("/guide", response_class=HTMLResponse)
def guide_page(request: Request, me: Me):
    sections = {}
    for r in guide.RULES.values():
        sections.setdefault(r["section"], []).append(r)
    return page(request, "guide.html", me, sections=sections)


@app.get("/accuracy", response_class=HTMLResponse)
def accuracy_page(request: Request, me: Me):
    with connect() as c:
        return page(request, "accuracy.html", me, **accuracy.measure(c))


@app.get("/api/keep-alive")
def keep_alive(request: Request):
    """Vercel calls this once a day, so the free database isn't paused for being idle."""
    if config.CRON_SECRET and not secrets.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {config.CRON_SECRET}".encode()):
        raise HTTPException(403)
    with connect() as c:
        return JSONResponse({"ok": True, "submissions": one(c, "SELECT count(*) AS n FROM submission")["n"]})
