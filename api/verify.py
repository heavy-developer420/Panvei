"""
PAN verifier — Vercel serverless.
Proxy baked into the code (HARDCODED_PROXIES).
Seed session baked in (SEED_CI_SESSION).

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

# ============ EDIT THESE TWO BLOCKS ============

# Seed session — replace if it expires.
SEED_CI_SESSION = "ap63fteaucsom4vcm9q6ja1l54g9v9qrye"

# Proxies — put your residential/ISP proxies here, one per entry.
# Format: "http://user:pass@host:port"  or  "http://host:port"
# Empty list = direct (will 403 from Vercel).
HARDCODED_PROXIES = [
    # "http://user:pass@1.2.3.4:8080",
    # "http://user:pass@5.6.7.8:9090",
]

# ================================================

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


# Loaded at import — picks the first valid proxy from HARDCODED_PROXIES.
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

def verify_pan(pan: str) -> dict:
    pan = pan.strip().upper()
    if not pan:
        send_sms("PAN verification error: PAN number is required")
        return {"status": 0, "message": "PAN number is required", "timestamp": now_local()}

    seed = _current_seed()
    proxy = current_proxy()
    session = _build_session(seed, proxy)

    # first attempt
    try:
        r = _post_verify(session, pan)
    except Exception:
        # retry once on fresh socket (same proxy)
        session = _build_session(seed, proxy)
        try:
            r = _post_verify(session, pan)
        except Exception as e2:
            # dead proxy -> rotate to next in pool
            if len(PROXIES) > 1:
                proxy = rotate_proxy()
                session = _build_session(seed, proxy)
                try:
                    r = _post_verify(session, pan)
                except Exception as e3:
                    send_sms(f"PAN verification error: {e3}")
                    return {"status": 0, "message": f"request failed: {e3}", "timestamp": now_local()}
            else:
                send_sms(f"PAN verification error: {e2}")
                return {"status": 0, "message": f"request failed: {e2}", "timestamp": now_local()}

    # 401/403 -> prime through same proxy and retry
    if r.status_code in (401, 403):
        new_ci = _prime(session, proxy)
        if new_ci:
            session = _build_session(new_ci, proxy)
            try:
                r = _post_verify(session, pan)
            except Exception as e:
                send_sms(f"PAN verification: re-prime verify failed: {e}")
                return {"status": 0, "message": f"re-prime verify failed: {e}", "timestamp": now_local()}
        else:
            send_sms(f"PAN verification: prime failed (HTTP {r.status_code}) — proxy likely blocked")
            return {
                "status": 0,
                "message": f"prime failed — proxy IP likely blocked (HTTP {r.status_code})",
                "timestamp": now_local(),
            }

    api_status, api_message, inner, raw_err = _parse_payload(r)

    if raw_err:
        append_response({
            "timestamp": now_local(), "timestamp_iso": now_iso(),
            "pan": pan, "http_code": r.status_code,
            "status": "invalid_response", "raw_response": raw_err,
        })
        send_sms(f"Invalid response from PAN verification server | HTTP: {r.status_code}")
        return {
            "status": 0, "message": "Invalid response from PAN verification server",
            "timestamp": now_local(), "raw": raw_err,
        }

    append_response({
        "timestamp": now_local(), "timestamp_iso": now_iso(),
        "pan": pan, "http_code": r.status_code, "response": {
            "status": api_status, "message": api_message,
            "data": {
                "pan_verified_status": inner.get("pan_verified_status", 0),
                "full_name":           inner.get("full_name", ""),
                "father_name":         inner.get("father_name", ""),
                "dob":                 inner.get("dob", ""),
                "gender":              _norm_gender(inner.get("gender", "")),
            },
        },
    })

    # logical session expiry inside 200 -> prime through same proxy, retry once
    if str(api_status) == "4" and api_message.lower() == "session expired":
        send_sms("PAN verification: Session Expired — re-priming")
        new_ci = _prime(session, proxy)
        if new_ci:
            session = _build_session(new_ci, proxy)
            try:
                r2 = _post_verify(session, pan)
                api_status, api_message, inner, raw_err = _parse_payload(r2)
                append_response({
                    "timestamp": now_local(), "timestamp_iso": now_iso(),
                    "pan": pan, "http_code": r2.status_code,
                    "response": {"status": api_status, "message": api_message},
                    "note": "after_reprime",
                })
            except Exception as e:
                send_sms(f"PAN verification: re-prime failed: {e}")

    elif str(api_status) != "1" and api_message:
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
