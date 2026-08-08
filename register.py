#!/usr/bin/env python3
import asyncio
import json
import os
import random
import re
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# ── Config ────────────────────────────────────────────────────────────────────

_ROOT = Path(__file__).resolve().parent

def _env(key: str, default: str = "") -> str:
    return (os.environ.get(key) or default).strip()

# Load .env if present
_env_file = _ROOT / ".env"
if _env_file.is_file():
    for line in _env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

CF_API_BASE = _env("CF_API_BASE", "")
CF_DOMAIN = _env("CF_DOMAIN", "")
CF_PASSWORD = _env("CF_PASSWORD", "")

ETTEUM_URL = _env("ETTEUM_URL", "").rstrip("/")
ETTEUM_KEY = _env("ETTEUM_KEY", "")

# 9router SQLite inject (provider=grok-cli oauth row)
NINEROUTER_DB = Path(_env(
    "NINEROUTER_DB",
    str(Path.home() / ".9router" / "db" / "data.sqlite"),
)).expanduser()
NINEROUTER_ENABLED = (_env("NINEROUTER_ENABLED", "1") or "1").lower() not in (
    "0", "false", "no", "off",
)

XAI_GRPC_HOST = "accounts.x.ai"
XAI_CLIENT_ID = "b1a00492-073a-47ea-816f-4c329264a828"
TURNSTILE_SITEKEY = "0x4AAAAAAAhr9JGVDZbrZOo0"
OAUTH_RETRIES = 2
SKIP_CHAT_PROBE = False

_cached_signup_action_id: str = ""


def _fetch_signup_action_id() -> str:
    """Return the Next.js server action ID for signup.

    Captured from live xAI signup POST request.
    """
    return "7f09a33abde784e87cd6cf347b96ec73d7ece6e695"

# ── Protobuf Encoder ──────────────────────────────────────────────────────────

def encode_varint(value: int) -> bytes:
    """Encode an integer as a protobuf varint."""
    result = bytearray()
    while value > 0x7F:
        result.append((value & 0x7F) | 0x80)
        value >>= 7
    result.append(value & 0x7F)
    return bytes(result)


def encode_field(field_num: int, wire_type: int, value: bytes) -> bytes:
    """Encode a single protobuf field."""
    tag = encode_varint((field_num << 3) | wire_type)
    return tag + value


def encode_string(field_num: int, value: str) -> bytes:
    """Encode a string field (wire type 2)."""
    data = value.encode("utf-8")
    return encode_field(field_num, 2, encode_varint(len(data)) + data)


def encode_message(fields: bytes) -> bytes:
    """Wrap encoded fields in a gRPC-Web frame."""
    # gRPC-Web: 1 byte flags (0) + 4 bytes big-endian length + message
    msg_len = len(fields)
    return b"\x00" + msg_len.to_bytes(4, "big") + fields


def decode_varint(data: bytes, pos: int) -> tuple:
    """Decode a protobuf varint from data at pos."""
    result = 0
    shift = 0
    while pos < len(data):
        b = data[pos]
        result |= (b & 0x7F) << shift
        pos += 1
        if not (b & 0x80):
            break
        shift += 7
    return result, pos


def decode_protobuf(data: bytes) -> dict:
    """Simple protobuf decoder returning {field_num: [(wire_type, value)]}."""
    pos = 0
    fields = {}
    while pos < len(data):
        tag, pos = decode_varint(data, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:  # varint
            val, pos = decode_varint(data, pos)
            fields.setdefault(field_num, []).append(val)
        elif wire_type == 2:  # length-delimited
            length, pos = decode_varint(data, pos)
            val = data[pos:pos + length]
            pos += length
            try:
                fields.setdefault(field_num, []).append(val.decode("utf-8"))
            except UnicodeDecodeError:
                fields.setdefault(field_num, []).append(val)
        else:
            break  # skip unknown wire types
    return fields


# ── gRPC-Web Client ──────────────────────────────────────────────────────────

def grpc_call(service: str, method: str, message: bytes) -> bytes:
    """Make a gRPC-Web call and return the response message bytes."""
    import http.client
    import ssl

    url_path = f"/{service}/{method}"
    frame = encode_message(message)

    ctx = ssl.create_default_context()
    conn = http.client.HTTPSConnection(XAI_GRPC_HOST, 443, timeout=30, context=ctx)
    headers = {
        "Content-Type": "application/grpc-web+proto",
        "X-Grpc-Web": "1",
        "X-User-Agent": "connect-es/2.1.1",
        "Accept": "application/grpc-web+proto",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36",
    }
    try:
        conn.request("POST", url_path, body=frame, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
    finally:
        conn.close()

    if status >= 400:
        raise RuntimeError(f"gRPC {service}/{method} → HTTP {status}: {raw[:200]}")

    if len(raw) < 5:
        raise RuntimeError(f"gRPC response too short: {raw.hex()}")

    # Parse gRPC-Web frames (may have message + trailer)
    pos = 0
    msg = b""
    trailer = b""
    while pos + 5 <= len(raw):
        flags = raw[pos]
        frame_len = int.from_bytes(raw[pos + 1:pos + 5], "big")
        frame_data = raw[pos + 5:pos + 5 + frame_len]
        pos += 5 + frame_len
        if flags & 0x80:  # trailer frame
            trailer = frame_data
        else:  # message frame
            msg = frame_data

    # Check gRPC status in trailer
    if trailer:
        trailer_str = trailer.decode("utf-8", errors="replace")
        if "grpc-status:0" not in trailer_str:
            # Extract error details
            raise RuntimeError(f"gRPC {service}/{method} failed: {trailer_str[:200]}")

    return msg


# ── cf-temp-email API ─────────────────────────────────────────────────────────

TEMPMAIL_API = "https://api.portal-tools.my.id"


def _tempmail_request(method: str, path: str, data: dict = None) -> dict:
    """HTTP request to portal-tools.my.id temp mail API."""
    import http.client
    import ssl

    parsed = urllib.parse.urlparse(TEMPMAIL_API)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    use_ssl = parsed.scheme == "https"

    ctx = ssl.create_default_context()
    conn = (http.client.HTTPSConnection if use_ssl else http.client.HTTPConnection)(
        host, port, timeout=30, context=ctx if use_ssl else None
    )

    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36",
        "Accept": "application/json",
    }

    body = json.dumps(data) if data is not None else None
    for attempt in range(3):
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            resp_body = resp.read().decode("utf-8", errors="replace")
            if resp.status >= 500 and attempt < 2:
                time.sleep(2 * (attempt + 1))
                conn.close()
                conn = (http.client.HTTPSConnection if use_ssl else http.client.HTTPConnection)(
                    host, port, timeout=30, context=ctx if use_ssl else None
                )
                continue
            if resp.status >= 400:
                raise RuntimeError(f"tempmail {method} {path} → {resp.status}: {resp_body[:300]}")
            return json.loads(resp_body)
        except (http.client.RemoteDisconnected, ConnectionError, OSError) as e:
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                conn.close()
                conn = (http.client.HTTPSConnection if use_ssl else http.client.HTTPConnection)(
                    host, port, timeout=30, context=ctx if use_ssl else None
                )
                continue
            raise RuntimeError(f"tempmail {method} {path} → connection error: {e}") from e
        finally:
            conn.close()


def create_temp_email() -> dict:
    """Create a new temp email. Returns {jwt, address, address_id}."""
    result = _tempmail_request("POST", "/api/generate")
    address = result.get("email") or result.get("address") or ""
    if not address:
        raise RuntimeError(f"Failed to create temp email: {result}")
    return {"jwt": address, "address": address, "address_id": address}


def fetch_messages(jwt_token: str) -> list:
    """Fetch messages for the temp email address."""
    email = jwt_token
    result = _tempmail_request("GET", f"/api/inbox/{email}")
    messages = result.get("messages", []) if isinstance(result, dict) else []
    normalized = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        normalized.append({
            "id": msg.get("id") or msg.get("message_id") or "",
            "message_id": msg.get("id") or msg.get("message_id") or "",
            "subject": msg.get("subject") or "",
            "sender": msg.get("sender") or "",
            "received_at": msg.get("received_at") or "",
        })
    return normalized


def wait_for_otp(jwt_token: str, timeout_s: int = 120,
                 email: str = "") -> str:
    """Poll for OTP email and extract the 6-char code from Subject or Body."""
    deadline = time.time() + timeout_s
    seen_ids = set()

    while time.time() < deadline:
        try:
            messages = fetch_messages(jwt_token)
        except Exception as e:
            print(f"  [otp] fetch error: {e}", flush=True)
            time.sleep(3)
            continue

        for msg in messages:
            msg_id = str(msg.get("id") or msg.get("message_id") or "")
            if msg_id in seen_ids:
                continue
            seen_ids.add(msg_id)

            subject = msg.get("subject", "")

            match = re.search(r"confirmation code:\s*([A-Z0-9]{3})-?([A-Z0-9]{3})", subject, re.I)
            if match:
                code = match.group(1) + match.group(2)
                print(f"  [otp] found: {code}", flush=True)
                return code

            match2 = re.search(r"\b([A-Z0-9]{6})\b", subject)
            if match2:
                code = match2.group(1)
                if not all(c in "0123456789" for c in code):
                    print(f"  [otp] found (fallback): {code}", flush=True)
                    return code

            if email and msg_id:
                try:
                    full = _tempmail_request("GET", f"/api/mail/{email}/{msg_id}")
                    for body_key in ("body_text", "body_html"):
                        body = full.get(body_key, "")
                        if body:
                            match3 = re.search(r"confirmation code:\s*([A-Z0-9]{3})-?([A-Z0-9]{3})", body, re.I)
                            if match3:
                                code = match3.group(1) + match3.group(2)
                                print(f"  [otp] found in {body_key}: {code}", flush=True)
                                return code
                except:
                    pass

        time.sleep(3)

    raise TimeoutError(f"OTP not received within {timeout_s}s")


# ── Turnstile Solver (rebrowser only) ─────────────────────────────────────────

def solve_turnstile(sitekey: str = TURNSTILE_SITEKEY,
                    page_url: str = "https://accounts.x.ai/sign-up") -> str:
    """Mint Turnstile via rebrowser interactive widget (bun + Xvfb)."""
    import shutil
    import subprocess

    solver_dir = _ROOT / "turnstile_rebrowser"
    solve_ts = solver_dir / "solve.ts"
    if not solve_ts.is_file():
        raise RuntimeError(f"rebrowser solver missing: {solve_ts}")

    bun = shutil.which("bun") or str(Path.home() / ".bun" / "bin" / "bun")
    if not Path(bun).is_file():
        raise RuntimeError("bun not found (install bun for turnstile_rebrowser)")

    if not (solver_dir / "node_modules" / "rebrowser-puppeteer-core").exists():
        print("  [turnstile] installing rebrowser deps (bun install)...", flush=True)
        subprocess.run(
            [bun, "install"], cwd=str(solver_dir), check=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
        )

    timeout_s = 90
    cmd = [
        bun, "solve.ts",
        "--sitekey", sitekey,
        "--url", page_url,
        "--timeout", str(timeout_s * 1000),
        "--json",
    ]
    print(f"  [turnstile] rebrowser mint url={page_url}", flush=True)
    try:
        proc = subprocess.run(
            cmd, cwd=str(solver_dir),
            capture_output=True, text=True, timeout=timeout_s + 30,
            env={**os.environ, "NODE_ENV": "development"},
        )
    except subprocess.TimeoutExpired as e:
        raise TimeoutError(f"rebrowser turnstile timeout ({timeout_s}s)") from e

    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        raise RuntimeError(
            f"rebrowser failed rc={proc.returncode}: "
            f"{out[-300:] or err[-300:] or 'no output'}"
        )
    line = out.splitlines()[-1] if out else ""
    try:
        data = json.loads(line)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"rebrowser non-JSON: {out[-300:]}") from e
    if data.get("error"):
        raise RuntimeError(f"rebrowser error: {data['error']}")
    token = data.get("token") or ""
    if len(token) < 10:
        raise RuntimeError(f"rebrowser empty token: {data}")
    print(
        f"  [turnstile] rebrowser ok len={len(token)} "
        f"elapsed={data.get('elapsed_ms')}ms",
        flush=True,
    )
    return token


# ── xAI Sign-up Flow ─────────────────────────────────────────────────────────

def step1_create_email_code(email: str, castle_token: str = "") -> bool:
    """gRPC: CreateEmailValidationCode — sends OTP to email.

    grpc_call already raises on non-zero trailer status. Empty body is OK.
    """
    fields = encode_string(1, email)
    if castle_token:
        fields += encode_string(3, castle_token)
    grpc_call("auth_mgmt.AuthManagement", "CreateEmailValidationCode", fields)
    return True


def step2_verify_code(email: str, code: str) -> bool:
    """gRPC: VerifyEmailValidationCode — verifies the OTP."""
    fields = encode_string(1, email) + encode_string(2, code)
    grpc_call("auth_mgmt.AuthManagement", "VerifyEmailValidationCode", fields)
    return True


def step3_validate_password(email: str, password: str) -> bool:
    """gRPC: ValidatePassword — validates password meets requirements."""
    fields = encode_string(4, email) + encode_string(5, password)
    grpc_call("auth_mgmt.AuthManagement", "ValidatePassword", fields)
    return True


def _signup_error_from_body(body: str) -> str:
    """Extract real action error from Next.js server-action / RSC body.

    Ignore RSC noise like `"error":"$undefined"`. Prefer known failure markers
    and JSON blobs that look like `{error:"...turnstile..."}`.
    """
    if not body:
        return ""
    # Strong known failures first
    if "Failed to verify Cloudflare turnstile" in body:
        return "Failed to verify Cloudflare turnstile token."
    # Action result lines like: 1:{"error":"[internal] ...","traceId":"$undefined"}
    for m in re.finditer(r'\d+:\{"error":"((?:\\.|[^"\\])+)"', body):
        err = m.group(1).encode("utf-8").decode("unicode_escape", errors="replace")
        if err and err not in ("$undefined", "undefined", "null"):
            return err
    return ""


def step4_sign_up(email: str, password: str, first_name: str, last_name: str,
                  otp_code: str, turnstile_token: str,
                  castle_token: str = "") -> dict:
    """POST /sign-up — creates the account. Returns response data.

    Success signal (live): Set-Cookie last-logged-in-with=EMAIL (and often sso).
    HTTP 200 alone is NOT success — bad turnstile still returns 200 RSC with error.
    """
    import http.client
    import ssl
    import uuid

    conversion_id = str(uuid.uuid4())
    payload = [{
        "emailValidationCode": otp_code,
        "createUserAndSessionRequest": {
            "email": email,
            "givenName": first_name,
            "familyName": last_name,
            "clearTextPassword": password,
            "tosAcceptedVersion": 1,
        },
        "turnstileToken": turnstile_token,
        "conversionId": conversion_id,
    }]
    if castle_token:
        payload[0]["castleRequestToken"] = castle_token

    body = json.dumps(payload)
    ctx = ssl.create_default_context()
    conn = http.client.HTTPSConnection("accounts.x.ai", 443, timeout=30, context=ctx)
    headers = {
        "Content-Type": "text/plain;charset=UTF-8",
        "Accept": "text/x-component",
        "next-action": _fetch_signup_action_id(),
        "Origin": "https://accounts.x.ai",
        "Referer": "https://accounts.x.ai/sign-up",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36",
    }

    cookies = {}
    try:
        conn.request("POST", "/sign-up", body=body, headers=headers)
        resp = conn.getresponse()
        resp_body = resp.read().decode("utf-8", errors="replace")
        for header_val in resp.getheaders():
            if header_val[0].lower() == "set-cookie":
                parts = header_val[1].split(";")[0].split("=", 1)
                if len(parts) == 2:
                    cookies[parts[0].strip()] = parts[1].strip()
        if resp.status >= 400:
            print(f"  [signup] HTTP {resp.status}: {resp_body[:300]}", flush=True)
            return {"error": f"HTTP {resp.status}", "body": resp_body[:500],
                    "cookies": cookies}
    except Exception as e:
        print(f"  [signup] error: {e}", flush=True)
        return {"error": str(e)}
    finally:
        conn.close()

    err = _signup_error_from_body(resp_body)
    # Positive success markers first (cookies set even if RSC is noisy)
    logged_in = cookies.get("last-logged-in-with", "") == "EMAIL"
    has_sso = bool(cookies.get("sso") or cookies.get("sso-rw"))
    if logged_in or has_sso:
        return {
            "cookies": cookies,
            "sso": cookies.get("sso", cookies.get("sso-rw", "")),
            "body": resp_body[:200],
        }

    if err:
        print(f"  [signup] action error: {err}", flush=True)
        return {"error": err, "body": resp_body[:500], "cookies": cookies,
                "turnstile_rejected": "turnstile" in err.lower()}

    print("  [signup] no session cookie after sign-up", flush=True)
    return {
        "error": "signup returned no session (last-logged-in-with/sso missing)",
        "body": resp_body[:500],
        "cookies": cookies,
        "turnstile_rejected": True,  # allow one rebrowser retry
    }


# ── HTTP helpers (cookie jar) ─────────────────────────────────────────────────

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")


def _merge_cookies(jar: dict, set_cookie_headers: list) -> None:
    for raw in set_cookie_headers:
        parts = raw.split(";")[0].split("=", 1)
        if len(parts) == 2 and parts[0].strip():
            jar[parts[0].strip()] = parts[1].strip()


def _http_request(method: str, url: str, body: str | bytes | None = None,
                  headers: dict | None = None, cookies: dict | None = None,
                  max_redirects: int = 8) -> tuple:
    """HTTP request with redirect + cookie jar updates.

    Returns (status, final_url, response_headers_list, body_str, cookies).
    """
    import http.client
    import ssl

    jar = dict(cookies or {})
    cur = url
    data = body
    meth = method.upper()
    hdrs_in = dict(headers or {})

    for _ in range(max_redirects + 1):
        parsed = urllib.parse.urlparse(cur)
        if parsed.scheme not in ("http", "https"):
            raise RuntimeError(f"Unsupported URL: {cur}")
        ctx = ssl.create_default_context()
        conn = http.client.HTTPSConnection(parsed.hostname, 443, timeout=30, context=ctx)
        path = parsed.path or "/"
        if parsed.query:
            path += f"?{parsed.query}"
        req_headers = {
            "User-Agent": _UA,
            "Accept": "text/html,application/xhtml+xml,application/json,*/*",
        }
        req_headers.update(hdrs_in)
        if jar:
            req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        payload = data
        if isinstance(payload, str):
            payload = payload.encode()
        try:
            conn.request(meth, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            resp_body = resp.read().decode("utf-8", errors="replace")
            resp_headers = resp.getheaders()
            status = resp.status
        finally:
            conn.close()

        set_cookies = [v for n, v in resp_headers if n.lower() == "set-cookie"]
        _merge_cookies(jar, set_cookies)

        if status in (301, 302, 303, 307, 308):
            loc = dict((n.lower(), v) for n, v in resp_headers).get("location")
            if not loc:
                return status, cur, resp_headers, resp_body, jar
            nxt = urllib.parse.urljoin(cur, loc)
            # 303 / classic 302 POST → GET
            if status in (302, 303) or (status == 301 and meth == "POST"):
                meth = "GET"
                data = None
                # drop content-type on redirect GET
                hdrs_in.pop("Content-Type", None)
                hdrs_in.pop("Content-type", None)
            cur = nxt
            continue
        return status, cur, resp_headers, resp_body, jar

    raise RuntimeError(f"Too many redirects for {url}")


def _http_post(url: str, body: str | bytes, content_type: str,
               cookies: dict = None) -> tuple:
    """POST. Returns (status, cookies_dict, body_str)."""
    status, _, _, resp_body, jar = _http_request(
        "POST", url, body=body,
        headers={"Content-Type": content_type},
        cookies=cookies, max_redirects=0,
    )
    return status, jar, resp_body




# ── Sign-in + OAuth device approval ───────────────────────────────────────────

def sign_in(email: str, password: str, turnstile_token: str,
            castle_token: str = "", cookies: dict | None = None) -> dict:
    """Sign in via POST /api/rpc createSession → cookieSetterUrl.

    Browser flow (from accounts.x.ai JS):
      callRpc("createSession", {
        createSessionRequest: {
          credentials: {case:"emailAndPassword",
                        value:{email, clearTextPassword}}
        },
        turnstileToken, castleRequestToken?
      }) → {cookieSetterUrl}
      then window.location = cookieSetterUrl  # sets session cookies
    """
    jar = dict(cookies or {})
    req_body = {
        "rpc": "createSession",
        "req": {
            "createSessionRequest": {
                "credentials": {
                    "case": "emailAndPassword",
                    "value": {
                        "email": email,
                        "clearTextPassword": password,
                    },
                },
            },
            "turnstileToken": turnstile_token,
        },
    }
    if castle_token:
        req_body["req"]["castleRequestToken"] = castle_token

    status, final_url, _, resp_body, jar = _http_request(
        "POST", "https://accounts.x.ai/api/rpc",
        body=json.dumps(req_body),
        headers={
            "Content-Type": "application/json",
            "Origin": "https://accounts.x.ai",
            "Referer": "https://accounts.x.ai/sign-in",
            "Accept": "application/json",
        },
        cookies=jar,
        max_redirects=0,
    )
    if status >= 400:
        # 500 often = bad/expired turnstile (seen with route-intercept tokens)
        raise RuntimeError(f"createSession HTTP {status}: {resp_body[:300]}")

    try:
        data = json.loads(resp_body)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"createSession non-JSON: {resp_body[:300]}") from e

    if data.get("error"):
        err = str(data.get("error"))
        raise RuntimeError(f"createSession error: {err}")

    cookie_setter = data.get("cookieSetterUrl") or data.get("cookie_setter_url") or ""
    if not cookie_setter:
        # Some responses nest under result
        if isinstance(data.get("result"), dict):
            cookie_setter = data["result"].get("cookieSetterUrl", "")
    if not cookie_setter:
        raise RuntimeError(f"createSession missing cookieSetterUrl: {data}")

    print(f"  [signin] cookieSetterUrl obtained, following...", flush=True)
    status, final_url, _, body, jar = _http_request(
        "GET", cookie_setter, cookies=jar, max_redirects=10,
        headers={"Referer": "https://accounts.x.ai/sign-in"},
    )
    print(f"  [signin] cookie setter → HTTP {status} url={final_url[:80]} "
          f"cookies={list(jar.keys())}", flush=True)

    # Heuristic: session cookie names xAI may set
    sso = ""
    for k, v in jar.items():
        kl = k.lower()
        if kl in ("sso", "_sso", "session", "sid", "__session", "auth_token"):
            sso = v
            break
    if not sso and jar:
        # keep any non-cf cookie as session marker
        for k, v in jar.items():
            if not k.startswith("__cf") and not k.startswith("mp_"):
                sso = v
                break

    return {"cookies": jar, "sso": sso, "cookie_setter_url": cookie_setter,
            "final_url": final_url, "raw": data}


def _approve_device_code(user_code: str, cookies: dict) -> dict:
    """Approve device user_code while authenticated.

    Live-verified flow (2026-07-20):
      1. POST https://auth.x.ai/oauth2/device/verify  user_code=...
         → 200/303 https://accounts.x.ai/oauth2/device/consent?user_code=...
      2. POST https://auth.x.ai/oauth2/device/approve
         fields: user_code, action=allow, principal_type=User, principal_id=
         → https://accounts.x.ai/oauth2/device/done
    Consent HTML leaves action/principal_id empty; JS fills action on click.
    Server accepts action=allow (action=approve → "Invalid action").
    """
    jar = dict(cookies or {})
    verify_body = urllib.parse.urlencode({"user_code": user_code})
    status, final_url, _, _body, jar = _http_request(
        "POST", "https://auth.x.ai/oauth2/device/verify",
        body=verify_body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://accounts.x.ai",
            "Referer": f"https://accounts.x.ai/oauth2/device?user_code={user_code}",
        },
        cookies=jar,
        max_redirects=10,
    )
    print(f"  [oauth] device/verify → HTTP {status} url={final_url}", flush=True)

    # Prefer direct approve (verified working). Fall back to form scrape if needed.
    consent_url = f"https://accounts.x.ai/oauth2/device/consent?user_code={user_code}"
    fields = {
        "user_code": user_code,
        "action": "allow",
        "principal_type": "User",
        "principal_id": "",
    }
    # If verify landed on consent HTML, try to harvest principal_id if present.
    if "consent" in final_url or status == 200:
        st_c, final_c, _, html, jar = _http_request(
            "GET", consent_url, cookies=jar, max_redirects=5,
            headers={"Referer": final_url or consent_url},
        )
        if st_c < 400 and html:
            for inp in re.findall(r"<input[^>]*>", html, flags=re.I):
                nm = re.search(r'name=["\']([^"\']+)["\']', inp, re.I)
                if not nm:
                    continue
                name = nm.group(1)
                val_m = re.search(r'value=["\']([^"\']*)["\']', inp, re.I)
                val = val_m.group(1) if val_m else ""
                if name == "principal_id" and val:
                    fields["principal_id"] = val
                elif name == "principal_type" and val:
                    fields["principal_type"] = val
                elif name == "user_code" and val:
                    fields["user_code"] = val

    referer = consent_url
    st2, final2, _, body2, jar = _http_request(
        "POST", "https://auth.x.ai/oauth2/device/approve",
        body=urllib.parse.urlencode(fields),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://accounts.x.ai",
            "Referer": referer,
        },
        cookies=jar,
        max_redirects=10,
    )
    print(f"  [oauth] device/approve action=allow → HTTP {st2} url={final2}", flush=True)
    if st2 >= 400 or "done" not in final2:
        # last-ditch: parse approve form from consent page and force action=allow
        st_c, final_c, _, html, jar = _http_request(
            "GET", consent_url, cookies=jar, max_redirects=5,
            headers={"Referer": final_url or consent_url},
        )
        for fm in re.finditer(r"<form([^>]*)>(.*?)</form>", html or "", flags=re.I | re.S):
            fattrs, finner = fm.group(1), fm.group(2)
            action_m = re.search(r'action=["\']([^"\']+)["\']', fattrs, re.I)
            post_url = action_m.group(1) if action_m else "https://auth.x.ai/oauth2/device/approve"
            if "approve" not in post_url:
                continue
            scraped = {}
            for inp in re.findall(r"<input[^>]*>", finner, flags=re.I):
                nm = re.search(r'name=["\']([^"\']+)["\']', inp, re.I)
                if not nm:
                    continue
                val_m = re.search(r'value=["\']([^"\']*)["\']', inp, re.I)
                scraped[nm.group(1)] = val_m.group(1) if val_m else ""
            scraped["user_code"] = scraped.get("user_code") or user_code
            scraped["action"] = "allow"  # HTML leaves this empty; required by server
            scraped.setdefault("principal_type", "User")
            scraped.setdefault("principal_id", "")
            post_url = urllib.parse.urljoin(final_c, post_url)
            st2, final2, _, body2, jar = _http_request(
                "POST", post_url,
                body=urllib.parse.urlencode(scraped),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": "https://accounts.x.ai",
                    "Referer": final_c,
                },
                cookies=jar,
                max_redirects=10,
            )
            print(f"  [oauth] form approve → HTTP {st2} url={final2}", flush=True)
            break

    if "done" not in (final2 or ""):
        raise RuntimeError(
            f"device approve failed: HTTP {st2} url={final2} body={ (body2 or '')[:200] }"
        )
    return jar


def oauth_device_flow(email: str = "", password: str = "",
                      turnstile_token: str = "", castle_token: str = "",
                      cookies: dict | None = None) -> dict:
    """Get OAuth refresh_token via RFC 8628 device flow (auto-approve if creds given).

    Steps:
      1. POST /oauth2/device/code → device_code + user_code
      2. If email/password: sign_in → session cookies, then approve user_code
      3. Else: print approval URL for manual browser approve
      4. Poll /oauth2/token
    """
    scope = ("openid profile email offline_access "
             "grok-cli:access api:access conversations:read conversations:write")

    body = urllib.parse.urlencode({
        "client_id": XAI_CLIENT_ID,
        "scope": scope,
    })
    status, jar, resp_body = _http_post(
        "https://auth.x.ai/oauth2/device/code", body,
        "application/x-www-form-urlencoded",
        cookies=cookies,
    )
    try:
        device_data = json.loads(resp_body)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Device flow start non-JSON (HTTP {status}): {resp_body[:300]}") from e

    device_code = device_data.get("device_code")
    user_code = device_data.get("user_code")
    expires_in = int(device_data.get("expires_in", 1800))
    interval = int(device_data.get("interval", 5))
    verification_uri_complete = device_data.get(
        "verification_uri_complete",
        f"https://accounts.x.ai/oauth2/device?user_code={user_code}",
    )

    if not device_code:
        raise RuntimeError(f"Device flow start failed (HTTP {status}): {device_data}")

    print(f"  [oauth] device_code obtained, user_code={user_code}", flush=True)

    session = dict(cookies or {})
    session.update(jar)

    if email and password:
        # Fresh turnstile for sign-in (signup token is single-use).
        ts = turnstile_token
        if not ts:
            print("  [oauth] solving turnstile for sign-in...", flush=True)
            ts = solve_turnstile(page_url="https://accounts.x.ai/sign-in")
        print(f"  [oauth] signing in as {email}...", flush=True)
        try:
            signed = sign_in(email, password, ts, castle_token=castle_token,
                             cookies=session)
        except RuntimeError as e:
            msg = str(e)
            # Retry once on turnstile-ish failures (HTTP 500 / generic error),
            # NOT on invalid-credentials (account never created).
            retriable = (
                "createSession HTTP 500" in msg
                or "turnstile" in msg.lower()
                or "Failed to verify" in msg
            )
            if retriable:
                print("  [oauth] createSession token rejected; retry turnstile...",
                      flush=True)
                ts = solve_turnstile(page_url="https://accounts.x.ai/sign-in")
                signed = sign_in(email, password, ts, castle_token=castle_token,
                                 cookies=session)
            else:
                raise
        session.update(signed.get("cookies") or {})
        print(f"  [oauth] approving device code {user_code}...", flush=True)
        session = _approve_device_code(user_code, session)
    else:
        # Manual fallback only when called without credentials
        print(f"  [oauth] APPROVE HERE: {verification_uri_complete}", flush=True)
        print(f"  [oauth] Waiting for approval (expires in {expires_in}s)...", flush=True)

    # Poll for tokens (shorter cap for auto path)
    poll_cap = min(expires_in, 180 if (email and password) else expires_in)
    deadline = time.time() + poll_cap
    while time.time() < deadline:
        time.sleep(interval)
        body = urllib.parse.urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": device_code,
            "client_id": XAI_CLIENT_ID,
        })
        status, _, resp_body = _http_post(
            "https://auth.x.ai/oauth2/token", body,
            "application/x-www-form-urlencoded",
        )
        try:
            err_or_token = json.loads(resp_body)
        except json.JSONDecodeError:
            raise RuntimeError(f"Token poll non-JSON (HTTP {status}): {resp_body[:300]}")

        if status == 400 or err_or_token.get("error"):
            err = err_or_token.get("error", "")
            if err == "authorization_pending":
                continue
            if err == "slow_down":
                interval = max(interval + 5, 10)
                continue
            raise RuntimeError(f"Device flow poll error: {err_or_token}")

        access = err_or_token.get("access_token")
        refresh = err_or_token.get("refresh_token")
        if access and refresh:
            print("  [oauth] tokens obtained!", flush=True)
            return {
                "access_token": access,
                "refresh_token": refresh,
                "id_token": err_or_token.get("id_token") or "",
                "expires_in": int(err_or_token.get("expires_in") or 21600),
                "scope": err_or_token.get("scope") or "",
                "token_type": err_or_token.get("token_type") or "Bearer",
                "cookies": session,
            }
        if access and not refresh:
            raise RuntimeError("token response missing refresh_token")

    raise TimeoutError(f"Device flow timed out after {poll_cap}s")


# ── Grok CLI token verification (before etteum inject) ────────────────────────

GROK_CLI_PROXY = "https://cli-chat-proxy.grok.com"
GROK_CLI_HEADERS_BASE = {
    "X-XAI-Token-Auth": "xai-grok-cli",
    "x-grok-client-version": "0.2.103",
    "x-grok-client-identifier": "grok-cli",
    "User-Agent": "grok-cli/0.2.103",
}


def _refresh_access_token(refresh_token: str) -> dict:
    """Exchange refresh_token for a new access_token via auth.x.ai."""
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": XAI_CLIENT_ID,
    }).encode()
    req = urllib.request.Request(
        "https://auth.x.ai/oauth2/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"refresh_token HTTP {e.code}: {text}") from e


def _cli_auth_headers(access_token: str) -> dict:
    h = dict(GROK_CLI_HEADERS_BASE)
    h["Authorization"] = f"Bearer {access_token}"
    return h


def verify_grok_cli_token(
    access_token: str,
    refresh_token: str = "",
    *,
    do_chat_probe: bool = True,
    chat_retries: int = 4,
    chat_retry_delay_s: float = 8.0,
) -> dict:
    """
    Fail-closed verification against Grok CLI proxy before inject.

    1) GET /v1/models  (auth must work; also discovers allowed model ids)
    2) optional POST /v1/chat/completions using a model from step 1

    New accounts sometimes return chat 403 permission-denied for a few seconds
    after OAuth while models already works — retry chat with backoff.

    If models returns 401/403 and refresh_token is present, refresh once and retry.
    """
    out = {
        "ok": False,
        "access_token": access_token or "",
        "refresh_token": refresh_token or "",
        "models_ok": False,
        "chat_ok": False,
        "model": "",
        "error": "",
        "http_status": 0,
    }
    if not access_token:
        out["error"] = "missing access_token"
        return out

    def models_check(token: str) -> tuple[bool, int, str, list]:
        req = urllib.request.Request(
            f"{GROK_CLI_PROXY}/v1/models",
            headers=_cli_auth_headers(token),
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                if resp.status != 200:
                    return False, resp.status, body[:200], []
                try:
                    data = json.loads(body)
                except json.JSONDecodeError:
                    return False, resp.status, "models non-JSON", []
                items = data.get("data")
                if not isinstance(items, list) or not items:
                    return False, resp.status, "models missing data[]", []
                ids = []
                for m in items:
                    mid = (m or {}).get("id") or (m or {}).get("model")
                    if mid:
                        ids.append(str(mid))
                return True, resp.status, "", ids
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", errors="replace")[:200]
            return False, e.code, text, []
        except Exception as e:
            return False, 0, str(e), []

    def chat_check(token: str, model: str) -> tuple[bool, int, str]:
        payload = json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 4,
            "stream": False,
        }).encode()
        headers = _cli_auth_headers(token)
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{GROK_CLI_PROXY}/v1/chat/completions",
            data=payload,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                if resp.status != 200:
                    return False, resp.status, body[:220]
                try:
                    data = json.loads(body)
                except json.JSONDecodeError:
                    return False, resp.status, "chat non-JSON"
                if data.get("error"):
                    return False, resp.status, str(data.get("error"))[:220]
                if data.get("choices") or data.get("message") or data.get("output"):
                    return True, resp.status, ""
                return True, resp.status, ""
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", errors="replace")[:220]
            return False, e.code, text
        except Exception as e:
            return False, 0, str(e)

    print("  [verify] GET cli-chat-proxy /v1/models ...", flush=True)
    ok, status, err, model_ids = models_check(out["access_token"])
    out["http_status"] = status

    if not ok and status in (401, 403) and out["refresh_token"]:
        print("  [verify] models auth failed; trying refresh_token once...", flush=True)
        try:
            refreshed = _refresh_access_token(out["refresh_token"])
            new_access = refreshed.get("access_token") or ""
            new_refresh = refreshed.get("refresh_token") or out["refresh_token"]
            if not new_access:
                out["error"] = f"refresh ok-ish but no access_token: {str(refreshed)[:160]}"
                return out
            out["access_token"] = new_access
            out["refresh_token"] = new_refresh
            ok, status, err, model_ids = models_check(out["access_token"])
            out["http_status"] = status
        except Exception as e:
            out["error"] = f"refresh failed: {e}"
            return out

    if not ok:
        out["error"] = f"models probe failed HTTP {status}: {err}"
        print(f"  [verify] FAIL models: {out['error']}", flush=True)
        return out

    out["models_ok"] = True
    # Prefer first model returned by CLI proxy (currently often only grok-4.5)
    model = model_ids[0] if model_ids else "grok-4.5"
    out["model"] = model
    print(f"  [verify] models OK ({len(model_ids)}): {', '.join(model_ids[:5])}", flush=True)

    # Device-grant access tokens often list models but 403 chat until refreshed once.
    # Proactively exchange refresh_token → new access_token before chat probe.
    if do_chat_probe and out["refresh_token"]:
        print("  [verify] refresh access_token once before chat probe...", flush=True)
        try:
            refreshed = _refresh_access_token(out["refresh_token"])
            new_access = refreshed.get("access_token") or ""
            if new_access:
                out["access_token"] = new_access
                out["refresh_token"] = (
                    refreshed.get("refresh_token") or out["refresh_token"]
                )
                print("  [verify] access_token refreshed", flush=True)
            else:
                print("  [verify] refresh returned no access_token; keep current",
                      flush=True)
        except Exception as e:
            print(f"  [verify] pre-chat refresh skipped: {e}", flush=True)

    if not do_chat_probe:
        out["chat_ok"] = True
        out["ok"] = True
        return out

    # Fresh accounts can still 403 briefly; retry with backoff.
    last_cerr = ""
    last_cstatus = 0
    for attempt in range(1, max(1, chat_retries) + 1):
        print(
            f"  [verify] POST cli-chat-proxy /v1/chat/completions "
            f"model={model} attempt={attempt}/{chat_retries} ...",
            flush=True,
        )
        cok, cstatus, cerr = chat_check(out["access_token"], model)
        last_cstatus, last_cerr = cstatus, cerr
        out["http_status"] = cstatus or out["http_status"]
        if cok:
            out["chat_ok"] = True
            out["ok"] = True
            print("  [verify] chat OK", flush=True)
            return out

        retriable = cstatus in (0, 403, 408, 425, 429, 500, 502, 503, 504)
        print(f"  [verify] chat attempt {attempt} FAIL HTTP {cstatus}: {cerr[:160]}",
              flush=True)
        if not retriable or attempt >= chat_retries:
            break
        time.sleep(chat_retry_delay_s * attempt)

    out["error"] = f"chat probe failed HTTP {last_cstatus}: {last_cerr}"
    print(f"  [verify] FAIL chat: {out['error']}", flush=True)
    return out


# ── Inject targets (etteum-pool / 9router) ────────────────────────────────────

def inject_to_etteum(refresh_token: str, email: str = "") -> bool:
    """Inject refresh_token to etteum-pool. Caller MUST verify tokens first."""
    if not ETTEUM_URL or not ETTEUM_KEY:
        print("  [etteum] not configured, skipping", flush=True)
        return False
    if not refresh_token:
        print("  [etteum] empty refresh_token, skip", flush=True)
        return False

    body = json.dumps({"tokens": [refresh_token]}).encode()
    req = urllib.request.Request(
        f"{ETTEUM_URL}/api/accounts/grok-refresh-token",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {ETTEUM_KEY}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())
        added = result.get("added", 0)
        if added > 0:
            print(f"  [etteum] injected {email} (+{added})", flush=True)
            return True
        dupes = result.get("duplicates", 0)
        errs = result.get("errors", [])
        print(f"  [etteum] added={added} dupes={dupes} err={errs[:1] if errs else 'none'}", flush=True)
        return False
    except Exception as e:
        print(f"  [etteum] inject failed: {e}", flush=True)
        return False


def _jwt_claims(token: str) -> dict:
    """Decode JWT payload without verify (for email/sub metadata only)."""
    import base64

    try:
        parts = (token or "").split(".")
        if len(parts) < 2:
            return {}
        pad = "=" * (-len(parts[1]) % 4)
        raw = base64.urlsafe_b64decode(parts[1] + pad)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def inject_to_9router(
    access_token: str,
    refresh_token: str,
    email: str = "",
    id_token: str = "",
    expires_in: int = 21600,
    scope: str = "",
    first_name: str = "",
    last_name: str = "",
    db_path: Path | None = None,
) -> bool:
    """Insert/update a grok-cli oauth connection in 9router SQLite DB.

    Matches existing row shape in providerConnections (provider='grok-cli').
    Dedupes by email or refreshToken. Caller MUST verify tokens first.
    """
    import sqlite3
    import uuid
    from datetime import datetime, timedelta, timezone

    if not NINEROUTER_ENABLED:
        print("  [9router] disabled, skipping", flush=True)
        return False
    if not access_token or not refresh_token:
        print("  [9router] missing tokens, skip", flush=True)
        return False

    path = Path(db_path or NINEROUTER_DB).expanduser()
    if not path.is_file():
        print(f"  [9router] db missing: {path}", flush=True)
        return False

    claims = _jwt_claims(id_token) or _jwt_claims(access_token)
    email = (
        email
        or str(claims.get("email") or "")
        or ""
    ).strip()
    user_id = str(claims.get("sub") or "").strip()
    given = first_name or str(claims.get("given_name") or "").strip()
    family = last_name or str(claims.get("family_name") or "").strip()
    display = (
        (f"{given} {family}".strip())
        or (email.split("@")[0] if email else "grok-cli")
    )

    now = datetime.now(timezone.utc)
    now_s = now.isoformat().replace("+00:00", "Z")
    exp_in = int(expires_in or 21600)
    expires_at = (now + timedelta(seconds=exp_in)).isoformat().replace("+00:00", "Z")
    scope = scope or (
        "openid profile email offline_access "
        "grok-cli:access api:access conversations:read conversations:write"
    )

    data = {
        "displayName": display,
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "expiresAt": expires_at,
        "expiresIn": exp_in,
        "scope": scope,
        "testStatus": "active",
        "lastRefreshAt": now_s,
        "providerSpecificData": {
            "authMethod": "device_code",
            "idToken": id_token or "",
            "email": email,
            "userId": user_id,
            "hasGrokCodeAccess": True,
            "subscriptionTier": None,
        },
    }
    if given:
        data["providerSpecificData"]["givenName"] = given
    if family:
        data["providerSpecificData"]["familyName"] = family

    data_json = json.dumps(data, separators=(",", ":"))
    name = email or display
    cid = str(uuid.uuid4())

    try:
        con = sqlite3.connect(str(path), timeout=30)
        try:
            con.execute("PRAGMA busy_timeout=30000")
            cur = con.cursor()
            # dedupe: same email or same refresh token
            existing = None
            if email:
                existing = cur.execute(
                    "SELECT id, priority FROM providerConnections "
                    "WHERE provider=? AND (email=? OR name=?) LIMIT 1",
                    ("grok-cli", email, email),
                ).fetchone()
            if not existing:
                existing = cur.execute(
                    "SELECT id, priority FROM providerConnections "
                    "WHERE provider=? AND json_extract(data,'$.refreshToken')=? "
                    "LIMIT 1",
                    ("grok-cli", refresh_token),
                ).fetchone()

            if existing:
                row_id, prio = existing[0], existing[1]
                cur.execute(
                    "UPDATE providerConnections SET "
                    "authType=?, name=?, email=?, isActive=1, data=?, updatedAt=? "
                    "WHERE id=?",
                    ("oauth", name, email or None, data_json, now_s, row_id),
                )
                con.commit()
                print(
                    f"  [9router] updated grok-cli {email or row_id[:8]} "
                    f"(priority={prio})",
                    flush=True,
                )
                return True

            row = cur.execute(
                "SELECT COUNT(*), MAX(priority) FROM providerConnections "
                "WHERE provider=?",
                ("grok-cli",),
            ).fetchone()
            max_prio = int(row[1] or 0)
            next_prio = max_prio + 1
            cur.execute(
                "INSERT INTO providerConnections "
                "(id, provider, authType, name, email, priority, isActive, "
                "data, createdAt, updatedAt) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    cid, "grok-cli", "oauth", name, email or None,
                    next_prio, 1, data_json, now_s, now_s,
                ),
            )
            con.commit()
            print(
                f"  [9router] injected grok-cli {email or cid[:8]} "
                f"(priority={next_prio})",
                flush=True,
            )
            return True
        finally:
            con.close()
    except Exception as e:
        print(f"  [9router] inject failed: {e}", flush=True)
        return False


def inject_tokens(
    targets: set[str],
    access_token: str,
    refresh_token: str,
    email: str = "",
    id_token: str = "",
    expires_in: int = 21600,
    scope: str = "",
    first_name: str = "",
    last_name: str = "",
) -> dict:
    """Inject verified tokens to selected targets. Returns per-target bools."""
    out = {"etteum": False, "ninerouter": False}
    if "etteum" in targets:
        out["etteum"] = inject_to_etteum(refresh_token, email)
    if "9router" in targets or "ninerouter" in targets:
        out["ninerouter"] = inject_to_9router(
            access_token=access_token,
            refresh_token=refresh_token,
            email=email,
            id_token=id_token,
            expires_in=expires_in,
            scope=scope,
            first_name=first_name,
            last_name=last_name,
        )
    return out


# ── Main Registration ─────────────────────────────────────────────────────────

FIRST_NAMES = [
    "Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Quinn", "Avery",
    "Noah", "Liam", "Emma", "Olivia", "Mia", "Lucas", "Mason", "Sophia",
]
LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller",
    "Davis", "Rodriguez", "Martinez", "Anderson", "Taylor", "Thomas",
]


def generate_password(length: int = 16) -> str:
    """Return the fixed password."""
    return "Pass1Dd23??"


def _result_public(result: dict) -> dict:
    """Strip bulky/sensitive session junk from saved results."""
    out = {
        "email": result.get("email", ""),
        "password": result.get("password", ""),
        "otp": result.get("otp", ""),
        "first_name": result.get("first_name", ""),
        "last_name": result.get("last_name", ""),
        "has_sso": bool(result.get("sso")),
        "has_refresh_token": bool(result.get("refresh_token")),
        "has_access_token": bool(result.get("access_token")),
        "refresh_token": result.get("refresh_token", ""),
        "access_token": result.get("access_token", ""),
        "etteum_injected": bool(result.get("etteum_injected")),
        "ninerouter_injected": bool(result.get("ninerouter_injected")),
    }
    if result.get("error"):
        out["error"] = result["error"]
    if result.get("oauth_error"):
        out["oauth_error"] = result["oauth_error"]
    return out


def register_one_account(
    castle_token: str = "",
    inject_targets: set[str] | None = None,
) -> dict:
    """Register a single xAI account end-to-end (signup → oauth → inject).

    After email create, runs concurrent:
      - OTP send → wait → verify
      - password validate
      - turnstile signup mint
      - turnstile signin mint
    then sequential signup → oauth → verify → inject (etteum/9router).
    """
    targets = set(inject_targets or set())
    first_name = random.choice(FIRST_NAMES)
    last_name = random.choice(LAST_NAMES)
    password = generate_password()

    print("\n[*] Creating temp email...", flush=True)
    email_data = create_temp_email()
    email = email_data["address"]
    jwt_token = email_data["jwt"]
    print(f"  Email: {email}", flush=True)

    def _otp_branch() -> str:
        print("[*] Sending OTP to email...", flush=True)
        step1_create_email_code(email, castle_token=castle_token)
        print("[*] Waiting for OTP...", flush=True)
        otp = wait_for_otp(jwt_token, timeout_s=120, email=email)
        print("[*] Verifying OTP...", flush=True)
        step2_verify_code(email, otp)
        return otp

    def _password_branch() -> bool:
        print("[*] Validating password...", flush=True)
        step3_validate_password(email, password)
        return True

    def _ts_signup() -> str:
        return solve_turnstile(TURNSTILE_SITEKEY, "https://accounts.x.ai/sign-up")

    def _ts_signin() -> str:
        return solve_turnstile(TURNSTILE_SITEKEY, "https://accounts.x.ai/sign-in")

    print("[*] Concurrent: OTP + password + turnstile signup/signin...", flush=True)
    otp_code = ""
    turnstile_signup = ""
    turnstile_signin = ""
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            fut_otp = pool.submit(_otp_branch)
            fut_pw = pool.submit(_password_branch)
            fut_ts_up = pool.submit(_ts_signup)
            fut_ts_in = pool.submit(_ts_signin)
            # collect with clear errors
            try:
                otp_code = fut_otp.result()
            except Exception as e:
                return {"email": email, "password": password,
                        "error": f"OTP path failed: {e}"}
            try:
                fut_pw.result()
            except Exception as e:
                return {"email": email, "password": password, "otp": otp_code,
                        "error": f"ValidatePassword failed: {e}"}
            try:
                turnstile_signup = fut_ts_up.result()
                turnstile_signin = fut_ts_in.result()
            except Exception as e:
                return {"email": email, "password": password, "otp": otp_code,
                        "error": f"Turnstile failed: {e}"}
    except Exception as e:
        return {"email": email, "password": password, "otp": otp_code,
                "error": f"concurrent prep failed: {e}"}

    print("[*] Signing up...", flush=True)
    signup_result = step4_sign_up(
        email=email,
        password=password,
        first_name=first_name,
        last_name=last_name,
        otp_code=otp_code,
        turnstile_token=turnstile_signup,
        castle_token=castle_token,
    )
    # If turnstile rejected, re-solve with a fresh token + retry once
    if signup_result.get("turnstile_rejected") or (
        signup_result.get("error") and "turnstile" in signup_result["error"].lower()
    ):
        print("  [signup] turnstile rejected; retry...", flush=True)
        try:
            turnstile_signup = solve_turnstile(
                page_url="https://accounts.x.ai/sign-up",
            )
            signup_result = step4_sign_up(
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
                otp_code=otp_code,
                turnstile_token=turnstile_signup,
                castle_token=castle_token,
            )
        except Exception as e:
            return {"email": email, "password": password, "otp": otp_code,
                    "error": f"signup turnstile retry failed: {e}"}
    if signup_result.get("error"):
        return {
            "email": email, "password": password, "otp": otp_code,
            "error": signup_result["error"],
        }

    result = {
        "email": email,
        "password": password,
        "otp": otp_code,
        "sso": "",
        "first_name": first_name,
        "last_name": last_name,
        "access_token": "",
        "refresh_token": "",
        "id_token": "",
        "expires_in": 21600,
        "scope": "",
        "etteum_injected": False,
        "ninerouter_injected": False,
    }
    session_cookies = dict(signup_result.get("cookies") or {})

    # OAuth with retries (fail closed — no silent success without refresh_token)
    print("[*] Starting OAuth device flow (auto sign-in)...", flush=True)
    last_err = None
    tokens = None
    for attempt in range(1, OAUTH_RETRIES + 1):
        try:
            ts = turnstile_signin if attempt == 1 else ""
            if attempt > 1:
                print(f"  [oauth] retry {attempt}/{OAUTH_RETRIES}...", flush=True)
            tokens = oauth_device_flow(
                email=email,
                password=password,
                turnstile_token=ts,
                castle_token=castle_token,
                cookies=session_cookies,
            )
            if tokens.get("refresh_token"):
                break
            last_err = "missing refresh_token"
            tokens = None
        except Exception as e:
            last_err = str(e)
            print(f"  [!] OAuth attempt {attempt} failed: {e}", flush=True)
            tokens = None
            time.sleep(2)

    if not tokens or not tokens.get("refresh_token"):
        result["error"] = f"OAuth failed: {last_err}"
        result["oauth_error"] = last_err or "unknown"
        print(f"  [!] OAuth failed closed: {last_err}", flush=True)
        return result

    result["access_token"] = tokens.get("access_token", "")
    result["refresh_token"] = tokens.get("refresh_token", "")
    result["id_token"] = tokens.get("id_token", "")
    result["expires_in"] = int(tokens.get("expires_in") or 21600)
    result["scope"] = tokens.get("scope") or ""
    for k, v in (tokens.get("cookies") or {}).items():
        if k.lower() in ("sso", "sso-rw"):
            result["sso"] = v
            break
    print(f"  refresh_token: {result['refresh_token'][:40]}...", flush=True)

    # Fail-closed: never inject tokens that cannot list models / chat.
    print("[*] Verifying Grok CLI token before inject...", flush=True)
    verify = verify_grok_cli_token(
        result["access_token"],
        result["refresh_token"],
        do_chat_probe=not SKIP_CHAT_PROBE,
    )
    result["verified"] = bool(verify.get("ok"))
    result["verify_error"] = verify.get("error") or ""
    result["models_ok"] = bool(verify.get("models_ok"))
    result["chat_ok"] = bool(verify.get("chat_ok"))
    # Prefer refreshed pair if verify rotated tokens
    if verify.get("access_token"):
        result["access_token"] = verify["access_token"]
    if verify.get("refresh_token"):
        result["refresh_token"] = verify["refresh_token"]

    if not verify.get("ok"):
        result["error"] = f"token verify failed: {verify.get('error') or 'unknown'}"
        result["oauth_error"] = result["error"]
        print(f"  [!] skip inject — {result['error']}", flush=True)
        return result

    if targets:
        inj = inject_tokens(
            targets=targets,
            access_token=result["access_token"],
            refresh_token=result["refresh_token"],
            email=email,
            id_token=result.get("id_token") or "",
            expires_in=int(result.get("expires_in") or 21600),
            scope=result.get("scope") or "",
            first_name=first_name,
            last_name=last_name,
        )
        result["etteum_injected"] = bool(inj.get("etteum"))
        result["ninerouter_injected"] = bool(inj.get("ninerouter"))
        fails = []
        if "etteum" in targets and not result["etteum_injected"]:
            fails.append("etteum")
        if ("9router" in targets or "ninerouter" in targets) and not result[
            "ninerouter_injected"
        ]:
            fails.append("9router")
        if fails:
            result["oauth_error"] = result.get("oauth_error") or (
                "inject failed: " + ",".join(fails)
            )
            print(f"  [!] tokens verified but inject failed: {fails}", flush=True)

    return result


def main():
    """CLI entry point."""
    import argparse

    parser = argparse.ArgumentParser(description="xAI account registration via API")
    parser.add_argument("--count", "-n", type=int, default=1, help="Number of accounts")
    parser.add_argument("--jobs", "-j", type=int, default=1,
                        help="Concurrent account registrations (default 1)")
    parser.add_argument("--castle-token", "-c", default="",
                        help="Castle request token (from browser HAR)")
    parser.add_argument("--output", "-o", default="", help="Output JSON file")
    parser.add_argument(
        "--inject",
        default="both",
        help="Inject targets after verify: both|etteum|9router|none (default both)",
    )
    parser.add_argument("--skip-etteum", action="store_true",
                        help="Deprecated: same as --inject 9router (if only that set) "
                             "or exclude etteum from inject set")
    parser.add_argument("--skip-9router", action="store_true",
                        help="Exclude 9router from inject targets")
    parser.add_argument("--skip-chat-probe", action="store_true",
                        help="Only verify GET /v1/models (skip chat completions probe)")
    parser.add_argument("--oauth-only", default="",
                        help="Skip register; re-auth existing email:password")
    args = parser.parse_args()
    global SKIP_CHAT_PROBE
    SKIP_CHAT_PROBE = bool(args.skip_chat_probe)
    jobs = max(1, int(args.jobs or 1))

    inj = (args.inject or "both").strip().lower()
    if inj in ("none", "off", "no", "0"):
        inject_targets: set[str] = set()
    elif inj in ("both", "all"):
        inject_targets = {"etteum", "9router"}
    elif inj in ("etteum", "pool"):
        inject_targets = {"etteum"}
    elif inj in ("9router", "ninerouter", "router"):
        inject_targets = {"9router"}
    else:
        # comma list: etteum,9router
        inject_targets = {p.strip() for p in inj.split(",") if p.strip()}
    if args.skip_etteum:
        inject_targets.discard("etteum")
    if args.skip_9router:
        inject_targets.discard("9router")
        inject_targets.discard("ninerouter")
    print(f"[*] inject targets: {sorted(inject_targets) or ['none']}", flush=True)

    results = []

    if args.oauth_only:
        if ":" not in args.oauth_only:
            print("ERROR: --oauth-only expects email:password", file=sys.stderr)
            sys.exit(2)
        email, password = args.oauth_only.split(":", 1)
        print(f"[*] OAuth-only for {email}", flush=True)
        try:
            tokens = oauth_device_flow(email=email, password=password,
                                       castle_token=args.castle_token)
            row = {
                "email": email,
                "password": password,
                "access_token": tokens.get("access_token", ""),
                "refresh_token": tokens.get("refresh_token", ""),
                "id_token": tokens.get("id_token", ""),
                "expires_in": int(tokens.get("expires_in") or 21600),
                "scope": tokens.get("scope") or "",
                "sso": (tokens.get("cookies") or {}).get("sso", ""),
                "etteum_injected": False,
                "ninerouter_injected": False,
                "verified": False,
            }
            if not row["refresh_token"]:
                row["error"] = "missing refresh_token"
            else:
                print("[*] Verifying Grok CLI token before inject...", flush=True)
                verify = verify_grok_cli_token(
                    row["access_token"],
                    row["refresh_token"],
                    do_chat_probe=not args.skip_chat_probe,
                )
                row["verified"] = bool(verify.get("ok"))
                row["verify_error"] = verify.get("error") or ""
                row["models_ok"] = bool(verify.get("models_ok"))
                row["chat_ok"] = bool(verify.get("chat_ok"))
                if verify.get("access_token"):
                    row["access_token"] = verify["access_token"]
                if verify.get("refresh_token"):
                    row["refresh_token"] = verify["refresh_token"]
                if not verify.get("ok"):
                    row["error"] = f"token verify failed: {verify.get('error') or 'unknown'}"
                elif inject_targets:
                    injr = inject_tokens(
                        targets=inject_targets,
                        access_token=row["access_token"],
                        refresh_token=row["refresh_token"],
                        email=email,
                        id_token=row.get("id_token") or "",
                        expires_in=int(row.get("expires_in") or 21600),
                        scope=row.get("scope") or "",
                    )
                    row["etteum_injected"] = bool(injr.get("etteum"))
                    row["ninerouter_injected"] = bool(injr.get("ninerouter"))
                    fails = []
                    if "etteum" in inject_targets and not row["etteum_injected"]:
                        fails.append("etteum")
                    if ("9router" in inject_targets or "ninerouter" in inject_targets) and not row[
                        "ninerouter_injected"
                    ]:
                        fails.append("9router")
                    if fails:
                        row["error"] = "inject failed: " + ",".join(fails)
            results.append(row)
            print("  OK" if not row.get("error") else f"  FAILED: {row['error']}",
                  flush=True)
        except Exception as e:
            results.append({"email": email, "error": str(e)})
            print(f"  FAILED: {e}", flush=True)
    else:
        n = max(1, int(args.count or 1))
        print(f"[*] Registering {n} account(s), jobs={jobs}", flush=True)

        def _run_one(idx: int) -> dict:
            print(f"\n{'=' * 60}", flush=True)
            print(f"Account {idx}/{n}", flush=True)
            print(f"{'=' * 60}", flush=True)
            try:
                result = register_one_account(
                    castle_token=args.castle_token,
                    inject_targets=inject_targets,
                )
            except Exception as e:
                result = {"error": str(e)}
            if result.get("error"):
                print(f"  FAILED: {result['error']}", flush=True)
            else:
                tags = []
                if result.get("etteum_injected"):
                    tags.append("etteum")
                if result.get("ninerouter_injected"):
                    tags.append("9router")
                inj = (" +" + "+".join(tags)) if tags else ""
                print(f"  OK: {result.get('email', '?')}{inj}", flush=True)
            return result

        if jobs == 1 or n == 1:
            for i in range(n):
                results.append(_run_one(i + 1))
                if i < n - 1:
                    time.sleep(1)
        else:
            # preserve completion order by index
            with ThreadPoolExecutor(max_workers=min(jobs, n)) as pool:
                futs = {pool.submit(_run_one, i + 1): i for i in range(n)}
                slots: list[dict | None] = [None] * n
                for fut in futs:
                    idx = futs[fut]
                    try:
                        slots[idx] = fut.result()
                    except Exception as e:
                        slots[idx] = {"error": str(e)}
                results = [r or {"error": "missing result"} for r in slots]

    output_path = args.output or str(_ROOT / "results.json")
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    public = [_result_public(r) for r in results]
    with open(output_path, "w") as f:
        json.dump(public, f, indent=2)
    print(f"\n[*] Results saved to {output_path}", flush=True)

    ok = sum(1 for r in results if not r.get("error") and r.get("refresh_token"))
    fail = len(results) - ok
    et = sum(1 for r in results if r.get("etteum_injected"))
    nr = sum(1 for r in results if r.get("ninerouter_injected"))
    print(
        f"\n[*] Done: {ok} success, {fail} failed, "
        f"{et} etteum-injected, {nr} 9router-injected",
        flush=True,
    )
    if fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
