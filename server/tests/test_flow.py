import importlib
import os
import sys
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("REMINDERS", "0")
    monkeypatch.setenv("PUSH_PROVIDER", "log")
    import app as m
    m = importlib.reload(m)
    clock = {"now": datetime(2026, 12, 14, 9, 0, tzinfo=m.TZ)}  # Monday morning
    monkeypatch.setattr(m, "now_il", lambda: clock["now"])
    monkeypatch.setattr(m, "later", lambda fn, *a: fn(*a))  # run messages right away
    m.push.SENT.clear()
    with TestClient(m.app) as c:
        tok = c.post("/api/admin/login", json={"password": "pw"}).json()["token"]
        yield m, c, {"authorization": "Bearer " + tok}, clock


SUN = "2026-12-20"


def book(c, name, tel, start, svc=("anat",), d=SUN):
    return c.post("/api/bookings", json={"name": name, "tel": tel, "services": list(svc), "date": d,
                                         "start": start, "terms": True})


def test_round_hours_only(env):
    m, c, adm, _ = env
    assert book(c, "דנה", "0501111111", 16 * 60 + 30).status_code == 400
    r = book(c, "דנה", "0501111111", 16 * 60)
    assert r.status_code == 200
    assert c.get("/api/public").json()["step"] == 60


def test_waitlist_offer_accept(env):
    m, c, adm, clock = env
    b = book(c, "דנה", "0501111111", 16 * 60).json()
    # free hour cannot be waitlisted
    assert c.post("/api/waitlist", json={"name": "נועה", "tel": "0502222222", "date": SUN, "start": 15 * 60,
                                         "services": ["feet"]}).status_code == 409
    w1 = c.post("/api/waitlist", json={"name": "נועה", "tel": "0502222222", "date": SUN, "start": 16 * 60,
                                       "services": ["feet"]}).json()
    w2 = c.post("/api/waitlist", json={"name": "מאיה", "tel": "0503333333", "date": SUN, "start": 16 * 60,
                                       "services": ["feet"]}).json()
    assert w2["ahead"] == 1
    # admin got live banners for the booking and the two waitlist joins
    feed = c.get("/api/admin/feed?after=0", headers=adm).json()["items"]
    assert [f["kind"] for f in feed] == ["new", "wait", "wait"]

    # the customer cancels by herself, more than 24h ahead: free cancellation
    r = c.post("/api/my/cancel", json={"id": b["id"], "k": b["k"]}).json()
    assert r == {"ok": True, "late": False}
    # slot is held for the first on the list, nobody else can book it
    assert book(c, "אחרת", "0504444444", 16 * 60).status_code == 409
    my = c.post("/api/my", json={"items": [{"id": w1["id"], "k": w1["k"]}]}).json()
    assert my["waits"][0]["status"] == "offered" and my["waits"][0]["offer"]["status"] == "offer"
    # admin sees it in the diary as held
    cal = c.get(f"/api/admin/bookings?start={SUN}&days=1", headers=adm).json()["bookings"]
    assert [x["status"] for x in cal] == ["offer"]
    # she accepts
    a = c.post("/api/my/offer", json={"id": w1["id"], "k": w1["k"], "accept": True}).json()
    assert a["booking"]["start"] == 16 * 60
    cal = c.get(f"/api/admin/bookings?start={SUN}&days=1", headers=adm).json()["bookings"]
    assert [(x["name"], x["status"]) for x in cal] == [("נועה", "active")]
    kinds = [f["kind"] for f in c.get("/api/admin/feed?after=3", headers=adm).json()["items"]]
    assert kinds == ["cancel", "offer", "new"]


def test_offer_expires_to_next(env):
    m, c, adm, clock = env
    b = book(c, "דנה", "0501111111", 10 * 60).json()
    w1 = c.post("/api/waitlist", json={"name": "נועה", "tel": "0502222222", "date": SUN, "start": 10 * 60, "services": ["anat"]}).json()
    w2 = c.post("/api/waitlist", json={"name": "מאיה", "tel": "0503333333", "date": SUN, "start": 10 * 60, "services": ["anat"]}).json()
    c.post(f"/api/admin/bookings/{b['id']}/cancel", headers=adm, json={"late": False})
    clock["now"] += timedelta(minutes=m.OFFER_MINUTES + 1)
    m.expire_offers()
    s1 = c.post("/api/my", json={"items": [w1]}).json()["waits"][0]["status"]
    s2 = c.post("/api/my", json={"items": [w2]}).json()["waits"][0]["status"]
    assert (s1, s2) == ("expired", "offered")
    # too late for the first one
    assert c.post("/api/my/offer", json={**w1, "accept": True}).status_code in (404, 410)
    # second declines: the hour becomes free for everyone
    c.post("/api/my/offer", json={**w2, "accept": False})
    assert book(c, "אחרת", "0504444444", 10 * 60).status_code == 200


def test_late_cancel_and_push(env):
    m, c, adm, clock = env
    b = book(c, "דנה", "0501111111", 16 * 60).json()
    sub = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "x", "auth": "y"}}
    assert c.post("/api/push/subscribe", json={"sub": sub, "items": [{"id": b["id"], "k": b["k"]}]}).json()["n"] == 1
    assert c.post("/api/push/subscribe", json={"sub": sub, "items": [{"id": b["id"], "k": "wrong"}]}).json()["n"] == 0
    asub = {"endpoint": "https://push.example/opal", "keys": {"p256dh": "x", "auth": "y"}}
    c.post("/api/admin/push/subscribe", headers=adm, json={"sub": asub, "test": False})
    clock["now"] = datetime(2026, 12, 20, 8, 0, tzinfo=m.TZ)
    m.push_reminders(clock["now"])
    r = c.post("/api/my/cancel", json={"id": b["id"], "k": b["k"]}).json()
    assert r["late"] is True
    sent = [(ep.rsplit("/", 1)[1], p["title"]) for ep, p in m.push.SENT]
    assert ("abc", "תזכורת לתור היום") in sent
    assert ("abc", "התור בוטל") in sent
    assert any(ep == "opal" and "ביטול" in t for ep, t in sent)
    # someone else cannot cancel with a guessed id
    b2 = book(c, "רוני", "0505555555", 12 * 60).json()
    assert c.post("/api/my/cancel", json={"id": b2["id"], "k": "nope"}).status_code == 404


def test_colors(env):
    m, c, adm, _ = env
    col = c.get("/api/admin/colors", headers=adm).json()["colors"]
    assert col["anat"] and col["feetped"] and col["feet"]
    assert c.put("/api/admin/colors", headers=adm, json={"colors": {"anat": "#FF00AA"}}).json()["colors"]["anat"] == "#ff00aa"
    assert c.put("/api/admin/colors", headers=adm, json={"colors": {"anat": "red"}}).status_code == 400
    assert c.get("/api/admin/colors").status_code == 401
