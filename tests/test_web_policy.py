"""Synthetic web policy tests without web daemons, accounts, keys or GUI sessions."""

import ast
import hashlib
import hmac
import io
import sys
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parent / "source"
sys.path.insert(0, str(SOURCE))
import lab_web_policy as policy


class WebPolicy(unittest.TestCase):
    def test_same_site_browser_requests(self):
        hosts = {"test.invalid"}
        for headers in (
            {},
            {"Origin": "http://test.invalid:8766"},
            {"Referer": "https://test.invalid/account"},
        ):
            self.assertTrue(policy.valid_post_origin(headers, hosts))
        for headers in (
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Origin": "http://test.invalid:not-a-port"},
            {"Origin": "http://other.invalid", "Referer": "http://test.invalid/"},
        ):
            self.assertFalse(policy.valid_post_origin(headers, hosts))

    def test_throttle_client(self):
        headers = {"X-Forwarded-For": "192.0.2.15, 192.0.2.22"}
        self.assertEqual(policy.client_address("192.0.2.1", headers, "192.0.2."), "192.0.2.22")
        peer = "198.51.100.9"
        self.assertEqual(policy.client_address(peer, headers, "192.0.2."), peer)
        self.assertEqual(policy.client_address(peer, {"X-Forwarded-For": "?"}, "198.51."), peer)

    def test_csrf(self):
        sess = {"csrf": "example", "email_csrf": "code"}
        for val in ("", None, "×", 123):
            self.assertFalse(policy.csrf_ok(sess, val))
        self.assertFalse(policy.csrf_ok({}, ""))
        self.assertTrue(policy.csrf_ok(sess, "example"))
        self.assertFalse(policy.csrf_ok(sess, "code"))
        self.assertTrue(policy.csrf_ok(sess, "code", "csrf", "email_csrf"))

    def test_session_persistence(self):
        record = dict(
            primary_user="member",
            login_user="member",
            login_node="host",
            uid=2100,
            gid=2100,
            is_root=False,
            is_personal=True,
            exp=1200,
            csrf="example",
        )
        snapshot = {
            "a" * 64: dict(record, flash="transient"),
            "b" * 64: dict(record, exp=1000),
            "c" * 64: dict(record, exp="tomorrow"),
            "d" * 64: dict(record, exp=float("nan")),
            "e" * 64: dict(record, is_root="false"),
            "f" * 64: dict(record, login_node="old"),
            "g" * 64: record,
            "0" * 64: dict(record, exp=999999),
        }
        self.assertEqual(policy.active_sessions(snapshot, ["host"], 1000, 400), {"a" * 64: record})

    def test_cookie_and_webview(self):
        module = ast.parse((SOURCE / "server.py").read_text())
        module.body = [
            n
            for n in module.body
            if isinstance(n, ast.FunctionDef) and n.name == "_cookie_headers_for_login"
        ]
        env = dict(SESSION_CACHE_TTL=2592000)
        exec(compile(module, "server", "exec"), env)
        login = env["_cookie_headers_for_login"]
        normal = dict(login("example"))
        self.assertIn("HttpOnly", normal["Set-Cookie"])
        self.assertIn("SameSite=Lax", normal["Set-Cookie"])
        self.assertIn("Max-Age=2592000", normal["Set-Cookie"])
        self.assertEqual(normal["X-Lab-Set-Sid"], "CLEAR")
        self.assertNotIn("Max-Age", dict(login("example", remember=False))["Set-Cookie"])
        self.assertEqual(dict(login("example", webview=True))["X-Lab-Set-Sid"], "example")

    def test_strict_fields_and_lengths(self):
        data = b"name=hello&item="
        header = {"Content-Length": str(len(data))}
        self.assertEqual(policy.form_data(header, io.BytesIO(data)), {"name": "hello", "item": ""})
        for size in ("?", str(len(data) + 2), "90000"):
            with self.assertRaises(ValueError):
                policy.form_data({"Content-Length": size}, io.BytesIO(data))
        ambiguous = Message()
        ambiguous["Content-Length"] = "4"
        ambiguous["Content-Length"] = "4"
        with self.assertRaises(ValueError):
            policy.form_data(ambiguous, io.BytesIO(data))
        repeated = b"foo=a&foo=b"
        with self.assertRaises(ValueError):
            policy.form_data({"Content-Length": str(len(repeated))}, io.BytesIO(repeated))

    def test_internal_request_contract(self):
        fixture = Mock()
        fixture.read_bytes.return_value = b"fixture"
        body = b'{"status":"ok"}'
        header = {
            "Content-Length": str(len(body)),
            "X-Lab-Ts": "1000",
            "X-Lab-Sig": hmac.new(b"fixture", b"1000\n" + body, hashlib.sha256).hexdigest(),
        }
        with patch.object(policy.time, "time", return_value=1000):
            for broker in (False, True):
                key, raw, obj = policy.signed_payload(header, io.BytesIO(body), fixture, broker=broker)
                self.assertEqual((key, raw, obj), (b"fixture", body, {"status": "ok"}))
        with patch.object(policy.time, "time", return_value=1100), self.assertRaises(PermissionError):
            policy.signed_payload(header, io.BytesIO(body), fixture, broker=False)
