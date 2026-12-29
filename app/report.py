"""Statistics for the dashboard, the monthly report and the summary messages."""
import calendar
import datetime
import os
import time

import db

CAUSES = ("local", "line", "isp", "internet", "dns")


# ---------------------------------------------------------------- time

def tzinfo():
    name = (db.get_setting("timezone") or "").strip() or os.environ.get("TZ", "")
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            pass
    return datetime.timezone.utc


def local(ts):
    return datetime.datetime.fromtimestamp(ts, tzinfo())


def fmt_time(ts, seconds=False):
    return local(ts).strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")


def fmt_clock(ts):
    return local(ts).strftime("%H:%M")


def day_start(ts):
    d = local(ts)
    return int(datetime.datetime(d.year, d.month, d.day, tzinfo=tzinfo()).timestamp())


def month_bounds(year, month):
    tz = tzinfo()
    start = datetime.datetime(year, month, 1, tzinfo=tz)
    ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
    end = datetime.datetime(ny, nm, 1, tzinfo=tz)
    return int(start.timestamp()), int(end.timestamp())


def day_bounds_list(year, month):
    tz = tzinfo()
    days = calendar.monthrange(year, month)[1]
    out = []
    for d in range(1, days + 1):
        a = datetime.datetime(year, month, d, tzinfo=tz)
        b = a + datetime.timedelta(days=1)
        out.append((d, int(a.timestamp()), int(b.timestamp())))
    return out


# ---------------------------------------------------------------- numbers

def overlap(a0, a1, b0, b1):
    return max(0, min(a1, b1) - max(a0, b0))


def outages_between(start, end):
    return db.q("SELECT * FROM outages WHERE started < ? AND (ended IS NULL OR ended > ?) ORDER BY started",
                (end, start))


def period(start, end, now=None, outages=None, speeds=None):
    """Totals for [start, end): uptime, outages, latency, loss and speed."""
    now = int(now or time.time())
    end_eff = min(end, now)
    h = db.q1("SELECT SUM(secs) secs, SUM(rounds) rounds, SUM(lat_sum) ls, SUM(lat_n) ln, "
              "SUM(sent) sent, SUM(lost) lost, SUM(blips) blips FROM hourly WHERE hour >= ? AND hour < ?",
              (start - start % 3600, end_eff)) or {}
    monitored = h.get("secs") or 0
    outs = outages if outages is not None else outages_between(start, end_eff)
    down = 0
    longest = 0
    count = 0
    by_cause = {c: 0 for c in CAUSES}
    for o in outs:
        o_end = o["ended"] or now
        part = overlap(o["started"], o_end, start, end_eff)
        down += part
        longest = max(longest, o_end - o["started"])
        if start <= o["started"] < end_eff:
            count += 1
        by_cause[o["cause"] if o["cause"] in by_cause else "internet"] += part
    down = min(down, monitored) if monitored else down
    uptime = round(100.0 * (1 - down / monitored), 3) if monitored > 0 else None
    sp = speeds if speeds is not None else db.q(
        "SELECT * FROM speedtests WHERE ts >= ? AND ts < ? AND down_mbps IS NOT NULL ORDER BY ts", (start, end_eff))
    downs = [s["down_mbps"] for s in sp if s["down_mbps"] is not None]
    ups = [s["up_mbps"] for s in sp if s["up_mbps"] is not None]
    contract = db.get_float("contract_down", 0)
    return {
        "start": start, "end": end,
        "monitored": monitored,
        "uptime": uptime,
        "downtime": down,
        "outages": count,
        "longest": longest,
        "by_cause": by_cause,
        "latency": round(h["ls"] / h["ln"], 1) if h.get("ln") else None,
        "loss": round(100.0 * (h.get("lost") or 0) / h["sent"], 2) if h.get("sent") else None,
        "blips": h.get("blips") or 0,
        "speed_tests": len(downs),
        "down_avg": round(sum(downs) / len(downs), 1) if downs else None,
        "down_min": round(min(downs), 1) if downs else None,
        "down_max": round(max(downs), 1) if downs else None,
        "up_avg": round(sum(ups) / len(ups), 1) if ups else None,
        "below_contract": len([d for d in downs if contract and d < contract * 0.8]),
    }


def month_report(year, month, now=None):
    now = int(now or time.time())
    start, end = month_bounds(year, month)
    outs = outages_between(start, min(end, now))
    speeds = db.q("SELECT * FROM speedtests WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end))
    good_speeds = [s for s in speeds if s["down_mbps"] is not None]
    days = []
    for d, a, b in day_bounds_list(year, month):
        if a >= now:
            break
        day_outs = [o for o in outs if o["started"] < b and (o["ended"] or now) > a]
        day_sp = [s for s in good_speeds if a <= s["ts"] < b]
        p = period(a, b, now, day_outs, day_sp)
        days.append({"day": d, "start": a, "uptime": p["uptime"], "downtime": p["downtime"],
                     "outages": p["outages"], "latency": p["latency"], "loss": p["loss"],
                     "down_avg": p["down_avg"], "up_avg": p["up_avg"], "monitored": p["monitored"]})
    hours = [{"hour": i, "count": 0, "downtime": 0} for i in range(24)]
    for o in outs:
        if o["started"] >= start:
            hh = local(o["started"]).hour
            hours[hh]["count"] += 1
            hours[hh]["downtime"] += (o["ended"] or now) - o["started"]
    summary = period(start, end, now, outs, good_speeds)
    ips = db.q("SELECT * FROM ip_changes WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end))
    return {
        "month": "%04d-%02d" % (year, month),
        "summary": summary,
        "days": days,
        "hours": hours,
        "outages": [dict(o, duration=(o["ended"] or now) - o["started"]) for o in outs],
        "speedtests": speeds,
        "ip_changes": len(ips),
        "contract_down": db.get_float("contract_down", 0),
        "contract_up": db.get_float("contract_up", 0),
        "generated": now,
    }


def months_available():
    row = db.q1("SELECT MIN(hour) h FROM hourly")
    first = row["h"] if row and row["h"] else int(time.time())
    a = local(first)
    b = local(time.time())
    out = []
    y, m = b.year, b.month
    while (y, m) >= (a.year, a.month) and len(out) < 24:
        out.append("%04d-%02d" % (y, m))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


def history(rng, now=None):
    """Points for the charts. 24 h: 5-minute buckets from the rounds;
    7 and 30 days: the hourly totals."""
    now = int(now or time.time())
    if rng == "24h":
        start = now - 86400
        rows = db.q("SELECT (ts / 300) * 300 AS b, COUNT(*) n, SUM(ok) ok, AVG(latency) lat, "
                    "SUM(sent) sent, SUM(lost) lost FROM rounds WHERE ts >= ? GROUP BY b ORDER BY b", (start,))
        pts = [{"t": r["b"], "ok": round(r["ok"] / r["n"], 3), "lat": round(r["lat"], 1) if r["lat"] is not None else None,
                "loss": round(100.0 * r["lost"] / r["sent"], 1) if r["sent"] else None} for r in rows]
    else:
        span = 7 * 86400 if rng == "7d" else 30 * 86400
        start = now - span
        rows = db.q("SELECT * FROM hourly WHERE hour >= ? ORDER BY hour", (start - start % 3600,))
        pts = [{"t": r["hour"], "ok": round(r["ok"] / r["rounds"], 3) if r["rounds"] else None,
                "lat": round(r["lat_sum"] / r["lat_n"], 1) if r["lat_n"] else None,
                "loss": round(100.0 * r["lost"] / r["sent"], 1) if r["sent"] else None} for r in rows]
    outs = [{"s": max(o["started"], start), "e": o["ended"] or now, "cause": o["cause"]}
            for o in outages_between(start, now)]
    return {"range": rng, "start": start, "points": pts, "outages": outs}


def daily(days=30, now=None):
    """Uptime and downtime per local day, oldest first."""
    now = int(now or time.time())
    tz = tzinfo()
    today = local(now).date()
    out = []
    first = today - datetime.timedelta(days=days - 1)
    a_all = int(datetime.datetime(first.year, first.month, first.day, tzinfo=tz).timestamp())
    outs = outages_between(a_all, now)
    for i in range(days):
        d = first + datetime.timedelta(days=i)
        a = int(datetime.datetime(d.year, d.month, d.day, tzinfo=tz).timestamp())
        b = int((datetime.datetime(d.year, d.month, d.day, tzinfo=tz) + datetime.timedelta(days=1)).timestamp())
        p = period(a, b, now, [o for o in outs if o["started"] < b and (o["ended"] or now) > a], [])
        out.append({"date": d.isoformat(), "start": a, "uptime": p["uptime"], "downtime": p["downtime"],
                    "outages": p["outages"], "monitored": p["monitored"]})
    return out
