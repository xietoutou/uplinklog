"""Tests for UplinkLog. Run from the repository root:  python -m unittest -v"""
import http.server
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="uplinklog-test-")
os.environ["UPLINKLOG_DATA"] = os.path.join(TMP, "data")
os.environ["UPLINKLOG_LOGIN"] = os.path.join(TMP, "login")
os.environ["TZ"] = "UTC"
sys.path.insert(0, os.path.join(ROOT, "app"))

import db  # noqa: E402
import engine  # noqa: E402
import notify  # noqa: E402
import probe  # noqa: E402
import report  # noqa: E402
import server  # noqa: E402
import speed  # noqa: E402

db.init()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Blob(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    chunk = b"x" * 65536

    def do_GET(self):
        size = 8 * 1024 * 1024
        self.send_response(200)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        try:
            for _ in range(size // len(self.chunk)):
                self.wfile.write(self.chunk)
        except OSError:
            pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        while n > 0:
            got = self.rfile.read(min(n, 65536))
            if not got:
                break
            n -= len(got)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


def serve(handler):
    port = free_port()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


def reset_tables():
    db.many([("DELETE FROM %s" % t, ()) for t in ("rounds", "hourly", "outages", "speedtests", "events", "ip_changes")])


class ProbeTests(unittest.TestCase):
    def test_targets(self):
        t, err = probe.parse_targets("223.5.5.5 AliDNS\n1.1.1.1:443\nhttps://example.com/x\n# comment\n\nexample.org")
        self.assertEqual(err, [])
        self.assertEqual([x["kind"] for x in t], ["ping", "tcp", "http", "ping"])
        self.assertEqual(t[0]["name"], "AliDNS")
        self.assertEqual(t[1]["port"], 443)
        _, err = probe.parse_targets("not a target!\n1.2.3.4:99999\nhttp://\nexa$mple.com")
        self.assertEqual(err, [1, 2, 3, 4])

    def test_echo_checksum(self):
        pkt = probe.echo_packet(1234)
        self.assertEqual(probe._checksum(pkt), 0)
        self.assertEqual(pkt[0], 8)

    def test_dns_roundtrip(self):
        qid, pkt = probe.dns_query("www.example.com")
        self.assertIn(b"\x07example\x03com\x00", pkt)
        reply = struct.pack("!HHHHHH", qid, 0x8180, 1, 2, 0, 0) + pkt[12:]
        self.assertEqual(probe.dns_answer(reply, qid), (0, 2))
        self.assertIsNone(probe.dns_answer(reply, (qid + 1) % 65536))
        nx = struct.pack("!HHHHHH", qid, 0x8183, 1, 0, 0, 0)
        self.assertEqual(probe.dns_answer(nx, qid), (3, 0))

    def test_classify_nas(self):
        r, i = probe.classify_path(["172.17.0.1", "192.168.1.1", "100.104.128.1", "10.1.1.1", "203.0.113.9"], "1.1.1.1")
        self.assertEqual(r, {"ip": "192.168.1.1", "ttl": 2})
        self.assertEqual(i, {"ip": "100.104.128.1", "ttl": 3})

    def test_classify_double_nat_and_silent_hops(self):
        r, i = probe.classify_path(["172.18.0.1", "192.168.31.1", "", "192.168.1.1", "61.1.2.3"], "1.1.1.1")
        self.assertEqual(r["ttl"], 4)
        self.assertEqual(i["ip"], "61.1.2.3")

    def test_classify_no_router(self):
        r, i = probe.classify_path(["172.17.0.1", "61.1.2.3"], "1.1.1.1")
        self.assertIsNone(r)
        self.assertEqual(i["ttl"], 2)
        r, i = probe.classify_path(["172.17.0.1", "", ""], "1.1.1.1")
        self.assertIsNone(r)
        self.assertIsNone(i)

    def test_tcp_refused_counts(self):
        r = probe.tcp("127.0.0.1", free_port(), 1)
        self.assertTrue(r["ok"])
        self.assertEqual(r["kind"], "refused")


class EngineTests(unittest.TestCase):
    def setUp(self):
        reset_tables()
        self.e = engine.Engine()

    def test_outage_lifecycle(self):
        e = self.e
        e.transition(True, "", 1000, 2)
        self.assertEqual(e.state, "online")
        e.transition(False, "isp", 1030, 2)
        self.assertEqual(e.state, "online")
        e.transition(False, "local", 1040, 2)
        self.assertEqual(e.state, "offline")
        o = db.q1("SELECT * FROM outages")
        self.assertEqual(o["started"], 1030)  # from the first failed check
        self.assertEqual(o["cause"], "local")  # the cause closest to home wins
        e.transition(False, "isp", 1050, 2)
        e.transition(True, "", 1060, 2)
        o = db.q1("SELECT * FROM outages")
        self.assertEqual(o["ended"], 1060)
        self.assertEqual(e.state, "online")
        self.assertEqual(db.get_int("status_since"), 1060)

    def test_blip(self):
        e = self.e
        e.transition(True, "", 7200, 3)
        e.transition(False, "internet", 7230, 3)
        e.transition(True, "", 7240, 3)
        self.assertEqual(db.q1("SELECT blips FROM hourly WHERE hour = 7200")["blips"], 1)
        self.assertIsNone(db.q1("SELECT * FROM outages"))

    def test_resume_closes_stale_outage(self):
        now = int(time.time())
        db.run("INSERT INTO outages (started, cause) VALUES (?, 'line')", (now - 7200,))
        db.set_setting("last_round_ts", str(now - 3600))
        self.e.resume()
        o = db.q1("SELECT * FROM outages")
        self.assertEqual(o["ended"], now - 3600)
        self.assertEqual(o["gap"], 1)
        self.assertEqual(self.e.state, "unknown")

    def test_resume_continues_recent_outage(self):
        now = int(time.time())
        db.run("INSERT INTO outages (started, cause) VALUES (?, 'line')", (now - 300,))
        db.set_setting("last_round_ts", str(now - 20))
        self.e.resume()
        self.assertEqual(self.e.state, "offline")
        self.assertIsNone(db.q1("SELECT * FROM outages")["ended"])

    def test_real_round(self):
        httpd, port = serve(Blob)
        try:
            db.set_setting("targets", "127.0.0.1:%d Local" % port)
            db.set_setting("dns_names", "")
            db.set_setting("router", "off")
            r = self.e.run_round()
            self.assertTrue(r["ok"])
            self.assertEqual(r["targets"][0]["name"], "Local")
            self.assertEqual(db.q1("SELECT COUNT(*) n FROM rounds")["n"], 1)
            db.set_setting("targets", "127.0.0.1:%d Local\n192.0.2.1:9 Nowhere" % free_port())
        finally:
            httpd.shutdown()
            db.set_setting("targets", db.DEFAULT_TARGETS)
            db.set_setting("dns_names", db.DEFAULT_SETTINGS["dns_names"])
            db.set_setting("router", "auto")

    def test_summary_text(self):
        db.set_setting("language", "zh-CN")
        try:
            p = {"uptime": 99.5, "outages": 2, "downtime": 400, "longest": 300, "latency": 12.3, "loss": 0.2,
                 "speed_tests": 1, "down_avg": 500.0, "up_avg": 50.0, "monitored": 86400}
            text = self.e.summary_text(p)
            self.assertIn("断网 2 次", text)
            self.assertIn("6分钟40秒", text)
            self.assertIn("500.0 Mbps", text)
        finally:
            db.set_setting("language", "")


class ReportTests(unittest.TestCase):
    def setUp(self):
        reset_tables()

    def test_period_uptime(self):
        base = 1798502400  # 2026-12-29 00:00 UTC
        db.many([("INSERT INTO hourly (hour, rounds, ok, secs, lat_sum, lat_n, sent, lost) VALUES (?, 120, 118, 3600, 1200, 120, 480, 4)",
                  (base + h * 3600,)) for h in range(24)])
        db.run("INSERT INTO outages (started, ended, cause) VALUES (?, ?, 'line')", (base + 3600, base + 3600 + 864))
        db.run("INSERT INTO outages (started, ended, cause) VALUES (?, ?, 'isp')", (base - 100, base + 100))
        p = report.period(base, base + 86400, now=base + 86400)
        self.assertEqual(p["monitored"], 86400)
        self.assertEqual(p["downtime"], 964)
        self.assertEqual(p["outages"], 1)  # the other one started the day before
        self.assertAlmostEqual(p["uptime"], 100 * (1 - 964 / 86400), places=2)
        self.assertEqual(p["by_cause"]["line"], 864)
        self.assertEqual(p["latency"], 10.0)
        self.assertAlmostEqual(p["loss"], 0.83, places=2)

    def test_month_report(self):
        a, b = report.month_bounds(2026, 12)
        db.run("INSERT INTO hourly (hour, rounds, ok, secs) VALUES (?, 1, 1, 3600)", (a + 20 * 3600,))
        db.run("INSERT INTO outages (started, ended, cause) VALUES (?, ?, 'local')", (a + 20 * 3600 + 60, a + 20 * 3600 + 180))
        db.run("INSERT INTO speedtests (ts, server, down_mbps, up_mbps) VALUES (?, 'x', 100, 10)", (a + 21 * 3600,))
        r = report.month_report(2026, 12, now=b)
        self.assertEqual(len(r["days"]), 31)
        self.assertEqual(r["hours"][20]["count"], 1)
        self.assertEqual(r["summary"]["downtime"], 120)
        self.assertEqual(r["summary"]["down_avg"], 100)
        self.assertEqual(r["days"][0]["outages"], 1)


class SpeedTests(unittest.TestCase):
    def test_measure_download_and_upload(self):
        httpd, port = serve(Blob)
        try:
            mbps, moved, err = speed.measure("down", "http://127.0.0.1:%d/" % port, 1.5, 200 * 1024 * 1024, streams=2)
            self.assertEqual(err, "")
            self.assertGreater(mbps, 1)
            self.assertGreater(moved, 0)
            mbps, moved, err = speed.measure("up", "http://127.0.0.1:%d/" % port, 1.5, 200 * 1024 * 1024, streams=2)
            self.assertGreater(mbps, 1)
        finally:
            httpd.shutdown()

    def test_measure_failure(self):
        mbps, moved, err = speed.measure("down", "http://127.0.0.1:%d/" % free_port(), 1, 1024 * 1024, streams=1)
        self.assertIsNone(mbps)
        self.assertTrue(err)


class NotifyTests(unittest.TestCase):
    def test_validate(self):
        with self.assertRaises(notify.NotifyError):
            notify.validate("webhook", {"url": "ftp://x"})
        with self.assertRaises(notify.NotifyError):
            notify.validate("ntfy", {})
        c = notify.validate("ntfy", {"url": "http://nas:8090/t"})
        self.assertEqual(c["url"], "http://nas:8090/t")
        self.assertEqual(notify.public_config("webhook", {"url": "http://x"})["url"], "•" * 8)


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.setup_password()
        with open(server.PASSWORD_FILE, encoding="utf-8") as f:
            cls.pw = next(l.split(": ", 1)[1].strip() for l in f if l.startswith("Password:"))
        cls.port = free_port()
        cls.httpd = server.Server(("127.0.0.1", cls.port), server.Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.cookie = None

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def call(self, method, path, body=None, header=True, cookie=True):
        h = {}
        if header:
            h["X-Requested-With"] = "UplinkLog"
        if body is not None:
            h["Content-Type"] = "application/json"
        if cookie and self.cookie:
            h["Cookie"] = self.cookie
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), method=method, headers=h,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                if r.headers.get("Set-Cookie"):
                    type(self).cookie = r.headers["Set-Cookie"].split(";")[0]
                return r.status, raw, r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def login(self):
        st, _, _ = self.call("POST", "/api/login", {"username": "admin", "password": self.pw})
        self.assertEqual(st, 200)

    def test_auth(self):
        self.assertEqual(self.call("GET", "/api/health", cookie=False)[0], 200)
        self.assertEqual(self.call("GET", "/api/state", cookie=False)[0], 401)
        self.assertEqual(self.call("POST", "/api/login", {"username": "admin", "password": "nope"}, cookie=False)[0], 401)
        self.assertEqual(self.call("POST", "/api/login", {"username": "admin", "password": self.pw}, header=False)[0], 403)
        st, _, hd = self.call("GET", "/", cookie=False)
        self.assertEqual(st, 200)
        self.assertIn("default-src 'self'", hd["Content-Security-Policy"])

    def test_settings_and_reports(self):
        self.login()
        self.assertEqual(self.call("PUT", "/api/settings", {"interval": "5"})[0], 400)
        self.assertEqual(self.call("PUT", "/api/settings", {"targets": "bad target"})[0], 400)
        self.assertEqual(self.call("PUT", "/api/settings", {"speed_hours": "21, 4,4"})[0], 200)
        self.assertEqual(db.get_setting("speed_hours"), "4,21")
        st, raw, _ = self.call("GET", "/api/report?month=2026-12")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["month"], "2026-12")
        self.assertEqual(self.call("GET", "/api/report?month=2026-13")[0], 400)
        st, raw, hd = self.call("GET", "/api/export/outages.csv?month=2026-12")
        self.assertEqual(st, 200)
        self.assertTrue(raw.decode("utf-8-sig").startswith("start,end,seconds,cause"))
        oid = db.run("INSERT INTO outages (started, ended, cause) VALUES (1798500000, 1798500100, 'line')")
        self.assertEqual(self.call("PUT", "/api/outages/%d" % oid, {"note": "ticket 42"})[0], 200)
        self.assertEqual(db.q1("SELECT note FROM outages WHERE id = ?", (oid,))["note"], "ticket 42")
        st, raw, _ = self.call("GET", "/api/history?range=7d")
        self.assertEqual(st, 200)
        self.assertIn("points", json.loads(raw))

    def test_backup_roundtrip(self):
        self.login()
        st, _, _ = self.call("POST", "/api/channels", {"kind": "ntfy", "name": "Home", "config": {"url": "http://nas:8090/x"}})
        self.assertEqual(st, 201)
        st, raw, _ = self.call("GET", "/api/export")
        data = json.loads(raw)
        self.assertEqual(data["channels"][-1]["config"]["url"], "http://nas:8090/x")
        st, raw, _ = self.call("POST", "/api/import", data)
        self.assertEqual(st, 200)
        self.assertGreaterEqual(json.loads(raw)["channels"], 1)
        self.assertEqual(self.call("POST", "/api/import", {"x": 1})[0], 400)


if __name__ == "__main__":
    unittest.main()
