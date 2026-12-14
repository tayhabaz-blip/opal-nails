"""Web push notifications: the banner that pops up on the phone even when the site is closed.

Free, no outside account. The server makes its own VAPID key pair once and keeps it next
to the database (vapid.pem), so phones that already allowed notifications keep working
after a restart. A provider is one function: send(sub, payload) that raises GoneError when
the phone unsubscribed, so the server can forget it.
"""
import base64
import json
import logging
import os

log = logging.getLogger("opal.push")
SENT = []           # last messages, for tests
KEY_PATH = None
PUBLIC_KEY = ""
SUBJECT = os.environ.get("VAPID_SUB", os.environ.get("SITE_URL", "https://opal-nails.onrender.com")).rstrip("/")


class GoneError(Exception):
    """The phone no longer accepts notifications from us."""


def init(data_dir):
    global KEY_PATH, PUBLIC_KEY
    try:
        from py_vapid import Vapid02
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        log.warning("pywebpush is not installed: push notifications are off")
        return
    KEY_PATH = os.path.join(data_dir, "vapid.pem")
    if not os.path.exists(KEY_PATH):
        v = Vapid02()
        v.generate_keys()
        v.save_key(KEY_PATH)
        os.chmod(KEY_PATH, 0o600)
    v = Vapid02.from_file(KEY_PATH)
    raw = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    PUBLIC_KEY = base64.urlsafe_b64encode(raw).decode().rstrip("=")


def enabled():
    return bool(PUBLIC_KEY)


def _real(sub, payload):
    from pywebpush import webpush, WebPushException
    try:
        webpush(subscription_info=sub, data=json.dumps(payload, ensure_ascii=False),
                vapid_private_key=KEY_PATH, vapid_claims={"sub": SUBJECT},
                ttl=12 * 3600, timeout=15, headers={"Urgency": "high"})
    except WebPushException as e:
        code = getattr(e.response, "status_code", 0)
        if code in (404, 410):
            raise GoneError() from e
        raise


def _log(sub, payload):
    SENT.append((sub.get("endpoint"), payload))
    del SENT[:-50]


def send(sub, payload):
    (_log if os.environ.get("PUSH_PROVIDER") == "log" else _real)(sub, payload)
