"""
PAN verifier — Vercel serverless.
Proxy pool baked in + auto-rotate. Seed session baked in.

Routes:
  GET  /verify?pan=XXXXX
  POST /verify  {"pan":"XXXXX"}
  GET  /health
  POST /prime
"""

import json
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from curl_cffi import requests as cffi
from flask import Flask, jsonify, request

COOKIE_FILE   = Path("/tmp/cookies.json")
RESPONSE_FILE = Path("/tmp/responses.json")
SMS_LOG_FILE  = Path("/tmp/sms-log.json")

SMS_NUMBER  = "81029884"
SMS_API_URL = "https://example.invalid/ht.php"

LANDING_URL = "https://www.loan112.com/check-eligibility"
VERIFY_URL  = "https://www.loan112.com/pancard-verify"

IMPERSONATE   = "chrome124"
PROXY_TIMEOUT = 20

# ============ EDIT ============

SEED_CI_SESSION = "ap63fteaucsom4vcm9q6ja1l54g9v9qrye"

# Proxy pool — first working one wins. Put your residential/ISP proxies
# at the FRONT of this list. Format: "http://user:pass@host:port"
HARDCODED_PROXIES = [
    # --- put your paid residential proxies here (top priority) ---
    # "http://user:pass@residential-host:port",

    # --- free fallbacks (usually flaky, kept for auto-try) ---
    "http://proxy.scrapeops.io:5353",
    "http://proxy.crawlera.com:8011",
]

# ================================

GENDER_MAP = {"1": "male", "2": "female"}

HEADERS_BASE = {
    "Accept":           "application/json, text/javascript, */*; q=0.01",
    "Content-Type":     "application/x-www-form-urlencoded; charset=UTF-8",
    "X-Requested-With": "XMLHttpRequest",
    "Origin":           "https://www.loan112.com",
    "Referer":          LANDING_URL,
    "User-Agent":       "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
}

app = Flask(__name__)


# ---------- helpers ----------

def now_local() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _norm_gender(g) -> str:
    return GENDER_MAP.get(str(g).strip(), "")


def _valid_proxy(p: str | None) -> str | None:
    if not p:
        return None
    p = p.strip()
    if not p or "," in p:
        return None
    if "://" not in p:
        p = "http://" + p
    return p


PROXIES: list[str] = []
for _p in HARDCODED_PROXIES:
    _v = _valid_proxy(_p)
    if _v:
        PROXIES.append(_v)

_proxy_idx = 0


def current_proxy() -> str | None:
    if not PROXIES:
        return None
    return PROXIES[_proxy_idx % len(PROXIES)]


def rotate_proxy() -> str | None:
    global _proxy_idx
    if len(PROXIES) > 1:
        _proxy_idx += 1
    return current_proxy()


def send_sms(message: str) -> None:
    url = f"{SMS_API_URL}?{urlencode({'sms_number': SMS_NUMBER, 'msg': message})}"
    entry = {"timestamp": now_local(), "http_code": 0, "curl_error": None, "response": False}
    try:
        r = cffi.get(url, timeout=15, impersonate=IMPERSONATE, verify=False, allow_redirects=True)
        entry.update(http_code=r.status_code, response=r.text)
    except Exception as e:
        entry["curl_error"] = str(e)
    try:
        with open(SMS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, indent=4) + "\n")
    except Exception:
        pass


def read_cookie_store() -> dict:
    if not COOKIE_FILE.exists():
        return {}
    try:
        data = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_cookie_store(data: dict) -> None:
    try:
        COOKIE_FILE.write_text(json.dumps(data, indent=4, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def append_response(entry: dict) -> None:
    arr = []
    if RESPONSE_FILE.exists():
        try:
            loaded = json.loads(RESPONSE_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                arr = loaded
        except Exception:
            arr = []
    arr.append(entry)
    try:
        RESPONSE_FILE.write_text(json.dumps(arr, ensure_ascii=False, indent=4), encoding="utf-8")
    except Exception:
        pass


def _build_session(seed: str, proxy: str | None) -> cffi.Session:
    s = cffi.Session(impersonate=IMPERSONATE)
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
    s.headers.update({
        "User-Agent": HEADERS_BASE["User-Agent"],
        "Accept-Language": "en-US,en;q=0.9",
    })
    if seed:
        try:
            s.cookies.set("ci_session", seed, domain="www.loan112.com")
        except Exception:
            pass
    return s


def _prime(session: cffi.Session, proxy: str | None) -> str:
    try:
        session.get(LANDING_URL, timeout=(10, PROXY_TIMEOUT))
    except Exception as e:
        send_sms(f"PAN verification: prime failed: {e}")
        return ""
    ci = session.cookies.get("ci_session", "")
    if ci:
        write_cookie_store({
            "ci_session": ci,
            "fetched_at": now_iso(),
            "source":     "auto",
            "proxy":      proxy or "direct",
        })
    return ci


def _current_seed() -> str:
    store = read_cookie_store()
    ci = store.get("ci_session")
    if isinstance(ci, str) and ci.strip():
        return ci
    return SEED_CI_SESSION


def _post_verify(session: cffi.Session, pan: str):
    body = urlencode({"pancard": pan, "current_page": "pancard_verification"})
    return session.post(
        VERIFY_URL, data=body, headers=HEADERS_BASE, timeout=(10, PROXY_TIMEOUT)
    )


def _parse_payload(r) -> tuple[int, str, dict, str]:
    try:
        payload = r.json()
    except ValueError:
        return 0, "Invalid response from PAN verification server", {}, r.text[:500]
    return (
        payload.get("status", 0),
        str(payload.get("message", "")).strip(),
        payload.get("data") or {},
        "",
    )


# ---------- core verify ----------

def _try_with_proxy(pan: str, proxy: str | None) -> tuple[int, str, dict, str, bool]:
    """
    Returns (api_status, api_message, inner, raw_err, need_rotate).
    need_rotate=True means this proxy is dead/blocked — caller should try next.
    """
    seed = _current_seed()
    session = _build_session(seed, proxy)

    try:
        r = _post_verify(session, pan)
    except Exception:
        session = _build_session(seed, proxy)
        try:
            r = _post_verify(session, pan)
        except Exception:
            return 0, "request failed", {}, "proxy/socket error", True

    # blocked at WAF -> try prime; if prime also fails -> this proxy is dead
    if r.status_code in (401, 403):
        new_ci = _prime(session, proxy)
        if new_ci:
            session = _build_session(new_ci, proxy)
            try:
                r = _post_verify(session, pan)
            except Exception:
                return 0, "re-prime verify failed", {}, "proxy error", True
        if r.status_code in (401, 403):
            return 0, f"blocked (HTTP {r.status_code})", {}, r.text[:200], True

    api_status, api_message, inner, raw_err = _parse_payload(r)

    if raw_err:
        # HTML response -> proxy/WAF block, rotate
        return 0, "invalid response", {}, raw_err, True

    if str(api_status) == "4" and api_message.lower() == "session expired":
        new_ci = _prime(session, proxy)
        if new_ci:
            session = _build_session(new_ci, proxy)
            try:
                r2 = _post_verify(session, pan)
                api_status, api_message, inner, raw_err = _parse_payload(r2)
            except Exception:
                return 0, "re-prime failed", {}, "proxy error", True

    return api_status, api_message, inner, raw_err, False


def verify_pan(pan: str) -> dict:
    pan = pan.strip().upper()
    if not pan:
        send_sms("PAN verification error: PAN number is required")
        return {"status": 0, "message": "PAN number is required", "timestamp": now_local()}

    attempts = len(PROXIES) if PROXIES else 1
    last_err = None
    used_proxy = None

    for i in range(attempts):
        proxy = current_proxy()
        used_proxy = proxy
        api_status, api_message, inner, raw_err, need_rotate = _try_with_proxy(pan, proxy)

        if not need_rotate:
            # success or real business error — log and return
            append_response({
                "timestamp": now_local(), "timestamp_iso": now_iso(),
                "pan": pan, "proxy": proxy or "direct",
                "response": {"status": api_status, "message": api_message},
            })

            if str(api_status) != "1" and api_message:
                send_sms(f"PAN verification error: {api_message}")

            return {
                "status":    api_status,
                "message":   api_message,
                "data": {
                    "pan_verified_status": inner.get("pan_verified_status", 0),
                    "full_name":           inner.get("full_name", ""),
                    "father_name":         inner.get("father_name", ""),
                    "dob":                 inner.get("dob", ""),
                    "gender":              _norm_gender(inner.get("gender", "")),
                },
                "proxy_used": proxy or "direct",
                "timestamp": now_local(),
            }

        last_err = raw_err
        if len(PROXIES) > 1:
            rotate_proxy()

    send_sms(f"PAN verification failed on all proxies: {last_err}")
    return {
        "status": 0,
        "message": "all proxies failed",
        "last_error": last_err,
        "proxy_used": used_proxy or "direct",
        "proxy_pool": len(PROXIES),
        "timestamp": now_local(),
    }


# ---------- routes ----------

@app.get("/health")
def health():
    store = read_cookie_store()
    return jsonify({
        "status":  1,
        "message": "ok",
        "session": {
            "has_cookie":  bool(store.get("ci_session") or SEED_CI_SESSION),
            "source":      store.get("source", "seed"),
            "fetched_at":  store.get("fetched_at"),
            "proxy":       current_proxy() or "direct",
            "proxy_pool":  len(PROXIES),
            "impersonate": IMPERSONATE,
        },
    })


@app.get("/verify")
def verify_get():
    pan = (request.args.get("pan") or "").strip()
    if not pan:
        return jsonify({"status": 0, "message": "pan query param required"}), 400
    return jsonify(verify_pan(pan))


@app.post("/verify")
def verify_post():
    body = request.get_json(silent=True) or {}
    pan = (body.get("pan") or request.form.get("pan") or "").strip()
    if not pan:
        return jsonify({"status": 0, "message": "pan field required"}), 400
    return jsonify(verify_pan(pan))


@app.post("/prime")
def prime():
    seed = _current_seed()
    proxy = current_proxy()
    session = _build_session(seed, proxy)
    ci = _prime(session, proxy)
    if ci:
        return jsonify({"status": 1, "message": "session primed",
                        "proxy": proxy or "direct",
                        "ci_session": ci[:8] + "..."})
    return jsonify({"status": 0, "message": "prime failed — proxy likely blocked"}), 500


@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def fallback(path):
    return jsonify({"status": 0, "message": "not found",
                    "routes": ["/verify?pan=...", "/health", "/prime"]}), 404
