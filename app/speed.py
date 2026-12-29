"""Download and upload speed test.

Four parallel HTTP streams pull (or push) data for a fixed time. The first
second is not counted, so TCP slow start does not lower the result. A byte
limit stops the test early on very fast lines.
"""
import http.client as httpc
import os
import ssl
import threading
import time
from urllib.parse import urlsplit

UA = "UplinkLog/1.0"
STREAMS = 4
WARMUP = 1.0

SERVERS = {
    "cloudflare": {"name": "Cloudflare",
                   "down": "https://speed.cloudflare.com/__down?bytes=26214400",
                   "up": "https://speed.cloudflare.com/__up"},
    "aliyun": {"name": "Alibaba Cloud mirror", "down": "https://mirrors.aliyun.com/debian/ls-lR.gz"},
    "tuna": {"name": "Tsinghua TUNA mirror", "down": "https://mirrors.tuna.tsinghua.edu.cn/debian/ls-lR.gz"},
    "ustc": {"name": "USTC mirror", "down": "https://mirrors.ustc.edu.cn/debian/ls-lR.gz"},
}
UPLOAD_URL = SERVERS["cloudflare"]["up"]

_lock = threading.Lock()
_running = {"active": False, "phase": "", "started": 0}


def status():
    with _lock:
        return dict(_running)


def _connect(url, timeout):
    u = urlsplit(url)
    port = u.port or (443 if u.scheme == "https" else 80)
    if u.scheme == "https":
        c = httpc.HTTPSConnection(u.hostname, port, timeout=timeout, context=ssl.create_default_context())
    else:
        c = httpc.HTTPConnection(u.hostname, port, timeout=timeout)
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    return c, path


class _Meter:
    def __init__(self, n):
        self.counts = [0] * n
        self.stop = threading.Event()
        self.errors = []

    def total(self):
        return sum(self.counts)


def _down_worker(url, meter, i, deadline):
    while not meter.stop.is_set() and time.monotonic() < deadline:
        try:
            c, path = _connect(url, 10)
            try:
                c.request("GET", path, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
                r = c.getresponse()
                if r.status != 200:
                    meter.errors.append("HTTP %d" % r.status)
                    return
                while not meter.stop.is_set() and time.monotonic() < deadline:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    meter.counts[i] += len(chunk)
            finally:
                c.close()
        except (OSError, httpc.HTTPException) as e:
            meter.errors.append(str(e)[:120])
            return


def _up_worker(url, meter, i, deadline, block):
    size = 50 * 1024 * 1024
    while not meter.stop.is_set() and time.monotonic() < deadline:
        try:
            c, path = _connect(url, 10)
            try:
                c.putrequest("POST", path)
                c.putheader("User-Agent", UA)
                c.putheader("Content-Type", "application/octet-stream")
                c.putheader("Content-Length", str(size))
                c.endheaders()
                sent = 0
                while sent < size and not meter.stop.is_set() and time.monotonic() < deadline:
                    c.send(block)
                    sent += len(block)
                    meter.counts[i] += len(block)
                if sent >= size:
                    c.getresponse().read()
            finally:
                c.close()
        except (OSError, httpc.HTTPException) as e:
            if not meter.stop.is_set() and time.monotonic() < deadline:
                meter.errors.append(str(e)[:120])
            return


def measure(kind, url, seconds, max_bytes, streams=STREAMS):
    """Mbit/s and bytes moved, or (None, bytes, error)."""
    meter = _Meter(streams)
    start = time.monotonic()
    deadline = start + WARMUP + seconds
    block = os.urandom(65536)
    threads = []
    for i in range(streams):
        if kind == "down":
            th = threading.Thread(target=_down_worker, args=(url, meter, i, deadline), daemon=True)
        else:
            th = threading.Thread(target=_up_worker, args=(url, meter, i, deadline, block), daemon=True)
        th.start()
        threads.append(th)
    time.sleep(WARMUP)
    b1, t1 = meter.total(), time.monotonic()
    while time.monotonic() < deadline and meter.total() < max_bytes and any(t.is_alive() for t in threads):
        time.sleep(0.1)
    b2, t2 = meter.total(), time.monotonic()
    meter.stop.set()
    for th in threads:
        th.join(3)
    moved = meter.total()
    if b2 - b1 <= 0 or t2 - t1 < 0.3:
        if moved and t2 - start > 0.3:  # tiny files on a fast line: use the whole time
            return moved * 8 / (t2 - start) / 1e6, moved, ""
        return None, moved, (meter.errors[0] if meter.errors else "no data")
    return (b2 - b1) * 8 / (t2 - t1) / 1e6, moved, ""


def pick_server(choice, custom_url):
    if choice == "custom" and custom_url:
        return "custom", custom_url
    if choice in SERVERS:
        return choice, SERVERS[choice]["down"]
    return None, None


def auto_pick():
    """Short single-stream test against every built-in server; the fastest wins."""
    best, best_speed = "cloudflare", -1
    for key, srv in SERVERS.items():
        mbps, _b, _e = measure("down", srv["down"], 1.5, 40 * 1024 * 1024, streams=1)
        if mbps and mbps > best_speed:
            best, best_speed = key, mbps
    return best


def run(choice, custom_url, seconds, max_mb, upload, on_phase=None):
    """Run a full test. Returns a dict for the speedtests table."""
    with _lock:
        if _running["active"]:
            return None
        _running.update(active=True, phase="select", started=int(time.time()))

    def phase(p):
        with _lock:
            _running["phase"] = p
        if on_phase:
            on_phase(p)

    try:
        if choice == "auto":
            phase("select")
            key = auto_pick()
            server, url = key, SERVERS[key]["down"]
        else:
            server, url = pick_server(choice, custom_url)
            if not url:
                server, url = "cloudflare", SERVERS["cloudflare"]["down"]
        max_bytes = max(10, int(max_mb)) * 1024 * 1024
        phase("download")
        down, bdown, err = measure("down", url, seconds, max_bytes)
        up, bup, uerr = None, 0, ""
        if upload and down is not None:
            phase("upload")
            up, bup, uerr = measure("up", UPLOAD_URL, max(4, seconds - 2), max_bytes)
        return {"server": server, "down_mbps": round(down, 1) if down is not None else None,
                "up_mbps": round(up, 1) if up is not None else None,
                "bytes_down": bdown, "bytes_up": bup,
                "error": err if down is None else (("upload: " + uerr) if upload and up is None and uerr else "")}
    finally:
        with _lock:
            _running.update(active=False, phase="", started=0)
