import json
import os
import random
import re
import threading
import time
from urllib.parse import urlparse

from flask import Flask, jsonify
import requests

API_TOKEN = os.getenv("PR_API_TOKEN", "").strip()
BASE_URL = "https://api.pr.social/api/v1"
IG_WEB_APP_ID = "936619743392459"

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


class IgWebSession:

  def __init__(self, username, session_data, proxy=""):
    self.username = username.strip().lower()
    self.proxy = (proxy or "").strip()
    self.session = requests.Session()
    if self.proxy:
      self.session.proxies = {"http": self.proxy, "https": self.proxy}

    cookies = (
        session_data.get("cookies", {}) if isinstance(session_data, dict) else {}
    )
    self.sessionid = (cookies.get("sessionid") or "").strip()
    self.csrftoken = (cookies.get("csrftoken") or "").strip()
    self.ds_user_id = (cookies.get("ds_user_id") or "").strip()

    if not self.ds_user_id and ":" in self.sessionid:
      prefix = self.sessionid.split(":", 1)[0]
      if prefix.isdigit():
        self.ds_user_id = prefix

    for k, v in cookies.items():
      if v:
        self.session.cookies.set(str(k), str(v), domain=".instagram.com")

    self.session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
        "X-IG-App-ID": IG_WEB_APP_ID,
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://www.instagram.com/",
        "Origin": "https://www.instagram.com",
    })
    self._sync_csrf()

  def _sync_csrf(self):
    cookie_csrf = self.session.cookies.get(
        "csrftoken", domain=".instagram.com"
    )
    if cookie_csrf:
      self.csrftoken = cookie_csrf
    if self.csrftoken:
      self.session.headers["X-CSRFToken"] = self.csrftoken

  def _request(self, method, url, **kwargs):
    self._sync_csrf()
    resp = self.session.request(method, url, timeout=25, **kwargs)
    self._sync_csrf()
    return resp

  def validate(self):
    if not self.sessionid:
      return False, "missing_sessionid"
    r = self._request(
        "GET", "https://www.instagram.com/api/v1/accounts/current_user/?edit=true"
    )
    if r.status_code == 200:
      try:
        data = r.json()
        user = data.get("user") or {}
        if user.get("username"):
          return True, f"ok (@{user.get('username')})"
      except Exception:
        pass
    return False, f"http_{r.status_code}: {r.text[:160]}"

  @staticmethod
  def extract_shortcode(url):
    m = re.search(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url or "")
    return m.group(1) if m else None

  @staticmethod
  def extract_target_username(url):
    path = urlparse(url or "").path.strip("/")
    parts = [p for p in path.split("/") if p]
    if not parts:
      return None
    if parts[0] in ("p", "reel", "tv", "reels", "stories", "explore"):
      return None
    return parts[0].lstrip("@")

  def get_media_id_from_url(self, url):
    shortcode = self.extract_shortcode(url)
    if not shortcode:
      return None, "invalid_media_url"

    # محاولة عبر graphql أو صفحة المنشور لاستخراج media_id
    r = self._request("GET", f"https://www.instagram.com/p/{shortcode}/")
    if r.status_code == 200:
      m = re.search(r'"media_id"\s*:\s*"(\d+)"', r.text)
      if m:
        return m.group(1), None
      m2 = re.search(r'"id"\s*:\s*"(\d+)"', r.text)
      if m2:
        return m2.group(1), None

    return None, f"media_id_not_found (http_{r.status_code})"

  def get_user_id_from_username(self, target_username):
    r = self._request(
        "GET",
        "https://www.instagram.com/api/v1/users/web_profile_info/",
        params={"username": target_username},
    )
    if r.status_code == 200:
      try:
        data = r.json()
        user = (data.get("data") or {}).get("user") or {}
        if user.get("id"):
          return str(user["id"]), None
      except Exception as e:
        return None, f"parse_error: {e}"
    return None, f"user_lookup_failed (http_{r.status_code}: {r.text[:140]})"

  def like_url(self, url):
    media_id, err = self.get_media_id_from_url(url)
    if not media_id:
      return False, err

    r = self._request(
        "POST",
        f"https://www.instagram.com/api/v1/web/likes/{media_id}/like/",
    )
    if r.status_code == 200:
      try:
        j = r.json()
        if j.get("status") == "ok":
          return True, "ok"
      except Exception:
        pass
    return False, f"like_failed (http_{r.status_code}: {r.text[:160]})"

  def follow_url(self, url):
    target_user = self.extract_target_username(url)
    if not target_user:
      return False, "invalid_profile_url"

    user_id, err = self.get_user_id_from_username(target_user)
    if not user_id:
      return False, err

    r = self._request(
        "POST",
        f"https://www.instagram.com/api/v1/friendships/create/{user_id}/",
    )
    if r.status_code == 200:
      try:
        j = r.json()
        if j.get("status") == "ok":
          return True, "ok"
      except Exception:
        pass
    return False, f"follow_failed (http_{r.status_code}: {r.text[:160]})"


ig_clients = {}


def load_account_session(acc):
  username = acc["username"].strip().lower()
  proxy = (acc.get("proxy") or "").strip()
  inline_sessionid = (acc.get("sessionid") or "").strip()
  session_file = os.path.join(SESSIONS_DIR, f"{username}.json")

  session_data = {}
  if os.path.exists(session_file):
    with open(session_file, "r", encoding="utf-8") as f:
      session_data = json.load(f)

  if inline_sessionid:
    session_data.setdefault("cookies", {})["sessionid"] = inline_sessionid

  client = IgWebSession(username, session_data, proxy=proxy)
  ok, info = client.validate()
  if ok:
    log(f"✅ جلسة ويب صالحة لـ [{username}]: {info}")
  else:
    log(
        f"⚠️ جلسة [{username}] لم تمرر فحص current_user ({info}) - سيتم إبقاءها"
        " للاختبار"
    )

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
              pr_get(
                  "/cancel", {"order_id": order_id, "account_identity": account}
              )
            else:
              pr_get(
                  "/ignore", {"order_id": order_id, "account_identity": account}
              )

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
