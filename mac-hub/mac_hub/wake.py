"""Wake-ups: fire a claude.ai task's API trigger so it fetches a new batch. Never raises; never logs the token or URL."""
import json
import os
import ssl
import urllib.error
import urllib.request

from .config import opt

TIMEOUT = 15
FIRE_PREFIX = "https://api.anthropic.com/"
NO_SECRET = "no valid heartbeat secret"
HEADERS = {"anthropic-version": "2023-06-01", "anthropic-beta": "experimental-cc-routine-2026-04-01",
           "Content-Type": "application/json"}


# macOS's own CA bundle, for a python.org Python whose OpenSSL cert.pem does not exist (2026-11-10: every fire failed
# with CERTIFICATE_VERIFY_FAILED). Same approach as the gateway's images.py.
SYSTEM_CA_FILE = "/etc/ssl/cert.pem"


def ssl_context():
    """A verifying context. SSL_CERT_FILE wins; else, when the default bundle file is missing and the macOS bundle
    exists, load that; else the default. Verification and hostname checks are never turned off."""
    env = os.environ.get("SSL_CERT_FILE")
    if env:
        return ssl.create_default_context(cafile=env)
    paths = ssl.get_default_verify_paths()
    default_ok = any(p and os.path.exists(p) for p in (paths.cafile, paths.openssl_cafile))
    if not default_ok and os.path.exists(SYSTEM_CA_FILE):
        return ssl.create_default_context(cafile=SYSTEM_CA_FILE)
    return ssl.create_default_context()


def _failure_name(e):
    """The exception class; for a URLError also its reason's class (never the message, which can carry the URL)."""
    name = type(e).__name__
    reason = getattr(e, "reason", None) if isinstance(e, urllib.error.URLError) else None
    return "%s(%s)" % (name, type(reason).__name__) if reason is not None and not isinstance(reason, str) else name


def urllib_post(url, headers, body, timeout):
    """The HTTP status code of a POST (4xx/5xx are returned, not raised); other failures raise."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as r:
            return r.status
    except urllib.error.HTTPError as e:
        e.close()
        return e.code


def _trigger_id(fire_url):
    parts = fire_url.split("/routines/", 1)
    return parts[1].split("/", 1)[0] if len(parts) == 2 else "?"


def valid_heartbeat(secrets):
    """secrets["heartbeat"] when it is {fire_url: "https://api.anthropic.com/...", token: non-empty string}; else None.
    The secret is pasted by hand, so any other shape is refused, never an exception."""
    hb = secrets.get("heartbeat") if isinstance(secrets, dict) else None
    if not isinstance(hb, dict):
        return None
    url, token = hb.get("fire_url"), hb.get("token")
    if not (isinstance(url, str) and url.startswith(FIRE_PREFIX) and isinstance(token, str) and token.strip()):
        return None
    return hb


def fire(store, cfg, secrets, task, text, now, post=urllib_post, batch=None):
    hb = valid_heartbeat(secrets)
    if hb is None:
        return {"fired": False, "reason": NO_SECRET}
    trig = _trigger_id(hb["fire_url"])
    gap = int(opt(cfg, "min_fire_gap_seconds"))
    last = store.last_ok_fire_at(task)
    if last is not None and 0 <= now - last < gap:   # not an attempt: nothing recorded, the cap is untouched
        return {"fired": False, "reason": "gap: %s fired %d seconds ago (minimum %d)" % (task, now - last, gap)}
    cap = int(cfg["max_fires_per_hour"])
    if store.count_fires(task, now - 3600) >= cap:
        store.record_fire(now, task, "capped", "cap of %d per hour reached (trigger %s)" % (cap, trig), False, batch)
        return {"fired": False, "reason": "cap of %d fires per hour reached" % cap}
    headers = dict(HEADERS, Authorization="Bearer " + hb["token"])
    try:
        status = post(hb["fire_url"], headers, json.dumps({"text": text}).encode(), TIMEOUT)
    except Exception as e:   # the message may carry the URL, so log only the type
        name = _failure_name(e)
        store.record_fire(now, task, name, "request failed: %s (trigger %s)" % (name, trig), False, batch)
        return {"fired": False, "reason": "request failed: " + name}
    ok = 200 <= int(status) < 300
    reason = "fired (trigger %s)" % trig if ok else "HTTP %s (trigger %s)" % (status, trig)
    store.record_fire(now, task, status, reason, ok, batch)
    return {"fired": ok, "reason": "fired" if ok else "HTTP %s" % status}
