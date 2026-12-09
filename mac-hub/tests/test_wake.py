import json
import os
import ssl
import unittest
import urllib.error
from unittest import mock

from mac_hub import wake
from mac_hub.config import DEFAULTS
from mac_hub.store import Store

NOW = 1_800_000_000
TOKEN = "tok-SECRET-123"
URL = "https://api.anthropic.com/v1/claude_code/routines/trig_abc123/fire"
SECRETS = {"heartbeat": {"fire_url": URL, "token": TOKEN}}


class Post:
    def __init__(self, status=200, exc=None):
        self.calls, self.status, self.exc = [], status, exc

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, headers, body, timeout))
        if self.exc:
            raise self.exc
        return self.status


class WakeTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = dict(DEFAULTS)

    def fire(self, post, now=NOW, secrets=SECRETS):
        return wake.fire(self.store, self.cfg, secrets, "heartbeat", "batch b_1", now, post=post)

    def test_request_shape(self):
        post = Post()
        self.assertEqual(self.fire(post)["fired"], True)
        url, h, body, timeout = post.calls[0]
        self.assertEqual(url, URL)
        self.assertEqual(h["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(h["anthropic-version"], "2023-06-01")
        self.assertEqual(h["anthropic-beta"], "experimental-cc-routine-2026-04-01")
        self.assertEqual(h["Content-Type"], "application/json")
        self.assertEqual(json.loads(body), {"text": "batch b_1"})
        self.assertEqual(timeout, 15)

    def test_fire_capped_at_20_per_hour(self):
        self.cfg["min_fire_gap_seconds"] = 0   # the gap has its own tests (test_backlog.py)
        post = Post()
        for i in range(20):
            self.assertTrue(self.fire(post, NOW + i)["fired"])
        r = self.fire(post, NOW + 30)
        self.assertFalse(r["fired"])
        self.assertEqual(len(post.calls), 20)
        self.assertIn("cap", r["reason"])
        self.assertFalse(self.fire(post, NOW + 3000)["fired"])   # refusals don't extend the window
        self.assertTrue(self.fire(post, NOW + 3600 + 19)["fired"])   # first 19 aged out of the hour

    def test_fire_never_logs_token(self):
        self.cfg["min_fire_gap_seconds"] = 0
        self.fire(Post())
        self.fire(Post(status=500))
        self.fire(Post(exc=OSError("boom " + TOKEN + " " + URL)))
        rows = self.store._db.execute("SELECT * FROM fires").fetchall()
        self.assertEqual(len(rows), 3)
        dump = json.dumps(rows)
        self.assertNotIn(TOKEN, dump)
        self.assertNotIn("api.anthropic.com", dump)

    def test_http_error_and_exception_returned_not_raised(self):
        r = self.fire(Post(status=403))
        self.assertEqual((r["fired"], "403" in r["reason"]), (False, True))
        r = self.fire(Post(exc=TimeoutError("slow")))
        self.assertFalse(r["fired"])
        self.assertIn("TimeoutError", r["reason"])

    def test_no_heartbeat_secret(self):
        post = Post()
        self.assertEqual(self.fire(post, secrets={}), {"fired": False, "reason": "no valid heartbeat secret"})
        self.assertEqual(post.calls, [])

    def test_malformed_heartbeat_secret_never_raises(self):
        post = Post()
        for hb in ({"fire_url": URL}, {"token": TOKEN}, {"fire_url": URL, "token": ""}, {"fire_url": URL, "token": 5},
                   {"fire_url": "http://api.anthropic.com/v1/x", "token": TOKEN},
                   {"fire_url": "https://api.anthropic.com.evil.example/x", "token": TOKEN}, "x", None):
            self.assertEqual(self.fire(post, secrets={"heartbeat": hb}),
                             {"fired": False, "reason": "no valid heartbeat secret"}, hb)
        self.assertEqual(self.fire(post, secrets=None)["fired"], False)
        self.assertEqual(post.calls, [])


class Paths:
    def __init__(self, cafile, openssl_cafile):
        self.cafile, self.openssl_cafile = cafile, openssl_cafile


class SslContextTest(unittest.TestCase):
    def pick(self, env, existing, paths=Paths(None, "/missing/cert.pem")):
        """(cafile passed to create_default_context, context) with a faked environment and file system."""
        calls = []
        real = ssl.create_default_context

        def fake(*a, **kw):
            calls.append(kw.get("cafile"))
            return real()   # no real file is loaded
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(wake.ssl, "get_default_verify_paths", return_value=paths), \
                mock.patch.object(wake.os.path, "exists", side_effect=lambda p: p in existing), \
                mock.patch.object(wake.ssl, "create_default_context", side_effect=fake):
            ctx = wake.ssl_context()
        return calls, ctx

    def test_macos_bundle_when_default_bundle_missing(self):
        calls, ctx = self.pick({}, {"/etc/ssl/cert.pem"})
        self.assertEqual(calls, ["/etc/ssl/cert.pem"])
        self.assertNotEqual(ctx.verify_mode, ssl.CERT_NONE)

    def test_default_when_default_bundle_exists(self):
        calls, _ = self.pick({}, {"/etc/ssl/cert.pem", "/x/cert.pem"}, Paths(None, "/x/cert.pem"))
        self.assertEqual(calls, [None])
        calls, _ = self.pick({}, {"/etc/ssl/cert.pem", "/y/ca.pem"}, Paths("/y/ca.pem", "/missing"))
        self.assertEqual(calls, [None])

    def test_default_when_nothing_to_fall_back_to(self):
        calls, ctx = self.pick({}, set())
        self.assertEqual(calls, [None])
        self.assertNotEqual(ctx.verify_mode, ssl.CERT_NONE)

    def test_ssl_cert_file_wins(self):
        calls, _ = self.pick({"SSL_CERT_FILE": "/my/ca.pem"}, {"/etc/ssl/cert.pem"})
        self.assertEqual(calls, ["/my/ca.pem"])

    def test_real_context_verifies(self):
        for ctx in (wake.ssl_context(),):
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(ctx.check_hostname)

    def test_real_post_uses_the_context(self):
        ctx = object()
        resp = mock.MagicMock()
        resp.__enter__.return_value.status = 202
        with mock.patch.object(wake, "ssl_context", return_value=ctx), \
                mock.patch.object(wake.urllib.request, "urlopen", return_value=resp) as uo:
            self.assertEqual(wake.urllib_post(URL, {}, b"{}", 15), 202)
        self.assertIs(uo.call_args.kwargs["context"], ctx)
        self.assertEqual(uo.call_args.kwargs["timeout"], 15)


class UrlErrorLogTest(unittest.TestCase):
    def test_urlerror_logs_reason_class_without_url_or_token(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        err = urllib.error.URLError(ssl.SSLCertVerificationError("verify failed " + URL + TOKEN))
        r = wake.fire(store, dict(DEFAULTS), SECRETS, "heartbeat", "t", NOW, post=Post(exc=err))
        self.assertIn("URLError(SSLCertVerificationError)", r["reason"])
        dump = json.dumps(store._db.execute("SELECT * FROM fires").fetchall())
        self.assertIn("URLError(SSLCertVerificationError)", dump)
        self.assertNotIn(TOKEN, dump)
        self.assertNotIn("api.anthropic.com", dump)


if __name__ == "__main__":
    unittest.main()
