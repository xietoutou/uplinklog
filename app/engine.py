"""The check loop: every round probes the internet targets, the DNS, the home
router and the provider's first hop, keeps the statistics, opens and closes
outages, and runs the scheduled speed tests, address checks and reports."""
import datetime
import json
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import db
import notify
import probe
import report
import speed

FAST = 10  # seconds between rounds while a failure is being confirmed

MSG = {
    "en": {
        "c_local": "home network: the router does not answer",
        "c_line": "broadband line: the provider's first hop does not answer",
        "c_isp": "provider network: the line is up, the internet is not reachable",
        "c_internet": "the internet is not reachable",
        "c_dns": "DNS: names cannot be resolved",
        "down_title": "\U0001F534 Internet connection lost",
        "down_text": "No connection since {start}.\nCause: {cause}",
        "up_title": "\U0001F7E2 Internet connection is back",
        "up_text": "The connection was down from {start} to {end} ({duration}).\nCause: {cause}",
        "speed_title": "⚠ Slow internet speed",
        "speed_text": "Speed test at {time}: download {down} Mbit/s, upload {up} Mbit/s. That is below {pct}% of your plan ({plan} Mbit/s).",
        "ip_title": "Public IP address changed",
        "ip_text": "The public address of your connection changed at {time}:\n{prev} → {ip}",
        "day_title": "Internet report for {date}",
        "month_title": "Internet report for {date}",
        "sum_text": "Uptime {uptime}, {outages} outage(s), {downtime} offline in total{longest}.\nAverage latency {latency}, packet loss {loss}.{speed}",
        "sum_longest": ", the longest {d}",
        "sum_speed": "\nSpeed tests: download {down} Mbit/s on average, upload {up} Mbit/s.",
        "sum_link": "\nFull report: UplinkLog → Report.",
        "test_title": "UplinkLog test message",
        "test_text": "If you can read this, the channel “{name}” works.",
    },
    "zh-CN": {
        "c_local": "家庭网络：路由器没有响应",
        "c_line": "宽带线路：运营商第一跳没有响应",
        "c_isp": "运营商网络：线路正常，但连不上外网",
        "c_internet": "外网无法访问",
        "c_dns": "DNS：无法解析域名",
        "down_title": "\U0001F534 网络已断开",
        "down_text": "从 {start} 起连不上网。\n原因：{cause}",
        "up_title": "\U0001F7E2 网络已恢复",
        "up_text": "从 {start} 断到 {end}，共 {duration}。\n原因：{cause}",
        "speed_title": "⚠ 网速偏低",
        "speed_text": "{time} 测速：下载 {down} Mbps，上传 {up} Mbps，低于套餐速率（{plan} Mbps）的 {pct}%。",
        "ip_title": "公网 IP 已变化",
        "ip_text": "{time} 公网地址变化：\n{prev} → {ip}",
        "day_title": "{date} 网络日报",
        "month_title": "{date} 网络月报",
        "sum_text": "在线率 {uptime}，断网 {outages} 次，共 {downtime}{longest}。\n平均延迟 {latency}，丢包 {loss}。{speed}",
        "sum_longest": "，最长一次 {d}",
        "sum_speed": "\n测速平均：下载 {down} Mbps，上传 {up} Mbps。",
        "sum_link": "\n完整报告：UplinkLog → 报告。",
        "test_title": "UplinkLog 测试消息",
        "test_text": "能看到这条消息，说明通知渠道「{name}」可以正常使用。",
    },
    "zh-TW": {
        "c_local": "家用網路：路由器沒有回應",
        "c_line": "寬頻線路：電信業者第一跳沒有回應",
        "c_isp": "電信業者網路：線路正常，但連不上外網",
        "c_internet": "外網無法連線",
        "c_dns": "DNS：無法解析網域名稱",
        "down_title": "\U0001F534 網路已中斷",
        "down_text": "從 {start} 起連不上網。\n原因：{cause}",
        "up_title": "\U0001F7E2 網路已恢復",
        "up_text": "從 {start} 斷到 {end}，共 {duration}。\n原因：{cause}",
        "speed_title": "⚠ 網速偏低",
        "speed_text": "{time} 測速：下載 {down} Mbps，上傳 {up} Mbps，低於方案速率（{plan} Mbps）的 {pct}%。",
        "ip_title": "公網 IP 已變更",
        "ip_text": "{time} 公網位址變更：\n{prev} → {ip}",
        "day_title": "{date} 網路日報",
        "month_title": "{date} 網路月報",
        "sum_text": "連線率 {uptime}，斷線 {outages} 次，共 {downtime}{longest}。\n平均延遲 {latency}，掉包 {loss}。{speed}",
        "sum_longest": "，最長一次 {d}",
        "sum_speed": "\n測速平均：下載 {down} Mbps，上傳 {up} Mbps。",
        "sum_link": "\n完整報告：UplinkLog → 報告。",
        "test_title": "UplinkLog 測試訊息",
        "test_text": "能看到這則訊息，代表通知管道「{name}」可以正常使用。",
    },
}


def lang():
    v = (db.get_setting("language") or "").strip()
    return v if v in MSG else "en"


def msg(key, **kw):
    return MSG[lang()][key].format(**kw)


def fmt_duration(sec):
    sec = max(0, int(sec))
    zh = lang().startswith("zh")
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    units = ("天", "小时" if lang() == "zh-CN" else "小時", "分钟" if lang() == "zh-CN" else "分鐘", "秒") if zh \
        else ("d", "h", "min", "s")
    parts = ["%d%s%s" % (v, "" if zh else " ", u) for v, u in ((d, units[0]), (h, units[1]), (m, units[2]), (s, units[3])) if v]
    return ("" if zh else " ").join(parts[:2]) or ("0秒" if zh else "0 s")


def cause_text(c):
    return msg("c_" + (c if c in report.CAUSES else "internet"))


CAUSE_RANK = {"local": 0, "line": 1, "isp": 2, "internet": 3, "dns": 4}


class Engine:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=24, thread_name_prefix="probe")
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.round_lock = threading.Lock()
        self.state = "unknown"
        self.fail_streak = 0
        self.streak_start = 0
        self.streak_cause = ""
        self.last_round = None
        self.last_ts = 0
        self.path = None
        self.path_busy = False
        self.last_path = 0
        self.last_ip = 0
        self.last_prune = 0
        self.speed_busy = False

    # ------------------------------------------------------------ start
    def _load_path(self):
        try:
            return json.loads(db.get_setting("path", "") or "null")
        except ValueError:
            return None

    def resume(self):
        """Close an outage left open by a stop, or carry on with it."""
        now = int(time.time())
        last = db.get_int("last_round_ts", 0)
        interval = max(10, db.get_int("interval", 30))
        o = db.q1("SELECT * FROM outages WHERE ended IS NULL ORDER BY id DESC LIMIT 1")
        stale = not last or now - last > max(600, 3 * interval)
        if o:
            if stale:
                db.run("UPDATE outages SET ended = ?, gap = 1 WHERE id = ?", (max(last, o["started"]), o["id"]))
                db.add_event("gap", "outage %d closed: UplinkLog was not running after %s" % (o["id"], report.fmt_time(last or o["started"])))
            else:
                self.state = "offline"
                self.fail_streak = db.get_int("failures", 2)
                self.streak_start = o["started"]
                self.streak_cause = o["cause"]
        if stale:
            # Monitoring was interrupted: "online since" starts again now.
            db.set_setting("status_since", str(now))
            db.set_setting("status_since_kind", "start")
            db.set_setting("last_round_ts", "0")
        elif not o and db.get_setting("status", "") == "online":
            self.state = "online"

    def start(self):
        self.path = self._load_path()
        self.resume()
        threading.Thread(target=self.loop, daemon=True, name="rounds").start()
        threading.Thread(target=self.housekeeping, daemon=True, name="housekeeping").start()

    # ------------------------------------------------------------ rounds
    def loop(self):
        while not self.stop.is_set():
            t0 = time.time()
            try:
                self.run_round()
            except Exception as e:  # keep the loop alive whatever happens
                db.add_event("error", "round: %s" % str(e)[:200])
            interval = max(10, db.get_int("interval", 30))
            delay = FAST if (self.fail_streak or self.state == "offline") and interval > FAST else interval
            self.wake.wait(max(1.0, delay - (time.time() - t0)))
            self.wake.clear()

    def check_now(self):
        """Run a round right away (from the web interface)."""
        if self.round_lock.locked():
            return None
        return self.run_round()

    def run_round(self):
        with self.round_lock:
            return self._round()

    def _round(self):
        s = db.all_settings()
        timeout = max(1, min(10, int(s.get("timeout") or 3)))
        targets, _errors = probe.parse_targets(s.get("targets") or "")
        if not targets:
            targets, _ = probe.parse_targets(db.DEFAULT_TARGETS)
        names = [n for n in (s.get("dns_names") or "").replace(",", " ").split() if n][:4]
        futs = [(t, self.pool.submit(probe.run_target, t, timeout)) for t in targets]
        dns_futs = [(n, self.pool.submit(probe.dns, n, None, timeout)) for n in names]
        router_f = isp_f = None
        router_info = isp_info = None
        rset = (s.get("router") or "auto").strip()
        path = self.path or {}
        if rset == "auto":
            if path.get("router") and probe.icmp_available():
                router_info = path["router"]
                router_f = self.pool.submit(probe.hop_alive, path["target"], router_info["ttl"], timeout)
        elif rset != "off":
            router_info = {"ip": rset, "ttl": None}
            router_f = self.pool.submit(probe.ping, rset, timeout)
        if path.get("isp") and probe.icmp_available() and rset != "off":
            isp_info = path["isp"]
            isp_f = self.pool.submit(probe.hop_alive, path["target"], isp_info["ttl"], timeout)

        results = []
        for t, f in futs:
            r = f.result()
            results.append({"name": t["name"], "kind": t["kind"], "ok": r["ok"],
                            "rtt": round(r["rtt"], 1) if r.get("rtt") is not None else None})
        dns_res = []
        for n, f in dns_futs:
            r = f.result()
            dns_res.append({"name": n, "ok": r["ok"], "rtt": round(r["rtt"], 1) if r.get("rtt") is not None else None})
        router = isp = None
        if router_f:
            r = router_f.result()
            router = {"ip": router_info["ip"], "ok": r["ok"], "rtt": round(r["rtt"], 1) if r.get("rtt") is not None else None}
        if isp_f:
            r = isp_f.result()
            isp = {"ip": isp_info["ip"], "ok": r["ok"], "rtt": round(r["rtt"], 1) if r.get("rtt") is not None else None}

        inet_ok = any(r["ok"] for r in results)
        dns_ok = any(r["ok"] for r in dns_res) if dns_res else None
        ok = inet_ok and dns_ok is not False
        pings = [r for r in results if r["kind"] != "http"]
        rtts = [r["rtt"] for r in pings if r["ok"] and r["rtt"] is not None]
        latency = round(statistics.median(rtts), 1) if rtts else None
        sent = len(pings) if inet_ok else 0
        lost = len([r for r in pings if not r["ok"]]) if inet_ok else 0
        cause = ""
        if not inet_ok:
            if router and not router["ok"]:
                cause = "local"
            elif isp and not isp["ok"]:
                cause = "line"
            elif isp and isp["ok"]:
                cause = "isp"
            else:
                cause = "internet"
        elif dns_ok is False:
            cause = "dns"

        now = int(time.time())
        interval = max(10, int(s.get("interval") or 30))
        prev = self.last_ts or db.get_int("last_round_ts", 0)
        secs = min(now - prev, 2 * interval + timeout) if prev and now > prev else min(interval, 60)
        hour = now - now % 3600
        stmts = [
            ("INSERT INTO rounds (ts, ok, inet_ok, dns_ok, router_ok, isp_ok, latency, sent, lost) "
             "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
             (now, int(ok), int(inet_ok), None if dns_ok is None else int(dns_ok),
              None if router is None else int(router["ok"]), None if isp is None else int(isp["ok"]),
              latency, sent, lost)),
            ("INSERT INTO hourly (hour, rounds, ok, secs, lat_sum, lat_n, sent, lost) VALUES (?, 1, ?, ?, ?, ?, ?, ?) "
             "ON CONFLICT(hour) DO UPDATE SET rounds = rounds + 1, ok = ok + excluded.ok, secs = secs + excluded.secs, "
             "lat_sum = lat_sum + excluded.lat_sum, lat_n = lat_n + excluded.lat_n, "
             "sent = sent + excluded.sent, lost = lost + excluded.lost",
             (hour, int(ok), secs, latency or 0, 1 if latency is not None else 0, sent, lost)),
        ]
        db.many(stmts)
        self.last_ts = now
        db.set_setting("last_round_ts", str(now))
        self.last_round = {"ts": now, "ok": ok, "inet_ok": inet_ok, "dns_ok": dns_ok, "cause": cause,
                           "latency": latency, "targets": results, "dns": dns_res, "router": router, "isp": isp,
                           "icmp": probe.icmp_available()}
        self.transition(ok, cause, now, int(s.get("failures") or 2))
        return self.last_round

    def transition(self, ok, cause, now, failures):
        if ok:
            if self.state == "offline":
                self.close_outage(now)
            elif self.fail_streak:
                hour = now - now % 3600
                db.run("INSERT INTO hourly (hour, blips) VALUES (?, 1) ON CONFLICT(hour) DO UPDATE SET blips = blips + 1",
                       (hour,))
            if self.state != "online":
                if db.get_setting("status_since_kind", "") != "online" or not db.get_int("status_since", 0):
                    db.set_setting("status_since", str(now))
                    db.set_setting("status_since_kind", "online")
                self.state = "online"
                db.set_setting("status", "online")
            self.fail_streak = 0
            self.streak_cause = ""
            return
        if not self.fail_streak:
            self.streak_start = now
        self.fail_streak += 1
        if not self.streak_cause or CAUSE_RANK.get(cause, 3) < CAUSE_RANK.get(self.streak_cause, 3):
            self.streak_cause = cause
        if self.state == "offline":
            o = db.q1("SELECT * FROM outages WHERE ended IS NULL ORDER BY id DESC LIMIT 1")
            if o and CAUSE_RANK.get(cause, 3) < CAUSE_RANK.get(o["cause"], 3):
                db.run("UPDATE outages SET cause = ? WHERE id = ?", (cause, o["id"]))
            return
        if self.fail_streak >= max(1, failures):
            self.open_outage(self.streak_start, self.streak_cause)

    def open_outage(self, started, cause):
        db.run("INSERT INTO outages (started, cause) VALUES (?, ?)", (started, cause or "internet"))
        self.state = "offline"
        db.set_setting("status", "offline")
        db.set_setting("status_since", str(started))
        db.set_setting("status_since_kind", "offline")
        db.add_event("down", "%s – %s" % (report.fmt_time(started), cause_text(cause)))
        kw = {"start": report.fmt_time(started, True), "cause": cause_text(cause)}
        notify.dispatch("down", msg("down_title"), msg("down_text", **kw),
                        {"event": "down", "started": started, "cause": cause}, quiet_errors=True)

    def close_outage(self, now):
        o = db.q1("SELECT * FROM outages WHERE ended IS NULL ORDER BY id DESC LIMIT 1")
        if not o:
            return
        db.run("UPDATE outages SET ended = ? WHERE id = ?", (now, o["id"]))
        dur = now - o["started"]
        db.add_event("up", "%s – %s (%s)" % (report.fmt_time(o["started"]), report.fmt_clock(now), fmt_duration(dur)))
        kw = {"start": report.fmt_time(o["started"], True), "end": report.fmt_time(now, True),
              "duration": fmt_duration(dur), "cause": cause_text(o["cause"])}
        notify.dispatch("up", msg("up_title"), msg("up_text", **kw),
                        {"event": "up", "started": o["started"], "ended": now, "seconds": dur, "cause": o["cause"]},
                        retries=3)
        db.set_setting("status_since", str(now))
        db.set_setting("status_since_kind", "online")
        # The route may have changed (a new line, a restarted modem): look again soon.
        self.last_path = time.time() - 86400 + 60

    # ------------------------------------------------------------ path
    def detect_path(self):
        if self.path_busy or not probe.icmp_available():
            return self.path
        self.path_busy = True
        try:
            targets, _ = probe.parse_targets(db.get_setting("targets") or db.DEFAULT_TARGETS)
            target = probe.first_ip_target(targets)
            hops = probe.trace(target)
            if not any(hops):
                return self.path
            router, isp = probe.classify_path(hops, target)
            self.path = {"target": target, "hops": hops, "router": router, "isp": isp,
                         "nas": probe.default_gateway(), "ts": int(time.time())}
            db.set_setting("path", json.dumps(self.path))
            return self.path
        finally:
            self.path_busy = False
            self.last_path = time.time()

    # ------------------------------------------------------------ background jobs
    def housekeeping(self):
        time.sleep(3)
        while not self.stop.is_set():
            try:
                self.jobs()
            except Exception as e:
                db.add_event("error", "jobs: %s" % str(e)[:200])
            self.stop.wait(20)

    def jobs(self):
        now = time.time()
        if now - self.last_path > 86400:
            self.detect_path()
        if self.state == "online":
            minutes = db.get_int("public_ip_minutes", 10)
            if minutes > 0 and now - self.last_ip > minutes * 60:
                self.last_ip = now
                self.check_ip()
        self.maybe_speedtest()
        self.maybe_reports()
        if now - self.last_prune > 3600:
            self.last_prune = now
            self.prune(int(now))

    def check_ip(self):
        ip = probe.public_ip()
        if not ip:
            return
        old = db.get_setting("public_ip", "")
        if ip == old:
            return
        now = int(time.time())
        db.set_setting("public_ip", ip)
        db.run("INSERT INTO ip_changes (ts, ip, prev) VALUES (?, ?, ?)", (now, ip, old))
        if old:
            db.add_event("ip", "%s → %s" % (old, ip))
            notify.dispatch("ip", msg("ip_title"), msg("ip_text", time=report.fmt_time(now), prev=old, ip=ip),
                            {"event": "ip", "ip": ip, "previous": old})

    def speed_slots(self):
        out = []
        for p in (db.get_setting("speed_hours") or "").replace(" ", "").split(","):
            if p.isdigit() and 0 <= int(p) <= 23:
                out.append(int(p))
        return out

    def maybe_speedtest(self):
        hours = self.speed_slots()
        if not hours:
            return
        d = report.local(time.time())
        if d.hour not in hours or d.minute < 7:
            return
        slot = d.strftime("%Y-%m-%d-%H")
        if db.get_setting("speed_last_slot", "") == slot:
            return
        db.set_setting("speed_last_slot", slot)
        if self.state != "online":
            db.add_event("speed", "scheduled test skipped: no connection")
            return
        self.start_speedtest("schedule")

    def start_speedtest(self, trigger):
        if speed.status()["active"]:
            return False
        threading.Thread(target=self.speedtest, args=(trigger,), daemon=True, name="speedtest").start()
        return True

    def speedtest(self, trigger):
        s = db.all_settings()
        res = speed.run(s.get("speed_server") or "auto", s.get("speed_custom_url") or "",
                        max(3, min(30, int(s.get("speed_seconds") or 8))),
                        max(10, min(5000, int(s.get("speed_max_mb") or 300))),
                        s.get("speed_upload", "1") == "1")
        if res is None:
            return
        now = int(time.time())
        ping_ms = self.last_round["latency"] if self.last_round else None
        db.run("INSERT INTO speedtests (ts, server, down_mbps, up_mbps, ping_ms, bytes_down, bytes_up, trigger, error) "
               "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (now, res["server"], res["down_mbps"], res["up_mbps"], ping_ms, res["bytes_down"], res["bytes_up"],
                trigger, res["error"]))
        if res["down_mbps"] is None:
            db.add_event("speed", "speed test failed: %s" % res["error"])
            return
        db.add_event("speed", "%s Mbit/s down, %s Mbit/s up (%s)" % (
            res["down_mbps"], res["up_mbps"] if res["up_mbps"] is not None else "–", res["server"]))
        plan = db.get_float("contract_down", 0)
        pct = db.get_int("speed_alert_pct", 0)
        if plan > 0 and pct > 0 and res["down_mbps"] < plan * pct / 100.0:
            notify.dispatch("speed", msg("speed_title"), msg("speed_text", time=report.fmt_time(now),
                                                             down=res["down_mbps"], up=res["up_mbps"] if res["up_mbps"] is not None else "–",
                                                             pct=pct, plan=int(plan)),
                            {"event": "speed", "down_mbps": res["down_mbps"], "up_mbps": res["up_mbps"], "plan_mbps": plan})

    def maybe_reports(self):
        hour = db.get_int("report_hour", 9)
        d = report.local(time.time())
        if d.hour != hour:
            return
        today = d.date()
        if db.get_setting("daily_report", "0") == "1" and db.get_setting("daily_last", "") != today.isoformat():
            db.set_setting("daily_last", today.isoformat())
            y = today - datetime.timedelta(days=1)
            a = int(datetime.datetime(y.year, y.month, y.day, tzinfo=report.tzinfo()).timestamp())
            b = int(datetime.datetime(today.year, today.month, today.day, tzinfo=report.tzinfo()).timestamp())
            self.send_summary("day_title", y.isoformat(), report.period(a, b))
        if today.day == 1 and db.get_setting("monthly_report", "1") == "1" and \
                db.get_setting("monthly_last", "") != today.isoformat():
            db.set_setting("monthly_last", today.isoformat())
            py, pm = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
            a, b = report.month_bounds(py, pm)
            self.send_summary("month_title", "%04d-%02d" % (py, pm), report.period(a, b), link=True)

    def summary_text(self, p, link=False):
        def pct(v):
            return "–" if v is None else ("%.2f%%" % v if v < 100 else "100%")
        speed_part = ""
        if p["speed_tests"]:
            speed_part = msg("sum_speed", down=p["down_avg"], up=p["up_avg"] if p["up_avg"] is not None else "–")
        text = msg("sum_text", uptime=pct(p["uptime"]), outages=p["outages"], downtime=fmt_duration(p["downtime"]),
                   longest=msg("sum_longest", d=fmt_duration(p["longest"])) if p["outages"] else "",
                   latency=("%s ms" % p["latency"]) if p["latency"] is not None else "–",
                   loss=("%s%%" % p["loss"]) if p["loss"] is not None else "–", speed=speed_part)
        return text + (msg("sum_link") if link else "")

    def send_summary(self, title_key, label, p, link=False):
        if not p["monitored"]:
            return
        notify.dispatch("report", msg(title_key, date=label), self.summary_text(p, link),
                        {"event": "report", "period": label, "uptime": p["uptime"], "outages": p["outages"],
                         "downtime_seconds": p["downtime"]})

    def prune(self, now):
        days = max(30, db.get_int("retention_days", 400))
        db.many([
            ("DELETE FROM rounds WHERE ts < ?", (now - 8 * 86400,)),
            ("DELETE FROM hourly WHERE hour < ?", (now - days * 86400,)),
            ("DELETE FROM outages WHERE ended IS NOT NULL AND ended < ?", (now - days * 86400,)),
            ("DELETE FROM speedtests WHERE ts < ?", (now - days * 86400,)),
            ("DELETE FROM ip_changes WHERE ts < ?", (now - days * 86400,)),
            ("DELETE FROM events WHERE ts < ?", (now - 90 * 86400,)),
            ("DELETE FROM sessions WHERE expires < ?", (now,)),
        ])


def test_channel(channel):
    notify.send(channel, msg("test_title"), msg("test_text", name=channel["name"]), {"event": "test"})
