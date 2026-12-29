"""Network probes: ping (unprivileged ICMP, TCP as fallback), hop probes with a
limited TTL, HTTP, DNS over UDP, the network path and the public address.

Unprivileged ICMP sockets (SOCK_DGRAM + IPPROTO_ICMP) need no capability:
Docker allows them for every group through net.ipv4.ping_group_range. When
they are not available, a TCP connection attempt is used instead; a refused
connection still proves that the host answered.
"""
import ipaddress
import os
import random
import select
import socket
import struct
import time
import http.client as httpc
import ssl
from urllib.parse import urlsplit

IP_RECVERR = 11
ICMP_ECHO_REPLY = 0
ICMP_UNREACH = 3
ICMP_TIME_EXCEEDED = 11
UA = "UplinkLog/1.0"

_icmp_ok = None


def _checksum(b):
    if len(b) % 2:
        b += b"\0"
    s = sum(struct.unpack("!%dH" % (len(b) // 2), b))
    s = (s >> 16) + (s & 0xFFFF)
    s += s >> 16
    return (~s) & 0xFFFF


def echo_packet(seq, payload=b"uplinklog-probe!"):
    hdr = struct.pack("!BBHHH", 8, 0, 0, 0, seq)
    return struct.pack("!BBHHH", 8, 0, _checksum(hdr + payload), 0, seq) + payload


def icmp_available():
    global _icmp_ok
    if _icmp_ok is None:
        try:
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP).close()
            _icmp_ok = True
        except OSError:
            _icmp_ok = False
    return _icmp_ok


def _parse_errqueue(sock):
    """Read one queued ICMP error: (type, offender address)."""
    try:
        _data, anc, _flags, _addr = sock.recvmsg(512, 512, socket.MSG_ERRQUEUE)
    except OSError:
        return None, None
    for level, typ, d in anc:
        if level == socket.IPPROTO_IP and typ == IP_RECVERR and len(d) >= 24:
            _errno, _origin, etype, _code = struct.unpack("=IBBB", d[:7])
            return etype, socket.inet_ntoa(d[20:24])
    return None, None


def icmp(host, timeout=2.0, ttl=None):
    """Send one echo request. Returns dict(ok, rtt, kind, from).

    kind: 'reply' (echo reply), 'ttl' (time exceeded from a hop on the way),
    'unreach', 'timeout' or 'error'.
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP)
    except OSError as e:
        return {"ok": False, "rtt": None, "kind": "error", "from": None, "error": str(e)}
    try:
        s.setsockopt(socket.IPPROTO_IP, IP_RECVERR, 1)
        if ttl:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, int(ttl))
        seq = random.randint(1, 65000)
        t0 = time.monotonic()
        try:
            s.sendto(echo_packet(seq), (host, 0))
        except OSError as e:
            return {"ok": False, "rtt": None, "kind": "unreach", "from": None, "error": str(e)}
        end = t0 + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return {"ok": False, "rtt": None, "kind": "timeout", "from": None}
            r, _w, x = select.select([s], [], [s], left)
            if not r and not x:
                return {"ok": False, "rtt": None, "kind": "timeout", "from": None}
            rtt = (time.monotonic() - t0) * 1000.0
            try:
                data, addr = s.recvfrom(2048)
            except OSError:
                etype, offender = _parse_errqueue(s)
                if etype == ICMP_TIME_EXCEEDED:
                    return {"ok": True, "rtt": rtt, "kind": "ttl", "from": offender}
                if etype is None:
                    continue
                return {"ok": False, "rtt": None, "kind": "unreach", "from": offender}
            if len(data) >= 8 and data[0] == ICMP_ECHO_REPLY and struct.unpack("!H", data[6:8])[0] == seq:
                return {"ok": True, "rtt": rtt, "kind": "reply", "from": addr[0]}
    finally:
        s.close()


def tcp(host, port, timeout=2.0):
    """TCP connect. A refused connection also counts: the host answered."""
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            pass
        return {"ok": True, "rtt": (time.monotonic() - t0) * 1000.0, "kind": "tcp"}
    except ConnectionRefusedError:
        return {"ok": True, "rtt": (time.monotonic() - t0) * 1000.0, "kind": "refused"}
    except socket.timeout:
        return {"ok": False, "rtt": None, "kind": "timeout"}
    except OSError as e:
        return {"ok": False, "rtt": None, "kind": "error", "error": str(e)[:120]}


def ping(host, timeout=2.0):
    if icmp_available():
        return icmp(host, timeout)
    for port in (53, 443, 80):
        r = tcp(host, port, timeout)
        if r["ok"] or r["kind"] == "timeout":
            return r
    return r


def http_get(url, timeout=3.0):
    """Any HTTP answer counts as reachable. rtt = time to the response head."""
    u = urlsplit(url)
    port = u.port or (443 if u.scheme == "https" else 80)
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    t0 = time.monotonic()
    try:
        if u.scheme == "https":
            c = httpc.HTTPSConnection(u.hostname, port, timeout=timeout, context=ssl.create_default_context())
        else:
            c = httpc.HTTPConnection(u.hostname, port, timeout=timeout)
        try:
            c.request("GET", path, headers={"User-Agent": UA, "Connection": "close"})
            r = c.getresponse()
            rtt = (time.monotonic() - t0) * 1000.0
            r.read(4096)
            return {"ok": True, "rtt": rtt, "kind": "http", "code": r.status}
        finally:
            c.close()
    except (OSError, httpc.HTTPException) as e:
        kind = "timeout" if isinstance(e, socket.timeout) else "error"
        return {"ok": False, "rtt": None, "kind": kind, "error": str(e)[:120]}


# ---------------------------------------------------------------- DNS

def dns_query(name, qtype=1):
    qid = random.randint(0, 65535)
    hdr = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    qname = b"".join(bytes([len(p)]) + p.encode("idna") for p in name.strip(".").split(".")) + b"\0"
    return qid, hdr + qname + struct.pack("!HH", qtype, 1)


def dns_answer(data, qid):
    """(rcode, answer count) of a reply, or None when it is not ours."""
    if len(data) < 12:
        return None
    rid, flags, _qd, an, _ns, _ar = struct.unpack("!HHHHHH", data[:12])
    if rid != qid or not flags & 0x8000:
        return None
    return flags & 0x000F, an


def resolvers():
    out = []
    try:
        with open("/etc/resolv.conf", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver":
                    out.append(parts[1])
    except OSError:
        pass
    return [r for r in out if ":" not in r][:2] or ["127.0.0.11"]


def dns(name, server=None, timeout=2.0):
    """Ask the system resolver (or the given server) for the A record of name."""
    servers = [server] if server else resolvers()
    qid, pkt = dns_query(name)
    t0 = time.monotonic()
    socks = []
    try:
        for srv in servers:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setblocking(False)
            try:
                s.sendto(pkt, (srv, 53))
            except OSError:
                s.close()
                continue
            socks.append(s)
        end = t0 + timeout
        while socks:
            left = end - time.monotonic()
            if left <= 0:
                break
            ready, _w, _x = select.select(socks, [], [], left)
            if not ready:
                break
            for s in ready:
                try:
                    data = s.recv(4096)
                except OSError:
                    socks.remove(s)
                    s.close()
                    continue
                ans = dns_answer(data, qid)
                if ans is None:
                    continue
                rcode, count = ans
                if rcode in (0, 3):
                    return {"ok": True, "rtt": (time.monotonic() - t0) * 1000.0, "kind": "dns", "answers": count}
                return {"ok": False, "rtt": None, "kind": "dns_error", "error": "rcode %d" % rcode}
        return {"ok": False, "rtt": None, "kind": "timeout"}
    finally:
        for s in socks:
            s.close()


# ---------------------------------------------------------------- path

def default_gateway():
    """The container's default gateway: on a NAS, the NAS itself."""
    try:
        with open("/proc/net/route", encoding="ascii") as f:
            for line in f.readlines()[1:]:
                p = line.split()
                if len(p) >= 3 and p[1] == "00000000":
                    return socket.inet_ntoa(struct.pack("<L", int(p[2], 16)))
    except (OSError, ValueError):
        pass
    return ""


def is_private(ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_private and a not in ipaddress.ip_network("100.64.0.0/10")


def trace(target, max_hops=8, timeout=1.5):
    """Hops on the way to target: list of addresses ('' when a hop is silent)."""
    hops = []
    for ttl in range(1, max_hops + 1):
        seen = ""
        for _ in range(2):
            r = icmp(target, timeout, ttl=ttl)
            if r["ok"]:
                seen = r["from"] or ""
                break
        hops.append(seen)
        if seen == target:
            break
    return hops


def classify_path(hops, target):
    """Pick the home router and the first provider hop from a trace.

    hop 1 is the container's gateway (the NAS). The router is the last private
    address before the first public one; the provider hop is that first
    non-private address (a carrier-grade NAT address counts as provider).
    """
    router = isp = None
    first_public = None
    for i, ip in enumerate(hops):
        if ip and ip != target and not is_private(ip):
            first_public = i
            break
    limit = first_public if first_public is not None else len(hops)
    for i in range(limit - 1, 0, -1):  # skip hop 1 (index 0): that is the NAS
        if hops[i] and is_private(hops[i]):
            router = {"ip": hops[i], "ttl": i + 1}
            break
    if first_public is not None:
        isp = {"ip": hops[first_public], "ttl": first_public + 1}
    return router, isp


def hop_alive(target, ttl, timeout=2.0):
    """Probe a hop by sending to target with a TTL that expires at that hop."""
    r = icmp(target, timeout, ttl=ttl)
    if r["ok"] and r["kind"] == "ttl":
        return r
    if r["ok"]:  # reached the target already: the hop is certainly alive
        return r
    return {"ok": False, "rtt": None, "kind": r["kind"]}


# ---------------------------------------------------------------- public address

IP_SERVICES = [
    "https://myip.ipip.net/s",
    "https://api.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://ifconfig.me/ip",
]


def public_ip(timeout=5.0):
    services = IP_SERVICES[:]
    for url in services:
        u = urlsplit(url)
        try:
            c = httpc.HTTPSConnection(u.hostname, 443, timeout=timeout, context=ssl.create_default_context())
            try:
                c.request("GET", u.path or "/", headers={"User-Agent": UA, "Accept": "text/plain"})
                r = c.getresponse()
                body = r.read(200).decode("ascii", "replace").strip()
            finally:
                c.close()
            if r.status == 200:
                ipaddress.IPv4Address(body)
                return body
        except (OSError, httpc.HTTPException, ValueError):
            continue
    return ""


# ---------------------------------------------------------------- targets

def parse_targets(text):
    """One target per line: an IP or host name (ping), host:port (TCP) or
    an http(s):// address. Anything after a space is the display name."""
    out = []
    errors = []
    for n, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        spec, _, name = line.partition(" ")
        name = name.strip()[:40]
        if spec.lower().startswith(("http://", "https://")):
            u = urlsplit(spec)
            if not u.hostname:
                errors.append(n)
                continue
            out.append({"kind": "http", "url": spec, "name": name or u.hostname})
            continue
        host, port = spec, None
        if spec.count(":") == 1:
            host, port = spec.split(":")
            if not port.isdigit() or not 0 < int(port) < 65536:
                errors.append(n)
                continue
            port = int(port)
        if not host or len(host) > 253 or "." not in host.strip(".") or \
                not all(ch.isalnum() or ch in ".-_" for ch in host):
            errors.append(n)
            continue
        if port:
            out.append({"kind": "tcp", "host": host, "port": port, "name": name or "%s:%d" % (host, port)})
        else:
            out.append({"kind": "ping", "host": host, "name": name or host})
    return out, errors


def run_target(t, timeout):
    if t["kind"] == "http":
        return http_get(t["url"], timeout)
    host = t["host"]
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        try:
            host = socket.gethostbyname(host)
        except OSError:
            return {"ok": False, "rtt": None, "kind": "dns_error"}
    if t["kind"] == "tcp":
        return tcp(host, t["port"], timeout)
    return ping(host, timeout)


def first_ip_target(targets):
    for t in targets:
        if t["kind"] == "ping":
            try:
                ipaddress.IPv4Address(t["host"])
                return t["host"]
            except ValueError:
                continue
    return "1.1.1.1"
