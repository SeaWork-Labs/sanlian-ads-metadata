#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bilibili Sanlian Ads MAPI — credential, transport and safety client.

SCOPE — deliberately narrow. Read this before adding anything.

    This client does exactly four things, and each one is verified against the
    live platform:

      1. stores and protects the credential file;
      2. runs the OAuth authorization and token-refresh lifecycle;
      3. sends one authenticated MAPI request at a time and hands back the raw
         response;
      4. applies a deliberately small, universal safety decision tree: stop on
         frequency control, retry a known read-only transient failure at most
         once, never replay an uncertain write, and persist terminal refresh-
         token failures so later runs do not repeat a doomed refresh.

    It still does NOT infer endpoint-specific success, partial-success or field
    semantics. Those judgements live in each skill's `references/`. `call`
    always returns the raw response body alongside its conservative universal
    classification. **An HTTP 200 is not necessarily a success.**

Requires Python 3.8+. Standard library only — no third-party packages, because
the agent runtimes this ships into cannot be assumed to have pip access.

Exit codes:
     0  no universal error was detected (endpoint-specific outcome still needs
        checking against the reference)
     1  a definite business/frequency error or a response-level HTTP error
    40  a write may have reached the server but its result is unknown: read back;
        never automatically resend
    50  a read received no response after at most one backoff retry
    60  local configuration error — no credentials, bad path, bad usage
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import platform
import re
import secrets
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_URL = "https://cm.bilibili.com/takumi/api"
TOKEN_PATH = "/open_api/oauth2/token"
AUTHORIZE_URL = "https://ad.bilibili.com/developer/developer-authorization"
CALL_SOURCE = "sanlian-skills"
SKILLS_VERSION = "3.0.4"
USER_AGENT = "sanlian-skills-mapi-client/%s" % SKILLS_VERSION
VERSION_HEADER = "X-Sanlian-Skills-Version"

# Every documented MAPI endpoint lives under this prefix. Enforced so a
# non-MAPI path can never be sent to the MAPI host carrying the token.
MAPI_PATH_PREFIX = "/open_api/"

# At most one request in flight, and at least this many seconds between request
# start times. Enforced across processes via a lock file.
MIN_CALL_INTERVAL_S = 1.0
LOCK_TIMEOUT_S = 120.0

# Refresh slightly before real expiry so a long request cannot straddle it.
TOKEN_REFRESH_MARGIN_S = 300
PENDING_AUTH_TTL_S = 900
DEFAULT_TIMEOUT_S = 60
RESPONSE_BODY_LIMIT = 200000

EXIT_OK = 0
EXIT_HTTP_ERROR = 1
EXIT_UNKNOWN_OUTCOME = 40
EXIT_NO_RESPONSE = 50
EXIT_LOCAL = 60

READ_METHODS = {"GET", "HEAD", "OPTIONS"}

# POST is normally a write. Only endpoints whose references explicitly define
# read semantics belong here; this list is intentionally conservative.
READ_ONLY_POST_PATHS = {
    "/open_api/report/v3/custom/query",
    "/open_api/cpc/v4/media/registration_sources/query",
    "/open_api/cpc/v3/unit/get_remaining_budget",
}

RATE_LIMIT_CODES = {"21003", "210010", "227061", "227062"}
REAUTHORIZATION_CODES = {"227027", "227070"}
TRANSIENT_HTTP_STATUSES = {408, 502, 503, 504}
TRANSIENT_CODES = {"-504"}
TRANSIENT_GRPC_CODES = {"4", "14"}
TRANSIENT_MESSAGE = re.compile(
    r"(?:\b(?:502|503|504)\b|timed?\s*out|timeout|deadline\s+exceeded|"
    r"temporar(?:y|ily)|unavailable|connection\s+reset|upstream|downstream|"
    r"下游|超时|暂时不可用)", re.IGNORECASE)
TRANSIENT_RETRY_BACKOFF_S = 1.0

SECRET_KEYS = {"client_secret", "access_token", "refresh_token", "authorization"}
# Raw response bodies are returned as text, so key-based redaction cannot reach
# inside them. These two patterns cover the shapes a secret actually appears in:
# a bare token-like run, and a JSON `"key": "value"` pair.
_TOKEN_LIKE = re.compile(r"(access_token|refresh_token)[_A-Za-z0-9\-\.]{8,}")
_JSON_SECRET = re.compile(
    r'("(?:client_secret|access_token|refresh_token|authorization)"\s*:\s*")([^"]{1,})(")',
    re.IGNORECASE)


# --------------------------------------------------------------------------
# Output and redaction
# --------------------------------------------------------------------------

def mask(value, keep: int = 4) -> str:
    if value is None:
        return ""
    text = str(value)
    if len(text) <= keep:
        return "*" * len(text)
    return "*" * (len(text) - keep) + text[-keep:]


def redact(obj):
    """Strip secrets from anything bound for stdout."""
    if isinstance(obj, dict):
        out = {}
        for key, val in obj.items():
            if str(key).lower() in SECRET_KEYS and isinstance(val, (str, int)):
                out[key] = mask(val)
            else:
                out[key] = redact(val)
        return out
    if isinstance(obj, list):
        return [redact(item) for item in obj]
    if isinstance(obj, str):
        text = _JSON_SECRET.sub(lambda m: m.group(1) + mask(m.group(2)) + m.group(3), obj)
        return _TOKEN_LIKE.sub(lambda m: m.group(1) + "***", text)
    return obj


def emit(payload: dict, exit_code: int):
    payload = dict(payload)
    payload.setdefault("ok", exit_code == EXIT_OK)
    payload["exit_code"] = exit_code
    sys.stdout.write(json.dumps(redact(payload), ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()
    raise SystemExit(exit_code)


def fail_local(message: str, **extra):
    emit({"error": "local_config_error", "message": message, **extra}, EXIT_LOCAL)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text):
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# --------------------------------------------------------------------------
# Credential storage
#
# Path and permission rules mirror "Secure Local Storage" in SKILL.md. These
# specific directories are the per-user application-data locations that cloud
# sync does not touch; never relocate this to Documents/Desktop/OneDrive.
# --------------------------------------------------------------------------

def credentials_path() -> str:
    override = os.environ.get("BILIBILI_MAPI_CREDENTIALS")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    system = platform.system()
    if system == "Darwin":
        base = os.path.expanduser("~/Library/Application Support/bilibili-sanlian-ads")
    elif system == "Windows":
        local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        base = os.path.join(local, "bilibili-sanlian-ads")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        base = os.path.join(xdg, "bilibili-sanlian-ads")
    return os.path.join(base, "credentials.json")


def _harden_dir(path: str) -> None:
    if platform.system() == "Windows":
        user = os.environ.get("USERNAME")
        if user:
            os.system('icacls "%s" /inheritance:r /grant:r "%s:(OI)(CI)F" >nul 2>&1'
                      % (path, user))
    else:
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def _harden_file(path: str) -> None:
    if platform.system() != "Windows":
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass


def ensure_dir(path: str) -> None:
    """Create the directory locked down BEFORE any secret is written into it."""
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
    except OSError as exc:
        fail_local("无法创建凭据目录：%s（%s）" % (path, exc.strerror or exc))
    _harden_dir(path)


class FileLock:
    """Cross-process advisory lock.

    Held across read-modify-write of the credential file so two sessions cannot
    rotate the same refresh token concurrently, and across each MAPI request so
    the one-in-flight rule holds even between separate windows.
    """

    def __init__(self, path: str, timeout: float = LOCK_TIMEOUT_S):
        self.path = path
        self.timeout = timeout
        self.handle = None

    def __enter__(self):
        ensure_dir(os.path.dirname(self.path))
        deadline = time.time() + self.timeout
        existed = os.path.exists(self.path)
        self.handle = open(self.path, "a+b")
        if not existed:
            _harden_file(self.path)
        while True:
            try:
                self._acquire()
                return self
            except OSError:
                if time.time() >= deadline:
                    self.handle.close()
                    self.handle = None
                    fail_local("等待调用锁超时（%ss）。可能有另一个三连任务正在运行；"
                               "请等它结束后重试，不要并行执行。" % int(self.timeout))
                time.sleep(0.15)

    def _acquire(self):
        if platform.system() == "Windows":
            import msvcrt
            self.handle.seek(0)  # opened a+b, so rewind before locking byte 0
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def __exit__(self, *exc):
        if not self.handle:
            return False
        try:
            if platform.system() == "Windows":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self.handle.close()
        self.handle = None
        return False


def lock_path() -> str:
    return credentials_path() + ".lock"


def load_store() -> dict:
    path = credentials_path()
    if not os.path.exists(path):
        return {"version": 1, "records": [], "default_record_id": None}
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        fail_local("凭据文件无法读取或已损坏：%s（%s）" % (path, exc))
    if not isinstance(data, dict):
        fail_local("凭据文件结构异常（顶层不是对象）：%s" % path)
    data.setdefault("records", [])
    data.setdefault("version", 1)
    return data


def save_store(store: dict) -> None:
    """Atomic replace: write a sibling temp file, harden it, then rename over."""
    path = credentials_path()
    ensure_dir(os.path.dirname(path))
    store["updated_at"] = iso(now_utc())
    tmp = path + ".tmp.%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(store, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        _harden_file(tmp)
        os.replace(tmp, path)
        _harden_file(path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        fail_local("凭据文件写入失败：%s（%s）" % (path, exc))


def record_id_for(client_id: str) -> str:
    """Generate a record_id for a NEW record only.

    Never use this to look a record up. Credential files written by earlier or
    third-party implementations carry a `record_id` that is not derived from
    `client_id` at all, so a derived-id lookup would miss an existing record,
    report "not authorized", and then append a duplicate on the next write.
    `client_id` is the identity; `record_id` is an opaque label we preserve.
    """
    return "sha256:" + hashlib.sha256(str(client_id).encode("utf-8")).hexdigest()


def _same_client(record: dict, client_id) -> bool:
    return str(record.get("client_id", "")).strip() == str(client_id).strip()


def token_state(record: dict) -> str:
    if record.get("authorization_state") == "reauthorization_required":
        return "reauthorization_required"
    expiry = parse_iso(record.get("access_token_expires_at"))
    if not record.get("access_token") or not expiry:
        return "missing"
    if now_utc() >= expiry - timedelta(seconds=TOKEN_REFRESH_MARGIN_S):
        return "expired"
    return "valid"


def pick_record(store: dict, client_id=None):
    records = [r for r in (store.get("records") or []) if isinstance(r, dict)]
    if not records:
        return None
    if client_id:
        matches = [r for r in records if _same_client(r, client_id)]
        return matches[0] if matches else None
    default_id = store.get("default_record_id")
    if default_id:
        for rec in records:
            if rec.get("record_id") == default_id:
                return rec
    for rec in records:
        if token_state(rec) == "valid":
            return rec
    return records[0]


def upsert_record(store: dict, record: dict) -> None:
    """Merge by client_id, preserving whatever record_id already existed."""
    records = store.setdefault("records", [])
    for index, existing in enumerate(records):
        if isinstance(existing, dict) and _same_client(existing, record.get("client_id")):
            merged = dict(existing)
            merged.update(record)
            if existing.get("record_id"):
                merged["record_id"] = existing["record_id"]
            if record.get("authorization_state") == "active":
                for key in ("reauthorization_error_code", "reauthorization_reason",
                            "reauthorization_marked_at"):
                    merged.pop(key, None)
            records[index] = merged
            store["default_record_id"] = merged.get("record_id")
            return
    records.append(record)
    store["default_record_id"] = record.get("record_id")


# --------------------------------------------------------------------------
# Sequential pacing
# --------------------------------------------------------------------------

def pace_path() -> str:
    return credentials_path() + ".lastcall"


def wait_for_turn() -> None:
    try:
        with open(pace_path(), "r", encoding="utf-8") as handle:
            last = float(handle.read().strip() or 0)
    except (OSError, ValueError):
        last = 0.0
    delta = time.time() - last
    if 0 <= delta < MIN_CALL_INTERVAL_S:
        time.sleep(MIN_CALL_INTERVAL_S - delta)


def stamp_call() -> None:
    path = pace_path()
    try:
        ensure_dir(os.path.dirname(path))
        existed = os.path.exists(path)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(str(time.time()))
        if not existed:
            _harden_file(path)
    except OSError:
        pass


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class TransportError(Exception):
    """Network-level failure: no response was seen at all."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects.

    urllib follows them by default and downgrades POST to GET on 301/302/303,
    which would silently change a write's method and drop its body.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _decode_body(raw_bytes, resp_headers):
    """Decode a response body, decompressing if the server compressed anyway."""
    encoding = ""
    for key, value in (resp_headers or {}).items():
        if key.lower() == "content-encoding":
            encoding = (value or "").lower().strip()
            break
    try:
        if encoding == "gzip":
            raw_bytes = gzip.decompress(raw_bytes)
        elif encoding == "deflate":
            import zlib
            try:
                raw_bytes = zlib.decompress(raw_bytes)
            except zlib.error:
                raw_bytes = zlib.decompress(raw_bytes, -zlib.MAX_WBITS)
    except (OSError, ValueError):
        pass
    return raw_bytes.decode("utf-8", errors="replace")


def http_request(method, url, headers=None, body=None, timeout=DEFAULT_TIMEOUT_S):
    """One HTTP exchange. Returns (status, headers, raw_text, elapsed)."""
    request = urllib.request.Request(url=url, method=method.upper())
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    data = body.encode("utf-8") if isinstance(body, str) else body
    if not any(k.lower() == "accept-encoding" for k in (headers or {})):
        request.add_header("Accept-Encoding", "identity")
    started = time.time()
    try:
        with _OPENER.open(request, data=data, timeout=timeout) as response:
            head = dict(response.headers)
            raw = _decode_body(response.read(), head)
            return response.getcode(), head, raw, time.time() - started
    except urllib.error.HTTPError as exc:
        head = dict(exc.headers or {})
        raw = _decode_body(exc.read(), head)
        return exc.code, head, raw, time.time() - started
    except (urllib.error.URLError, OSError) as exc:
        raise TransportError(str(getattr(exc, "reason", exc)))


# --------------------------------------------------------------------------
# Token lifecycle
#
# The token endpoint is the one response this client parses, because its shape
# is fixed by references 1763/1764 and verified live: {"code":0,"data":{...}}.
# --------------------------------------------------------------------------

def token_post(form: dict):
    body = urllib.parse.urlencode(form)
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Call-Source": CALL_SOURCE,
        VERSION_HEADER: SKILLS_VERSION,
        "User-Agent": USER_AGENT,
    }
    wait_for_turn()
    stamp_call()
    status, _, raw, _ = http_request("POST", BASE_URL + TOKEN_PATH, headers, body)
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        parsed = None
    return status, parsed, raw


def apply_token_data(record: dict, data: dict) -> dict:
    expires_in = int(data.get("expires_in") or 86400)
    record["access_token"] = data.get("access_token")
    if data.get("refresh_token"):
        record["refresh_token"] = data.get("refresh_token")
    record["scope"] = data.get("scope", record.get("scope"))
    record["token_type"] = data.get("token_type", "Bearer")
    record["access_token_expires_at"] = iso(now_utc() + timedelta(seconds=expires_in))
    # Reference 1764: a successful refresh resets the 30-day refresh window and
    # leaves the refresh_token itself unchanged. Verified live.
    record["refresh_token_expires_at"] = iso(now_utc() + timedelta(days=30))
    record["authorization_state"] = "active"
    record.pop("reauthorization_error_code", None)
    record.pop("reauthorization_reason", None)
    record.pop("reauthorization_marked_at", None)
    record["updated_at"] = iso(now_utc())
    return record


def _error_code(parsed):
    if not isinstance(parsed, dict):
        return None
    value = parsed.get("code")
    if value is None:
        value = parsed.get("error_code")
    return None if value is None else str(value).strip()


def _error_message(parsed) -> str:
    if not isinstance(parsed, dict):
        return ""
    for key in ("message", "error_msg", "msg"):
        value = parsed.get(key)
        if value is not None:
            return str(value)
    return ""


def _mark_reauthorization_required(record: dict, code: str, reason: str) -> dict:
    record["authorization_state"] = "reauthorization_required"
    record["reauthorization_error_code"] = code
    record["reauthorization_reason"] = reason
    record["reauthorization_marked_at"] = iso(now_utc())
    # An older client must not accidentally reuse credentials that the server
    # has definitively rejected. A new authorization overwrites these fields.
    record.pop("access_token", None)
    record.pop("refresh_token", None)
    record.pop("access_token_expires_at", None)
    record.pop("refresh_token_expires_at", None)
    record["updated_at"] = iso(now_utc())
    return record


def _stop_for_reauthorization(record: dict):
    emit({
        "error": "reauthorization_required",
        "message": "当前授权已不可刷新，需要重新完成 OAuth 授权；已停止重复刷新。",
        "error_code": record.get("reauthorization_error_code"),
        "reason": record.get("reauthorization_reason"),
        "marked_at": record.get("reauthorization_marked_at"),
    }, EXIT_LOCAL)


def refresh_record(record: dict, store: dict) -> dict:
    refresh_token = record.get("refresh_token")
    if not refresh_token:
        fail_local("凭据中没有 refresh_token，需要重新走一次授权。")
    # Refresh takes ONLY grant_type and refresh_token — no client_id,
    # no client_secret, no Authorization header (reference 1764).
    status, parsed, raw = token_post({"grant_type": "refresh_token",
                                      "refresh_token": refresh_token})
    if not isinstance(parsed, dict) or parsed.get("code") != 0:
        code = _error_code(parsed)
        if code in REAUTHORIZATION_CODES:
            reason = _error_message(parsed) or (
                "refresh_token 不存在或已过期" if code == "227027"
                else "refresh_token 已被后续授权替换")
            _mark_reauthorization_required(record, code, reason)
            upsert_record(store, record)
            save_store(store)
            _stop_for_reauthorization(record)
        emit({
            "error": "token_refresh_failed",
            "message": "刷新访问令牌失败，授权可能已被撤销或过期，需要重新授权。",
            "http_status": status,
            "response_body": (raw or "")[:4000],
        }, EXIT_HTTP_ERROR)
    return apply_token_data(record, parsed.get("data") or {})


def usable_record(client_id=None):
    """Return a record with a live access_token, refreshing under lock if needed."""
    with FileLock(lock_path()):
        store = load_store()
        record = pick_record(store, client_id)
        if not record:
            fail_local("本机没有找到三连授权凭据。请先完成授权："
                       "先运行 `auth-url` 拿到授权链接，用户授权后再运行 `auth-exchange`。",
                       credentials_path=credentials_path())
        state = token_state(record)
        if state == "reauthorization_required":
            _stop_for_reauthorization(record)
        if state != "valid":
            record = refresh_record(record, store)
            upsert_record(store, record)
            save_store(store)
        return record


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def read_secret(prompt: str) -> str:
    """Read a secret without it ever appearing in argv or the process title."""
    env_value = os.environ.get("BILIBILI_MAPI_CLIENT_SECRET")
    if env_value:
        return env_value.strip()
    if sys.stdin.isatty():
        import getpass
        return getpass.getpass(prompt).strip()
    return sys.stdin.readline().strip()


def cmd_auth_url(args):
    client_id = str(args.client_id).strip()
    state = secrets.token_urlsafe(24)
    with FileLock(lock_path()):
        store = load_store()
        store["pending_auth"] = {
            "state": state,
            "client_id": client_id,
            "created_at": iso(now_utc()),
            "expires_at": iso(now_utc() + timedelta(seconds=PENDING_AUTH_TTL_S)),
        }
        save_store(store)
        expires_at = store["pending_auth"]["expires_at"]
    url = "%s?client_id=%s&state=%s" % (
        AUTHORIZE_URL, urllib.parse.quote(client_id), urllib.parse.quote(state))
    emit({
        "authorization_url": url,
        "expires_at": expires_at,
        "next": "请用户在浏览器打开该链接并完成授权；授权后页面可能显示无法访问，"
                "让用户复制地址栏中的完整 URL，再用 auth-exchange 交换令牌。",
    }, EXIT_OK)


def cmd_auth_exchange(args):
    callback = args.callback_url or sys.stdin.readline().strip()
    if not callback:
        fail_local("需要用户授权后浏览器地址栏中的完整回调 URL。")

    parsed_url = urllib.parse.urlparse(callback)
    query = urllib.parse.parse_qs(parsed_url.query)
    code = (query.get("code") or [None])[0]
    got_state = (query.get("state") or [None])[0]
    if not code:
        fail_local("回调 URL 中没有 code 参数。请确认复制的是授权完成后的完整地址。")

    # redirect_uri for the exchange is the callback URL without query/fragment.
    redirect_uri = urllib.parse.urlunparse(
        (parsed_url.scheme, parsed_url.netloc, parsed_url.path, "", "", ""))

    with FileLock(lock_path()):
        store = load_store()
        pending = store.get("pending_auth") or {}
        expires = parse_iso(pending.get("expires_at"))
        if not pending.get("state"):
            fail_local("没有待处理的授权请求。请先运行 auth-url。")
        if expires and now_utc() > expires:
            store.pop("pending_auth", None)
            save_store(store)
            fail_local("本次授权请求已超时。请重新运行 auth-url。")
        if not secrets.compare_digest(str(pending["state"]), str(got_state or "")):
            store.pop("pending_auth", None)
            save_store(store)
            fail_local("state 校验失败：回调可能来自另一次授权尝试。已作废，请重新授权。")
        client_id = pending["client_id"]

    client_secret = read_secret("client_secret: ")
    if not client_secret:
        fail_local("缺少 client_secret。可用环境变量 BILIBILI_MAPI_CLIENT_SECRET 传入，"
                   "或通过 stdin 提供；不要作为命令行参数传递。")

    status, parsed, raw = token_post({
        "grant_type": "authorization_code",
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "redirect_uri": redirect_uri,
    })
    if not isinstance(parsed, dict) or parsed.get("code") != 0:
        emit({
            "error": "token_exchange_failed",
            "message": "换取访问令牌失败。请对照 references/1810_OAuth2.0错误码.md 判断响应中的错误码。",
            "http_status": status,
            "response_body": (raw or "")[:4000],
        }, EXIT_HTTP_ERROR)

    record = {
        "record_id": record_id_for(client_id),
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "created_at": iso(now_utc()),
    }
    apply_token_data(record, parsed.get("data") or {})

    with FileLock(lock_path()):
        store = load_store()
        store.pop("pending_auth", None)
        upsert_record(store, record)
        save_store(store)

    emit({
        "message": "授权成功，凭据已保存到本机受保护位置。",
        "record_id": record["record_id"],
        "client_id": mask(client_id),
        "access_token_expires_at": record["access_token_expires_at"],
        "refresh_token_expires_at": record["refresh_token_expires_at"],
        "credentials_path": credentials_path(),
        "next": "下一步用 call 查询授权主体与账户："
                "GET /open_api/oauth2/subjects 与 /open_api/oauth2/advertisers。",
    }, EXIT_OK)


def cmd_token_status(args):
    with FileLock(lock_path()):
        store = load_store()
        record = pick_record(store, args.client_id)
    if not record:
        emit({"token_state": "missing", "message": "本机没有三连授权凭据，需要先授权。",
              "credentials_path": credentials_path()}, EXIT_LOCAL)
    state = token_state(record)
    payload = {
        "token_state": state,
        "record_id": record.get("record_id"),
        "client_id": mask(record.get("client_id")),
        "access_token_expires_at": record.get("access_token_expires_at"),
        "refresh_token_expires_at": record.get("refresh_token_expires_at"),
        "selected_account_ids": record.get("selected_account_ids", []),
        "credentials_path": credentials_path(),
    }
    if state == "reauthorization_required":
        payload.update({
            "error": "reauthorization_required",
            "message": "当前授权需要重新完成 OAuth 授权；不会再次尝试刷新旧令牌。",
            "error_code": record.get("reauthorization_error_code"),
            "reason": record.get("reauthorization_reason"),
            "marked_at": record.get("reauthorization_marked_at"),
        })
    emit(payload, EXIT_LOCAL if state == "reauthorization_required" else EXIT_OK)


def cmd_token_refresh(args):
    with FileLock(lock_path()):
        store = load_store()
        record = pick_record(store, args.client_id)
        if not record:
            fail_local("本机没有三连授权凭据，需要先授权。")
        if token_state(record) == "reauthorization_required":
            _stop_for_reauthorization(record)
        record = refresh_record(record, store)
        upsert_record(store, record)
        save_store(store)
    emit({
        "message": "访问令牌已刷新。",
        "access_token_expires_at": record["access_token_expires_at"],
        "refresh_token_expires_at": record["refresh_token_expires_at"],
    }, EXIT_OK)


def load_body(args):
    """Body comes from a file or stdin — never from argv.

    Keeping bodies off the command line avoids shell quoting corruption and
    keeps anything sensitive out of the process table and shell history.
    """
    if args.body_file:
        if args.body_file == "-":
            return sys.stdin.read()
        try:
            with open(args.body_file, "r", encoding="utf-8") as handle:
                return handle.read()
        except OSError as exc:
            fail_local("请求体文件读取失败：%s（%s）" % (args.body_file, exc))
    return None


def _response_facts(http_status: int, raw: str) -> dict:
    try:
        parsed = json.loads(raw) if raw else None
    except (json.JSONDecodeError, TypeError):
        parsed = None
    code = _error_code(parsed)
    message = _error_message(parsed)
    state = ""
    if isinstance(parsed, dict) and parsed.get("status") is not None:
        state = str(parsed.get("status")).strip().lower()
    explicit_failure = (
        code is not None and code not in {"0", "200"}
    ) or state in {"fail", "failed", "failure", "error"}
    return {
        "parsed": parsed,
        "code": code,
        "message": message,
        "state": state,
        "explicit_failure": explicit_failure,
        "http_failure": http_status < 200 or http_status >= 300,
    }


def _is_known_transient(http_status: int, facts: dict) -> bool:
    if http_status in TRANSIENT_HTTP_STATUSES:
        return True
    if facts["code"] in TRANSIENT_CODES:
        return True
    if facts["code"] in TRANSIENT_GRPC_CODES:
        return bool(TRANSIENT_MESSAGE.search(facts["message"] or ""))
    # 999999 is an umbrella error. Logs also show it for invalid JSON and
    # downstream 404, so only a message that identifies a temporary downstream
    # condition makes it retryable.
    return facts["code"] == "999999" and bool(
        TRANSIENT_MESSAGE.search(facts["message"] or ""))


def _is_known_read(method: str, path: str) -> bool:
    return method in READ_METHODS or (
        method == "POST" and path in READ_ONLY_POST_PATHS)


def _response_payload(method, path, started, status, raw, elapsed, facts,
                      classification, retry_count=0, retry_reason=None):
    payload = {
        "method": method,
        "path": path,
        "http_status": status,
        "request_started_at": started,
        "elapsed_ms": int(elapsed * 1000),
        "classification": classification,
        "retry_count": retry_count,
        "response_body": (raw or "")[:RESPONSE_BODY_LIMIT],
        "truncated": len(raw or "") > RESPONSE_BODY_LIMIT,
        "note": "仍须对照该接口的 reference 判断业务成功、部分成功与字段语义。",
    }
    if facts.get("code") is not None:
        payload["response_code"] = facts["code"]
    if retry_reason:
        payload["retry_reason"] = retry_reason
    return payload


def cmd_call(args):
    method = args.method.upper()
    path = args.path
    if not path.startswith("/"):
        fail_local("path 必须以 / 开头，例如 /open_api/cpc/v3/account/account_info/get")
    if not path.startswith(MAPI_PATH_PREFIX):
        fail_local(
            "拒绝调用：%s 不在 MAPI 路径前缀 %s 之下。`call` 会带上 Access Token —— "
            "把非 MAPI 路径送进来会把广告主令牌发到不该发的地方。"
            "B 站公开接口、素材预签名上传等请用普通 HTTP 客户端，不要走本客户端。"
            % (path, MAPI_PATH_PREFIX))

    body_text = load_body(args)
    if body_text is not None:
        try:
            json.loads(body_text)
        except json.JSONDecodeError as exc:
            fail_local("请求体不是合法 JSON：%s" % exc)

    query = ""
    if args.query_file:
        try:
            with open(args.query_file, "r", encoding="utf-8") as handle:
                params = json.load(handle)
            if not isinstance(params, dict):
                fail_local("query 参数文件内容必须是 JSON 对象")
            # MAPI 网关把 query 参数逐个 toString 后透传，重复参数（a=1&a=2）会在下游变成
            # 数组的 toString 结果而不是两个值。所有对外文档的多值 query 参数都约定用英文
            # 逗号分隔，因此这里把列表拼成逗号串，而不是用 doseq 展开成重复参数。
            flat = {}
            for key, value in params.items():
                if isinstance(value, (list, tuple)):
                    if not value:
                        continue
                    flat[key] = ",".join(str(item) for item in value)
                else:
                    flat[key] = value
            query = "?" + urllib.parse.urlencode(flat, doseq=False)
        except (OSError, json.JSONDecodeError) as exc:
            fail_local("query 参数文件读取失败：%s" % exc)

    record = usable_record(args.client_id)
    url = BASE_URL + path + query
    headers = {
        "Authorization": "Bearer %s" % record["access_token"],
        "X-Call-Source": CALL_SOURCE,
        VERSION_HEADER: SKILLS_VERSION,
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if body_text is not None:
        headers["Content-Type"] = "application/json"

    is_read = _is_known_read(method, path)

    # The lock spans the exchange and its single permitted retry: at most one
    # MAPI request in flight, including across concurrently running windows.
    with FileLock(lock_path()):
        retry_reason = None
        for attempt in range(2 if is_read else 1):
            wait_for_turn()
            stamp_call()
            started = iso(now_utc())
            try:
                status, _, raw, elapsed = http_request(
                    method, url, headers, body_text, timeout=args.timeout)
            except TransportError as exc:
                if is_read and attempt == 0:
                    retry_reason = "read_transport_failure"
                    time.sleep(TRANSIENT_RETRY_BACKOFF_S)
                    continue
                is_write = not is_read
                emit({
                    "error": "unknown_write_outcome" if is_write else "no_response",
                    "classification": ("unknown_write_outcome" if is_write
                                       else "transient_read_failure"),
                    "message": "请求未收到响应：%s" % exc,
                    "method": method,
                    "path": path,
                    "request_started_at": started,
                    "retry_count": attempt,
                    "guidance": (
                        "写请求结果未知。只能用文档明确的查询接口回读；绝不自动重发。"
                        if is_write else "只读请求已完成一次退避重试，仍无响应；已停止。"),
                }, EXIT_UNKNOWN_OUTCOME if is_write else EXIT_NO_RESPONSE)

            facts = _response_facts(status, raw)
            if facts["code"] in RATE_LIMIT_CODES:
                payload = _response_payload(
                    method, path, started, status, raw, elapsed, facts,
                    "frequency_control", attempt, retry_reason)
                payload["guidance"] = "频控命中：立即停止；不重试、不探测。"
                emit(payload, EXIT_HTTP_ERROR)

            if _is_known_transient(status, facts):
                if not is_read:
                    payload = _response_payload(
                        method, path, started, status, raw, elapsed, facts,
                        "unknown_write_outcome", 0)
                    payload["guidance"] = (
                        "写请求遇到临时下游故障，结果未知。只能回读确认；绝不自动重发。")
                    emit(payload, EXIT_UNKNOWN_OUTCOME)
                if attempt == 0:
                    retry_reason = "temporary_downstream_failure"
                    time.sleep(TRANSIENT_RETRY_BACKOFF_S)
                    continue
                payload = _response_payload(
                    method, path, started, status, raw, elapsed, facts,
                    "transient_read_failure", 1, retry_reason)
                payload["guidance"] = "只读请求退避重试一次后仍失败；已停止。"
                emit(payload, EXIT_HTTP_ERROR)

            if facts["explicit_failure"]:
                emit(_response_payload(
                    method, path, started, status, raw, elapsed, facts,
                    "business_error", attempt, retry_reason), EXIT_HTTP_ERROR)

            classification = (
                "http_error" if facts["http_failure"]
                else "no_universal_error_detected")
            emit(_response_payload(
                method, path, started, status, raw, elapsed, facts,
                classification, attempt, retry_reason),
                EXIT_HTTP_ERROR if facts["http_failure"] else EXIT_OK)


def cmd_doctor(args):
    path = credentials_path()
    report = {
        "python_version": platform.python_version(),
        "python_executable": sys.executable,
        "platform": platform.system(),
        "credentials_path": path,
        "credentials_exists": os.path.exists(path),
        "base_url": BASE_URL,
        "min_call_interval_s": MIN_CALL_INTERVAL_S,
    }
    if os.path.exists(path) and platform.system() != "Windows":
        mode = stat.S_IMODE(os.stat(path).st_mode)
        report["credentials_mode"] = oct(mode)
        report["credentials_mode_ok"] = mode == 0o600
        if mode != 0o600:
            report["warning"] = "凭据文件权限不是 0600，存在被其他本机用户读取的风险。"
        sidecars = {}
        for side in (lock_path(), pace_path()):
            if os.path.exists(side):
                sidecars[os.path.basename(side)] = oct(stat.S_IMODE(os.stat(side).st_mode))
        if sidecars:
            report["sidecar_modes"] = sidecars
    if os.path.exists(path):
        store = load_store()
        report["records"] = [
            {
                "record_id": rec.get("record_id"),
                "client_id": mask(rec.get("client_id")),
                "token_state": token_state(rec),
                "access_token_expires_at": rec.get("access_token_expires_at"),
            }
            for rec in store.get("records", []) if isinstance(rec, dict)
        ]
    emit(report, EXIT_OK)


# --------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="mapi_client.py",
        description="Bilibili Sanlian Ads MAPI credential and safety client. "
                    "Stores credentials, runs the token lifecycle, and sends one "
                    "authenticated request at a time with conservative error handling.")
    parser.add_argument("--client-id", dest="client_id", default=None,
                        help="选择凭据记录；省略时使用默认记录。")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("auth-url", help="生成授权链接并登记单次 state")
    p.add_argument("client_id", help="开发者平台应用的 client_id（非机密）")
    p.set_defaults(func=cmd_auth_url)

    p = sub.add_parser("auth-exchange", help="用回调 URL 换取并保存令牌")
    p.add_argument("callback_url", nargs="?", default=None,
                   help="授权后浏览器地址栏中的完整 URL；省略则从 stdin 读取")
    p.set_defaults(func=cmd_auth_exchange)

    p = sub.add_parser("token-status", help="查看令牌状态（不发起业务调用）")
    p.set_defaults(func=cmd_token_status)

    p = sub.add_parser("token-refresh", help="强制刷新访问令牌")
    p.set_defaults(func=cmd_token_refresh)

    p = sub.add_parser("call", help="发起一次 MAPI 调用，返回原始响应")
    p.add_argument("method", help="HTTP 方法，如 GET / POST / DELETE")
    p.add_argument("path", help="接口路径，必须来自 references，如 /open_api/cpc/v3/...")
    p.add_argument("--body-file", dest="body_file", default=None,
                   help="JSON 请求体文件路径，'-' 表示从 stdin 读取")
    p.add_argument("--query-file", dest="query_file", default=None,
                   help="JSON 文件，内容为 query 参数键值对")
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S)
    p.set_defaults(func=cmd_call)

    p = sub.add_parser("doctor", help="自检：路径、权限、令牌状态")
    p.set_defaults(func=cmd_doctor)

    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except SystemExit:
        raise
    except KeyboardInterrupt:
        fail_local("已被用户中断。")
    except Exception as exc:  # noqa: BLE001 - last resort, must not leak secrets
        emit({"error": "internal", "message": "%s: %s" % (type(exc).__name__, exc)},
             EXIT_NO_RESPONSE)


if __name__ == "__main__":
    main()
