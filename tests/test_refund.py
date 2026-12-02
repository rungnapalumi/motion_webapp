"""Credit / refund logic of serve.py (run: python -m unittest discover -s tests)."""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import serve  # noqa: E402

SECRET = "unit-test-secret"


def fresh_state():
    return serve.normalize_state(None)


class CreditLogicTests(unittest.TestCase):
    def test_consume_then_refund_restores_quota(self):
        st = fresh_state()
        user = "aipeoplereader01"
        before = st["users"][user]["remaining"]
        status, _ = serve.consume_credit(st, user, "g1")
        self.assertEqual(status, 200)
        self.assertEqual(st["users"][user]["remaining"], before - 1)
        status, body = serve.refund_credit(st, "g1")
        self.assertEqual((status, body["status"]), (200, "refunded"))
        self.assertEqual(st["users"][user]["remaining"], before)

    def test_refund_is_idempotent(self):
        st = fresh_state()
        user = "aipeoplereader01"
        before = st["users"][user]["remaining"]
        serve.consume_credit(st, user, "g1")
        serve.refund_credit(st, "g1")
        _, body = serve.refund_credit(st, "g1")
        self.assertEqual(body["status"], "already_refunded")
        self.assertEqual(st["users"][user]["remaining"], before)

    def test_refund_never_exceeds_quota(self):
        st = fresh_state()
        user = "TTB"
        serve.consume_credit(st, user, "g1")
        st["users"][user]["remaining"] = serve.account_quota(user)  # e.g. quota reset by hand
        serve.refund_credit(st, "g1")
        self.assertEqual(st["users"][user]["remaining"], serve.account_quota(user))

    def test_consume_same_group_twice_charges_once(self):
        st = fresh_state()
        user = "aipeoplereader02"
        before = st["users"][user]["remaining"]
        serve.consume_credit(st, user, "g1")
        serve.consume_credit(st, user, "g1")
        self.assertEqual(st["users"][user]["remaining"], before - 1)

    def test_refund_before_consume_skips_the_charge(self):
        st = fresh_state()
        user = "aipeoplereader03"
        before = st["users"][user]["remaining"]
        _, body = serve.refund_credit(st, "g1")
        self.assertEqual(body["status"], "pending")
        serve.consume_credit(st, user, "g1")
        self.assertEqual(st["users"][user]["remaining"], before)
        # a late duplicate refund must not add a credit
        serve.refund_credit(st, "g1")
        self.assertEqual(st["users"][user]["remaining"], before)
        self.assertNotIn("g1", st["pending_refunds"])

    def test_refund_goes_to_the_account_that_was_charged(self):
        st = fresh_state()
        b1 = st["users"]["aipeoplereader01"]["remaining"]
        b2 = st["users"]["aipeoplereader02"]["remaining"]
        serve.consume_credit(st, "aipeoplereader01", "g1")
        serve.consume_credit(st, "aipeoplereader02", "g2")
        serve.refund_credit(st, "g2")
        self.assertEqual(st["users"]["aipeoplereader01"]["remaining"], b1 - 1)
        self.assertEqual(st["users"]["aipeoplereader02"]["remaining"], b2)

    def test_consume_without_group_id_still_works_and_is_not_refundable(self):
        st = fresh_state()
        user = "aipeoplereader04"
        before = st["users"][user]["remaining"]
        status, _ = serve.consume_credit(st, user, "")
        self.assertEqual(status, 200)
        self.assertEqual(st["users"][user]["remaining"], before - 1)
        self.assertEqual(st["charges"], {})

    def test_no_credit_left_is_rejected(self):
        st = fresh_state()
        user = "aipeoplereader05"
        st["users"][user]["remaining"] = 0
        status, body = serve.consume_credit(st, user, "g1")
        self.assertEqual(status, 403)
        self.assertEqual(body["remaining"], 0)
        self.assertNotIn("g1", st["charges"])

    def test_old_records_are_pruned_and_state_keys_survive_normalize(self):
        st = fresh_state()
        serve.consume_credit(st, "aipeoplereader01", "old", now=1.0)
        serve.consume_credit(st, "aipeoplereader01", "new")
        st = serve.normalize_state(json.loads(json.dumps(st)))
        self.assertNotIn("old", st["charges"])
        self.assertIn("new", st["charges"])

    def test_normalize_adds_missing_keys_to_legacy_state(self):
        legacy = {"users": {}, "sessions": {}}
        st = serve.normalize_state(legacy)
        self.assertEqual(st["charges"], {})
        self.assertEqual(st["pending_refunds"], {})

    def test_group_id_validation(self):
        self.assertEqual(serve.clean_group_id("abc-123_X.y"), "abc-123_X.y")
        for bad in ("", "a/b", "a b", "x" * 200, None):
            self.assertEqual(serve.clean_group_id(bad), "")


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        (tmp / "dist").mkdir()
        (tmp / "dist" / "index.html").write_text("<html></html>")
        serve.DIST = tmp / "dist"
        serve.STORE = tmp / "quotas.json"
        serve.S3_CLIENT = None
        os.environ[serve.REFUND_SECRET_ENV] = SECRET
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), serve.SpaHandler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.tmp.cleanup()
        os.environ.pop(serve.REFUND_SECRET_ENV, None)

    def call(self, path, body, headers=None):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def login(self, user="aipeoplereader06", pw="partner06"):
        status, data = self.call("/api/login", {"username": user, "password": pw})
        self.assertEqual(status, 200)
        return data["token"], data["remaining"]

    def test_end_to_end_consume_refund_over_http(self):
        token, start = self.login()
        auth = {"Authorization": f"Bearer {token}"}
        status, data = self.call("/api/consume", {"group_id": "http-g1"}, auth)
        self.assertEqual((status, data["remaining"]), (200, start - 1))
        # refund needs the secret
        self.assertEqual(self.call("/api/refund", {"group_id": "http-g1"})[0], 401)
        self.assertEqual(
            self.call("/api/refund", {"group_id": "http-g1"}, {"X-Refund-Secret": "wrong"})[0], 401
        )
        ok = {"X-Refund-Secret": SECRET}
        status, data = self.call("/api/refund", {"group_id": "http-g1"}, ok)
        self.assertEqual((status, data["status"], data["remaining"]), (200, "refunded", start))
        status, data = self.call("/api/refund", {"group_id": "http-g1"}, ok)
        self.assertEqual(data["status"], "already_refunded")
        _, remaining = self.login()
        self.assertEqual(remaining, start)

    def test_refund_requires_group_id_and_configured_secret(self):
        ok = {"X-Refund-Secret": SECRET}
        self.assertEqual(self.call("/api/refund", {}, ok)[0], 400)
        self.assertEqual(self.call("/api/refund", {"group_id": "../x"}, ok)[0], 400)
        saved = os.environ.pop(serve.REFUND_SECRET_ENV)
        try:
            self.assertEqual(self.call("/api/refund", {"group_id": "g"}, ok)[0], 503)
        finally:
            os.environ[serve.REFUND_SECRET_ENV] = saved

    def test_consume_requires_login(self):
        self.assertEqual(self.call("/api/consume", {"group_id": "g"})[0], 401)


if __name__ == "__main__":
    unittest.main()
