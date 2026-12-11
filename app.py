import json
import os
import random
import re
import threading
import time
from urllib.parse import urlparse

from flask import Flask, jsonify
import requests
from instagrapi import Client

API_TOKEN = os.getenv("PR_API_TOKEN", "").strip()
BASE_URL = "https://api.pr.social/api/v1"

DEFAULT_ACCOUNTS = []
ACCOUNTS_CONFIG = json.loads(
    os.getenv("IG_ACCOUNTS", json.dumps(DEFAULT_ACCOUNTS))
)
SESSIONS_DIR = "ig_sessions"
os.makedirs(SESSIONS_DIR, exist_ok=True)

WORKER_STATS = {
    "status": "starting",
    "token_configured": bool(API_TOKEN),
    "logged_in_accounts": [],
    "failed_logins": {},
    "tasks_completed": 0,
    "tasks_failed": 0,
    "last_log": "Initializing...",
}


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)
    WORKER_STATS["last_log"] = msg


def pr_get(path, params=None):
    q = {"api_token": API_TOKEN}
    if params:
        q.update(params)
    try:
        r = requests.get(f"{BASE_URL}{path}", params=q, timeout=25)
        return r.status_code, r.json()
    except Exception as e:
        return 500, {"error": str(e)}


def pr_post(path, payload=None):
    try:
        r = requests.post(
            f"{BASE_URL}{path}",
            params={"api_token": API_TOKEN},
            json=payload or {},
            timeout=25,
        )
        return r.status_code, r.json()
    except Exception as e:
        return 500, {"error": str(e)}


class IgInstaSession:
    """غلاف يستخدم instagrapi (Mobile API) بدلاً من طلبات الويب.
    لا يعاني من مشكلة useragent/TLS fingerprint."""

    def __init__(self, username, session_data, proxy=""):
        self.username = username.strip().lower()
        self.proxy = (proxy or "").strip()

        cookies = session_data.get("cookies", {}) if isinstance(session_data, dict) else {}
        self.sessionid = (cookies.get("sessionid") or "").strip()
        self.password = (session_data.get("password") or "").strip() if isinstance(session_data, dict) else ""
        self.settings_file = os.path.join(SESSIONS_DIR, f"{self.username}.settings.json")

        self.cl = Client()
        self.cl.delay_range = [2, 5]
        if self.proxy:
            try:
                self.cl.set_proxy(self.proxy)
            except Exception as e:
                log(f"⚠️ فشل ضبط البروكسي [{self.username}]: {e}")

        if os.path.exists(self.settings_file):
            try:
                self.cl.load_settings(self.settings_file)
                log(f"📂 تم تحميل إعدادات محفوظة لـ [{self.username}]")
            except Exception as e:
                log(f"⚠️ فشل تحميل الإعدادات [{self.username}]: {e}")

    def _persist(self):
        try:
            self.cl.dump_settings(self.settings_file)
        except Exception as e:
            log(f"⚠️ فشل حفظ الإعدادات [{self.username}]: {e}")

    def validate(self):
        if self.sessionid:
            try:
                self.cl.login_by_sessionid(self.sessionid)
                info = self.cl.account_info()
                self._persist()
                return True, f"ok_sessionid (@{info.username}, pk={info.pk})"
            except Exception as e:
                log(f"⚠️ [{self.username}] sessionid_failed: {type(e).__name__}: {str(e)[:200]}")

        if self.password:
            try:
                self.cl.login(self.username, self.password)
                self._persist()
                return True, f"ok_password (@{self.cl.username})"
            except Exception as e:
                return False, f"password_failed: {type(e).__name__}: {str(e)[:200]}"

        return False, "no_valid_credentials"

    @staticmethod
    def extract_target_username(url):
        path = urlparse(url or "").path.strip("/")
        parts = [p for p in path.split("/") if p]
        if not parts:
            return None
        if parts[0] in ("p", "reel", "tv", "reels", "stories", "explore"):
            return None
        return parts[0].lstrip("@")

    def like_url(self, url):
        try:
            pk = self.cl.media_pk_from_url(url)
            ok = self.cl.media_like(pk)
            if ok:
                return True, "ok"
            return False, "like_returned_false"
        except Exception as e:
            return False, f"like_failed: {type(e).__name__}: {str(e)[:150]}"

    def follow_url(self, url):
        target = self.extract_target_username(url)
        if not target:
            return False, "invalid_profile_url"
        try:
            uid = self.cl.user_id_from_username(target)
            ok = self.cl.user_follow(uid)
            if ok:
                return True, "ok"
            return False, "follow_returned_false"
        except Exception as e:
            return False, f"follow_failed: {type(e).__name__}: {str(e)[:150]}"


ig_clients = {}


def load_account_session(acc):
    username = acc["username"].strip().lower()
    proxy = (acc.get("proxy") or "").strip()
    inline_sessionid = (acc.get("sessionid") or "").strip()
    inline_password = (acc.get("password") or "").strip()
    session_file = os.path.join(SESSIONS_DIR, f"{username}.json")

    session_data = {}
    if os.path.exists(session_file):
        with open(session_file, "r", encoding="utf-8") as f:
            session_data = json.load(f)

    if inline_sessionid:
        session_data.setdefault("cookies", {})["sessionid"] = inline_sessionid
    if inline_password:
        session_data["password"] = inline_password

    client = IgInstaSession(username, session_data, proxy=proxy)
    ok, info = client.validate()
    if not ok:
        log(f"❌ فشل تسجيل الدخول [{username}]: {info}")
        WORKER_STATS["failed_logins"][username] = info
        return False

    log(f"✅ جلسة صالحة لـ [{username}]: {info}")
    ig_clients[username] = client
    if username not in WORKER_STATS["logged_in_accounts"]:
        WORKER_STATS["logged_in_accounts"].append(username)
    WORKER_STATS["failed_logins"].pop(username, None)
    return True


def init_all_accounts():
    active_usernames = []
    for acc in ACCOUNTS_CONFIG:
        if acc.get("username"):
            if load_account_session(acc):
                active_usernames.append(acc["username"].strip().lower())
            time.sleep(2)

    if active_usernames:
        _, res = pr_post(
            "/accounts/add",
            {"platform": "instagram", "usernames": active_usernames},
        )
        log(f"نتيجة ربط الحسابات في PR.SOCIAL: {res}")
    else:
        log("⚠️ لم يتم ربط أي حساب، تحقق من بيانات الاعتماد.")


def execute_ig_task(username, action, url):
    client = ig_clients.get(username)
    if not client:
        return False, "not_logged_in"

    if action == "like":
        ok, reason = client.like_url(url)
        if ok:
            log(f"❤️ [{username}] لايك ناجح على: {url}")
            return True, "ok"
        log(f"❌ [{username}] فشل لايك ({url}) -> {reason}")
        return False, reason

    if action == "follow":
        ok, reason = client.follow_url(url)
        if ok:
            log(f"➕ [{username}] متابعة ناجحة لـ: {url}")
            return True, "ok"
        log(f"❌ [{username}] فشل متابعة ({url}) -> {reason}")
        return False, reason

    return False, "unsupported_action"


def handle_unconfirmed_accounts():
    _, data = pr_get("/accounts/confirm")
    if not data.get("required"):
        return

    for acc in data.get("accounts", []):
        uname = acc.get("username")
        state = acc.get("state")
        if uname not in ig_clients:
            continue

        if state in ("none", "failed"):
            _, post_data = pr_get(
                "/accounts/confirm", {"usernames": uname, "post": "1"}
            )
            for p_acc in post_data.get("accounts", []):
                if p_acc.get("state") == "waiting" and p_acc.get("post_url"):
                    log(f"🧪 تأكيد حساب [{uname}] عبر منشور النظام")
                    execute_ig_task(uname, "like", p_acc["post_url"])
                    time.sleep(10)
        elif state == "waiting" and acc.get("post_url"):
            execute_ig_task(uname, "like", acc["post_url"])
            time.sleep(10)


def worker_loop():
    if not API_TOKEN:
        WORKER_STATS["status"] = "missing_api_token"
        log("🛑 لم يتم ضبط PR_API_TOKEN في متغيرات البيئة.")
        return

    WORKER_STATS["status"] = "loading_sessions"
    init_all_accounts()

    if not ig_clients:
        WORKER_STATS["status"] = "stopped_no_accounts"
        log("🛑 لا توجد جلسات نشطة.")
        return

    WORKER_STATS["status"] = "running"
    last_confirm_check = 0

    while True:
        try:
            if time.time() - last_confirm_check > 300:
                handle_unconfirmed_accounts()
                last_confirm_check = time.time()

            _, srv_data = pr_get("/services")
            services = [
                s
                for s in srv_data.get("services", [])
                if s.get("platform") == "instagram"
                and s.get("action") in ("like", "follow")
                and s.get("available", 0) > 0
            ]

            if not services:
                time.sleep(60)
                continue

            for srv in services:
                service_id = srv["service_id"]
                action = srv["action"]
                delay = max(srv.get("delay", 15), random.randint(18, 28))

                count = min(len(ig_clients) * 2, 50)
                _, batch = pr_post(
                    "/getOrders", {"service_id": service_id, "count": count}
                )

                if "error" in batch:
                    err = batch["error"]
                    wait_sec = batch.get("retry_after", 60)
                    if err in ("flood", "empty"):
                        time.sleep(min(wait_sec, 60))
                    continue

                orders = batch.get("orders", [])
                if not orders:
                    continue

                reports = []
                for item in orders:
                    order_id = item["order_id"]
                    url = item["url"]
                    account = item["account"]

                    success, reason = execute_ig_task(account, action, url)
                    if success:
                        reports.append({"order_id": order_id, "account": account})
                        WORKER_STATS["tasks_completed"] += 1
                    else:
                        WORKER_STATS["tasks_failed"] += 1
                        if "not_found" in reason or "invalid" in reason:
                            pr_get("/cancel", {"order_id": order_id, "account_identity": account})
                        else:
                            pr_get("/ignore", {"order_id": order_id, "account_identity": account})

                    time.sleep(delay + random.uniform(2, 6))

                if reports:
                    _, rep_res = pr_post("/report", {"reports": reports})
                    log(f"💰 تم إرسال التقرير ({len(reports)} مهام): {rep_res}")

        except Exception as e:
            log(f"خطأ في حلقة العمل: {e}")
            time.sleep(30)


app = Flask(__name__)


@app.route("/")
def index():
    return jsonify(WORKER_STATS)


@app.route("/health")
def health():
    return jsonify({"ok": True})


@app.route("/check-api")
def check_api():
    if not API_TOKEN:
        return jsonify({"ok": False, "error": "PR_API_TOKEN is not set"}), 400
    code, data = pr_get("/services")
    if "error" in data:
        return jsonify({"ok": False, "api_response": data}), 200
    ig_srvs = [s for s in data.get("services", []) if s.get("platform") == "instagram"]
    return jsonify({
        "ok": True,
        "http_status": code,
        "instagram_services_count": len(ig_srvs),
        "instagram_services": ig_srvs,
    })


if __name__ == "__main__":
    t = threading.Thread(target=worker_loop, daemon=True)
    t.start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
