"""SQLite storage for UplinkLog.

One connection per thread; every write goes through a single lock so the
probe loop, the speed test and the web server never fight over the file.
"""
import json
import os
import sqlite3
import threading
import time

DATA_DIR = os.environ.get("UPLINKLOG_DATA", "/data")
DB_PATH = os.path.join(DATA_DIR, "uplinklog.db")

_local = threading.local()
write_lock = threading.RLock()

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    # One row per check round (kept 8 days, for the 24-hour views).
    """CREATE TABLE IF NOT EXISTS rounds (
        ts INTEGER NOT NULL,
        ok INTEGER NOT NULL,
        inet_ok INTEGER NOT NULL,
        dns_ok INTEGER,
        router_ok INTEGER,
        isp_ok INTEGER,
        latency REAL,
        sent INTEGER NOT NULL DEFAULT 0,
        lost INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS rounds_ts ON rounds (ts)",
    # Hourly totals (kept as long as the retention setting says).
    """CREATE TABLE IF NOT EXISTS hourly (
        hour INTEGER PRIMARY KEY,
        rounds INTEGER NOT NULL DEFAULT 0,
        ok INTEGER NOT NULL DEFAULT 0,
        secs INTEGER NOT NULL DEFAULT 0,
        lat_sum REAL NOT NULL DEFAULT 0,
        lat_n INTEGER NOT NULL DEFAULT 0,
        sent INTEGER NOT NULL DEFAULT 0,
        lost INTEGER NOT NULL DEFAULT 0,
        blips INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS outages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started INTEGER NOT NULL,
        ended INTEGER,
        cause TEXT NOT NULL DEFAULT 'internet',
        gap INTEGER NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS outages_started ON outages (started)",
    """CREATE TABLE IF NOT EXISTS speedtests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        server TEXT NOT NULL DEFAULT '',
        down_mbps REAL,
        up_mbps REAL,
        ping_ms REAL,
        bytes_down INTEGER NOT NULL DEFAULT 0,
        bytes_up INTEGER NOT NULL DEFAULT 0,
        trigger TEXT NOT NULL DEFAULT 'schedule',
        error TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS speedtests_ts ON speedtests (ts)",
    """CREATE TABLE IF NOT EXISTS ip_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        ip TEXT NOT NULL,
        prev TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS channels (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        name TEXT NOT NULL,
        config TEXT NOT NULL DEFAULT '{}',
        enabled INTEGER NOT NULL DEFAULT 1,
        on_down INTEGER NOT NULL DEFAULT 1,
        on_up INTEGER NOT NULL DEFAULT 1,
        on_speed INTEGER NOT NULL DEFAULT 1,
        on_ip INTEGER NOT NULL DEFAULT 1,
        on_report INTEGER NOT NULL DEFAULT 1,
        created INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        created INTEGER NOT NULL,
        expires INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        kind TEXT NOT NULL,
        text TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS events_ts ON events (ts)",
]

DEFAULT_TARGETS = "\n".join([
    "223.5.5.5 AliDNS",
    "119.29.29.29 DNSPod",
    "1.1.1.1 Cloudflare",
    "8.8.8.8 Google",
    "http://connect.rom.miui.com/generate_204",
    "http://cp.cloudflare.com/generate_204",
])

DEFAULT_SETTINGS = {
    "interval": "30",
    "timeout": "3",
    "failures": "2",
    "targets": DEFAULT_TARGETS,
    "dns_names": "www.baidu.com www.cloudflare.com",
    "router": "auto",
    "speed_hours": "4,21",
    "speed_server": "auto",
    "speed_custom_url": "",
    "speed_seconds": "8",
    "speed_max_mb": "300",
    "speed_upload": "1",
    "contract_down": "0",
    "contract_up": "0",
    "speed_alert_pct": "0",
    "public_ip_minutes": "10",
    "hide_ip": "0",
    "daily_report": "0",
    "monthly_report": "1",
    "report_hour": "9",
    "retention_days": "400",
    "timezone": "",
    "language": "",
}


def conn():
    c = getattr(_local, "conn", None)
    if c is None:
        c = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        _local.conn = c
    return c


def init():
    os.makedirs(DATA_DIR, exist_ok=True)
    old = os.umask(0o077)
    try:
        c = conn()
        with write_lock:
            for stmt in SCHEMA:
                c.execute(stmt)
            for k, v in DEFAULT_SETTINGS.items():
                c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
            c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('schema', '1')")
    finally:
        os.umask(old)


def q(sql, args=()):
    return [dict(r) for r in conn().execute(sql, args).fetchall()]


def q1(sql, args=()):
    r = conn().execute(sql, args).fetchone()
    return dict(r) if r else None


def run(sql, args=()):
    with write_lock:
        cur = conn().execute(sql, args)
        return cur.lastrowid


def many(statements):
    """Run several (sql, args) pairs in one transaction."""
    with write_lock:
        c = conn()
        c.execute("BEGIN")
        try:
            for sql, args in statements:
                c.execute(sql, args)
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise


def get_setting(key, default=None):
    r = q1("SELECT value FROM settings WHERE key = ?", (key,))
    if r is None:
        return DEFAULT_SETTINGS.get(key, default)
    return r["value"]


def get_int(key, default=0):
    try:
        return int(float(get_setting(key, str(default))))
    except (TypeError, ValueError):
        return default


def get_float(key, default=0.0):
    try:
        return float(get_setting(key, str(default)))
    except (TypeError, ValueError):
        return default


def set_setting(key, value):
    run("INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))


def all_settings():
    out = dict(DEFAULT_SETTINGS)
    for r in q("SELECT key, value FROM settings"):
        out[r["key"]] = r["value"]
    return out


def add_event(kind, text):
    run("INSERT INTO events (ts, kind, text) VALUES (?, ?, ?)", (int(time.time()), kind, text))


def channel_config(row):
    try:
        return json.loads(row["config"] or "{}")
    except ValueError:
        return {}
