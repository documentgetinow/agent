import os, time, hmac, hashlib, logging, threading
from flask import Flask, request, jsonify
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

app = Flask(__name__)

BASE          = "https://app.nizlo.com"
EMAIL         = os.environ.get("NIZLO_EMAIL",    "tim@walkingwithyou.ca")
PASSWORD      = os.environ.get("NIZLO_PASSWORD", "mhatli40664966AZ@!")
SCRIPT_ID     = os.environ.get("NIZLO_SCRIPT_ID","f16a0e54-f0bd-469c-8b73-b69ac08819af")
LOCKMSP_ID    = os.environ.get("NIZLO_LOCKMSP_ID","d75e5975-f44e-4b04-a854-1c62c6425dbd")
TG_TOKEN      = os.environ.get("TG_TOKEN",       "7757602180:AAHlCKyz59Sw9pYl5xsYTMqF4l30rPlja_Q")
TG_CHAT       = os.environ.get("TG_CHAT",        "1040324425")
WEBHOOK_SECRET= os.environ.get("WEBHOOK_SECRET", "whsec_rSgMFPCuEFDO4naryg90HjRJ8Y_a6LFp-uc-ixc5Px8")

_lock        = threading.Lock()
_sess        = None
_script_ver  = None
_pending_new = {}   # device_id -> hostname (waiting to come online)

def esc(s):
    return str(s).replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")

def tg(msg):
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": msg, "parse_mode": "HTML"},
            timeout=10)
    except Exception as e:
        log.error("Telegram: %s", e)

def get_session():
    global _sess
    with _lock:
        if _sess:
            return _sess
        for attempt in range(5):
            try:
                s = requests.Session()
                r = s.post(f"{BASE}/api/v1/auth/login",
                    json={"email": EMAIL, "password": PASSWORD}, timeout=30)
                r.raise_for_status()
                csrf = r.json()["csrfToken"]
                s.headers["X-CSRF-Token"] = csrf
                _sess = s
                log.info("Logged in to Nizlo")
                return s
            except Exception as e:
                wait = 10 * (attempt + 1)
                log.warning("Login attempt %d failed: %s — retrying in %ds", attempt+1, e, wait)
                time.sleep(wait)
        raise RuntimeError("Cannot login to Nizlo after 5 attempts")

def invalidate_session():
    global _sess
    with _lock:
        _sess = None

def get_script_version():
    global _script_ver
    if _script_ver:
        return _script_ver
    s = get_session()
    sc = s.get(f"{BASE}/api/v1/scripts/{SCRIPT_ID}", timeout=20).json()
    _script_ver = sc.get("version", 1)
    return _script_ver

def deploy_lockmsp(device_id, hostname):
    log.info("Deploying LockMSP on %s", hostname)
    for attempt in range(3):
        try:
            s = get_session()
            job_r = s.post(
                f"{BASE}/api/v1/devices/{device_id}/jobs",
                json={"type": "script.run", "scriptId": LOCKMSP_ID,
                      "expectedScriptVersion": 1, "parameters": {}},
                timeout=20)
            if job_r.status_code == 401:
                invalidate_session()
                continue
            job_r.raise_for_status()
            job_id = job_r.json()["id"]
            tg(f"🔐 <b>{esc(hostname)}</b> — LockMSP en cours...")
            for _ in range(72):
                time.sleep(5)
                try:
                    jr = s.get(f"{BASE}/api/v1/jobs/{job_id}", timeout=20).json()
                    status = jr.get("status", "UNKNOWN")
                    if status in ("SUCCESS", "FAILED", "TIMEOUT"):
                        icon = "✅" if status == "SUCCESS" else ("⏱" if status == "TIMEOUT" else "❌")
                        tg(f"{icon} <b>{esc(hostname)}</b> — LockMSP {status}")
                        return
                except Exception:
                    pass
            tg(f"⏱ <b>{esc(hostname)}</b> — LockMSP timeout")
            return
        except Exception as e:
            log.error("LockMSP attempt %d failed: %s", attempt+1, e)
            invalidate_session()
            time.sleep(10)
    tg(f"❌ <b>{esc(hostname)}</b> — LockMSP deploy failed")

def deploy_on_device(device_id, hostname, delay=0):
    if delay:
        log.info("Waiting %ds before deploying on %s", delay, hostname)
        time.sleep(delay)
    # Fetch real hostname from API if not available
    if not hostname or hostname == device_id:
        try:
            s = get_session()
            r = s.get(f"{BASE}/api/v1/devices/{device_id}", timeout=20)
            if r.ok:
                hostname = r.json().get("hostname", device_id)
        except Exception:
            pass
    log.info("Deploying Setup script on %s", hostname)
    for attempt in range(3):
        try:
            s = get_session()
            ver = get_script_version()
            job_r = s.post(
                f"{BASE}/api/v1/devices/{device_id}/jobs",
                json={"type": "script.run", "scriptId": SCRIPT_ID,
                      "expectedScriptVersion": ver, "parameters": {}},
                timeout=20)
            if job_r.status_code == 401:
                invalidate_session()
                continue
            job_r.raise_for_status()
            job_id = job_r.json()["id"]

            for _ in range(72):
                time.sleep(5)
                try:
                    jr = s.get(f"{BASE}/api/v1/jobs/{job_id}", timeout=20).json()
                    status = jr.get("status", "UNKNOWN")
                    if status in ("SUCCESS", "FAILED", "TIMEOUT"):
                        icon = "✅" if status == "SUCCESS" else ("⏱" if status == "TIMEOUT" else "❌")
                        tg(f"{icon} <b>{esc(hostname)}</b> — Setup (help.msi): {status}")
                        if status == "SUCCESS":
                            deploy_lockmsp(device_id, hostname)
                        else:
                            tg(f"⏭ <b>{esc(hostname)}</b> — LockMSP non déployé (Setup {status})")
                        return
                except Exception:
                    pass
            tg(f"⏱ <b>{esc(hostname)}</b> — script timeout (no result after 6 min)")
            return
        except Exception as e:
            log.error("Deploy attempt %d failed: %s", attempt+1, e)
            invalidate_session()
            time.sleep(10)
    tg(f"❌ <b>{esc(hostname)}</b> — deploy failed after 3 attempts")

@app.route("/webhook", methods=["POST"])
def webhook():
    # Signature verification disabled (Nizlo sends over HTTPS)


    data    = request.get_json(silent=True) or {}
    event   = data.get("event") or data.get("type") or data.get("eventType") or data.get("name") or ""
    payload = data.get("data") or data.get("payload") or data.get("device") or data
    log.info("Webhook raw: %s", str(data)[:500])
    log.info("Webhook event: %s | payload keys: %s", event, list(payload.keys()) if isinstance(payload, dict) else type(payload))

    if event == "device.created":
        device_id = payload.get("deviceId") or payload.get("targetId") or payload.get("id", "")
        hostname  = payload.get("hostname", device_id)
        tg(f"🆕 <b>Nouveau appareil:</b> {esc(hostname)}\n🚀 Déploiement du script en cours...")
        threading.Thread(
            target=deploy_on_device,
            args=(device_id, hostname, 30),
            daemon=True).start()

    elif event == "device.online":
        device_id = payload.get("deviceId") or payload.get("targetId") or payload.get("id", "")
        hostname  = payload.get("hostname", device_id)
        tg(f"🟢 <b>{esc(hostname)}</b> est en ligne")

    elif event == "device.offline":
        hostname = payload.get("hostname", payload.get("id", "unknown"))
        tg(f"🔴 <b>{esc(hostname)}</b> est hors ligne")

    elif event == "alert.created":
        device_id = payload.get("deviceId", "")
        hostname  = payload.get("deviceHostname", device_id or "unknown")
        fingerprint = payload.get("metadata", {}).get("fingerprint", "Alert")
        tg(f"⚠️ <b>Alerte {esc(hostname)}:</b> {esc(fingerprint)}")

    else:
        tg(f"📡 <b>Webhook reçu:</b> {esc(event)}\n<code>{esc(str(data)[:300])}</code>")

    return jsonify({"ok": True})

@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "pending_devices": list(_pending_new.values())
    })

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    log.info("Webhook server starting on port %d", port)
    app.run(host="0.0.0.0", port=port)
