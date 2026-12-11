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
from instagrapi.exceptions import (
    LoginRequired, ClientError, MediaError, UserError, 
    ChallengeRequired, TwoFactorRequired
)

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
    ...


def pr_post(path, payload=None):
    ...


class IgInstaSession:
    """Session wrapper using instagrapi (avoids useragent/TLS fingerprint issues)."""
    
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
            except Exception:
                pass
        
        # Load persisted settings if any
        if os.path.exists(self.settings_file):
            try:
                self.cl.load_settings(self.settings_file)
            except Exception as e:
                log(f"⚠️ فشل تحميل إعدادات [{self.username}]: {e}")
    
    def _persist(self):
        try:
            self.cl.dump_settings(self.settings_file)
        except Exception as e:
            log(f"⚠️ فشل حفظ إعدادات [{self.username}]: {e}")
    
    def validate(self):
        # 1) Try sessionid
        if self.sessionid:
            try:
                self.cl.login_by_sessionid(self.sessionid)
                info = self.cl.account_info()
                self._persist()
                return True, f"ok_sessionid (@{info.username})"
            except Exception as e:
                err = f"sessionid_failed: {type(e).__name__}: {str(e)[:200]}"
                log(f"⚠️ [{self.username}] {err}")
        
        # 2) Try password
        if self.password:
            try:
                self.cl.login(self.username, self.password)
                self._persist()
                return True, f"ok_password (@{self.cl.username})"
            except Exception as e:
                return False, f"password_failed: {type(e).__name__}: {str(e)[:200]}"
        
        return False, "no_valid_credentials"
    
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
        try:
            return str(self.cl.media_pk_from_url(url)), None
        except Exception as e:
            return None, f"media_pk_failed: {type(e).__name__}: {str(e)[:150]}"
    
    def get_user_id_from_username(self, target):
        try:
            return str(self.cl.user_id_from_username(target)), None
        except Exception as e:
            return None, f"user_lookup_failed: {type(e).__name__}: {str(e)[:150]}"
    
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
