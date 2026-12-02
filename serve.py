"""Serve the React build and partner login / upload-quota API."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

PORT = int(os.environ.get("PORT", "8502"))
DEFAULT_QUOTA = 200
# Per-username overrides; everyone else keeps DEFAULT_QUOTA.
ACCOUNT_QUOTAS = {"TTB": 635}
ACCOUNTS = {f"aipeoplereader{i:02d}": f"partner{i:02d}" for i in range(1, 11)}
ACCOUNTS.update({"Alisa": "Founder", "Rungnapa": "Co Founder", "The Mall": "Pilot Group 2026", "KSDMP": "KSDMP", "TTB": "TTBaipeoplereader"})
S3_KEY = os.environ.get("MOTION_WEBAPP_S3_KEY", "motion_webapp/quotas.json").strip()
STORE_LOCK = threading.Lock()

# Refunds: when the report worker rejects a clip (too short, full body not visible, ...)
# it calls POST /api/refund with this shared secret so the partner gets the credit back.
REFUND_SECRET_ENV = "MOTION_WEBAPP_REFUND_SECRET"
REFUND_HEADER = "X-Refund-Secret"
GROUP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
CHARGE_RETENTION_SEC = 90 * 24 * 3600  # keep charge records long enough to refund/audit
PENDING_REFUND_RETENTION_SEC = 3 * 24 * 3600  # refund that arrived before its charge


def account_quota(username: str) -> int:
    return int(ACCOUNT_QUOTAS.get(username, DEFAULT_QUOTA))


def resolve_dist() -> Path:
    env = os.environ.get("MOTION_WEBAPP_DIST", "").strip()
    candidates = []
    if env:
        candidates.append(Path(env))
    candidates.extend(
        [
            Path.cwd() / "dist",
            Path("/opt/render/project/src/dist"),
            Path(__file__).resolve().parent / "dist",
        ]
    )
    for path in candidates:
        if (path / "index.html").is_file():
            return path
    checked = ", ".join(str(p) for p in candidates)
    raise SystemExit(f"Missing React build (index.html). Looked in: {checked}")


def resolve_store() -> Path:
    env = os.environ.get("MOTION_WEBAPP_STORE", "").strip()
    if env:
        return Path(env)
    for root in (Path.cwd(), Path("/opt/render/project/src"), Path(__file__).resolve().parent):
        if (root / "dist" / "index.html").is_file() or (root / "serve.py").is_file():
            path = root / "data" / "quotas.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            return path
    path = Path.cwd() / "data" / "quotas.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


DIST = None
STORE = None
S3_CLIENT = None
S3_BUCKET = ""


def s3_config() -> tuple[str, str, str, str]:
    bucket = (
        os.environ.get("AWS_BUCKET")
        or os.environ.get("AWS_S3_BUCKET")
        or os.environ.get("S3_BUCKET")
        or ""
    ).strip()
    key_id = os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
    secret = os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
    region = (os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "ap-southeast-1").strip()
    return bucket, key_id, secret, region


def init_s3() -> None:
    global S3_CLIENT, S3_BUCKET
    bucket, key_id, secret, region = s3_config()
    if not (bucket and key_id and secret):
        S3_CLIENT = None
        S3_BUCKET = ""
        print(
            "Quota store is local-only. Set AWS_BUCKET, AWS_ACCESS_KEY_ID, "
            "AWS_SECRET_ACCESS_KEY on Render so counts survive deploys.",
            flush=True,
        )
        return
    try:
        import boto3
    except ImportError as exc:
        raise SystemExit("boto3 is required for durable quota storage") from exc
    S3_CLIENT = boto3.client(
        "s3",
        region_name=region,
        aws_access_key_id=key_id,
        aws_secret_access_key=secret,
    )
    S3_BUCKET = bucket
    print(f"Quota S3 s3://{S3_BUCKET}/{S3_KEY}", flush=True)


def load_s3_state() -> dict | None:
    if S3_CLIENT is None:
        return None
    try:
        obj = S3_CLIENT.get_object(Bucket=S3_BUCKET, Key=S3_KEY)
        data = json.loads(obj["Body"].read().decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception as exc:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code in {"NoSuchKey", "404", "NotFound"}:
            return None
        print(f"Quota S3 read failed: {exc}", flush=True)
        return None


def save_s3_state(data: dict) -> None:
    if S3_CLIENT is None:
        return
    S3_CLIENT.put_object(
        Bucket=S3_BUCKET,
        Key=S3_KEY,
        Body=json.dumps(data, indent=2).encode("utf-8"),
        ContentType="application/json",
    )


def default_state() -> dict:
    return {
        "users": {
            name: {
                "password": password,
                "remaining": account_quota(name),
                "quota": account_quota(name),
            }
            for name, password in ACCOUNTS.items()
        },
        "sessions": {},
        "charges": {},
        "pending_refunds": {},
    }


def normalize_state(data: dict | None) -> dict:
    state = default_state() if not isinstance(data, dict) else data
    users = state.setdefault("users", {})
    state.setdefault("sessions", {})
    if not isinstance(state.get("charges"), dict):
        state["charges"] = {}
    if not isinstance(state.get("pending_refunds"), dict):
        state["pending_refunds"] = {}
    prune_refund_records(state)
    for name, password in ACCOUNTS.items():
        quota = account_quota(name)
        current = users.get(name)
        if not isinstance(current, dict):
            users[name] = {"password": password, "remaining": quota, "quota": quota}
            continue
        current["password"] = password
        if not isinstance(current.get("remaining"), int):
            current["remaining"] = quota
        else:
            prev_quota = current.get("quota")
            if not isinstance(prev_quota, int) or prev_quota <= 0:
                # Historical stores had no per-user quota field (always 30).
                prev_quota = DEFAULT_QUOTA
            if prev_quota != quota:
                used = max(0, int(prev_quota) - int(current["remaining"]))
                current["remaining"] = max(0, quota - used)
            else:
                current["remaining"] = max(0, min(quota, int(current["remaining"])))
        current["quota"] = quota
    return state


def load_state() -> dict:
    assert STORE is not None
    remote = load_s3_state()
    if remote is not None:
        return normalize_state(remote)
    if STORE.is_file():
        try:
            return normalize_state(json.loads(STORE.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            pass
    return default_state()


def save_state(data: dict) -> None:
    assert STORE is not None
    STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    payload = json.dumps(data, indent=2)
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(STORE)
    save_s3_state(data)


def public_user(username: str, remaining: int) -> dict:
    return {
        "ok": True,
        "username": username,
        "remaining": remaining,
        "quota": account_quota(username),
    }


def prune_refund_records(state: dict, now: float | None = None) -> None:
    """Drop charge / pending-refund records older than their retention window."""
    now = time.time() if now is None else now
    charges = state.get("charges")
    if isinstance(charges, dict):
        for gid in [
            g
            for g, rec in charges.items()
            if not isinstance(rec, dict) or now - float(rec.get("at") or 0) > CHARGE_RETENTION_SEC
        ]:
            charges.pop(gid, None)
    pending = state.get("pending_refunds")
    if isinstance(pending, dict):
        for gid in [
            g
            for g, rec in pending.items()
            if not isinstance(rec, dict) or now - float(rec.get("at") or 0) > PENDING_REFUND_RETENTION_SEC
        ]:
            pending.pop(gid, None)


def clean_group_id(value: object) -> str:
    gid = str(value or "").strip()
    return gid if GROUP_ID_RE.match(gid) else ""


def consume_credit(state: dict, username: str, group_id: str = "", now: float | None = None) -> tuple[int, dict]:
    """Charge one upload. Returns (http_status, payload).

    With a ``group_id`` the charge is recorded so a later rejection can refund it:
    * the same group_id is never charged twice (retries are idempotent);
    * if the worker already rejected this group_id (refund arrived first) the credit
      is not taken at all.
    """
    now = time.time() if now is None else now
    user = state["users"][username]
    charges = state.setdefault("charges", {})
    pending = state.setdefault("pending_refunds", {})
    if group_id and group_id in charges:
        return 200, public_user(username, int(user["remaining"]))
    if group_id and group_id in pending:
        pending.pop(group_id, None)
        charges[group_id] = {"username": username, "at": now, "refunded": True, "refunded_at": now}
        return 200, public_user(username, int(user["remaining"]))
    remaining = int(user["remaining"])
    if remaining <= 0:
        return 403, {"ok": False, "error": "No video uploads remaining.", **public_user(username, 0)}
    user["remaining"] = remaining - 1
    if group_id:
        charges[group_id] = {"username": username, "at": now, "refunded": False}
    return 200, public_user(username, int(user["remaining"]))


def refund_credit(state: dict, group_id: str, now: float | None = None) -> tuple[int, dict]:
    """Give back the credit charged for ``group_id`` (at most once, never above the quota)."""
    now = time.time() if now is None else now
    charges = state.setdefault("charges", {})
    pending = state.setdefault("pending_refunds", {})
    rec = charges.get(group_id)
    if not isinstance(rec, dict):
        # Worker rejected before the browser called /api/consume: remember it so the
        # charge is skipped when it arrives.
        pending.setdefault(group_id, {"at": now})
        return 200, {"ok": True, "status": "pending", "group_id": group_id}
    if rec.get("refunded"):
        return 200, {"ok": True, "status": "already_refunded", "group_id": group_id}
    username = str(rec.get("username") or "")
    user = state["users"].get(username)
    if not user:
        return 404, {"ok": False, "error": "Unknown account for this upload.", "group_id": group_id}
    quota = account_quota(username)
    user["remaining"] = min(quota, int(user["remaining"]) + 1)
    rec["refunded"] = True
    rec["refunded_at"] = now
    return 200, {"ok": True, "status": "refunded", "group_id": group_id, **public_user(username, int(user["remaining"]))}


class SpaHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(DIST), **kwargs)

    def end_headers(self) -> None:
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_GET(self) -> None:
        if self._api_path() == "/api/me":
            self._api_me()
            return
        requested = Path(self.translate_path(self.path))
        if requested.is_file():
            super().do_GET()
            return
        self.path = "/index.html"
        super().do_GET()

    def do_POST(self) -> None:
        path = self._api_path()
        if path == "/api/login":
            self._api_login()
            return
        if path == "/api/logout":
            self._api_logout()
            return
        if path == "/api/consume":
            self._api_consume()
            return
        if path == "/api/refund":
            self._api_refund()
            return
        self._json(404, {"ok": False, "error": "Not found"})

    def _api_path(self) -> str:
        return urlparse(self.path).path.rstrip("/") or "/"

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    def _token(self) -> str:
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _api_login(self) -> None:
        body = self._read_json()
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        with STORE_LOCK:
            state = load_state()
            user = state["users"].get(username)
            if not user or user.get("password") != password:
                self._json(401, {"ok": False, "error": "Invalid username or password."})
                return
            token = secrets.token_hex(24)
            state["sessions"][token] = username
            save_state(state)
            remaining = int(user["remaining"])
        payload = public_user(username, remaining)
        payload["token"] = token
        self._json(200, payload)

    def _api_logout(self) -> None:
        token = self._token()
        if token:
            with STORE_LOCK:
                state = load_state()
                state["sessions"].pop(token, None)
                save_state(state)
        self._json(200, {"ok": True})

    def _session_user(self) -> tuple[str, int] | None:
        token = self._token()
        if not token:
            return None
        with STORE_LOCK:
            state = load_state()
            username = state["sessions"].get(token)
            if not username:
                return None
            user = state["users"].get(username)
            if not user:
                return None
            return username, int(user["remaining"])

    def _api_me(self) -> None:
        session = self._session_user()
        if not session:
            self._json(401, {"ok": False, "error": "Please log in."})
            return
        username, remaining = session
        self._json(200, public_user(username, remaining))

    def _api_consume(self) -> None:
        token = self._token()
        if not token:
            self._json(401, {"ok": False, "error": "Please log in."})
            return
        body = self._read_json()
        raw_gid = str(body.get("group_id") or "").strip()
        group_id = clean_group_id(raw_gid)
        if raw_gid and not group_id:
            self._json(400, {"ok": False, "error": "Invalid group_id."})
            return
        with STORE_LOCK:
            state = load_state()
            username = state["sessions"].get(token)
            user = state["users"].get(username) if username else None
            if not username or not user:
                self._json(401, {"ok": False, "error": "Please log in."})
                return
            status, payload = consume_credit(state, username, group_id)
            if status == 200:
                save_state(state)
        self._json(status, payload)

    def _refund_secret_ok(self) -> bool | None:
        """None = refunds not configured, False = wrong secret, True = ok."""
        expected = os.environ.get(REFUND_SECRET_ENV, "").strip()
        if not expected:
            return None
        given = (self.headers.get(REFUND_HEADER) or "").strip()
        return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))

    def _api_refund(self) -> None:
        ok = self._refund_secret_ok()
        if ok is None:
            self._json(503, {"ok": False, "error": "Refunds are not configured."})
            return
        if not ok:
            self._json(401, {"ok": False, "error": "Unauthorized."})
            return
        group_id = clean_group_id(self._read_json().get("group_id"))
        if not group_id:
            self._json(400, {"ok": False, "error": "group_id is required."})
            return
        with STORE_LOCK:
            state = load_state()
            status, payload = refund_credit(state, group_id)
            if status == 200:
                save_state(state)
        self._json(status, payload)


def main() -> None:
    global DIST, STORE
    DIST = resolve_dist()
    STORE = resolve_store()
    init_s3()
    with STORE_LOCK:
        save_state(load_state())
    server = ThreadingHTTPServer(("0.0.0.0", PORT), SpaHandler)
    print(f"Serving {DIST} on 0.0.0.0:{PORT}", flush=True)
    print(f"Quota local cache {STORE}", flush=True)
    server.serve_forever()


def cli() -> None:
    """Console entry for Render's leftover `streamlit ...` start command."""
    main()


if __name__ == "__main__":
    main()
