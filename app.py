import json
import os
import random
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
from flask import Flask, jsonify
from instagrapi import Client

# ============================================================
# Configuration
# ============================================================
API_TOKEN = os.getenv("PR_API_TOKEN", "").strip()
BASE_URL = "https://api.pr.social/api/v1"
SESSIONS_DIR = Path(os.getenv("IG_SESSIONS_DIR", "ig_sessions"))
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

try:
    ACCOUNTS_CONFIG = json.loads(os.getenv("IG_ACCOUNTS", "[]"))
    if not isinstance(ACCOUNTS_CONFIG, list):
        raise ValueError("IG_ACCOUNTS must be a JSON array")
except Exception as exc:
    ACCOUNTS_CONFIG = []
    print(f"[CONFIG] Invalid IG_ACCOUNTS JSON: {exc}", flush=True)

API_TIMEOUT = int(os.getenv("PR_API_TIMEOUT", "25"))
SERVICE_REFRESH_SECONDS = int(os.getenv("SERVICE_REFRESH_SECONDS", "300"))
CONFIRM_REFRESH_SECONDS = int(os.getenv("CONFIRM_REFRESH_SECONDS", "300"))
MAX_BATCH_ORDERS = min(20, max(1, int(os.getenv("MAX_BATCH_ORDERS", "20"))))
API_MIN_INTERVAL = max(1.0, float(os.getenv("API_MIN_INTERVAL", "1.05")))
PENDING_REPORTS_FILE = Path(os.getenv("PENDING_REPORTS_FILE", "pending_reports.json"))

# ============================================================
# Runtime state
# ============================================================
WORKER_STATS = {
    "status": "starting",
    "logged_in_accounts": [],
    "failed_logins": {},
    "services": [],
    "tasks_completed": 0,
    "tasks_failed": 0,
    "reports_pending": 0,
    "last_log": "Initializing...",
    "started_at": None,
}

ig_clients = {}                 # normalized username -> IgInstaSession
account_pause = {}              # username -> timestamp
confirm_probe_pause = {}        # username -> timestamp; only throttles post=1 probes
service_cooldowns = {}          # service_id -> timestamp
state_tracking = {}             # username -> (state, since_ts)
account_confirmation_info = {}   # username -> latest state/how/retry_after from /accounts/confirm
confirmation_posts_done = {}     # username -> last confirmation post successfully liked
pending_reports = []            # persisted assignments awaiting /report

stats_lock = threading.RLock()
api_pace_lock = threading.Lock()
worker_start_lock = threading.Lock()
worker_started = False
last_api_call = 0.0
api_http = requests.Session()


def log(message):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    print(line, flush=True)
    with stats_lock:
        WORKER_STATS["last_log"] = str(message)


def update_stat(key, value):
    with stats_lock:
        WORKER_STATS[key] = value


def increment_stat(key, amount=1):
    with stats_lock:
        WORKER_STATS[key] = int(WORKER_STATS.get(key, 0)) + amount


def status_snapshot():
    with stats_lock:
        return dict(WORKER_STATS)


def _pace_api_requests():
    """Keep aggregate API traffic below the documented default rate."""
    global last_api_call
    with api_pace_lock:
        now = time.monotonic()
        wait = API_MIN_INTERVAL - (now - last_api_call)
        if wait > 0:
            time.sleep(wait)
        last_api_call = time.monotonic()


def _decode_response(response):
    try:
        data = response.json()
    except ValueError:
        data = {"error": "invalid_json_response", "body": response.text[:300]}

    if not isinstance(data, dict):
        data = {"error": "invalid_response_shape"}

    if response.status_code == 429:
        header_wait = response.headers.get("Retry-After")
        if header_wait and not data.get("retry_after"):
            try:
                data["retry_after"] = int(float(header_wait))
            except (TypeError, ValueError):
                pass
        data.setdefault("error", "http_429_flood")

    return response.status_code, data


def pr_get(path, params=None):
    if not API_TOKEN:
        return 0, {"error": "missing_api_token"}

    query = {"api_token": API_TOKEN}
    if params:
        query.update(params)

    try:
        _pace_api_requests()
        response = api_http.get(
            f"{BASE_URL}{path}", params=query, timeout=API_TIMEOUT
        )
        return _decode_response(response)
    except requests.RequestException as exc:
        return 0, {"error": "network_error", "detail": str(exc)[:250]}
    except Exception as exc:
        return 0, {"error": "request_error", "detail": str(exc)[:250]}


def pr_post(path, payload=None):
    if not API_TOKEN:
        return 0, {"error": "missing_api_token"}

    try:
        _pace_api_requests()
        response = api_http.post(
            f"{BASE_URL}{path}",
            params={"api_token": API_TOKEN},
            json=payload or {},
            timeout=API_TIMEOUT,
        )
        return _decode_response(response)
    except requests.RequestException as exc:
        return 0, {"error": "network_error", "detail": str(exc)[:250]}
    except Exception as exc:
        return 0, {"error": "request_error", "detail": str(exc)[:250]}


def retry_seconds(data, default=60, minimum=1):
    value = (data or {}).get("retry_after", default)
    try:
        return max(minimum, int(float(value)))
    except (TypeError, ValueError):
        return max(minimum, int(default))


# ============================================================
# Instagram session handling
# ============================================================
class IgInstaSession:
    def __init__(self, username, session_data, proxy=""):
        self.username = username.strip().lower()
        self.proxy = (proxy or "").strip()
        cookies = session_data.get("cookies", {}) if isinstance(session_data, dict) else {}
        self.sessionid = str(cookies.get("sessionid") or "").strip()
        self.password = str(session_data.get("password") or "").strip() if isinstance(session_data, dict) else ""
        self.settings_file = SESSIONS_DIR / f"{self.username}.settings.json"
        self.cl = self._new_client()

    def _new_client(self):
        client = Client()
        client.delay_range = [2, 5]
        if self.proxy:
            try:
                client.set_proxy(self.proxy)
            except Exception as exc:
                log(f"⚠️ تعذر إعداد proxy للحساب [{self.username}]: {type(exc).__name__}")
        return client

    def _persist(self):
        try:
            self.cl.dump_settings(str(self.settings_file))
        except Exception as exc:
            log(f"⚠️ تعذر حفظ إعدادات [{self.username}]: {type(exc).__name__}")

    def validate(self):
        if self.settings_file.exists():
            try:
                self.cl.load_settings(str(self.settings_file))
                info = self.cl.account_info()
                if info and info.username:
                    return True, f"ok_saved_settings (@{info.username})"
            except Exception as exc:
                log(
                    f"⚠️ [{self.username}] saved_settings_invalid: "
                    f"{type(exc).__name__}: {str(exc)[:120]}"
                )
                self.cl = self._new_client()

        if self.sessionid:
            try:
                self.cl.login_by_sessionid(self.sessionid)
                info = self.cl.account_info()
                self._persist()
                return True, f"ok_sessionid (@{info.username})"
            except Exception as exc:
                log(
                    f"⚠️ [{self.username}] sessionid_failed: "
                    f"{type(exc).__name__}: {str(exc)[:150]}"
                )
                self.cl = self._new_client()

        if self.password:
            try:
                self.cl.login(self.username, self.password)
                info = self.cl.account_info()
                self._persist()
                return True, f"ok_password (@{info.username})"
            except Exception as exc:
                return False, f"password_failed: {type(exc).__name__}: {str(exc)[:180]}"

        return False, "no_valid_credentials"

    @staticmethod
    def extract_target_username(url):
        raw = (url or "").strip()
        if not raw:
            return None

        if "://" not in raw and "/" not in raw:
            target = raw.lstrip("@").lower()
            return target or None

        path = urlparse(raw).path.strip("/")
        parts = [part for part in path.split("/") if part]
        if not parts or parts[0].lower() in {
            "p", "reel", "tv", "reels", "stories", "explore"
        }:
            return None
        return parts[0].lstrip("@").lower()

    def like_url(self, url):
        try:
            media_pk = self.cl.media_pk_from_url(url)
            success = self.cl.media_like(media_pk)
            return (True, "ok") if success else (False, "like_returned_false")
        except Exception as exc:
            return False, f"like_failed: {type(exc).__name__}: {str(exc)[:150]}"

    def follow_url(self, url):
        target = self.extract_target_username(url)
        if not target:
            return False, "invalid_profile_url"
        try:
            user_id = self.cl.user_id_from_username(target)
            success = self.cl.user_follow(user_id)
            return (True, "ok") if success else (False, "follow_returned_false")
        except Exception as exc:
            return False, f"follow_failed: {type(exc).__name__}: {str(exc)[:150]}"


def load_account_session(account):
    username = str(account.get("username") or "").strip().lower()
    if not username:
        return False

    proxy = str(account.get("proxy") or "").strip()
    session_data = {}
    session_file = SESSIONS_DIR / f"{username}.json"

    try:
        if session_file.exists():
            with session_file.open("r", encoding="utf-8") as stream:
                session_data = json.load(stream)
        if not isinstance(session_data, dict):
            session_data = {}
    except Exception as exc:
        log(f"⚠️ ملف الجلسة غير صالح [{username}]: {type(exc).__name__}")
        session_data = {}

    inline_sessionid = str(account.get("sessionid") or "").strip()
    inline_password = str(account.get("password") or "").strip()

    if inline_sessionid:
        session_data.setdefault("cookies", {})["sessionid"] = inline_sessionid
    if inline_password:
        session_data["password"] = inline_password

    client = IgInstaSession(username, session_data, proxy=proxy)
    ok, info = client.validate()
    if not ok:
        log(f"❌ فشل تسجيل الدخول [{username}]: {info}")
        with stats_lock:
            WORKER_STATS["failed_logins"][username] = info
        return False

    ig_clients[username] = client
    with stats_lock:
        if username not in WORKER_STATS["logged_in_accounts"]:
            WORKER_STATS["logged_in_accounts"].append(username)
        WORKER_STATS["failed_logins"].pop(username, None)

    log(f"✅ جلسة صالحة لـ [{username}]: {info}")
    return True


# ============================================================
# PR.SOCIAL account linking
# ============================================================
def get_linked_accounts():
    """Return None on API failure; never confuse API failure with zero accounts."""
    linked = set()
    page = 1
    limit = 500

    while True:
        status, data = pr_get(
            "/accounts",
            {"platform": "instagram", "status": "active", "page": page, "limit": limit},
        )
        if status != 200 or not isinstance(data, dict) or data.get("error"):
            log(f"❌ تعذر قراءة الحسابات المرتبطة: {data}")
            return None

        rows = data.get("accounts", [])
        if not isinstance(rows, list):
            log("❌ رد /accounts لا يحتوي على accounts list")
            return None

        for item in rows:
            username = str(item.get("username") or "").strip().lower()
            if username:
                linked.add(username)

        total = data.get("total")
        if len(rows) < limit or (isinstance(total, int) and len(linked) >= total):
            break
        page += 1

    return linked


def add_accounts_with_retry(usernames, max_attempts=4):
    if not usernames:
        return False

    for attempt in range(1, max_attempts + 1):
        status, result = pr_post(
            "/accounts/add",
            {"platform": "instagram", "usernames": usernames},
        )

        error = result.get("error") if isinstance(result, dict) else "invalid_response"
        if error in ("flood", "http_429_flood") or status == 429:
            wait = retry_seconds(result, default=60)
            log(f"🌊 flood عند /accounts/add؛ انتظار {wait}s ({attempt}/{max_attempts})")
            if attempt < max_attempts:
                time.sleep(wait + 1)
                continue
            return False

        if status != 200 or error:
            log(f"❌ فشل /accounts/add: {result}")
            return False

        log(
            "✅ نتيجة ربط الحسابات: "
            f"added={result.get('added', 0)}, "
            f"already_yours={result.get('already_yours', 0)}, "
            f"taken={len(result.get('taken', []))}, "
            f"invalid={len(result.get('invalid', []))}, "
            f"total_active={result.get('total_active', '?')}"
        )
        return True

    return False


def init_all_accounts():
    loaded = []
    for account in ACCOUNTS_CONFIG:
        if isinstance(account, dict) and account.get("username"):
            if load_account_session(account):
                loaded.append(str(account["username"]).strip().lower())
            time.sleep(1)

    if not loaded:
        log("⚠️ لم يتم تحميل أي جلسة صالحة.")
        return

    already = get_linked_accounts()
    if already is None:
        log("🛑 لم تتم محاولة ربط الحسابات لأن قراءة /accounts فشلت.")
        return

    log(f"📋 الحسابات المرتبطة في PR.SOCIAL: {len(already)}")
    to_add = [username for username in loaded if username not in already]
    if not to_add:
        log("✅ كل الحسابات المحملة مرتبطة بالفعل.")
        return

    log(f"➕ ربط {len(to_add)} حساب جديد.")
    add_accounts_with_retry(to_add)


# ============================================================
# Task execution and order settlement
# ============================================================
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
        log(f"✅ [{username}] {action} task executed")
        return True, "ok"

    log(f"❌ [{username}] {action} task failed: {reason}")
    return False, reason


def classify_failure(reason):
    value = (reason or "").lower()
    if "account_limit" in value or "account_paused" in value:
        return "account_limit"
    if any(token in value for token in (
        "not_logged_in", "login_required", "challenge_required", "checkpoint_required"
    )):
        return "drop"
    if any(token in value for token in (
        "media_pk_failed", "media not found", "user_id_from_username",
        "user not found", "invalid_profile_url", "404", "not_found"
    )):
        return "cancel"
    return "ignore"


def release_order(order_id, account, endpoint="/ignore"):
    status, result = pr_get(
        endpoint,
        {"order_id": order_id, "account_identity": account},
    )
    if status == 200 and isinstance(result, dict) and not result.get("error"):
        return True
    log(f"⚠️ فشل تحرير المهمة {order_id} عبر {endpoint}: {result}")
    return False


def load_pending_reports():
    global pending_reports
    try:
        if PENDING_REPORTS_FILE.exists():
            with PENDING_REPORTS_FILE.open("r", encoding="utf-8") as stream:
                value = json.load(stream)
            if isinstance(value, list):
                pending_reports = [
                    item for item in value
                    if isinstance(item, dict) and item.get("order_id") and item.get("account")
                ]
    except Exception as exc:
        log(f"⚠️ تعذر تحميل قائمة التقارير المعلقة: {type(exc).__name__}")
        pending_reports = []

    update_stat("reports_pending", len(pending_reports))


def save_pending_reports():
    temp_file = PENDING_REPORTS_FILE.with_suffix(PENDING_REPORTS_FILE.suffix + ".tmp")
    try:
        with temp_file.open("w", encoding="utf-8") as stream:
            json.dump(pending_reports, stream, ensure_ascii=False, indent=2)
        os.replace(temp_file, PENDING_REPORTS_FILE)
        update_stat("reports_pending", len(pending_reports))
    except Exception as exc:
        log(f"❌ تعذر حفظ التقارير المعلقة: {type(exc).__name__}: {exc}")


def queue_report(order_id, account):
    key = (str(order_id), str(account).lower())
    if any((str(item.get("order_id")), str(item.get("account", "")).lower()) == key
           for item in pending_reports):
        return

    pending_reports.append({
        "order_id": order_id,
        "account": account,
        "created_at": time.time(),
        "next_attempt_at": 0,
        "attempts": 0,
    })
    save_pending_reports()


def report_single(order_id, account):
    """Return (outcome, message, retry_seconds). /report is idempotent."""
    status, result = pr_post(
        "/report",
        {"reports": [{"order_id": order_id, "account": account}]},
    )

    if status == 0 or status in (429, 500, 502, 503, 504):
        return "retry", (result or {}).get("error", "transport_error"), retry_seconds(result, default=5)

    if not isinstance(result, dict):
        return "retry", "invalid_response", 5

    top_error = result.get("error")
    if top_error:
        if top_error in ("flood", "http_429_flood", "service_unavailable", "server_error", "busy"):
            return "retry", top_error, retry_seconds(result, default=5)
        return "failed", top_error, 0

    outcomes = result.get("results")
    if not isinstance(outcomes, list) or not outcomes:
        return "retry", "missing_results", 5

    outcome = outcomes[0]
    if outcome.get("ok") is True:
        # For Instagram, status='on_check' is still an accepted report.
        return "ok", outcome.get("status", "accepted"), 0

    item_error = outcome.get("error", "unknown_report_error")
    permanent_errors = {
        "order_not_taken", "completion_not_registered", "account_not_linked", "invalid_item"
    }
    if item_error in permanent_errors:
        return "failed", item_error, 0
    if item_error in {"flood", "service_unavailable", "server_error", "busy"}:
        return "retry", item_error, retry_seconds(outcome, default=5)
    return "retry", item_error, retry_seconds(outcome, default=5)


def process_pending_reports(force=False):
    now = time.time()
    for item in list(pending_reports):
        if not force and float(item.get("next_attempt_at", 0)) > now:
            continue

        order_id = item.get("order_id")
        account = item.get("account")
        outcome, message, server_wait = report_single(order_id, account)

        if outcome == "ok":
            pending_reports.remove(item)
            increment_stat("tasks_completed")
            log(f"✅ تم قبول التقرير للمهمة {order_id} ({message})")
            save_pending_reports()
            continue

        if outcome == "failed":
            pending_reports.remove(item)
            increment_stat("tasks_failed")
            log(f"❌ رفض تقرير المهمة {order_id}: {message}")
            save_pending_reports()
            continue

        item["attempts"] = int(item.get("attempts", 0)) + 1
        age = now - float(item.get("created_at", now))
        if age >= 540:
            pending_reports.remove(item)
            increment_stat("tasks_failed")
            log(f"❌ انتهت مهلة تقرير المهمة {order_id}; آخر خطأ: {message}")
            save_pending_reports()
            continue

        # Respect a server-provided retry_after where present; otherwise back off.
        backoff = 5 * (2 ** min(item["attempts"] - 1, 3))
        wait = server_wait if server_wait else backoff
        item["next_attempt_at"] = now + wait
        log(f"⏳ تأجيل تقرير المهمة {order_id} لمدة {wait}s: {message}")
        save_pending_reports()


# ============================================================
# Account confirmation
# ============================================================
def _track_state(username, state):
    previous = state_tracking.get(username)
    now = time.time()
    if previous is None or previous[0] != state:
        if previous is not None:
            log(f"🔄 [{username}] confirmation state: {previous[0]} -> {state}")
        state_tracking[username] = (state, now)
    elif state in ("none", "failed", "checking", "waiting") and now - previous[1] > 1800:
        minutes = int((now - previous[1]) / 60)
        log(f"⚠️ [{username}] ما زال في الحالة {state} منذ {minutes} دقيقة")
        state_tracking[username] = (state, now)


def _find_account_confirmation(data, username):
    if not isinstance(data, dict):
        return None
    for item in data.get("accounts", []):
        if str(item.get("username", "")).strip().lower() == username:
            return item
    return None


def _like_confirmation_post(username, post_url, retry_after=60):
    if confirmation_posts_done.get(username) == post_url:
        log(f"ℹ️ [{username}] منشور التأكيد نفسه تم التعامل معه؛ ننتظر تحديث الحالة")
        return

    ok, reason = execute_ig_task(username, "like", post_url)
    if ok:
        confirmation_posts_done[username] = post_url
        wait = max(60, int(retry_after or 60))
        account_pause[username] = time.time() + wait
        log(f"✅ [{username}] تم تنفيذ Like التأكيد؛ انتظار فحص PR.SOCIAL")
    else:
        account_pause[username] = time.time() + 120
        log(f"❌ [{username}] فشل Like التأكيد: {reason}")


def handle_unconfirmed_accounts(like_service_available=False):
    status, data = pr_get("/accounts/confirm")
    if status != 200 or not isinstance(data, dict):
        log(f"⚠️ تعذر فحص حالات التأكيد: {data}")
        return
    if data.get("error"):
        log(f"⚠️ خطأ /accounts/confirm: {data}")
        return
    if not data.get("required"):
        return

    for item in data.get("accounts", []):
        username = str(item.get("username") or "").strip().lower()
        state = item.get("state")
        how = item.get("how")
        post_url = item.get("post_url")
        retry_after = retry_seconds(item, default=60)

        if not username or username not in ig_clients:
            continue

        account_confirmation_info[username] = {
            "state": state,
            "how": how,
            "retry_after": retry_after,
        }
        _track_state(username, state)

        if state == "confirmed":
            account_pause.pop(username, None)
            confirm_probe_pause.pop(username, None)
            confirmation_posts_done.pop(username, None)
            continue

        if state == "checking":
            account_pause[username] = time.time() + retry_after
            log(f"🔍 [{username}] checking؛ الانتظار {retry_after}s")
            continue

        if state == "waiting":
            if post_url:
                if account_pause.get(username, 0) <= time.time():
                    _like_confirmation_post(username, post_url, retry_after)
            else:
                account_pause[username] = time.time() + retry_after
                log(f"⏳ [{username}] waiting لكن post_url غير موجود في الرد")
            continue

        if state in ("none", "failed"):
            if state == "failed":
                confirmation_posts_done.pop(username, None)
            # A failed exam must respect the API-provided retry_after before another exam.
            if state == "failed" and confirm_probe_pause.get(username, 0) > time.time():
                continue

            # Correct documented path: like_task means wait for a normal Like order.
            if how == "like_task" and like_service_available:
                log(f"⏳ [{username}] يحتاج أول Like من خدمة Instagram Like؛ لن نوقف الحساب")
                continue

            # post=1 is a fallback only when there are no Like orders, or API says how=post.
            should_request_post = (not like_service_available) or how == "post"
            if not should_request_post:
                continue

            if state == "failed" and retry_after > 1:
                confirm_probe_pause[username] = time.time() + retry_after
                log(f"⏳ [{username}] failed؛ احترام retry_after={retry_after}s")
                continue

            if confirm_probe_pause.get(username, 0) > time.time():
                continue

            post_status, post_data = pr_get(
                "/accounts/confirm",
                {"usernames": username, "post": "1"},
            )

            if post_status != 200 or not isinstance(post_data, dict):
                confirm_probe_pause[username] = time.time() + 180
                log(f"⚠️ [{username}] فشل طلب post=1: {post_data}")
                continue

            if post_data.get("error") == "confirm_unavailable":
                wait = retry_seconds(post_data, default=300)
                confirm_probe_pause[username] = time.time() + max(300, wait)
                # Critical: do NOT set account_pause here. A normal Like task may confirm it.
                log(f"⏳ [{username}] confirm_unavailable؛ لا يوجد منشور، انتظار {max(300, wait)}s")
                continue

            updated = _find_account_confirmation(post_data, username)
            if updated and updated.get("post_url"):
                confirm_probe_pause[username] = time.time() + 120
                _like_confirmation_post(
                    username,
                    updated["post_url"],
                    retry_seconds(updated, default=60),
                )
            else:
                wait = retry_seconds(updated or post_data, default=300)
                confirm_probe_pause[username] = time.time() + wait
                log(f"⏳ [{username}] لم يرجع post_url؛ انتظار {wait}s")


# ============================================================
# Services and order processing
# ============================================================
def fetch_services():
    status, data = pr_get("/services")
    if status != 200 or not isinstance(data, dict) or data.get("error"):
        log(f"⚠️ تعذر تحديث الخدمات؛ سنحتفظ بالقائمة السابقة: {data}")
        return None

    services = data.get("services", [])
    if not isinstance(services, list):
        log("⚠️ صيغة services غير صحيحة")
        return None

    selected = []
    for service in services:
        if not isinstance(service, dict):
            continue
        if service.get("platform") != "instagram":
            continue
        if service.get("action") not in ("like", "follow"):
            continue
        try:
            available = int(service.get("available", 0))
            service_id = int(service.get("service_id"))
            delay = max(15, int(service.get("delay", 15)))
        except (TypeError, ValueError):
            continue
        if available <= 0:
            continue
        service = dict(service)
        service["service_id"] = service_id
        service["delay"] = delay
        selected.append(service)

    # Process Like services before Follow: the first Like confirms an account.
    selected.sort(key=lambda service: (0 if service["action"] == "like" else 1, service["service_id"]))
    update_stat("services", [
        {"service_id": s["service_id"], "action": s["action"], "available": s.get("available", 0)}
        for s in selected
    ])
    log(
        "📋 الخدمات المتاحة: " + ", ".join(
            f"{s['service_id']}:{s['action']}({s.get('available', 0)})" for s in selected
        ) if selected else "📋 لا توجد خدمات Instagram Like/Follow متاحة الآن"
    )
    return selected


def process_skipped_accounts(batch):
    for skipped in batch.get("skipped", []) or []:
        username = str(skipped.get("account") or skipped.get("username") or "").strip().lower()
        if not username:
            continue
        wait = retry_seconds(skipped, default=300)
        account_pause[username] = time.time() + wait
        log(f"⏸️ [{username}] skipped by API؛ الانتظار {wait}s ({skipped.get('limit', 'unknown')})")


def handle_getorders_error(service, batch):
    service_id = service["service_id"]
    error = batch.get("error", "unknown") if isinstance(batch, dict) else "invalid_response"
    wait = retry_seconds(batch, default=60)

    if error in ("empty", "flood", "http_429_flood"):
        service_cooldowns[service_id] = time.time() + wait
        log(f"⏳ {error} للخدمة {service_id}؛ احترام retry_after={wait}s")

    elif error == "account_not_confirmed":
        server_confirmation = batch.get("confirm")
        if not isinstance(server_confirmation, dict):
            server_confirmation = {}

        # /getOrders may omit the nested confirm object. In that case,
        # use the latest authoritative snapshot from GET /accounts/confirm.
        known = next(iter(account_confirmation_info.values()), {})
        state = server_confirmation.get("state") or known.get("state", "unknown")
        how = server_confirmation.get("how") or known.get("how", "unknown")
        retry_source = server_confirmation if server_confirmation.get("retry_after") else known
        wait = retry_seconds(retry_source, default=wait)
        service_cooldowns[service_id] = time.time() + wait
        log(
            f"⏳ account_not_confirmed للخدمة {service_id}; "
            f"state={state}, how={how}, retry={wait}s; "
            f"confirm_in_response={'yes' if bool(batch.get('confirm')) else 'no'}. "
            "سيتم إعطاء الأولوية لخدمة Like."
        )

    elif error == "account_check_pending":
        service_cooldowns[service_id] = time.time() + wait
        log(f"⏳ account_check_pending؛ انتظار {wait}s")

    elif error == "account_check_failed":
        service_cooldowns[service_id] = time.time() + max(300, wait)
        log(f"❌ account_check_failed للخدمة {service_id}; راجع /accounts")

    elif error == "account_not_linked":
        service_cooldowns[service_id] = time.time() + max(300, wait)
        log(f"❌ account_not_linked للخدمة {service_id}; راجع ربط الحسابات")

    elif error == "confirm_unavailable":
        service_cooldowns[service_id] = time.time() + max(300, wait)
        log(f"⏳ confirm_unavailable للخدمة {service_id}; انتظار {max(300, wait)}s")

    elif error == "service_id_invalid":
        log(f"⚠️ service_id_invalid ({service_id}); سيتم تحديث الخدمات")
        return "refresh_services"

    elif error == "platform_not_allowed":
        service_cooldowns[service_id] = time.time() + 3600
        log("❌ المفتاح غير مسموح له بهذه المنصة؛ راجع دعم PR.SOCIAL")

    elif error in ("service_unavailable", "server_error", "busy", "network_error", "request_error"):
        service_cooldowns[service_id] = time.time() + max(30, wait)
        log(f"⚠️ {error}؛ انتظار {max(30, wait)}s")

    else:
        service_cooldowns[service_id] = time.time() + max(60, wait)
        log(f"⚠️ خطأ API غير معالج للخدمة {service_id}: {batch}")

    return "continue"


def process_orders(service, orders):
    action = service["action"]
    delay = service["delay"]

    for item in orders:
        try:
            order_id = int(item["order_id"])
            url = str(item["url"])
            username = str(item["account"]).strip().lower()
        except (KeyError, TypeError, ValueError):
            log(f"⚠️ عنصر order غير مكتمل: {item}")
            continue

        if not username or not url:
            log(f"⚠️ بيانات مهمة غير مكتملة: order_id={order_id}; لن نرسل release بهوية فارغة")
            if username:
                release_order(order_id, username)
            continue

        if username not in ig_clients:
            log(f"⚠️ المهمة {order_id} وصلت لحساب غير مسجل محليًا؛ تحريرها")
            release_order(order_id, username)
            continue

        if account_pause.get(username, 0) > time.time():
            log(f"⏸️ [{username}] الحساب في فترة انتظار؛ تحرير المهمة {order_id}")
            release_order(order_id, username)
            continue

        success, reason = execute_ig_task(username, action, url)
        if success:
            # Persist the report before attempting the network call. /report is idempotent.
            queue_report(order_id, username)
            process_pending_reports(force=False)
        else:
            increment_stat("tasks_failed")
            decision = classify_failure(reason)

            if decision == "cancel":
                release_order(order_id, username, "/cancel")
            elif decision == "account_limit":
                match = re.search(r"retry_after[=: ]+(\d+)", reason or "", re.IGNORECASE)
                wait = int(match.group(1)) if match else 300
                account_pause[username] = time.time() + wait
                release_order(order_id, username, "/ignore")
                log(f"⏸️ [{username}] توقف محلي لمدة {wait}s بسبب حد الحساب")
            elif decision == "drop":
                # Release the assignment before dropping the unusable local session.
                release_order(order_id, username, "/ignore")
                ig_clients.pop(username, None)
                with stats_lock:
                    WORKER_STATS["logged_in_accounts"] = [
                        name for name in WORKER_STATS["logged_in_accounts"] if name != username
                    ]
                log(f"🚫 تم تعطيل الجلسة المحلية للحساب [{username}]؛ يلزم فحص تسجيل الدخول")
                break
            else:
                release_order(order_id, username, "/ignore")

        # Conservative pacing: never shorten the service's documented delay.
        time.sleep(delay)


def worker_loop():
    if not API_TOKEN:
        update_stat("status", "missing_api_token")
        log("🛑 لم يتم ضبط PR_API_TOKEN")
        return

    update_stat("status", "loading_sessions")
    update_stat("started_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    load_pending_reports()
    init_all_accounts()

    if not ig_clients:
        update_stat("status", "stopped_no_accounts")
        log("🛑 لا توجد جلسات صالحة؛ العامل لن يبدأ تنفيذ المهام")
        return

    services = []
    last_services_refresh = 0.0
    last_confirm_refresh = 0.0
    update_stat("status", "running")
    log("🚀 Worker started")

    while True:
        try:
            now = time.time()

            if now - last_services_refresh >= SERVICE_REFRESH_SECONDS or not services:
                refreshed = fetch_services()
                if refreshed is not None:
                    services = refreshed
                last_services_refresh = now

            like_available = any(
                service.get("action") == "like" and int(service.get("available", 0)) > 0
                for service in services
            )

            if now - last_confirm_refresh >= CONFIRM_REFRESH_SECONDS:
                handle_unconfirmed_accounts(like_service_available=like_available)
                last_confirm_refresh = now

            # Reports have priority because each taken assignment expires after 600 seconds.
            process_pending_reports(force=False)

            if not services:
                time.sleep(20)
                continue

            refresh_needed = False
            any_service_attempted = False

            for service in services:
                service_id = service["service_id"]
                if int(service.get("available", 0)) <= 0:
                    continue
                if service_cooldowns.get(service_id, 0) > time.time():
                    continue

                count_by_ttl = max(1, int((600 - 120) / max(service["delay"], 15)))
                count = min(len(ig_clients), MAX_BATCH_ORDERS, count_by_ttl, 200)
                if count <= 0:
                    continue

                status, batch = pr_post(
                    "/getOrders",
                    {"service_id": service_id, "count": count},
                )
                any_service_attempted = True

                if status != 200 or not isinstance(batch, dict) or batch.get("error"):
                    batch_data = batch if isinstance(batch, dict) else {}
                    # Keep the /services availability snapshot intact. An empty getOrders
                    # response is temporary and must be retried after retry_after; setting
                    # service["available"] = 0 here would suppress this service until the
                    # next 300-second /services refresh.
                    result = handle_getorders_error(service, batch_data)
                    if result == "refresh_services":
                        refresh_needed = True
                        break
                    continue

                process_skipped_accounts(batch)

                not_confirmed = int(batch.get("not_confirmed", 0) or 0)
                checking = int(batch.get("checking", 0) or 0)
                if not_confirmed:
                    log(f"ℹ️ {not_confirmed} حساب غير مؤكد؛ خدمة Like لها الأولوية")
                if checking:
                    log(f"ℹ️ {checking} حساب قيد فحص التأكيد")

                orders = batch.get("orders", [])
                if not isinstance(orders, list):
                    log(f"⚠️ صيغة orders غير صحيحة في الخدمة {service_id}")
                    continue

                if orders:
                    log(
                        f"📥 getOrders service={service_id}: "
                        f"issued={batch.get('issued', len(orders))}, orders={len(orders)}"
                    )
                    process_orders(service, orders)
                else:
                    # Some API responses may be HTTP 200 without an explicit error
                    # while still containing no orders. Treat that as a temporary
                    # empty result and respect retry_after when supplied.
                    wait = retry_seconds(batch, default=60)
                    service_cooldowns[service_id] = time.time() + wait
                    log(
                        f"ℹ️ getOrders بدون مهام للخدمة {service_id}; "
                        f"issued={batch.get('issued', 0)}, "
                        f"not_confirmed={not_confirmed}, checking={checking}, "
                        f"keys={','.join(sorted(batch.keys()))}; انتظار {wait}s"
                    )

            if refresh_needed:
                services = []
                last_services_refresh = 0
            elif not any_service_attempted:
                time.sleep(5)
            else:
                time.sleep(2)

        except Exception as exc:
            log(f"❌ خطأ في worker_loop: {type(exc).__name__}: {str(exc)[:250]}")
            time.sleep(15)


# ============================================================
# Flask web process
# ============================================================
app = Flask(__name__)


def start_worker_once():
    global worker_started
    with worker_start_lock:
        if worker_started:
            return
        worker_started = True
        thread = threading.Thread(target=worker_loop, name="prsocial-worker", daemon=True)
        thread.start()


@app.before_request
def ensure_worker_started():
    # Works with Gunicorn as well as `python app.py`.
    start_worker_once()


@app.route("/")
def index():
    return jsonify(status_snapshot())


@app.route("/health")
def health():
    data = status_snapshot()
    return jsonify({
        "ok": True,
        "worker_status": data.get("status"),
        "logged_in_accounts": len(data.get("logged_in_accounts", [])),
        "reports_pending": data.get("reports_pending", 0),
    })


if __name__ == "__main__":
    # Use Gunicorn in Render for production; this is for local testing only.
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000")),
        debug=False,
        use_reloader=False,
        threaded=True,
    )
