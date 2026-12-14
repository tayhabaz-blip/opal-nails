"""Booking server for Nail Studio by Opal Ben Moha.

Customers book without logging in. The server is the only place that knows
names and phone numbers: the public endpoints return busy time ranges only.
Opal manages everything from the admin panel with a password.
"""
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, asynccontextmanager
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request, Depends, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field

import sms
import push

log = logging.getLogger("opal")
logging.basicConfig(level=logging.INFO)

TZ = ZoneInfo("Asia/Jerusalem")
DB_PATH = os.environ.get("DB_PATH", "opal.db")
GALLERY_DIR = os.environ.get("GALLERY_DIR", os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "gallery"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
SECRET_KEY = os.environ.get("SECRET_KEY", "")  # when not set, one is created on the disk at startup
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get(
    "ALLOWED_ORIGINS", "https://opal-nails.onrender.com,https://tayhabaz-blip.github.io").split(",") if o.strip()]
REMINDER_HOUR = int(os.environ.get("REMINDER_HOUR", "7"))  # reminders go out from this hour on the day of the booking
STUDIO = "Nail Studio by Opal Ben Moha"
ADDRESS = "אהרון בן יוסף 27, רמלה"
SITE_URL = os.environ.get("SITE_URL", "https://opal-nails.onrender.com").rstrip("/")

STEP = int(os.environ.get("SLOT_STEP", "60"))  # customer start times: on the round hour
MAX_DAYS_AHEAD = 365
TOKEN_DAYS = 30
CANCEL_HOURS = int(os.environ.get("CANCEL_HOURS", "24"))     # free cancellation up to this many hours before
OFFER_MINUTES = int(os.environ.get("OFFER_MINUTES", "60"))   # how long a freed slot is held for the woman on the waitlist
HOLD = ("active", "offer")                                   # statuses that take up time in the diary
DN = ["ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת"]

# The server's own price list. The site shows the same list, but duration and
# price of a booking are always computed here, never taken from the browser.
SERVICES = {
    "anat":    {"name": "מניקור לק ג׳ל מבנה אנטומי", "d": 65,  "p": 150, "f": 0},
    "manirem": {"name": "מניקור + הסרה",               "d": 30,  "p": 90,  "f": 0},
    "feet":    {"name": "לק ג׳ל רגליים",               "d": 60,  "p": 120, "f": 0},
    "feetped": {"name": "לק ג׳ל רגליים + פדיקור כף הרגל ללא סכין", "d": 80, "p": 190, "f": 0},
    "gel":     {"name": "בנייה בג׳ל",                  "d": 120, "p": 330, "f": 1},
    "revtips": {"name": "בנייה בטיפס הפוך",            "d": 120, "p": 380, "f": 0},
    "fill":    {"name": "השלמה",                       "d": 15,  "p": 10,  "f": 0},
}
# Day of week: 0 is Sunday. A day with no entry is closed.
DEFAULT_HOURS = {"0": [8, 17], "1": [8, 18], "2": [8, 17], "3": [8, 18], "4": [8, 17], "5": [8, 13]}
# Colour of each treatment in Opal's diary. She can change them in the settings.
DEFAULT_COLORS = {"anat": "#f7a8c4", "manirem": "#d4c1f7", "feet": "#a6e3b0", "feetped": "#a8d8f5",
                  "gel": "#ffc99e", "revtips": "#f6e08a", "fill": "#d9d3d5"}

PHONE_RE = re.compile(r"^(0|\+?972)\d{8,9}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ---------------------------------------------------------------- database

_lock = threading.Lock()


def connect():
    c = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    return c


@contextmanager
def tx():
    """One write transaction at a time, so two customers can never take the same slot."""
    with _lock:
        c = connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        finally:
            c.close()


def read():
    return connect()


def load_secret(d):
    """Signing key for admin logins. Kept next to the database so logins survive restarts."""
    global SECRET_KEY
    if SECRET_KEY:
        return
    p = os.path.join(d, "secret.key")
    if not os.path.exists(p):
        with open(p, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(p, 0o600)
    with open(p) as f:
        SECRET_KEY = f.read().strip()


def init_db():
    d = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(d, exist_ok=True)
    os.makedirs(GALLERY_DIR, exist_ok=True)
    load_secret(d)
    c = connect()
    try:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS bookings(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, tel TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
            services TEXT NOT NULL, date TEXT NOT NULL, start INTEGER NOT NULL, dur INTEGER NOT NULL,
            price INTEGER NOT NULL, from_price INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL,
            confirm_sent TEXT, reminder_sent TEXT, sms_error TEXT);
        CREATE INDEX IF NOT EXISTS bookings_day ON bookings(date, status);
        CREATE TABLE IF NOT EXISTS waitlist(id TEXT PRIMARY KEY, name TEXT, tel TEXT, date TEXT, services TEXT, dur INTEGER, created_at TEXT);
        CREATE TABLE IF NOT EXISTS reviews(id TEXT PRIMARY KEY, n TEXT, t TEXT, approved INTEGER NOT NULL DEFAULT 0, created_at TEXT);
        CREATE TABLE IF NOT EXISTS vacations(id TEXT PRIMARY KEY, start TEXT, end TEXT, note TEXT);
        CREATE TABLE IF NOT EXISTS gallery(id TEXT PRIMARY KEY, cat TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS push_subs(endpoint TEXT NOT NULL, who TEXT NOT NULL, sub TEXT NOT NULL,
            created_at TEXT, PRIMARY KEY(endpoint, who));
        CREATE TABLE IF NOT EXISTS feed(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, text TEXT,
            bid TEXT, date TEXT);
        """)
        c.execute("INSERT OR IGNORE INTO settings VALUES('hours', ?)", (json.dumps(DEFAULT_HOURS),))
        c.execute("INSERT OR IGNORE INTO settings VALUES('colors', ?)", (json.dumps(DEFAULT_COLORS),))
        add_cols(c, "bookings", {
            "k": "TEXT",              # secret that lets the customer see her own booking
            "wid": "TEXT",            # waitlist entry this booking was offered to
            "offer_until": "TEXT",    # while status is 'offer': the slot is held until then
            "cancelled_at": "TEXT",
            "cancelled_by": "TEXT",   # 'customer' or 'studio'
            "push_reminded": "TEXT"})
        add_cols(c, "waitlist", {
            "start": "INTEGER",       # the hour she wants; NULL on old entries (any time that day)
            "k": "TEXT",
            "status": "TEXT NOT NULL DEFAULT 'waiting'",  # waiting / offered / booked / declined / expired / left
            "svc_ids": "TEXT"})
    finally:
        c.close()
    push.init(d)


def add_cols(c, table, cols):
    have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
    for name, typ in cols.items():
        if name not in have:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")


def get_hours(c):
    return json.loads(c.execute("SELECT v FROM settings WHERE k='hours'").fetchone()["v"])


def get_vacations(c):
    return [dict(r) for r in c.execute("SELECT id, start AS 'from', end AS 'to', note FROM vacations ORDER BY start")]


def new_id(prefix):
    return prefix + secrets.token_hex(6)


def now_il():
    return datetime.now(TZ)


def today_il():
    return now_il().date().isoformat()

# ---------------------------------------------------------------- rate limits

_hits = {}
_hits_lock = threading.Lock()
# Limits for all visitors together. The per-visitor limit depends on the visitor's
# address, which a determined attacker can fake by sending a forged
# X-Forwarded-For header (Render appends to that header and never resets it).
# These caps hold no matter what address is claimed.
GLOBAL_LIMITS = {"login": (30, 900), "book": (150, 3600), "wait": (150, 3600), "rev": (20, 3600)}


def client_ip(req: Request):
    # Cloudflare in front of Render sets CF-Connecting-IP itself and overwrites any
    # value the visitor sent, so it is the trustworthy one when present.
    cf = req.headers.get("cf-connecting-ip", "").strip()
    if cf:
        return cf
    xf = req.headers.get("x-forwarded-for", "")
    return (xf.split(",")[0].strip() if xf else (req.client.host if req.client else "?"))


def _take(k, n, per_s, t):
    q = [x for x in _hits.get(k, []) if t - x < per_s]
    if len(q) >= n:
        _hits[k] = q
        return False
    q.append(t)
    _hits[k] = q
    return True


def limit(req: Request, bucket: str, n: int, per_s: int):
    t = time.time()
    with _hits_lock:
        if len(_hits) > 5000:  # forget visitors with no recent hits, so the table cannot grow without end
            for k in [k for k, v in _hits.items() if not v or t - v[-1] > 3600]:
                del _hits[k]
        ok = _take((bucket, client_ip(req)), n, per_s, t)
        if ok and bucket in GLOBAL_LIMITS:
            ok = _take((bucket, "*"), *GLOBAL_LIMITS[bucket], t)
    if not ok:
        raise HTTPException(429, "יש כרגע עומס, נא לנסות שוב בעוד כמה דקות")

# ---------------------------------------------------------------- admin auth


def _sign(payload: str) -> str:
    return hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_token():
    exp = int(time.time()) + TOKEN_DAYS * 86400
    p = f"admin.{exp}"
    return base64.urlsafe_b64encode(f"{p}.{_sign(p)}".encode()).decode()


def check_token(tok: str) -> bool:
    try:
        raw = base64.urlsafe_b64decode(tok.encode()).decode()
        who, exp, sig = raw.split(".")
        p = f"{who}.{exp}"
        return who == "admin" and hmac.compare_digest(sig, _sign(p)) and int(exp) > time.time()
    except Exception:
        return False


def admin(req: Request):
    if not SECRET_KEY or not ADMIN_PASSWORD:
        raise HTTPException(503, "הניהול לא הוגדר בשרת")
    h = req.headers.get("authorization", "")
    if not (h.startswith("Bearer ") and check_token(h[7:])):
        raise HTTPException(401, "נא להתחבר מחדש")

# ---------------------------------------------------------------- booking rules


def parse_day(s: str) -> date:
    if not DATE_RE.match(s or ""):
        raise HTTPException(400, "תאריך לא תקין")
    try:
        return date.fromisoformat(s)
    except ValueError:
        raise HTTPException(400, "תאריך לא תקין")


def norm_tel(t: str) -> str:
    t = re.sub(r"[\s\-()]", "", t or "")
    if not PHONE_RE.match(t):
        raise HTTPException(400, "נא להזין מספר טלפון תקין")
    return t


def dow(d: date) -> str:
    return str((d.weekday() + 1) % 7)  # Python Monday=0 -> Sunday=0


def busy(c, day: str, exclude=None):
    rows = c.execute("SELECT id, start, dur FROM bookings WHERE date=? AND status IN ('active','offer')", (day,)).fetchall()
    return [(r["start"], r["start"] + r["dur"]) for r in rows if r["id"] != exclude]


def overlaps(ranges, s, e):
    return any(s < b and a < e for a, b in ranges)


def day_open(c, d: date):
    """Returns (open_min, close_min) or None when closed or on vacation."""
    h = get_hours(c).get(dow(d))
    if not h:
        return None
    ds = d.isoformat()
    if c.execute("SELECT 1 FROM vacations WHERE start<=? AND end>=?", (ds, ds)).fetchone():
        return None
    return h[0] * 60, h[1] * 60


def clean(s, n):
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", (s or "").strip())[:n]


LINKISH = re.compile(r"(https?:|www\.|\w\.(com|co|il|net|org|ly|me|io|link|xyz|ru)\b|@)", re.I)


def clean_name(s):
    """The name goes into the SMS the studio sends, so it must not carry a link
    that would turn the studio's message into someone else's scam."""
    name = clean(s, 60)
    if not name:
        raise HTTPException(400, "נא למלא שם")
    if LINKISH.search(name) or re.search(r"\d{3}", name):
        raise HTTPException(400, "נא להזין שם בלבד")
    return name

# ---------------------------------------------------------------- messages


def hhmm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def ddmm(ds):
    y, m, d = ds.split("-")
    return f"{d}/{m}/{y}"


def my_link(b):
    return f"{SITE_URL}/#t={b['id']}.{b['k']}" if b.get("k") else ""


def confirm_text(b):
    link = my_link(b)
    return (f"שלום {b['name']}, התור שלך ב-{STUDIO} נקבע ואושר: "
            f"{ddmm(b['date'])} בשעה {hhmm(b['start'])}. {ADDRESS}, חניה גדולה ממול. "
            + (f"לצפייה או ביטול: {link} " if link else "")
            + f"ביטול ללא חיוב עד {CANCEL_HOURS} שעות לפני התור.")


def cancel_text(b, by_studio):
    who = "בוטל על ידי הסטודיו" if by_studio else "בוטל לבקשתך"
    return (f"שלום {b['name']}, התור שלך ב-{STUDIO} ב{day_name(b['date'])} בשעה {hhmm(b['start'])} {who}. "
            f"לקביעת תור חדש: {SITE_URL}")


def offer_text(b, w):
    return (f"שלום {w['name']}, התפנה התור שחיכית לו ב-{STUDIO}: {day_name(b['date'])} בשעה {hhmm(b['start'])}. "
            f"הוא שמור לך עד {hhmm_dt(b['offer_until'])}. לאישור: {SITE_URL}/#t={w['id']}.{w['k']}")


def day_name(ds):
    d = date.fromisoformat(ds)
    return f"יום {DN[int(dow(d))]} {d.day}/{d.month}"


def hhmm_dt(iso_s):
    return datetime.fromisoformat(iso_s).astimezone(TZ).strftime("%H:%M")


def svc_short(services_json):
    return ", ".join(json.loads(services_json))


def reminder_text(b):
    return (f"שלום {b['name']}, תזכורת לתור שלך היום בשעה {hhmm(b['start'])} ב-{STUDIO}, "
            f"{ADDRESS}. חניה גדולה ממול. מחכים לך!")


def send_and_mark(bid, kind):
    """kind is 'confirm' or 'reminder'. Marks the booking whatever happens, so a message is never sent twice."""
    c = read()
    b = c.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
    c.close()
    if not b or b["status"] != "active":
        return
    if not sms.real():
        # No SMS provider: nothing would reach the customer, so the booking is not marked.
        # Otherwise the panel shows "got a reminder" and Opal skips the WhatsApp one.
        return
    b = dict(b)
    col = "confirm_sent" if kind == "confirm" else "reminder_sent"
    with tx() as w:
        r = w.execute(f"UPDATE bookings SET {col}=? WHERE id=? AND {col} IS NULL", ("sending", bid))
        if r.rowcount == 0:
            return
    text = confirm_text(b) if kind == "confirm" else reminder_text(b)
    try:
        sms.send(b["tel"], text)
        with tx() as w:
            w.execute(f"UPDATE bookings SET {col}=? WHERE id=?", (now_il().isoformat(timespec="seconds"), bid))
    except Exception as e:  # keep the booking; Opal sees the error in the panel
        log.warning("sms %s failed for %s: %s", kind, bid, e)
        with tx() as w:
            w.execute(f"UPDATE bookings SET {col}=?, sms_error=? WHERE id=?", ("failed", str(e)[:200], bid))


# ---------------------------------------------------------------- notifications

_pool = ThreadPoolExecutor(max_workers=3)


def sms_try(tel, text):
    if not sms.real():
        return
    try:
        sms.send(tel, text)
    except Exception as e:
        log.warning("sms failed: %s", e)


def push_to(who, title, body, url="", tag=""):
    """Banner on every phone that asked for notifications about `who`
    ('admin' for Opal, 'b:<booking id>' or 'w:<waitlist id>' for a customer)."""
    if not push.enabled():
        return
    c = read()
    try:
        subs = [(r["endpoint"], json.loads(r["sub"])) for r in
                c.execute("SELECT endpoint, sub FROM push_subs WHERE who=?", (who,))]
    finally:
        c.close()
    payload = {"title": title, "body": body, "url": url or SITE_URL + "/", "tag": tag}
    for ep, sub in subs:
        try:
            push.send(sub, payload)
        except push.GoneError:
            with tx() as w:
                w.execute("DELETE FROM push_subs WHERE endpoint=?", (ep,))
        except Exception as e:
            log.warning("push to %s failed: %s", who, e)


def later(fn, *a):
    """Messages go out after the answer to the browser, so a slow provider never delays her."""
    _pool.submit(_safe, fn, *a)


def _safe(fn, *a):
    try:
        fn(*a)
    except Exception as e:
        log.exception("background %s: %s", getattr(fn, "__name__", fn), e)


def tell_opal(c, kind, title, text, bid=None, ds=None):
    """A line in the live feed of the admin panel, and a banner on Opal's phone.
    Called inside the transaction; the banner goes out when it is committed."""
    c.execute("INSERT INTO feed(ts,kind,text,bid,date) VALUES(?,?,?,?,?)",
              (now_il().isoformat(timespec="seconds"), kind, f"{title} · {text}", bid, ds))
    c.execute("DELETE FROM feed WHERE id <= (SELECT MAX(id) FROM feed) - 300")
    return (push_to, "admin", title, text, SITE_URL + "/?app=admin#admin", "b" + (bid or ""))

# ---------------------------------------------------------------- waitlist offers


def appt_dt(ds, m):
    d = date.fromisoformat(ds)
    return datetime(d.year, d.month, d.day, m // 60, m % 60, tzinfo=TZ)


def offer_free(c, ds, now=None):
    """Called whenever time frees up on day `ds`. The women waiting for an hour that is
    now free get it in the order they joined: the slot is held for the first one for
    OFFER_MINUTES, she gets a message, and if she does not confirm it goes to the next.
    Returns the jobs to run once the transaction is committed."""
    now = now or now_il()
    jobs = []
    if ds < now.date().isoformat():
        return jobs
    oc = day_open(c, date.fromisoformat(ds))
    rows = c.execute("SELECT * FROM waitlist WHERE date=? AND status='waiting' AND start IS NOT NULL"
                     " ORDER BY created_at, rowid", (ds,)).fetchall()
    for w in rows:
        appt = appt_dt(ds, w["start"])
        until = min(now + timedelta(minutes=OFFER_MINUTES), appt - timedelta(minutes=20))
        if until - now < timedelta(minutes=10):  # too late to hold it for her; it stays open to everyone
            c.execute("UPDATE waitlist SET status='expired' WHERE id=?", (w["id"],))
            continue
        if not oc or w["start"] < oc[0] or w["start"] > oc[1]:
            continue
        if overlaps(busy(c, ds), w["start"], w["start"] + w["dur"]):
            continue
        if c.execute("SELECT 1 FROM bookings WHERE tel=? AND date=? AND status IN ('active','offer')",
                     (w["tel"], ds)).fetchone():
            continue  # she already has a booking that day
        bid, bkey = new_id("b"), secrets.token_urlsafe(9)
        ids = json.loads(w["svc_ids"] or "[]")
        price = sum(SERVICES[s]["p"] for s in ids if s in SERVICES)
        frm = int(any(SERVICES[s]["f"] for s in ids if s in SERVICES))
        c.execute("INSERT INTO bookings(id,name,tel,note,services,date,start,dur,price,from_price,status,created_at,k,wid,offer_until)"
                  " VALUES(?,?,?,?,?,?,?,?,?,?,'offer',?,?,?,?)",
                  (bid, w["name"], w["tel"], "", w["services"], ds, w["start"], w["dur"], price, frm,
                   now.isoformat(timespec="seconds"), bkey, w["id"], until.isoformat(timespec="seconds")))
        c.execute("UPDATE waitlist SET status='offered' WHERE id=?", (w["id"],))
        b = dict(c.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone())
        jobs.append((sms_try, w["tel"], offer_text(b, dict(w))))
        jobs.append((push_to, "w:" + w["id"], "התפנה התור שחיכית לו!",
                     f"{day_name(ds)} בשעה {hhmm(w['start'])} · שמור לך עד {hhmm_dt(b['offer_until'])}. לחצי לאישור",
                     f"{SITE_URL}/#t={w['id']}.{w['k']}", "w" + w["id"]))
        jobs.append(tell_opal(c, "offer", "הוצע מרשימת ההמתנה",
                              f"{w['name']} · {day_name(ds)} {hhmm(w['start'])} · שמור עד {hhmm_dt(b['offer_until'])}", bid, ds))
    return jobs


def run_jobs(jobs):
    for j in jobs:
        later(*j)


def expire_offers(now=None):
    now = now or now_il()
    jobs = []
    with tx() as c:
        rows = c.execute("SELECT * FROM bookings WHERE status='offer'").fetchall()
        days = set()
        for b in rows:
            if datetime.fromisoformat(b["offer_until"]) > now:
                continue
            c.execute("UPDATE bookings SET status='offer_expired' WHERE id=?", (b["id"],))
            c.execute("UPDATE waitlist SET status='expired' WHERE id=?", (b["wid"],))
            jobs.append(tell_opal(c, "offer_expired", "ההצעה לא אושרה בזמן",
                                  f"{b['name']} · {day_name(b['date'])} {hhmm(b['start'])}", b["id"], b["date"]))
            days.add(b["date"])
        for ds in sorted(days):
            jobs += offer_free(c, ds, now)
    run_jobs(jobs)


def push_reminders(now: datetime):
    """Morning-of reminder as a phone banner, for customers who turned notifications on. Free, so it
    goes out whether or not there is an SMS provider."""
    if now.hour < REMINDER_HOUR or not push.enabled():
        return
    ds, nm = now.date().isoformat(), now.hour * 60 + now.minute
    c = read()
    try:
        rows = c.execute("SELECT b.* FROM bookings b WHERE date=? AND status='active' AND push_reminded IS NULL"
                         " AND start>? AND EXISTS(SELECT 1 FROM push_subs s WHERE s.who='b:'||b.id)", (ds, nm)).fetchall()
    finally:
        c.close()
    for b in rows:
        with tx() as w:
            if w.execute("UPDATE bookings SET push_reminded=? WHERE id=? AND push_reminded IS NULL",
                         (now.isoformat(timespec="seconds"), b["id"])).rowcount == 0:
                continue
        push_to("b:" + b["id"], "תזכורת לתור היום", f"בשעה {hhmm(b['start'])} ב-{STUDIO}, {ADDRESS}. מחכים לך!",
                f"{SITE_URL}/#t={b['id']}.{b['k']}", "r" + b["id"])


def due_reminders(now: datetime):
    """Bookings that should get today's reminder right now."""
    if now.hour < REMINDER_HOUR:
        return []
    ds = now.date().isoformat()
    nm = now.hour * 60 + now.minute
    c = read()
    rows = c.execute(
        "SELECT id, start, created_at FROM bookings WHERE date=? AND status='active' AND reminder_sent IS NULL",
        (ds,)).fetchall()
    c.close()
    out = []
    for r in rows:
        if r["start"] <= nm:
            continue  # already started
        created = datetime.fromisoformat(r["created_at"])
        if created.date().isoformat() == ds and created.hour >= REMINDER_HOUR:
            continue  # booked this morning after reminder time; the confirmation was enough
        out.append(r["id"])
    return out


async def reminder_loop():
    while True:
        try:
            await asyncio.to_thread(expire_offers)
            await asyncio.to_thread(push_reminders, now_il())
            for bid in due_reminders(now_il()):
                await asyncio.to_thread(send_and_mark, bid, "reminder")
        except Exception as e:
            log.exception("reminder loop: %s", e)
        await asyncio.sleep(60)

# ---------------------------------------------------------------- app


@asynccontextmanager
async def lifespan(app):
    init_db()
    task = asyncio.create_task(reminder_loop()) if os.environ.get("REMINDERS", "1") == "1" else None
    yield
    if task:
        task.cancel()

app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(CORSMiddleware, allow_origins=ALLOWED_ORIGINS, allow_methods=["*"],
                   allow_headers=["authorization", "content-type"], max_age=86400)


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/public")
def public():
    c = read()
    try:
        return {
            "hours": get_hours(c),
            "vacations": [{"from": v["from"], "to": v["to"]} for v in get_vacations(c)],
            "reviews": [{"id": r["id"], "n": r["n"], "t": r["t"]} for r in
                        c.execute("SELECT * FROM reviews WHERE approved=1 ORDER BY created_at")],
            "gallery": [dict(r) for r in c.execute("SELECT id, cat FROM gallery ORDER BY created_at DESC")],
            "services": SERVICES,
            "today": today_il(),
            "sms": sms.real(),
            "step": STEP,
            "cancel_hours": CANCEL_HOURS,
            "offer_minutes": OFFER_MINUTES,
            "push_key": push.PUBLIC_KEY,
        }
    finally:
        c.close()


@app.get("/api/availability")
def availability(start: str, days: int = 7):
    d0 = parse_day(start)
    days = max(1, min(days, 14))
    c = read()
    try:
        return {"busy": {(d0 + timedelta(i)).isoformat(): busy(c, (d0 + timedelta(i)).isoformat())
                         for i in range(days)}}
    finally:
        c.close()


class BookingIn(BaseModel):
    name: str = Field(max_length=80)
    tel: str = Field(max_length=20)
    note: str = Field(default="", max_length=500)
    services: list[str] = Field(max_length=7)
    date: str
    start: int
    terms: bool = False


@app.post("/api/bookings")
async def create_booking(b: BookingIn, req: Request):
    limit(req, "book", 8, 3600)
    name = clean_name(b.name)
    tel = norm_tel(b.tel)
    svc = list(dict.fromkeys(b.services))
    if not svc or any(s not in SERVICES for s in svc):
        raise HTTPException(400, "נא לבחור לפחות טיפול אחד")
    if not b.terms:
        raise HTTPException(400, "נא לאשר את התקנון")
    d = parse_day(b.date)
    now = now_il()
    if d < now.date() or d > now.date() + timedelta(MAX_DAYS_AHEAD):
        raise HTTPException(400, "אי אפשר לקבוע בתאריך הזה")
    dur = sum(SERVICES[s]["d"] for s in svc)
    price = sum(SERVICES[s]["p"] for s in svc)
    frm = int(any(SERVICES[s]["f"] for s in svc))
    if b.start % STEP:
        raise HTTPException(400, "שעה לא תקינה")
    bid = new_id("b")
    bkey = secrets.token_urlsafe(9)
    with tx() as c:
        oc = day_open(c, d)
        if not oc:
            raise HTTPException(409, "הסטודיו סגור ביום הזה")
        if b.start < oc[0] or b.start > oc[1]:  # closing hour = latest start time
            raise HTTPException(409, "השעה מחוץ לשעות הפעילות")
        if d == now.date() and b.start <= now.hour * 60 + now.minute:
            raise HTTPException(409, "השעה הזו כבר עברה")
        if overlaps(busy(c, d.isoformat()), b.start, b.start + dur):
            raise HTTPException(409, "מצטערים, השעה הזו כבר נתפסה. נא לבחור שעה אחרת.")
        c.execute("INSERT INTO bookings(id,name,tel,note,services,date,start,dur,price,from_price,created_at,k)"
                  " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                  (bid, name, tel, clean(b.note, 400), json.dumps([SERVICES[s]["name"] for s in svc], ensure_ascii=False),
                   d.isoformat(), b.start, dur, price, frm, now.isoformat(timespec="seconds"), bkey))
        job = tell_opal(c, "new", "תור חדש נקבע",
                        f"{name} · {day_name(d.isoformat())} {hhmm(b.start)} · {', '.join(SERVICES[s]['name'] for s in svc)}",
                        bid, d.isoformat())
    later(*job)
    later(send_and_mark, bid, "confirm")
    return {"id": bid, "k": bkey, "date": d.isoformat(), "start": b.start, "dur": dur, "price": price, "from": frm}


class MyItem(BaseModel):
    id: str = Field(max_length=20)
    k: str = Field(max_length=40)


class MyIn(BaseModel):
    items: list[MyItem] = Field(max_length=20)


def own(c, table, it):
    """The row, only when the secret matches. Nobody can see or touch someone else's booking."""
    r = c.execute(f"SELECT * FROM {table} WHERE id=?", (it.id,)).fetchone()
    if not r or not r["k"] or not hmac.compare_digest(r["k"], it.k):
        return None
    return r


def my_booking(r):
    st = r["status"]
    return {"id": r["id"], "k": r["k"], "name": r["name"], "services": json.loads(r["services"]),
            "date": r["date"], "start": r["start"], "dur": r["dur"], "price": r["price"],
            "from": r["from_price"], "status": "active" if st == "active" else "cancelled",
            "by": r["cancelled_by"] or ""}


@app.post("/api/my")
def my_bookings(x: MyIn, req: Request):
    """The customer's own bookings and waitlist places, kept on her phone with their secrets."""
    limit(req, "my", 60, 3600)
    out, waits = [], []
    c = read()
    try:
        for it in x.items:
            if it.id.startswith("w"):
                w = own(c, "waitlist", it)
                if not w:
                    continue
                item = {"id": w["id"], "k": w["k"], "date": w["date"], "start": w["start"],
                        "services": json.loads(w["services"] or "[]"), "status": w["status"]}
                if w["status"] in ("offered", "booked"):
                    b = c.execute("SELECT * FROM bookings WHERE wid=? ORDER BY created_at DESC LIMIT 1", (w["id"],)).fetchone()
                    if b:
                        item["offer"] = {"id": b["id"], "k": b["k"], "until": b["offer_until"], "status": b["status"]}
                waits.append(item)
                continue
            r = own(c, "bookings", it)
            if r and r["status"] != "offer":
                out.append(my_booking(r))
        return {"bookings": out, "waits": waits, "today": today_il(), "now": now_il().isoformat(timespec="seconds")}
    finally:
        c.close()


@app.post("/api/my/cancel")
def my_cancel(it: MyItem, req: Request):
    """The customer cancels by herself. Inside CANCEL_HOURS it is still possible, and is
    recorded as a late cancellation (charged by the studio's terms, which she agreed to)."""
    limit(req, "my", 60, 3600)
    now = now_il()
    with tx() as c:
        b = own(c, "bookings", it)
        if not b or b["status"] != "active":
            raise HTTPException(404, "התור לא נמצא או שכבר בוטל")
        appt = appt_dt(b["date"], b["start"])
        if appt <= now:
            raise HTTPException(409, "התור כבר התחיל, לביטול יש לפנות לסטודיו")
        late = appt - now < timedelta(hours=CANCEL_HOURS)
        c.execute("UPDATE bookings SET status=?, cancelled_at=?, cancelled_by='customer' WHERE id=?",
                  ("late_cancel" if late else "cancelled", now.isoformat(timespec="seconds"), b["id"]))
        jobs = [tell_opal(c, "cancel", "ביטול בחיוב (פחות מ־%d שעות)" % CANCEL_HOURS if late else "תור בוטל",
                          f"{b['name']} ביטלה · {day_name(b['date'])} {hhmm(b['start'])} · {svc_short(b['services'])}",
                          b["id"], b["date"])]
        jobs += offer_free(c, b["date"], now)
    b = dict(b)
    jobs += [(sms_try, b["tel"], cancel_text(b, False)),
             (push_to, "b:" + b["id"], "התור בוטל", f"{day_name(b['date'])} בשעה {hhmm(b['start'])} בוטל לבקשתך", SITE_URL + "/", "c" + b["id"])]
    run_jobs(jobs)
    return {"ok": True, "late": late}


class OfferIn(BaseModel):
    id: str = Field(max_length=20)
    k: str = Field(max_length=40)
    accept: bool


@app.post("/api/my/offer")
def my_offer(x: OfferIn, req: Request):
    """She answers the offer of a freed slot she waited for."""
    limit(req, "my", 60, 3600)
    now = now_il()
    with tx() as c:
        w = own(c, "waitlist", x)
        if not w:
            raise HTTPException(404, "לא נמצא")
        b = c.execute("SELECT * FROM bookings WHERE wid=? AND status='offer'", (w["id"],)).fetchone()
        if not b or datetime.fromisoformat(b["offer_until"]) <= now:
            raise HTTPException(410, "מצטערים, הזמן לאישור עבר והתור כבר לא שמור")
        when = f"{w['name']} · {day_name(b['date'])} {hhmm(b['start'])}"
        if x.accept:
            c.execute("UPDATE bookings SET status='active', offer_until=NULL, created_at=? WHERE id=?",
                      (now.isoformat(timespec="seconds"), b["id"]))
            c.execute("UPDATE waitlist SET status='booked' WHERE id=?", (w["id"],))
            jobs = [tell_opal(c, "new", "תור נקבע מרשימת ההמתנה", f"{when} · {svc_short(b['services'])}", b["id"], b["date"])]
        else:
            c.execute("UPDATE bookings SET status='offer_declined' WHERE id=?", (b["id"],))
            c.execute("UPDATE waitlist SET status='declined' WHERE id=?", (w["id"],))
            jobs = [tell_opal(c, "offer_declined", "ויתרה על התור שהוצע", when, b["id"], b["date"])]
            jobs += offer_free(c, b["date"], now)
    run_jobs(jobs)
    if x.accept:
        later(send_and_mark, b["id"], "confirm")
        return {"ok": True, "booking": {"id": b["id"], "k": b["k"], "date": b["date"], "start": b["start"],
                                        "dur": b["dur"], "price": b["price"], "from": b["from_price"]}}
    return {"ok": True}


@app.post("/api/my/wait/leave")
def my_wait_leave(it: MyItem, req: Request):
    limit(req, "my", 60, 3600)
    with tx() as c:
        w = own(c, "waitlist", it)
        if not w:
            raise HTTPException(404, "לא נמצא")
        jobs = []
        if w["status"] == "offered":  # she leaves while a slot is held for her: pass it on
            b = c.execute("SELECT * FROM bookings WHERE wid=? AND status='offer'", (w["id"],)).fetchone()
            if b:
                c.execute("UPDATE bookings SET status='offer_declined' WHERE id=?", (b["id"],))
                jobs += offer_free(c, b["date"])
        c.execute("UPDATE waitlist SET status='left' WHERE id=? AND status IN ('waiting','offered')", (w["id"],))
    run_jobs(jobs)
    return {"ok": True}


class WaitIn(BaseModel):
    name: str = Field(max_length=80)
    tel: str = Field(max_length=20)
    date: str
    start: int | None = None
    services: list[str] = Field(max_length=7)


@app.post("/api/waitlist")
def join_waitlist(w: WaitIn, req: Request):
    limit(req, "wait", 6, 3600)
    name = clean_name(w.name)
    tel = norm_tel(w.tel)
    d = parse_day(w.date)
    now = now_il()
    if d < now.date() or d > now.date() + timedelta(MAX_DAYS_AHEAD):
        raise HTTPException(400, "אי אפשר להירשם לתאריך הזה")
    svc = [s for s in dict.fromkeys(w.services) if s in SERVICES]
    if not svc:
        raise HTTPException(400, "נא לבחור לפחות טיפול אחד")
    dur = sum(SERVICES[s]["d"] for s in svc)
    with tx() as c:
        if w.start is not None:
            oc = day_open(c, d)
            if w.start % STEP or not oc or w.start < oc[0] or w.start > oc[1]:
                raise HTTPException(400, "שעה לא תקינה")
            if appt_dt(d.isoformat(), w.start) <= now:
                raise HTTPException(409, "השעה הזו כבר עברה")
            if not overlaps(busy(c, d.isoformat()), w.start, w.start + dur):
                raise HTTPException(409, "השעה הזו פנויה עכשיו, אפשר לקבוע אותה ישירות")
            old = c.execute("SELECT id, k FROM waitlist WHERE tel=? AND date=? AND start=? AND status='waiting'",
                            (tel, d.isoformat(), w.start)).fetchone()
            if old:
                return {"id": old["id"], "k": old["k"]}
        wid, wkey = new_id("w"), secrets.token_urlsafe(9)
        c.execute("INSERT INTO waitlist(id,name,tel,date,services,dur,created_at,start,k,status,svc_ids)"
                  " VALUES(?,?,?,?,?,?,?,?,?,'waiting',?)",
                  (wid, name, tel, d.isoformat(), json.dumps([SERVICES[s]["name"] for s in svc], ensure_ascii=False),
                   dur, now.isoformat(timespec="seconds"), w.start, wkey, json.dumps(svc)))
        ahead = c.execute("SELECT COUNT(*) n FROM waitlist WHERE date=? AND start IS ? AND status='waiting' AND id!=?",
                          (d.isoformat(), w.start, wid)).fetchone()["n"]
        job = tell_opal(c, "wait", "הצטרפה לרשימת ההמתנה",
                        f"{name} · {day_name(d.isoformat())}" + (f" {hhmm(w.start)}" if w.start is not None else ""),
                        None, d.isoformat())
    later(*job)
    return {"ok": True, "id": wid, "k": wkey, "ahead": ahead}


class SubIn(BaseModel):
    sub: dict
    items: list[MyItem] = Field(default=[], max_length=20)


def check_sub(sub):
    ep = str(sub.get("endpoint", ""))
    keys = sub.get("keys") or {}
    if not ep.startswith("https://") or len(ep) > 1000 or not keys.get("p256dh") or not keys.get("auth"):
        raise HTTPException(400, "מנוי לא תקין")
    return ep, json.dumps({"endpoint": ep, "keys": {"p256dh": str(keys["p256dh"])[:200], "auth": str(keys["auth"])[:100]}})


@app.post("/api/push/subscribe")
def push_subscribe(x: SubIn, req: Request):
    """A customer's phone asks for banners about her own bookings and waitlist places."""
    limit(req, "my", 60, 3600)
    ep, sub = check_sub(x.sub)
    n = 0
    with tx() as c:
        for it in x.items:
            table = "waitlist" if it.id.startswith("w") else "bookings"
            if own(c, table, it):
                c.execute("INSERT OR REPLACE INTO push_subs VALUES(?,?,?,?)",
                          (ep, ("w:" if table == "waitlist" else "b:") + it.id, sub, now_il().isoformat(timespec="seconds")))
                n += 1
    return {"ok": True, "n": n}


class ReviewIn(BaseModel):
    n: str = Field(max_length=60)
    t: str = Field(max_length=600)
    ok: bool = False


@app.post("/api/reviews")
def send_review(r: ReviewIn, req: Request):
    limit(req, "rev", 3, 3600)
    n, t = clean(r.n, 40), clean(r.t, 400)
    if not n or not t:
        raise HTTPException(400, "נא למלא שם והמלצה")
    if not r.ok:
        raise HTTPException(400, "נא לאשר פרסום ההמלצה")
    with tx() as c:
        c.execute("INSERT INTO reviews(id,n,t,approved,created_at) VALUES(?,?,?,0,?)",
                  (new_id("r"), n, t, now_il().isoformat(timespec="seconds")))
    return {"ok": True}


@app.get("/api/gallery/{gid}")
def gallery_image(gid: str):
    if not re.fullmatch(r"g[0-9a-f]{12}", gid):
        raise HTTPException(404)
    p = os.path.join(GALLERY_DIR, gid + ".jpg")
    if not os.path.exists(p):
        raise HTTPException(404)
    with open(p, "rb") as f:
        return Response(f.read(), media_type="image/jpeg", headers={"Cache-Control": "public, max-age=31536000, immutable"})

# ---------------------------------------------------------------- admin endpoints


class LoginIn(BaseModel):
    password: str = Field(max_length=200)


@app.post("/api/admin/login")
def login(x: LoginIn, req: Request):
    limit(req, "login", 6, 900)
    if not SECRET_KEY or not ADMIN_PASSWORD:
        raise HTTPException(503, "הניהול לא הוגדר בשרת")
    if not hmac.compare_digest(x.password.encode(), ADMIN_PASSWORD.encode()):
        raise HTTPException(401, "סיסמה שגויה")
    return {"token": make_token()}


def booking_out(r):
    d = dict(r)
    d["services"] = json.loads(d["services"])
    return d


@app.get("/api/admin/bookings", dependencies=[Depends(admin)])
def admin_bookings(start: str = "", days: int = 0):
    """Without start: every active booking from today on. With start: the active
    bookings of that range (past days included), for the weekly calendar."""
    c = read()
    try:
        if start:
            d0 = parse_day(start)
            d1 = d0 + timedelta(max(1, min(days or 7, 42)) - 1)
            rows = c.execute("SELECT * FROM bookings WHERE date BETWEEN ? AND ? AND status IN ('active','offer') ORDER BY date, start",
                             (d0.isoformat(), d1.isoformat())).fetchall()
        else:
            rows = c.execute("SELECT * FROM bookings WHERE date>=? AND status IN ('active','offer') ORDER BY date, start",
                             (today_il(),)).fetchall()
        out = []
        for r in rows:
            b = booking_out(r)
            if r["status"] == "offer":  # held for someone on the waitlist: Opal can send her the link
                w = c.execute("SELECT id, k FROM waitlist WHERE id=?", (r["wid"],)).fetchone()
                b["link"] = f"{SITE_URL}/#t={w['id']}.{w['k']}" if w else ""
            out.append(b)
        return {"bookings": out, "today": today_il()}
    finally:
        c.close()


class AdminBookingIn(BaseModel):
    name: str = Field(max_length=80)
    tel: str = Field(max_length=20)
    note: str = Field(default="", max_length=500)
    services: list[str] = Field(max_length=7)
    date: str
    start: int


@app.post("/api/admin/bookings", dependencies=[Depends(admin)])
def admin_add_booking(b: AdminBookingIn):
    """Opal books a customer who called or wrote. She may book outside the opening
    hours or on a past day, but never on top of another booking."""
    name = clean_name(b.name)
    tel = norm_tel(b.tel)
    svc = list(dict.fromkeys(b.services))
    if not svc or any(s not in SERVICES for s in svc):
        raise HTTPException(400, "נא לבחור לפחות טיפול אחד")
    d = parse_day(b.date)
    dur = sum(SERVICES[s]["d"] for s in svc)
    if not (0 <= b.start < 24 * 60) or b.start % 5:
        raise HTTPException(400, "שעה לא תקינה")
    if b.start + dur > 24 * 60:
        raise HTTPException(400, "התור חייב להסתיים באותו יום")
    bid, bkey = new_id("b"), secrets.token_urlsafe(9)
    with tx() as c:
        if overlaps(busy(c, d.isoformat()), b.start, b.start + dur):
            raise HTTPException(409, "יש כבר תור בשעה הזו")
        c.execute("INSERT INTO bookings(id,name,tel,note,services,date,start,dur,price,from_price,created_at,k)"
                  " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                  (bid, name, tel, clean(b.note, 400), json.dumps([SERVICES[s]["name"] for s in svc], ensure_ascii=False),
                   d.isoformat(), b.start, dur, sum(SERVICES[s]["p"] for s in svc),
                   int(any(SERVICES[s]["f"] for s in svc)), now_il().isoformat(timespec="seconds"), bkey))
        r = c.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
    out = booking_out(r)
    out["link"] = my_link(out)
    return out


@app.get("/api/admin/customers", dependencies=[Depends(admin)])
def admin_customers(q: str = ""):
    """Earlier customers whose phone or name matches, newest visit first, so Opal
    does not retype a regular customer's details."""
    q = clean(q, 40)
    digits = re.sub(r"\D", "", q)
    if len(digits) < 3 and len(q) < 2:
        return {"customers": []}
    c = read()
    try:
        rows = c.execute(
            "SELECT tel, name, MAX(date) AS last, COUNT(*) AS n FROM bookings"
            " WHERE status!='cancelled' AND (replace(replace(tel,'-',''),' ','') LIKE ? OR name LIKE ?)"
            " GROUP BY tel ORDER BY last DESC LIMIT 6",
            (f"%{digits}%" if len(digits) >= 3 else "\x00", f"%{q}%" if len(q) >= 2 else "\x00")).fetchall()
        out = []
        for r in rows:
            last = c.execute("SELECT name, services FROM bookings WHERE tel=? AND status!='cancelled' ORDER BY date DESC, start DESC LIMIT 1",
                             (r["tel"],)).fetchone()
            out.append({"tel": r["tel"], "name": last["name"], "last": r["last"], "n": r["n"],
                        "services": json.loads(last["services"])})
        return {"customers": out}
    finally:
        c.close()


class CancelIn(BaseModel):
    late: bool = False


@app.post("/api/admin/bookings/{bid}/cancel", dependencies=[Depends(admin)])
def admin_cancel(bid: str, x: CancelIn):
    now = now_il()
    with tx() as c:
        b = c.execute("SELECT * FROM bookings WHERE id=? AND status IN ('active','offer')", (bid,)).fetchone()
        if not b:
            raise HTTPException(404, "התור לא נמצא")
        if b["status"] == "offer":  # Opal releases a slot held for someone on the waitlist
            c.execute("UPDATE bookings SET status='offer_declined' WHERE id=?", (bid,))
            c.execute("UPDATE waitlist SET status='expired' WHERE id=?", (b["wid"],))
        else:
            c.execute("UPDATE bookings SET status=?, cancelled_at=?, cancelled_by='studio' WHERE id=?",
                      ("late_cancel" if x.late else "cancelled", now.isoformat(timespec="seconds"), bid))
        jobs = offer_free(c, b["date"], now)
        offered = [dict(r) for r in c.execute(
            "SELECT name, start FROM bookings WHERE date=? AND status='offer' AND created_at=?",
            (b["date"], now.isoformat(timespec="seconds")))]
    b = dict(b)
    if b["status"] == "active" and appt_dt(b["date"], b["start"]) > now:
        jobs += [(sms_try, b["tel"], cancel_text(b, True)),
                 (push_to, "b:" + bid, "התור שלך בוטל", f"{day_name(b['date'])} בשעה {hhmm(b['start'])} בוטל על ידי הסטודיו",
                  SITE_URL + "/", "c" + bid)]
    run_jobs(jobs)
    return {"ok": True, "text": cancel_text(b, True), "offered": offered, "sms": sms.real()}


class MoveIn(BaseModel):
    date: str
    start: int


@app.post("/api/admin/bookings/{bid}/move", dependencies=[Depends(admin)])
def admin_move(bid: str, x: MoveIn):
    d = parse_day(x.date)
    if not (0 <= x.start < 24 * 60) or x.start % 5:
        raise HTTPException(400, "שעה לא תקינה")
    with tx() as c:
        b = c.execute("SELECT * FROM bookings WHERE id=? AND status='active'", (bid,)).fetchone()
        if not b:
            raise HTTPException(404, "התור לא נמצא")
        if x.start + b["dur"] > 24 * 60:
            raise HTTPException(400, "התור חייב להסתיים באותו יום")
        if overlaps(busy(c, d.isoformat(), exclude=bid), x.start, x.start + b["dur"]):
            raise HTTPException(409, "השעה החדשה תפוסה")
        same_day = b["date"] == d.isoformat()
        c.execute("UPDATE bookings SET date=?, start=?, reminder_sent=CASE WHEN ? THEN reminder_sent ELSE NULL END,"
                  " push_reminded=CASE WHEN ? THEN push_reminded ELSE NULL END WHERE id=?",
                  (d.isoformat(), x.start, same_day, same_day, bid))
        jobs = offer_free(c, b["date"])
    run_jobs(jobs)
    return {"ok": True}


@app.get("/api/admin/waitlist", dependencies=[Depends(admin)])
def admin_waitlist():
    c = read()
    try:
        rows = c.execute("SELECT * FROM waitlist WHERE date>=? AND status IN ('waiting','offered')"
                         " ORDER BY date, start, created_at", (today_il(),)).fetchall()
        out = []
        for r in rows:
            d = dict(r, services=json.loads(r["services"] or "[]"))
            d["link"] = f"{SITE_URL}/#t={r['id']}.{r['k']}" if r["k"] else ""
            if r["status"] == "offered":
                b = c.execute("SELECT id, offer_until FROM bookings WHERE wid=? AND status='offer'", (r["id"],)).fetchone()
                d["until"] = b["offer_until"] if b else None
            out.append(d)
        return {"waitlist": out}
    finally:
        c.close()


@app.delete("/api/admin/waitlist/{wid}", dependencies=[Depends(admin)])
def admin_waitlist_del(wid: str):
    with tx() as c:
        jobs = []
        b = c.execute("SELECT * FROM bookings WHERE wid=? AND status='offer'", (wid,)).fetchone()
        if b:  # a slot was held for her: release it to the next one
            c.execute("UPDATE bookings SET status='offer_declined' WHERE id=?", (b["id"],))
        c.execute("UPDATE waitlist SET status='left' WHERE id=?", (wid,))
        if b:
            jobs = offer_free(c, b["date"])
    run_jobs(jobs)
    return {"ok": True}


@app.get("/api/admin/feed", dependencies=[Depends(admin)])
def admin_feed(after: int = -1):
    """What happened since `after`: new bookings, cancellations, waitlist. The panel asks
    every few seconds and shows a banner for each new line."""
    c = read()
    try:
        last = c.execute("SELECT COALESCE(MAX(id),0) m FROM feed").fetchone()["m"]
        if after < 0:
            return {"last": last, "items": []}
        rows = c.execute("SELECT * FROM feed WHERE id>? ORDER BY id LIMIT 30", (after,)).fetchall()
        return {"last": last, "items": [dict(r) for r in rows]}
    finally:
        c.close()


@app.get("/api/admin/push/key", dependencies=[Depends(admin)])
def admin_push_key():
    return {"key": push.PUBLIC_KEY}


class AdminSubIn(BaseModel):
    sub: dict
    test: bool = True


@app.post("/api/admin/push/subscribe", dependencies=[Depends(admin)])
def admin_push_subscribe(x: AdminSubIn):
    ep, sub = check_sub(x.sub)
    with tx() as c:
        c.execute("INSERT OR REPLACE INTO push_subs VALUES(?,?,?,?)", (ep, "admin", sub, now_il().isoformat(timespec="seconds")))
    if x.test:
        later(push.send, json.loads(sub), {"title": "ההתראות פועלות ✓", "body": "מעכשיו כל תור חדש, ביטול או הרשמה להמתנה יקפצו כאן",
                                           "url": SITE_URL + "/?app=admin#admin", "tag": "test"})
    return {"ok": True}


@app.post("/api/admin/push/unsubscribe", dependencies=[Depends(admin)])
def admin_push_unsubscribe(x: AdminSubIn):
    ep, _ = check_sub(x.sub)
    with tx() as c:
        c.execute("DELETE FROM push_subs WHERE endpoint=? AND who='admin'", (ep,))
    return {"ok": True}


@app.get("/api/admin/colors", dependencies=[Depends(admin)])
def admin_colors():
    c = read()
    try:
        r = c.execute("SELECT v FROM settings WHERE k='colors'").fetchone()
        return {"colors": {**DEFAULT_COLORS, **json.loads(r["v"] if r else "{}")}}
    finally:
        c.close()


class ColorsIn(BaseModel):
    colors: dict[str, str]


@app.put("/api/admin/colors", dependencies=[Depends(admin)])
def admin_colors_set(x: ColorsIn):
    out = {}
    for k, v in x.colors.items():
        if k not in SERVICES or not re.fullmatch(r"#[0-9a-fA-F]{6}", v):
            raise HTTPException(400, "צבע לא תקין")
        out[k] = v.lower()
    with tx() as c:
        c.execute("INSERT OR REPLACE INTO settings VALUES('colors', ?)", (json.dumps({**DEFAULT_COLORS, **out}),))
    return {"ok": True, "colors": {**DEFAULT_COLORS, **out}}


class HoursIn(BaseModel):
    h: dict[str, list[int]]


@app.put("/api/admin/hours", dependencies=[Depends(admin)])
def admin_hours(x: HoursIn):
    out = {}
    for k, v in x.h.items():
        if k not in {"0", "1", "2", "3", "4", "5", "6"} or len(v) != 2 or not (0 <= v[0] < v[1] <= 24):
            raise HTTPException(400, "שעות לא תקינות")
        out[k] = v
    with tx() as c:
        c.execute("UPDATE settings SET v=? WHERE k='hours'", (json.dumps(out),))
    return {"ok": True, "hours": out}


class VacIn(BaseModel):
    start: str = Field(alias="from")
    end: str = Field(alias="to")
    note: str = Field(default="", max_length=100)


@app.get("/api/admin/vacations", dependencies=[Depends(admin)])
def admin_vac_list():
    c = read()
    try:
        return {"vacations": get_vacations(c)}
    finally:
        c.close()


@app.post("/api/admin/vacations", dependencies=[Depends(admin)])
def admin_vac_add(x: VacIn):
    a, b = parse_day(x.start), parse_day(x.end)
    if b < a:
        raise HTTPException(400, "תאריך הסיום לפני תאריך ההתחלה")
    with tx() as c:
        c.execute("INSERT INTO vacations VALUES(?,?,?,?)", (new_id("v"), a.isoformat(), b.isoformat(), clean(x.note, 100)))
        clash = c.execute("SELECT COUNT(*) n FROM bookings WHERE status='active' AND date BETWEEN ? AND ?",
                          (a.isoformat(), b.isoformat())).fetchone()["n"]
    return {"ok": True, "existing_bookings": clash}


@app.delete("/api/admin/vacations/{vid}", dependencies=[Depends(admin)])
def admin_vac_del(vid: str):
    with tx() as c:
        c.execute("DELETE FROM vacations WHERE id=?", (vid,))
    return {"ok": True}


@app.get("/api/admin/reviews", dependencies=[Depends(admin)])
def admin_reviews():
    c = read()
    try:
        return {"reviews": [dict(r) for r in c.execute("SELECT * FROM reviews ORDER BY approved, created_at")]}
    finally:
        c.close()


class AdminReviewIn(BaseModel):
    n: str = Field(max_length=60)
    t: str = Field(max_length=600)


@app.post("/api/admin/reviews", dependencies=[Depends(admin)])
def admin_review_add(x: AdminReviewIn):
    n, t = clean(x.n, 40), clean(x.t, 400)
    if not n or not t:
        raise HTTPException(400, "נא למלא שם והמלצה")
    with tx() as c:
        c.execute("INSERT INTO reviews(id,n,t,approved,created_at) VALUES(?,?,?,1,?)",
                  (new_id("r"), n, t, now_il().isoformat(timespec="seconds")))
    return {"ok": True}


@app.post("/api/admin/reviews/{rid}/approve", dependencies=[Depends(admin)])
def admin_review_approve(rid: str):
    with tx() as c:
        c.execute("UPDATE reviews SET approved=1 WHERE id=?", (rid,))
    return {"ok": True}


@app.delete("/api/admin/reviews/{rid}", dependencies=[Depends(admin)])
def admin_review_del(rid: str):
    with tx() as c:
        c.execute("DELETE FROM reviews WHERE id=?", (rid,))
    return {"ok": True}


GALLERY_CATS = ["בנייה", "מבנה אנטומי", "פרנץ׳", "עיצובים", "פדיקור"]


@app.post("/api/admin/gallery", dependencies=[Depends(admin)])
async def admin_gallery_add(cat: str = Form(...), file: UploadFile = File(...)):
    from PIL import Image, ImageOps
    if cat not in GALLERY_CATS:
        raise HTTPException(400, "קטגוריה לא מוכרת")
    data = await file.read(12 * 1024 * 1024 + 1)
    if len(data) > 12 * 1024 * 1024:
        raise HTTPException(413, "התמונה גדולה מדי")
    try:
        im = Image.open(io.BytesIO(data))
        im = ImageOps.exif_transpose(im).convert("RGB")  # re-encoding drops location data from the photo
    except Exception:
        raise HTTPException(400, "הקובץ אינו תמונה")
    im.thumbnail((1400, 1400))
    gid = "g" + secrets.token_hex(6)
    im.save(os.path.join(GALLERY_DIR, gid + ".jpg"), "JPEG", quality=84, optimize=True)
    with tx() as c:
        c.execute("INSERT INTO gallery VALUES(?,?,?)", (gid, cat, now_il().isoformat(timespec="seconds")))
    return {"id": gid, "cat": cat}


@app.delete("/api/admin/gallery/{gid}", dependencies=[Depends(admin)])
def admin_gallery_del(gid: str):
    if not re.fullmatch(r"g[0-9a-f]{12}", gid):
        raise HTTPException(404)
    with tx() as c:
        c.execute("DELETE FROM gallery WHERE id=?", (gid,))
    try:
        os.remove(os.path.join(GALLERY_DIR, gid + ".jpg"))
    except FileNotFoundError:
        pass
    return {"ok": True}
