"""
Nizlo RMM Watcher
-----------------
Polls https://app.nizlo.com for new devices, sends Telegram notifications,
and optionally runs saved scripts on newly discovered devices.

Usage:
  python nizlo_watcher.py --login       # interactive login (saves session cookie)
  python nizlo_watcher.py               # start watching
  pythonw nizlo_watcher.py              # run silently in background (Windows)
"""

import json
import logging
import os
import re
import sys
import time
import argparse
import threading
from datetime import datetime, timezone
from http.cookiejar import MozillaCookieJar

import requests

# ─────────────────────────── paths ───────────────────────────
DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(DIR, "config.json")
STATE_PATH  = os.path.join(DIR, "known_devices.json")
COOKIE_PATH = os.path.join(DIR, "session.cookies")
LOG_PATH    = os.path.join(DIR, "watcher.log")

# ─────────────────────────── logging ─────────────────────────
log = logging.getLogger("nizlo")
log.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
_fh  = logging.FileHandler(LOG_PATH, encoding="utf-8")
_fh.setFormatter(_fmt)
_sh  = logging.StreamHandler(sys.stdout)
_sh.setFormatter(_fmt)
log.addHandler(_fh)
log.addHandler(_sh)

# ─────────────────────────── helpers ─────────────────────────
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/125.0.0.0 Safari/537.36")

class AuthError(Exception):
    pass


def esc(v):
    """HTML-escape for Telegram HTML parse mode."""
    if v is None:
        return ""
    return str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def load_config():
    with open(CONFIG_PATH, encoding="utf-8-sig") as f:
                cfg = json.load(f)
    for env_key, cfg_key in [


def load_state():
    if not os.path.exists(STATE_PATH):
        return None
    with open(STATE_PATH, encoding="utf-8-sig") as f:
        return json.load(f)


def save_state(devices: dict):
    data = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "devices": devices,
    }
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def send_telegram(cfg, msg: str):
    token = cfg.get("telegram_bot_token", "")
    chat  = cfg.get("telegram_chat_id", "")
    if not token or not chat:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": msg, "parse_mode": "HTML"},
            timeout=15,
        )
    except Exception as e:
        log.warning("send_telegram failed: %s", e)


# ─────────────────────────── session ─────────────────────────
def make_session(cfg):
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    jar = MozillaCookieJar(COOKIE_PATH)
    if os.path.exists(COOKIE_PATH):
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except Exception:
            pass
    s.cookies = jar
    # Restore CSRF token from cookie if present
    for c in jar:
        if c.name == "cloud84_csrf":
            s.headers["X-CSRF-Token"] = c.value
            break
    return s


def save_session(s):
    try:
        s.cookies.save(ignore_discard=True, ignore_expires=True)
    except Exception as e:
        log.warning("save_session: %s", e)


def login(s, cfg):
    email    = cfg["email"]
    password = cfg["password"]
    base_url = cfg["base_url"]
    log.info("logging in as %s", email)
    try:
        r = s.post(
            f"{base_url}/api/v1/auth/login",
            json={"email": email, "password": password},
            timeout=20,
        )
        if r.status_code not in (200, 201):
            body_text = r.text.lower()
            if any(k in body_text for k in ("banned", "blocked", "suspended", "disabled", "account")):
                send_telegram(
                    cfg,
                    f"🚫 Nizlo account <b>{esc(email)}</b> appears to be <b>banned/blocked</b>.\n"
                    f"HTTP {r.status_code}: {esc(r.text[:200])}",
                )
            log.error("login failed %s: %s", r.status_code, r.text[:200])
            return False
        data = r.json()
        csrf = data.get("csrfToken", "")
        if csrf:
            s.headers["X-CSRF-Token"] = csrf
        save_session(s)
        log.info("login OK")
        return True
    except Exception as e:
        log.error("login exception: %s", e)
        return False


def check_auth(s, cfg):
    """Return True if session is still valid."""
    try:
        r = s.get(f"{cfg['base_url']}/api/v1/auth/me", timeout=15)
        if r.status_code == 200:
            # Refresh CSRF from cookie in case it rotated
            for c in s.cookies:
                if c.name == "cloud84_csrf":
                    s.headers["X-CSRF-Token"] = c.value
                    break
            return True
        return False
    except Exception:
        return False


# ─────────────────────────── API helpers ─────────────────────
def api_get(s, cfg, path, params=None):
    r = s.get(f"{cfg['base_url']}{path}", params=params, timeout=20)
    if r.status_code == 401:
        raise AuthError("401 on GET " + path)
    r.raise_for_status()
    return r.json()


def api_post(s, cfg, path, body=None):
    r = s.post(f"{cfg['base_url']}{path}", json=body, timeout=20)
    if r.status_code == 401:
        raise AuthError("401 on POST " + path)
    r.raise_for_status()
    return r.json()


def fetch_devices(s, cfg):
    data = api_get(s, cfg, "/api/v1/devices", {"pageSize": 200, "view": "summary"})
    return {d["id"]: d for d in data.get("items", [])}


def fetch_scripts(s, cfg):
    """Return active scripts list. Each item has 'id', 'name', 'version' (int)."""
    data = api_get(s, cfg, "/api/v1/scripts", {"page": 1, "pageSize": 100})
    return [sc for sc in data.get("items", []) if not sc.get("archivedAt")]


def create_job(s, cfg, device_id, job_type, payload):
    return api_post(s, cfg, f"/api/v1/devices/{device_id}/jobs", {"type": job_type, **payload})


def poll_job(s, cfg, job_id, timeout=180):
    """Poll job until terminal status or timeout. Returns job dict or None."""
    terminal = {"SUCCESS", "FAILED", "TIMEOUT", "CANCELLED", "ERROR", "EXPIRED"}
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            job = api_get(s, cfg, f"/api/v1/jobs/{job_id}")
            status = job.get("status", "")
            if status.upper() in terminal:
                return job
        except AuthError:
            raise
        except Exception as e:
            log.warning("poll_job %s: %s", job_id, e)
        time.sleep(4)
    return None


# ─────────────────────────── script execution ─────────────────
def _job_output(job):
    """Extract stdout text from a completed job."""
    # Events array may contain output lines
    events = job.get("events") or []
    lines = []
    for ev in events:
        payload = ev.get("payload") or ev.get("data") or {}
        if isinstance(payload, dict):
            text = payload.get("text") or payload.get("output") or payload.get("line") or ""
        else:
            text = str(payload)
        if text:
            lines.append(text)
    if lines:
        return "\n".join(lines)
    # Fall back to resultSummary
    return (job.get("resultSummary") or "").strip()


def run_scripts_on_device(s, cfg, device_id, device):
    hostname = device.get("hostname") or device_id
    scripts = fetch_scripts(s, cfg)
    if not scripts:
        log.info("no scripts configured in Nizlo for %s", hostname)
        return

    for script in scripts:
        script_id      = script.get("id")
        script_name    = script.get("name", "script")
        script_version = script.get("version", 1)

        log.info("running script '%s' v%s on %s", script_name, script_version, hostname)
        try:
            job = create_job(s, cfg, device_id, "script.run", {
                "scriptId": script_id,
                "expectedScriptVersion": script_version,
                "parameters": {},
            })
        except Exception as e:
            log.error("create script job failed for '%s' on %s: %s", script_name, hostname, e)
            send_telegram(cfg, f"❌ <b>{esc(hostname)}</b> — failed to queue script <b>{esc(script_name)}</b>: {esc(e)}")
            continue

        job_id = job.get("id")
        log.info("script job queued: %s", job_id)

        result = poll_job(s, cfg, job_id, timeout=cfg.get("script_timeout_seconds", 300) + 30)
        if result is None:
            send_telegram(cfg, f"⏱ <b>{esc(hostname)}</b> — script <b>{esc(script_name)}</b> timed out waiting for result.")
            continue

        status    = result.get("status", "unknown")
        exit_code = result.get("exitCode")
        output    = _job_output(result)[-600:]

        icon = "✅" if status.upper() == "SUCCESS" or exit_code == 0 else "❌"
        msg = (
            f"{icon} <b>{esc(hostname)}</b> — script <b>{esc(script_name)}</b>\n"
            f"Status: {esc(status)}  |  Exit code: {esc(exit_code)}\n"
        )
        if output:
            msg += f"<pre>{esc(output)}</pre>\n"
        send_telegram(cfg, msg)
        log.info("script '%s' on %s: status=%s exitCode=%s", script_name, hostname, status, exit_code)


# ─────────────────────────── main loop ───────────────────────
def poll_once(s, cfg, known: dict):
    """Fetch devices, detect new ones, optionally run scripts. Returns updated known dict."""
    try:
        devices = fetch_devices(s, cfg)
    except AuthError:
        raise
    except Exception as e:
        log.error("fetch_devices: %s", e)
        return known

    new_ids = set(devices) - set(known)
    for device_id in new_ids:
        d = devices[device_id]
        hostname    = d.get("hostname") or device_id
        platform    = d.get("agentPlatform", "unknown")
        conn_state  = d.get("connectionState", "unknown")
        customer    = (d.get("customer") or {}).get("name", "")
        site        = (d.get("site") or {}).get("name", "")
        public_ip   = d.get("publicIp", "")
        agent_ver   = d.get("agentVersion", "")

        log.info("NEW device: %s (%s) state=%s ip=%s", hostname, device_id, conn_state, public_ip)

        msg = (
            f"🖥️ <b>New Nizlo endpoint detected!</b>\n"
            f"Hostname: <b>{esc(hostname)}</b>\n"
            f"Platform: {esc(platform)}\n"
            f"Status: {esc(conn_state)}\n"
        )
        if customer:
            msg += f"Customer: {esc(customer)}"
            if site:
                msg += f" / {esc(site)}"
            msg += "\n"
        if public_ip:
            msg += f"Public IP: {esc(public_ip)}\n"
        if agent_ver:
            msg += f"Agent: {esc(agent_ver)}\n"
        msg += f"ID: <code>{esc(device_id)}</code>"
        send_telegram(cfg, msg)

        if cfg.get("auto_run_scripts"):
            if conn_state.upper() not in ("ONLINE",):
                log.info("skipping script deploy on %s (connectionState: %s)", hostname, conn_state)
            else:
                try:
                    run_scripts_on_device(s, cfg, device_id, d)
                except AuthError:
                    raise
                except Exception as e:
                    log.error("run_scripts_on_device error for %s: %s", hostname, e)

    known.update(devices)
    return known


def run_loop(cfg):
    interval = cfg.get("poll_interval_seconds", 30)
    s = make_session(cfg)

    if not check_auth(s, cfg):
        log.info("session invalid, logging in...")
        if not login(s, cfg):
            log.error("cannot login, exiting")
            return

    state = load_state()
    if state is None:
        log.info("no known_devices.json — seeding from live device list")
        try:
            live = fetch_devices(s, cfg)
            save_state(live)
            known = live
        except Exception as e:
            log.error("initial device fetch failed: %s", e)
            known = {}
    else:
        known = state.get("devices", {})
        log.info("loaded %d known devices from state", len(known))

    if cfg.get("notify_on_start"):
        send_telegram(cfg, f"🟢 Nizlo watcher started for <b>{esc(cfg.get('email','?'))}</b>. "
                           f"Watching {len(known)} known device(s).")

    last_relogin = 0

    while True:
        try:
            known = poll_once(s, cfg, known)
            save_state(known)
        except AuthError:
            now = time.time()
            if now - last_relogin < 60:
                log.warning("auth error too soon after last relogin, sleeping 60s")
                time.sleep(60)
                continue
            last_relogin = now
            log.warning("session expired, re-logging in")
            send_telegram(
                cfg,
                f"⚠️ Nizlo watcher: session expired for <b>{esc(cfg.get('email','?'))}</b>.\n"
                "Run <code>python nizlo_watcher.py --login</code> on the watcher machine.",
            )
            if not login(s, cfg):
                log.error("re-login failed, sleeping 60s")
                time.sleep(60)
        except Exception as e:
            log.error("poll_once unhandled exception: %s", e)

        time.sleep(interval)


# ─────────────────────────── entry ───────────────────────────
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--login", action="store_true", help="Force interactive login")
    parser.add_argument("--rebuild-state", action="store_true", help="Rebuild known_devices from live list")
    args = parser.parse_args()

    cfg = load_config()

    if args.rebuild_state:
        s = make_session(cfg)
        if not check_auth(s, cfg):
            login(s, cfg)
        live = fetch_devices(s, cfg)
        save_state(live)
        print(f"Rebuilt state: {len(live)} device(s)")
        return

    if args.login:
        s = make_session(cfg)
        if login(s, cfg):
            print("Login OK. Session saved.")
        else:
            print("Login failed.")
        return

    run_loop(cfg)


if __name__ == "__main__":
    main()
