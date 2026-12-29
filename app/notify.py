"""Notification channels. Each sender takes (config, title, text) and raises
on failure. Nothing is sent unless the user has added a channel."""
import base64
import hashlib
import hmac
import json
import smtplib
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

import db

TIMEOUT = 15

# kind -> list of (field, required, secret)
KINDS = {
    "ntfy": [("url", True, False), ("token", False, True), ("priority", False, False)],
    "gotify": [("url", True, False), ("token", True, True)],
    "telegram": [("bot_token", True, True), ("chat_id", True, False), ("api_url", False, False)],
    "bark": [("url", True, True)],
    "dingtalk": [("webhook", True, True), ("secret", False, True)],
    "feishu": [("webhook", True, True), ("secret", False, True)],
    "wecom": [("webhook", True, True)],
    "serverchan": [("sendkey", True, True)],
    "pushplus": [("token", True, True), ("topic", False, False)],
    "discord": [("webhook", True, True)],
    "slack": [("webhook", True, True)],
    "webhook": [("url", True, True), ("header_name", False, False), ("header_value", False, True)],
    "email": [("host", True, False), ("port", True, False), ("security", True, False),
              ("username", False, False), ("password", False, True),
              ("sender", True, False), ("to", True, False)],
}


class NotifyError(Exception):
    pass


def _post(url, data=None, headers=None, form=False):
    headers = dict(headers or {})
    headers.setdefault("User-Agent", "UplinkLog/1.0")
    if form:
        body = urllib.parse.urlencode(data or {}).encode()
        headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif isinstance(data, (bytes, bytearray)):
        body = bytes(data)
    else:
        body = json.dumps(data or {}, ensure_ascii=False).encode("utf-8")
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read(65536)
            return r.status, raw
    except urllib.error.HTTPError as e:
        detail = e.read(300).decode("utf-8", "replace")
        raise NotifyError("HTTP %d %s" % (e.code, detail.strip()[:200]))
    except urllib.error.URLError as e:
        raise NotifyError(str(e.reason)[:200])


def _check_json_code(raw, key, ok_values, msg_keys=("errmsg", "msg", "message")):
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError:
        return
    if key in data and data[key] not in ok_values:
        msg = next((str(data[k]) for k in msg_keys if k in data), "")
        raise NotifyError("%s=%s %s" % (key, data[key], msg))


def _http_url(url):
    url = (url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise NotifyError("the address must start with http:// or https://")
    return url


def send_ntfy(c, title, text):
    enc_title = title if title.isascii() else "=?UTF-8?B?%s?=" % base64.b64encode(title.encode()).decode()
    headers = {"Title": enc_title, "Tags": "satellite", "Content-Type": "text/plain; charset=utf-8"}
    if c.get("priority"):
        headers["Priority"] = str(c["priority"])
    if c.get("token"):
        headers["Authorization"] = "Bearer " + c["token"]
    _post(_http_url(c["url"]), text.encode("utf-8"), headers)


def send_gotify(c, title, text):
    url = _http_url(c["url"]).rstrip("/") + "/message"
    _post(url, {"title": title, "message": text, "priority": 5},
          {"X-Gotify-Key": c["token"]})


def send_telegram(c, title, text):
    api = (c.get("api_url") or "https://api.telegram.org").rstrip("/")
    url = "%s/bot%s/sendMessage" % (_http_url(api), c["bot_token"].strip())
    _, raw = _post(url, {"chat_id": c["chat_id"], "text": "%s\n\n%s" % (title, text),
                         "disable_web_page_preview": True})
    _check_json_code(raw, "ok", (True,), ("description",))


def send_bark(c, title, text):
    url = _http_url(c["url"]).rstrip("/")
    _, raw = _post(url, {"title": title, "body": text, "group": "UplinkLog"})
    _check_json_code(raw, "code", (200,))


def send_dingtalk(c, title, text):
    url = _http_url(c["webhook"])
    secret = (c.get("secret") or "").strip()
    if secret:
        ts = str(int(time.time() * 1000))
        sign = base64.b64encode(hmac.new(secret.encode(), ("%s\n%s" % (ts, secret)).encode(),
                                         hashlib.sha256).digest()).decode()
        url += ("&" if "?" in url else "?") + "timestamp=%s&sign=%s" % (ts, urllib.parse.quote(sign))
    _, raw = _post(url, {"msgtype": "text", "text": {"content": "%s\n%s" % (title, text)}})
    _check_json_code(raw, "errcode", (0,))


def send_feishu(c, title, text):
    body = {"msg_type": "text", "content": {"text": "%s\n%s" % (title, text)}}
    secret = (c.get("secret") or "").strip()
    if secret:
        ts = str(int(time.time()))
        key = ("%s\n%s" % (ts, secret)).encode()
        body["timestamp"] = ts
        body["sign"] = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode()
    _, raw = _post(_http_url(c["webhook"]), body)
    _check_json_code(raw, "code", (0,), ("msg",))


def send_wecom(c, title, text):
    _, raw = _post(_http_url(c["webhook"]), {"msgtype": "text", "text": {"content": "%s\n%s" % (title, text)}})
    _check_json_code(raw, "errcode", (0,))


def send_serverchan(c, title, text):
    key = c["sendkey"].strip()
    if key.startswith("sctp"):
        num = "".join(ch for ch in key[4:].split("t")[0] if ch.isdigit())
        url = "https://%s.push.ft07.com/send/%s.send" % (num, key)
    else:
        url = "https://sctapi.ftqq.com/%s.send" % key
    _, raw = _post(url, {"title": title[:32], "desp": text}, form=True)
    _check_json_code(raw, "code", (0,), ("message",))


def send_pushplus(c, title, text):
    body = {"token": c["token"].strip(), "title": title, "content": text, "template": "txt"}
    if c.get("topic"):
        body["topic"] = c["topic"]
    _, raw = _post("https://www.pushplus.plus/send", body)
    _check_json_code(raw, "code", (200,), ("msg",))


def send_discord(c, title, text):
    _post(_http_url(c["webhook"]), {"content": ("**%s**\n%s" % (title, text))[:1900]})


def send_slack(c, title, text):
    _post(_http_url(c["webhook"]), {"text": "*%s*\n%s" % (title, text)})


def send_webhook(c, title, text, event=None):
    headers = {}
    if c.get("header_name") and c.get("header_value"):
        headers[c["header_name"].strip()] = c["header_value"]
    payload = {"title": title, "message": text, "app": "UplinkLog"}
    if event:
        payload.update(event)
    _post(_http_url(c["url"]), payload, headers)


def send_email(c, title, text):
    port = int(c.get("port") or 587)
    sec = (c.get("security") or "starttls").lower()
    msg = EmailMessage()
    msg["Subject"] = title
    msg["From"] = c["sender"]
    rcpts = [a.strip() for a in c["to"].replace(";", ",").split(",") if a.strip()]
    msg["To"] = ", ".join(rcpts)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="uplinklog.local")
    msg.set_content(text)
    ctx = ssl.create_default_context()
    try:
        if sec == "ssl":
            s = smtplib.SMTP_SSL(c["host"], port, timeout=TIMEOUT, context=ctx)
        else:
            s = smtplib.SMTP(c["host"], port, timeout=TIMEOUT)
            if sec == "starttls":
                s.starttls(context=ctx)
        with s:
            if c.get("username"):
                s.login(c["username"], c.get("password") or "")
            s.send_message(msg, to_addrs=rcpts)
    except (smtplib.SMTPException, OSError) as e:
        raise NotifyError(str(e)[:200])


SENDERS = {
    "ntfy": send_ntfy, "gotify": send_gotify, "telegram": send_telegram, "bark": send_bark,
    "dingtalk": send_dingtalk, "feishu": send_feishu, "wecom": send_wecom,
    "serverchan": send_serverchan, "pushplus": send_pushplus, "discord": send_discord,
    "slack": send_slack, "webhook": send_webhook, "email": send_email,
}


def validate(kind, config):
    if kind not in KINDS:
        raise NotifyError("unknown channel type")
    clean = {}
    for field, required, _secret in KINDS[kind]:
        v = config.get(field, "")
        v = "" if v is None else str(v).strip()
        if required and not v:
            raise NotifyError("missing field: " + field)
        clean[field] = v
    for field in ("url", "webhook", "api_url"):
        if clean.get(field) and not clean[field].lower().startswith(("http://", "https://")):
            raise NotifyError("%s must start with http:// or https://" % field)
    if kind == "email" and clean["security"] not in ("none", "starttls", "ssl"):
        raise NotifyError("security must be none, starttls or ssl")
    return clean


def public_config(kind, config):
    """Config for the browser: secrets are replaced by a marker."""
    out = {}
    for field, _req, secret in KINDS.get(kind, []):
        v = config.get(field, "")
        out[field] = ("•" * 8 if v else "") if secret else v
    return out


def merge_secrets(kind, new, old):
    """Keep the stored secret when the browser sends back the marker."""
    for field, _req, secret in KINDS.get(kind, []):
        if secret and new.get(field, "") == "•" * 8:
            new[field] = old.get(field, "")
    return new


def send(channel, title, text, event=None):
    kind = channel["kind"]
    cfg = db.channel_config(channel)
    fn = SENDERS[kind]
    if kind == "webhook":
        fn(cfg, title, text, event)
    else:
        fn(cfg, title, text)


def dispatch(event_kind, title, text, event=None, quiet_errors=False, retries=0):
    """Send to every enabled channel subscribed to this event, in the background."""
    col = {"down": "on_down", "up": "on_up", "speed": "on_speed", "ip": "on_ip", "report": "on_report"}[event_kind]
    rows = db.q("SELECT * FROM channels WHERE enabled = 1 AND %s = 1" % col)
    if not rows:
        return

    def worker():
        for ch in rows:
            for attempt in range(retries + 1):
                try:
                    send(ch, title, text, event)
                    break
                except Exception as e:
                    if attempt < retries:
                        time.sleep(20)
                        continue
                    _failed(ch, e)

    def _failed(ch, e):
        # While the internet is down, channels on the internet cannot be
        # reached; that is expected and not worth an error entry.
        if not quiet_errors:
            db.add_event("notify_error", "%s: %s" % (ch["name"], str(e)[:200]))

    threading.Thread(target=worker, daemon=True, name="notify").start()
