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

# حالة العامل
WORKER_STATS = {
    "status": "starting",
    "token_configured": bool(API_TOKEN),
    "logged_in_accounts": [],
    "failed_logins": {},
    "tasks_completed": 0,
    "tasks_failed": 0,
    "last_log": "Initializing...",
}

# قواميس الحالة داخل العامل
ig_clients = {}          # username -> IgInstaSession
account_pause = {}       # username -> timestamp (إيقاف مؤقت بسبب account_limit/paused)
service_cooldowns = {}   # service_id -> timestamp (تبريد بعد empty/flood)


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
    """غلاف instagrapi مع التحقق التدريجي من الجلسة."""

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
        # 1) الإعدادات المحفوظة أولاً (الأسرع والأكثر استقراراً)
        if os.path.exists(self.settings_file):
            try:
                info = self.cl.account_info()
                if info and info.username:
                    return True, f"ok_saved_settings (@{info.username}, pk={info.pk})"
            except Exception as e:
                log(f"⚠️ [{self.username}] saved_settings_invalid: {type(e).__name__}: {str(e)[:160]}")

        # 2) sessionid (قد يفشل من IP مركز بيانات بخطأ 467)
        if self.sessionid:
            try:
                self.cl.login_by_sessionid(self.sessionid)
                info = self.cl.account_info()
                self._persist()
                return True, f"ok_sessionid (@{info.username}, pk={info.pk})"
            except Exception as e:
                log(f"⚠️ [{self.username}] sessionid_failed: {type(e).__name__}: {str(e)[:200]}")

        # 3) كلمة المرور كخيار أخير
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
            return (True, "ok") if ok else (False, "like_returned_false")
        except Exception as e:
            return False, f"like_failed: {type(e).__name__}: {str(e)[:150]}"

    def follow_url(self, url):
        target = self.extract_target_username(url)
        if not target:
            return False, "invalid_profile_url"
        try:
            uid = self.cl.user_id_from_username(target)
            ok = self.cl.user_follow(uid)
            return (True, "ok") if ok else (False, "follow_returned_false")
        except Exception as e:
            return False, f"follow_failed: {type(e).__name__}: {str(e)[:150]}"


def load_account_session(acc):
    """يحمل جلسة الحساب محليًا (لا يتصل بـ PR.SOCIAL هنا)."""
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


def get_linked_accounts():
    """يجلب الحسابات المرتبطة حاليًا من PR.SOCIAL."""
    _, data = pr_get("/accounts", {"platform": "instagram"})
    linked = set()
    if isinstance(data, dict) and "error" not in data:
        for a in data.get("accounts", []):
            uname = (a.get("username") or "").strip().lower()
            if uname:
                linked.add(uname)
    return linked


def add_accounts_with_retry(usernames, max_attempts=3):
    """يضيف الحسابات مع إعادة محاولة عند flood."""
    if not usernames:
        return
    for attempt in range(1, max_attempts + 1):
        _, res = pr_post(
            "/accounts/add",
            {"platform": "instagram", "usernames": usernames},
        )
        if isinstance(res, dict) and res.get("error") == "flood":
            wait = int(res.get("retry_after", 60))
            log(f"🌊 flood عند /accounts/add (محاولة {attempt}/{max_attempts})، انتظر {wait}s")
            if attempt < max_attempts:
                time.sleep(wait + 2)
                continue
        log(f"نتيجة ربط الحسابات في PR.SOCIAL: {res}")
        return


def init_all_accounts():
    """يحمّل الجلسات، ثم يضيف فقط الحسابات غير المرتبطة مسبقًا."""
    # 1) حمّل الجلسات محليًا
    loaded_usernames = []
    for acc in ACCOUNTS_CONFIG:
        if acc.get("username"):
            if load_account_session(acc):
                loaded_usernames.append(acc["username"].strip().lower())
            time.sleep(2)

    if not loaded_usernames:
        log("⚠️ لم يتم تحميل أي جلسة، تحقق من بيانات الاعتماد.")
        return

    # 2) اجلب الحسابات المرتبطة حاليًا من PR.SOCIAL
    already_linked = get_linked_accounts()
    log(f"📋 حسابات مرتبطة في PR.SOCIAL: {len(already_linked)} ({sorted(already_linked)})")

    # 3) أضف فقط الجديد
    to_add = [u for u in loaded_usernames if u not in already_linked]
    if not to_add:
        log("✅ كل الحسابات مرتبطة بالفعل، لا حاجة لإعادة الإضافة")
        return

    log(f"➕ إضافة {len(to_add)} حساب جديد: {to_add}")
    add_accounts_with_retry(to_add)


def execute_ig_task(username, action, url):
    client = ig_clients.get(username)
    if not client:
        return False, "not_logged_in"

    if action == "like":
        ok, reason = client.like_url(url)
    elif action == "follow":
        ok, reason = client.follow_url(url)
    else:
        return False, "unsupported_action"

    if ok:
        log(f"✅ [{username}] {action} ناجح: {url}")
        return True, "ok"
    log(f"❌ [{username}] فشل {action} ({url}) -> {reason}")
    return False, reason


def classify_failure(reason):
    """يصنف الفشل: cancel / ignore / drop / account_limit."""
    r = (reason or "").lower()
    if "account_limit" in r or "account_paused" in r:
        return "account_limit"
    if "not_logged_in" in r or "login_required" in r or "challenge_required" in r:
        return "drop"
    if any(k in r for k in (
        "media_pk_failed", "media not found", "user_id_from_username", "user not found",
        "404", "not_found", "invalid_profile_url",
    )):
        return "cancel"
    return "ignore"


def report_single(order_id, account):
    """يرسل تقريرًا لمهمة واحدة فورًا (يلتزم بمهلة 600 ثانية)."""
    try:
        _, res = pr_post("/report", {"reports": [{"order_id": order_id, "account": account}]})
        if isinstance(res, dict):
            err = res.get("error")
            if err in ("completion_not_registered", "order_not_taken"):
                return True  # ليس خطأ حقيقيًا
            if err:
                log(f"⚠️ report error ({order_id}): {err}")
                return False
        return True
    except Exception as e:
        log(f"⚠️ report exception: {e}")
        return False


def handle_unconfirmed_accounts():
    """يعالج تأكيد الحسابات وفق توثيق /accounts/confirm."""
    _, data = pr_get("/accounts/confirm")
    if not isinstance(data, dict) or not data.get("required"):
        return

    for acc in data.get("accounts", []):
        uname = acc.get("username")
        state = acc.get("state")
        post_url = acc.get("post_url")
        how = acc.get("how")
        retry_after = acc.get("retry_after", 0)

        if uname not in ig_clients:
            continue

        if state in ("checking", "failed"):
            if retry_after and retry_after > 0:
                account_pause[uname] = time.time() + retry_after
            log(f"⏳ [{uname}] state={state}، انتظر {retry_after}s")
            continue

        if state in ("none", "waiting") or not post_url:
            _, post_data = pr_get("/accounts/confirm", {"usernames": uname, "post": "1"})
            if isinstance(post_data, dict):
                for p_acc in post_data.get("accounts", []):
                    if p_acc.get("post_url"):
                        post_url = p_acc["post_url"]
                        break

        if not post_url:
            log(f"⏳ [{uname}] لا يوجد post_url بعد (state={state})، سنحاول لاحقًا")
            continue

        log(f"🧪 تأكيد حساب [{uname}] عبر لايك على منشور النظام (how={how})")
        execute_ig_task(uname, "like", post_url)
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
    last_services_refresh = 0
    cached_services = []

    while True:
        try:
            # 1) تأكيد الحسابات كل 5 دقائق
            if time.time() - last_confirm_check > 300:
                handle_unconfirmed_accounts()
                last_confirm_check = time.time()

            # 2) تحديث الخدمات كل 5 دقائق
            if time.time() - last_services_refresh > 300 or not cached_services:
                _, srv_data = pr_get("/services")
                cached_services = [
                    s for s in srv_data.get("services", [])
                    if s.get("platform") == "instagram"
                    and s.get("action") in ("like", "follow")
                    and s.get("available", 0) > 0
                ]
                last_services_refresh = time.time()

            if not cached_services:
                time.sleep(60)
                continue

            for srv in cached_services:
                service_id = srv["service_id"]
                action = srv["action"]
                delay = max(int(srv.get("delay", 15)), 15)

                if service_cooldowns.get(service_id, 0) > time.time():
                    continue

                # حساب عدد آمن: (600s - هامش) / delay ، بحد أقصى 20
                safe_count = max(1, min(20, int((600 - 120) / max(delay, 5))))
                count = min(len(ig_clients) * safe_count, safe_count)

                _, batch = pr_post(
                    "/getOrders", {"service_id": service_id, "count": count}
                )

                if not isinstance(batch, dict) or "error" in batch:
                    err = (batch or {}).get("error", "unknown")
                    retry_after = (batch or {}).get("retry_after", 60)
                    if err in ("flood", "empty", "account_check_pending"):
                        wait = int(retry_after) if str(retry_after).isdigit() else 60
                        service_cooldowns[service_id] = time.time() + min(wait, 120)
                    elif err == "service_id_invalid":
                        log(f"⚠️ service_id_invalid ({service_id}) — تحديث الخدمات")
                        cached_services = []
                        break
                    elif err in ("service_unavailable", "server_error", "busy"):
                        log(f"⚠️ getOrders error: {err} — سننتظر")
                        time.sleep(30)
                    continue

                # معالجة skipped (حسابات موقوفة مؤقتًا)
                for sk in batch.get("skipped", []):
                    uname = sk.get("account") or sk.get("username")
                    retry_after = sk.get("retry_after", 300)
                    if uname:
                        account_pause[uname] = time.time() + int(retry_after)

                if batch.get("not_confirmed", 0) > 0:
                    log(f"ℹ️ يوجد {batch['not_confirmed']} حساب غير مؤكد لهذه الخدمة")
                if batch.get("checking", 0) > 0:
                    log(f"ℹ️ يوجد {batch['checking']} حساب قيد فحص التأكيد")

                orders = batch.get("orders", [])
                if not orders:
                    continue

                # 3) نفّذ وأبلغ فورًا بعد كل مهمة
                for item in orders:
                    order_id = item["order_id"]
                    url = item["url"]
                    account = item["account"]

                    if account_pause.get(account, 0) > time.time():
                        pr_get("/ignore", {"order_id": order_id, "account_identity": account})
                        continue

                    success, reason = execute_ig_task(account, action, url)
                    if success:
                        if report_single(order_id, account):
                            WORKER_STATS["tasks_completed"] += 1
                        continue

                    WORKER_STATS["tasks_failed"] += 1
                    decision = classify_failure(reason)

                    if decision == "cancel":
                        pr_get("/cancel", {"order_id": order_id, "account_identity": account})
                    elif decision == "ignore":
                        pr_get("/ignore", {"order_id": order_id, "account_identity": account})
                    elif decision == "account_limit":
                        m = re.search(r"retry_after[=:]\s*(\d+)", reason or "")
                        wait = int(m.group(1)) if m else 300
                        account_pause[account] = time.time() + wait
                        log(f"⏸️ [{account}] إيقاف مؤقت {wait}s بسبب {reason}")
                        pr_get("/ignore", {"order_id": order_id, "account_identity": account})
                    elif decision == "drop":
                        log(f"🛑 [{account}] يبدو أنه فقد الجلسة، إزالته من العامل")
                        ig_clients.pop(account, None)
                        break

                    time.sleep(delay + random.uniform(2, 6))

                time.sleep(5)

        except Exception as e:
            log(f"خطأ في حلقة العمل: {type(e).__name__}: {e}")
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
    if not isinstance(data, dict) or "error" in data:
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
