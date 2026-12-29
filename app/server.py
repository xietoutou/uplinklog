"""UplinkLog web server: JSON API, static files and the login."""
import csv
import hashlib
import hmac
import io
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import signal
import string
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import db
import engine as engine_mod
import notify
import probe
import report
import speed

VERSION = "1.0.0"
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
LOGIN_DIR = os.environ.get("UPLINKLOG_LOGIN", "/login")
PASSWORD_FILE = os.path.join(LOGIN_DIR, "admin-password.txt")
RESET_MARKER = os.path.join(LOGIN_DIR, "reset-password")
PORT = int(os.environ.get("UPLINKLOG_PORT", "8080"))
COOKIE = "uplinklog_session"
SESSION_DAYS = 30
MAX_BODY = 1024 * 1024

engine = engine_mod.Engine()
_fail_lock = threading.Lock()
_failures = {}

MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9\-]{0,62})(?:\.[A-Za-z0-9\-]{1,63})*\.?$")


# ---------------------------------------------------------------- passwords

def hash_password(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$%s$%s" % (salt.hex(), dk.hex())


def verify_password(pw, stored):
    try:
        _, salt, dk = stored.split("$")
        test = hashlib.scrypt(pw.encode("utf-8"), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(test.hex(), dk)
    except (ValueError, TypeError):
        return False


def new_password(n=20):
    alphabet = string.ascii_letters + string.digits
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(n))
        if any(c.islower() for c in pw) and any(c.isupper() for c in pw) and any(c.isdigit() for c in pw):
            return pw


def write_password_file(text):
    os.makedirs(LOGIN_DIR, exist_ok=True)
    tmp = PASSWORD_FILE + ".tmp"
    old = os.umask(0o022)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, PASSWORD_FILE)
    finally:
        os.umask(old)


RESET_HELP = ("Forgot it? Create an empty file named reset-password in this folder\n"
              "and restart UplinkLog: a new password is written here.\n")


def setup_password():
    reset = os.path.exists(RESET_MARKER)
    if db.get_setting("admin_hash", "") and not reset:
        return
    pw = new_password()
    db.set_setting("admin_hash", hash_password(pw))
    db.run("DELETE FROM sessions")
    write_password_file("UplinkLog administrator\nUsername: admin\nPassword: %s\n\n"
                        "Change it in UplinkLog under Settings > Password.\n%s" % (pw, RESET_HELP))
    if reset:
        try:
            os.remove(RESET_MARKER)
        except OSError:
            pass
        print("UplinkLog: administrator password reset, new password written to the login folder", flush=True)
    else:
        print("UplinkLog: administrator password written to the login folder", flush=True)


# ---------------------------------------------------------------- validation

class Bad(Exception):
    pass


def _int(v, lo, hi, name):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise Bad("%s must be a number" % name)
    if not lo <= n <= hi:
        raise Bad("%s must be between %d and %d" % (name, lo, hi))
    return n


def rule_int(lo, hi):
    return lambda v: v if re.match(r"^\d+$", v) and lo <= int(v) <= hi else None


def rule_num(lo, hi):
    def f(v):
        try:
            n = float(v)
        except ValueError:
            return None
        return ("%g" % n) if lo <= n <= hi else None
    return f


def rule_router(v):
    if v in ("auto", "off"):
        return v
    try:
        ipaddress.IPv4Address(v)
        return v
    except ValueError:
        return None


def rule_hours(v):
    parts = [p for p in v.replace(" ", "").split(",") if p]
    if len(parts) > 12 or not all(p.isdigit() and 0 <= int(p) <= 23 for p in parts):
        return None
    return ",".join(str(int(p)) for p in sorted(set(parts), key=int))


def rule_targets(v):
    if len(v) > 4000:
        return None
    targets, errors = probe.parse_targets(v)
    if errors:
        raise Bad("targets: line %s is not an IP address, host:port or http(s):// address" % errors[0])
    if not targets:
        raise Bad("targets: add at least one")
    if len(targets) > 12:
        raise Bad("targets: at most 12")
    return v.strip()


def rule_dns(v):
    names = [n for n in v.replace(",", " ").split() if n]
    if len(names) > 4 or not all(HOSTNAME_RE.match(n) and len(n) <= 253 for n in names):
        return None
    return " ".join(names)


def rule_url(v):
    if not v:
        return ""
    u = urlparse(v)
    return v if u.scheme in ("http", "https") and u.hostname and len(v) <= 500 else None


def rule_timezone(v):
    if not v:
        return ""
    if not re.match(r"^[A-Za-z0-9_+\-/]{1,60}$", v):
        return None
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(v)
        return v
    except Exception:
        return None


SETTING_RULES = {
    "interval": rule_int(10, 600),
    "timeout": rule_int(1, 10),
    "failures": rule_int(1, 20),
    "targets": rule_targets,
    "dns_names": rule_dns,
    "router": rule_router,
    "speed_hours": rule_hours,
    "speed_server": lambda v: v if v in ("auto", "custom") or v in speed.SERVERS else None,
    "speed_custom_url": rule_url,
    "speed_seconds": rule_int(3, 30),
    "speed_max_mb": rule_int(10, 5000),
    "speed_upload": lambda v: v if v in ("0", "1") else None,
    "contract_down": rule_num(0, 100000),
    "contract_up": rule_num(0, 100000),
    "speed_alert_pct": rule_int(0, 100),
    "public_ip_minutes": rule_int(0, 1440),
    "hide_ip": lambda v: v if v in ("0", "1") else None,
    "daily_report": lambda v: v if v in ("0", "1") else None,
    "monthly_report": lambda v: v if v in ("0", "1") else None,
    "report_hour": rule_int(0, 23),
    "retention_days": rule_int(30, 1000),
    "timezone": rule_timezone,
    "language": lambda v: v if v in ("", "en", "zh-CN", "zh-TW") else None,
}

FLAGS = ("on_down", "on_up", "on_speed", "on_ip", "on_report")


def hide_ip():
    return db.get_setting("hide_ip", "0") == "1"


def mask_ip(ip, force=False):
    """With "hide addresses" on, keep only the last number (enough to notice a change)."""
    if not ip or not (force or hide_ip()):
        return ip
    p = ip.split(".")
    return "x.x.x.%s" % p[3] if len(p) == 4 else "hidden"



def parse_month(qs):
    m = MONTH_RE.match((qs.get("month") or [""])[0])
    if not m:
        d = report.local(time.time())
        return d.year, d.month
    y, mo = int(m.group(1)), int(m.group(2))
    if not 1 <= mo <= 12 or not 2000 <= y <= 2100:
        raise Bad("month must look like 2026-12")
    return y, mo


# ---------------------------------------------------------------- handler

class Handler(BaseHTTPRequestHandler):
    server_version = "UplinkLog"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def send_body(self, body, ctype, status=200, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.common_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, data, status=200, headers=None):
        self.send_body(json.dumps(data, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8", status, headers)

    def common_headers(self):
        self.send_header("X-UplinkLog", VERSION)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; style-src 'self'; "
                         "script-src 'self'; connect-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'self'")

    def error(self, status, message):
        self.send_json({"error": message}, status)

    def read_body(self):
        """Read the whole body before anything else, so a keep-alive
        connection never sees leftover bytes as the next request."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n > MAX_BODY:
            self.close_connection = True
            raise Bad("request too large")
        self.body = self.rfile.read(n) if n > 0 else b""

    def read_json(self):
        if not self.body:
            return {}
        try:
            data = json.loads(self.body.decode("utf-8"))
        except ValueError:
            raise Bad("invalid JSON")
        if not isinstance(data, dict):
            raise Bad("invalid JSON")
        return data

    def session_token(self):
        c = SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except Exception:
            return None
        return c[COOKIE].value if COOKIE in c else None

    def authed(self):
        tok = self.session_token()
        if not tok:
            return False
        row = db.q1("SELECT expires FROM sessions WHERE token_hash = ?", (hashlib.sha256(tok.encode()).hexdigest(),))
        return bool(row and row["expires"] > time.time())

    def serve_file(self, path, cache=True):
        full = os.path.realpath(os.path.join(STATIC, path))
        if not full.startswith(os.path.realpath(STATIC) + os.sep) or not os.path.isfile(full):
            return self.error(404, "not found")
        with open(full, "rb") as f:
            body = f.read()
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype == "application/javascript":
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=300" if cache else "no-cache")
        self.common_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # ---- dispatch
    def do_HEAD(self):
        self.route("GET")

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def do_DELETE(self):
        self.route("DELETE")

    def route(self, method):
        url = urlparse(self.path)
        path = url.path
        self.query = parse_qs(url.query)
        self.body = b""
        try:
            self.read_body()
            if method == "GET" and not path.startswith("/api/"):
                return self.static_route(path)
            if path == "/api/health":
                return self.send_json({"ok": True, "version": VERSION})
            if method != "GET" and self.headers.get("X-Requested-With") != "UplinkLog":
                # Browsers cannot add this header to a cross-site form post.
                return self.error(403, "missing request header")
            if path == "/api/login" and method == "POST":
                return self.login()
            if not self.authed():
                return self.error(401, "login required")
            return self.api(method, path)
        except (Bad, notify.NotifyError) as e:
            return self.error(400, str(e))
        except BrokenPipeError:
            return
        except Exception as e:
            db.add_event("error", "%s %s: %s" % (method, path, str(e)[:200]))
            return self.error(500, "internal error")

    def static_route(self, path):
        if path in ("/", "/index.html"):
            return self.serve_file("index.html", cache=False)
        if path.startswith("/static/"):
            return self.serve_file(path[len("/static/"):])
        if path == "/favicon.svg":
            return self.serve_file("icon.svg")
        return self.error(404, "not found")

    # ---- login
    def login(self):
        ip = self.client_address[0]
        now = time.time()
        with _fail_lock:
            recent = [t for t in _failures.get(ip, []) if now - t < 300]
            _failures[ip] = recent
            if len(recent) >= 8:
                return self.error(429, "too many attempts, wait a few minutes")
        d = self.read_json()
        if str(d.get("username", "")).strip() != "admin" or \
                not verify_password(str(d.get("password", "")), db.get_setting("admin_hash", "")):
            with _fail_lock:
                _failures.setdefault(ip, []).append(now)
            time.sleep(0.5)
            return self.error(401, "wrong username or password")
        with _fail_lock:
            _failures.pop(ip, None)
        tok = secrets.token_urlsafe(32)
        db.run("INSERT INTO sessions (token_hash, created, expires) VALUES (?, ?, ?)",
               (hashlib.sha256(tok.encode()).hexdigest(), int(now), int(now) + SESSION_DAYS * 86400))
        cookie = "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict" % (COOKIE, tok, SESSION_DAYS * 86400)
        return self.send_json({"ok": True}, headers={"Set-Cookie": cookie})

    def logout(self):
        tok = self.session_token()
        if tok:
            db.run("DELETE FROM sessions WHERE token_hash = ?", (hashlib.sha256(tok.encode()).hexdigest(),))
        return self.send_json({"ok": True}, headers={"Set-Cookie": "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict" % COOKIE})

    # ---- authenticated API
    def api(self, method, path):
        parts = [p for p in path.split("/") if p][1:]
        key = (method, "/".join(parts))
        simple = {
            ("POST", "logout"): self.logout,
            ("GET", "state"): self.state,
            ("GET", "history"): self.history,
            ("GET", "daily"): lambda: self.send_json({"days": report.daily(int(self.qv("days", "30")) if self.qv("days", "30").isdigit() and int(self.qv("days", "30")) <= 90 else 30)}),
            ("GET", "outages"): self.outages,
            ("GET", "speedtests"): self.speedtests,
            ("POST", "speedtest"): self.speedtest_start,
            ("GET", "report"): self.month_report,
            ("GET", "export/outages.csv"): self.csv_outages,
            ("GET", "export/speedtests.csv"): self.csv_speed,
            ("POST", "check"): self.check,
            ("POST", "path"): self.path_detect,
            ("GET", "settings"): self.settings_get,
            ("PUT", "settings"): self.settings_put,
            ("POST", "password"): self.change_password,
            ("GET", "events"): lambda: self.send_json({"events": db.q("SELECT * FROM events ORDER BY id DESC LIMIT 200")}),
            ("GET", "export"): self.export,
            ("POST", "import"): self.import_config,
        }
        if key in simple:
            return simple[key]()
        if parts and parts[0] == "channels":
            return self.channels_api(method, parts[1:])
        if len(parts) == 2 and parts[0] == "outages" and method == "PUT":
            return self.outage_note(parts[1])
        return self.error(404, "not found")

    def qv(self, k, default=""):
        return (self.query.get(k) or [default])[0]

    def state(self):
        now = int(time.time())
        s = db.all_settings()
        today = report.period(report.day_start(now), now + 1, now)
        d30 = report.period(now - 30 * 86400, now + 1, now)
        last_speed = db.q1("SELECT * FROM speedtests ORDER BY id DESC LIMIT 1")
        open_o = db.q1("SELECT * FROM outages WHERE ended IS NULL ORDER BY id DESC LIMIT 1")
        lr = engine.last_round
        path = engine.path or {}
        if lr and hide_ip():
            lr = dict(lr)
            if lr.get("isp"):
                lr["isp"] = dict(lr["isp"], ip=mask_ip(lr["isp"]["ip"]))
        p_isp = path.get("isp")
        if p_isp and hide_ip():
            p_isp = dict(p_isp, ip=mask_ip(p_isp["ip"]))
        tzname = (s.get("timezone") or "").strip() or os.environ.get("TZ", "") or "UTC"
        return self.send_json({
            "version": VERSION,
            "now": now,
            "status": engine.state,
            "since": db.get_int("status_since", 0),
            "since_kind": db.get_setting("status_since_kind", ""),
            "fail_streak": engine.fail_streak,
            "outage": open_o,
            "round": lr,
            "path": {"hops": [h if (not h or probe.is_private(h)) else mask_ip(h) for h in (path.get("hops") or [])],
                     "router": path.get("router"), "isp": p_isp,
                     "nas": path.get("nas") or probe.default_gateway(), "ts": path.get("ts"),
                     "target": path.get("target")},
            "router_setting": s.get("router", "auto"),
            "icmp": probe.icmp_available(),
            "public_ip": mask_ip(s.get("public_ip", "")),
            "public_ip_minutes": int(s.get("public_ip_minutes") or 0),
            "today": today,
            "d30": d30,
            "last_speed": last_speed,
            "speed": speed.status(),
            "contract_down": float(s.get("contract_down") or 0),
            "contract_up": float(s.get("contract_up") or 0),
            "channels": db.q1("SELECT COUNT(*) AS n FROM channels WHERE enabled = 1")["n"],
            "interval": int(s.get("interval") or 30),
            "language": s.get("language", ""),
            "timezone": tzname,
            "timezone_set": bool((s.get("timezone") or "").strip()),
        })

    def history(self):
        rng = self.qv("range", "24h")
        if rng not in ("24h", "7d", "30d"):
            rng = "24h"
        return self.send_json(report.history(rng))

    def outages(self):
        if self.qv("month"):
            y, m = parse_month(self.query)
            a, b = report.month_bounds(y, m)
            rows = db.q("SELECT * FROM outages WHERE started < ? AND (ended IS NULL OR ended >= ?) ORDER BY started DESC", (b, a))
        else:
            rows = db.q("SELECT * FROM outages ORDER BY started DESC LIMIT 200")
        now = int(time.time())
        for r in rows:
            r["duration"] = (r["ended"] or now) - r["started"]
        return self.send_json({"outages": rows, "months": report.months_available()})

    def outage_note(self, oid):
        try:
            oid = int(oid)
        except ValueError:
            return self.error(404, "not found")
        note = str(self.read_json().get("note", ""))[:300]
        if not db.q1("SELECT id FROM outages WHERE id = ?", (oid,)):
            return self.error(404, "not found")
        db.run("UPDATE outages SET note = ? WHERE id = ?", (note.strip(), oid))
        return self.send_json({"ok": True})

    def speedtests(self):
        days = self.qv("days", "90")
        days = int(days) if days.isdigit() and 1 <= int(days) <= 1000 else 90
        rows = db.q("SELECT * FROM speedtests WHERE ts >= ? ORDER BY ts", (int(time.time()) - days * 86400,))
        return self.send_json({"tests": rows, "status": speed.status(),
                               "servers": {k: v["name"] for k, v in speed.SERVERS.items()}})

    def speedtest_start(self):
        if engine.state == "offline":
            raise Bad("there is no internet connection right now")
        started = engine.start_speedtest("manual")
        return self.send_json({"started": started, "status": speed.status()}, 202 if started else 200)

    def month_report(self):
        y, m = parse_month(self.query)
        rep = report.month_report(y, m)
        rep["months"] = report.months_available()
        return self.send_json(rep)

    def send_csv(self, name, header, rows):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(header)
        for r in rows:
            w.writerow(r)
        body = ("﻿" + buf.getvalue()).encode("utf-8")
        self.send_body(body, "text/csv; charset=utf-8",
                       headers={"Content-Disposition": 'attachment; filename="%s"' % name})

    def csv_outages(self):
        y, m = parse_month(self.query)
        a, b = report.month_bounds(y, m)
        now = int(time.time())
        rows = db.q("SELECT * FROM outages WHERE started < ? AND (ended IS NULL OR ended >= ?) ORDER BY started", (b, a))
        out = [[report.fmt_time(r["started"], True), report.fmt_time(r["ended"], True) if r["ended"] else "",
                (r["ended"] or now) - r["started"], r["cause"], "yes" if r["gap"] else "", r["note"]] for r in rows]
        return self.send_csv("uplinklog-outages-%04d-%02d.csv" % (y, m),
                             ["start", "end", "seconds", "cause", "monitoring_interrupted", "note"], out)

    def csv_speed(self):
        y, m = parse_month(self.query)
        a, b = report.month_bounds(y, m)
        rows = db.q("SELECT * FROM speedtests WHERE ts >= ? AND ts < ? ORDER BY ts", (a, b))
        out = [[report.fmt_time(r["ts"], True), r["server"], r["down_mbps"], r["up_mbps"], r["ping_ms"],
                r["bytes_down"], r["bytes_up"], r["trigger"], r["error"]] for r in rows]
        return self.send_csv("uplinklog-speedtests-%04d-%02d.csv" % (y, m),
                             ["time", "server", "download_mbps", "upload_mbps", "latency_ms", "bytes_down",
                              "bytes_up", "trigger", "error"], out)

    def check(self):
        res = engine.check_now()
        return self.send_json({"busy": res is None, "round": res, "status": engine.state})

    def path_detect(self):
        if not probe.icmp_available():
            raise Bad("path detection needs ping, which this system does not allow")
        p = engine.detect_path()
        return self.send_json({"path": p})

    # ---- channels
    def channels_api(self, method, rest):
        if not rest:
            if method == "GET":
                out = []
                for r in db.q("SELECT * FROM channels ORDER BY id"):
                    r["config"] = notify.public_config(r["kind"], db.channel_config(r))
                    out.append(r)
                return self.send_json({"channels": out, "kinds": {k: [f[0] for f in v] for k, v in notify.KINDS.items()}})
            if method == "POST":
                d = self.read_json()
                kind = d.get("kind")
                if kind not in notify.KINDS:
                    raise Bad("unknown channel type")
                cfg = notify.validate(kind, d.get("config") or {})
                name = str(d.get("name") or kind).strip()[:60]
                cid = db.run("INSERT INTO channels (kind, name, config, enabled, %s, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                             % ", ".join(FLAGS), (kind, name, json.dumps(cfg), 1, *self._flags(d), int(time.time())))
                return self.send_json({"id": cid}, 201)
            return self.error(405, "method not allowed")
        try:
            cid = int(rest[0])
        except ValueError:
            return self.error(404, "not found")
        ch = db.q1("SELECT * FROM channels WHERE id = ?", (cid,))
        if not ch:
            return self.error(404, "not found")
        action = rest[1] if len(rest) > 1 else ""
        if not action and method == "PUT":
            d = self.read_json()
            new = notify.merge_secrets(ch["kind"], dict(d.get("config") or {}), db.channel_config(ch))
            cfg = notify.validate(ch["kind"], new)
            name = str(d.get("name") or ch["name"]).strip()[:60]
            db.run("UPDATE channels SET name = ?, config = ?, enabled = ?, %s WHERE id = ?" % ", ".join("%s = ?" % f for f in FLAGS),
                   (name, json.dumps(cfg), 1 if d.get("enabled", True) else 0, *self._flags(d), cid))
            return self.send_json({"ok": True})
        if not action and method == "DELETE":
            db.run("DELETE FROM channels WHERE id = ?", (cid,))
            return self.send_json({"ok": True})
        if action == "test" and method == "POST":
            try:
                engine_mod.test_channel(ch)
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)[:300]})
            return self.send_json({"ok": True})
        return self.error(404, "not found")

    @staticmethod
    def _flags(d):
        return tuple(1 if d.get(k, True) else 0 for k in FLAGS)

    # ---- settings
    def settings_get(self):
        s = db.all_settings()
        out = {k: s.get(k, "") for k in SETTING_RULES}
        out["env_timezone"] = os.environ.get("TZ", "")
        out["default_targets"] = db.DEFAULT_TARGETS
        out["servers"] = {k: v["name"] for k, v in speed.SERVERS.items()}
        out["icmp"] = probe.icmp_available()
        out["resolvers"] = probe.resolvers()
        return self.send_json(out)

    def settings_put(self):
        d = self.read_json()
        changes = {}
        for k, v in d.items():
            if k not in SETTING_RULES:
                continue
            ok = SETTING_RULES[k](str(v).strip())
            if ok is None:
                raise Bad("invalid value for %s" % k)
            changes[k] = ok
        old_targets = db.get_setting("targets")
        for k, v in changes.items():
            db.set_setting(k, v)
        if "targets" in changes and changes["targets"] != old_targets:
            engine.last_path = 0  # trace again towards the new first target
        engine.wake.set()
        return self.send_json({"ok": True})

    def change_password(self):
        d = self.read_json()
        if not verify_password(str(d.get("current", "")), db.get_setting("admin_hash", "")):
            time.sleep(0.5)
            raise Bad("the current password is wrong")
        new = str(d.get("new", ""))
        if len(new) < 10 or len(new) > 128:
            raise Bad("the new password needs 10 to 128 characters")
        db.set_setting("admin_hash", hash_password(new))
        keep = self.session_token()
        db.run("DELETE FROM sessions WHERE token_hash != ?", (hashlib.sha256(keep.encode()).hexdigest() if keep else "",))
        write_password_file("UplinkLog administrator\nUsername: admin\n\n"
                            "The password was changed in the web interface on %s.\n%s" % (report.fmt_time(time.time()), RESET_HELP))
        return self.send_json({"ok": True})

    # ---- backup of the configuration (not the history)
    def export(self):
        chans = [{"kind": c["kind"], "name": c["name"], "config": db.channel_config(c), "enabled": c["enabled"],
                  **{f: c[f] for f in FLAGS}} for c in db.q("SELECT * FROM channels ORDER BY id")]
        s = db.all_settings()
        data = {"uplinklog": VERSION, "exported": int(time.time()), "channels": chans,
                "settings": {k: s.get(k, "") for k in SETTING_RULES}}
        self.send_body(json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"), "application/json; charset=utf-8",
                       headers={"Content-Disposition": 'attachment; filename="uplinklog-settings.json"'})

    def import_config(self):
        d = self.read_json()
        if "uplinklog" not in d:
            raise Bad("this is not an UplinkLog settings file")
        added = 0
        for raw in (d.get("channels") or [])[:50]:
            kind = raw.get("kind")
            if kind not in notify.KINDS:
                continue
            try:
                cfg = notify.validate(kind, raw.get("config") or {})
            except notify.NotifyError:
                continue
            db.run("INSERT INTO channels (kind, name, config, enabled, %s, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                   % ", ".join(FLAGS), (kind, str(raw.get("name") or kind)[:60], json.dumps(cfg),
                                        1 if raw.get("enabled", 1) else 0, *self._flags(raw), int(time.time())))
            added += 1
        applied = 0
        for k, v in (d.get("settings") or {}).items():
            if k in SETTING_RULES:
                try:
                    ok = SETTING_RULES[k](str(v).strip())
                except Bad:
                    ok = None
                if ok is not None:
                    db.set_setting(k, ok)
                    applied += 1
        return self.send_json({"channels": added, "settings": applied})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    db.init()
    setup_password()
    httpd = Server(("0.0.0.0", PORT), Handler)

    def stop(*_):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    engine.start()
    print("UplinkLog %s listening on port %d (ping %s)" % (
        VERSION, PORT, "available" if probe.icmp_available() else "not allowed, using TCP"), flush=True)
    httpd.serve_forever()
    engine.stop.set()
    engine.wake.set()
    print("UplinkLog stopped", flush=True)
    sys.exit(0)


if __name__ == "__main__":
    main()
