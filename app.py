import json
import os
import threading
import time
from urllib.parse import urlparse

from flask import Flask, jsonify
from instagrapi import Client
from instagrapi.exceptions import ClientError, LoginRequired, PleaseWaitFewMinutes
import requests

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


ig_clients = {}


def login_with_session(acc):
  username = acc["username"].strip().lower()
  sessionid = acc.get("sessionid", "").strip()
  proxy = acc.get("proxy", "").strip()

  cl = Client()
  cl.delay_range = [2, 5]
  if proxy:
    cl.set_proxy(proxy)

  session_file = os.path.join(SESSIONS_DIR, f"{username}.json")

  try:
    if os.path.exists(session_file):
      cl.load_settings(session_file)
      try:
        cl.account_info()
        cl.dump_settings(session_file)
        log(f"✅ تم تحميل وتفعيل الجلسة بنجاح: {username}")
      except Exception as info_err:
        log(
            f"⚠️ تم تحميل الجلسة لـ [{username}] لكن فحص account_info أعطى:"
            f" {info_err}"
        )

    elif sessionid:
      cl.login_by_sessionid(sessionid)
      cl.dump_settings(session_file)
      log(f"✅ تم الدخول عبر sessionid وحفظ الجلسة: {username}")

    else:
      raise Exception("لا يوجد ملف جلسة ولا sessionid لهذا الحساب")

    ig_clients[username] = cl
    if username not in WORKER_STATS["logged_in_accounts"]:
      WORKER_STATS["logged_in_accounts"].append(username)
    WORKER_STATS["failed_logins"].pop(username, None)
    return True

  except LoginRequired:
    err = "الكوكيز أو الجلسة منتهية الصلاحية (LoginRequired) - جدد الكوكيز"
    log(f"❌ [{username}] {err}")
    WORKER_STATS["failed_logins"][username] = err
  except Exception as e:
    err = str(e)
    log(f"❌ فشل تفعيل جلسة [{username}]: {err}")
    WORKER_STATS["failed_logins"][username] = err

  return False


def init_all_accounts():
  active_usernames = []
  for acc in ACCOUNTS_CONFIG:
    if acc.get("username"):
      if login_with_session(acc):
        active_usernames.append(acc["username"].strip().lower())
      time.sleep(3)

  if active_usernames:
    _, res = pr_post(
        "/accounts/add",
        {"platform": "instagram", "usernames": active_usernames},
    )
    log(f"نتيجة ربط الحسابات في PR.SOCIAL: {res}")


def extract_username_from_url(url):
  path = urlparse(url).path.strip("/")
  parts = [p for p in path.split("/") if p]
  return parts[0] if parts else None


def execute_ig_task(username, action, url):
  cl = ig_clients.get(username)
  if not cl:
    return False, "not_logged_in"

  session_file = os.path.join(SESSIONS_DIR, f"{username}.json")

  try:
    if action == "like":
      media_pk = cl.media_pk_from_url(url)
      media_id = cl.media_id(media_pk)
      cl.media_like(media_id)
      cl.dump_settings(session_file)
      log(f"❤️ [{username}] لايك على: {url}")
      return True, "ok"

    elif action == "follow":
      target_user = extract_username_from_url(url)
      if not target_user:
        return False, "bad_url"
      user_id = cl.user_id_from_username(target_user)
      cl.user_follow(user_id)
      cl.dump_settings(session_file)
      log(f"➕ [{username}] متابعة لـ: {target_user}")
      return True, "ok"

    return False, "unsupported_action"

  except LoginRequired:
    log(f"⚠️ انتهت صلاحية كوكيز [{username}]!")
    WORKER_STATS["failed_logins"][username] = "انتهت الجلسة - تحتاج تحديث الكوكيز"
    ig_clients.pop(username, None)
    return False, "login_required"

  except PleaseWaitFewMinutes:
    log(f"⏳ إنستغرام طلب الانتظار لحساب [{username}]")
    return False, "ig_rate_limit"

  except ClientError as e:
    err_str = str(e).lower()
    if "not found" in err_str or "private" in err_str or "404" in err_str:
      return False, "broken_link"
    return False, "client_error"

  except Exception as e:
    log(f"❌ خطأ تنفيذ [{username}]: {e}")
    return False, "unknown_error"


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
    log("🛑 لا توجد جلسات نشطة. تأكد من ملف الجلسة أو IG_ACCOUNTS.")
    return

  WORKER_STATS["status"] = "running"
  last_confirm_check = 0

  while True:
    try:
      if not ig_clients:
        WORKER_STATS["status"] = "all_sessions_expired"
        log("🛑 انتهت صلاحية جميع الجلسات.")
        time.sleep(120)
        continue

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
        delay = max(srv.get("delay", 15), 15)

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
            if reason == "broken_link":
              pr_get(
                  "/cancel", {"order_id": order_id, "account_identity": account}
              )
            else:
              pr_get(
                  "/ignore", {"order_id": order_id, "account_identity": account}
              )

          time.sleep(delay)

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
  ig_srvs = [
      s for s in data.get("services", []) if s.get("platform") == "instagram"
  ]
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
