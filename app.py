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
