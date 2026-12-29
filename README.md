<p align="center"><img src="app/static/icon.svg" width="96" alt="UplinkLog icon"></p>

# UplinkLog

**A logbook for your internet connection.** UplinkLog runs on an always-on NAS (written for TerraMaster TOS 7), checks the home internet connection every 30 seconds, records every outage with its start, end and likely cause, keeps latency, packet loss and speed-test history, and gives you a monthly report you can print or hand to your provider.

It is a small, original Python application for people whose connection "drops sometimes" and who want proof of when, how long and where.

[简体中文说明](#简体中文)

![Overview](docs/screenshots/01-overview.png)

## What it does

- **Logs every outage.** Several internet targets (ping, TCP or HTTP; defaults include AliDNS, DNSPod, Cloudflare and Google) are checked every 30 seconds. The connection counts as down only when *all* targets fail for a set number of checks in a row, so one slow server does not create false alarms. While a failure is being confirmed it checks every 10 seconds, so start and end times are accurate.
- **Tells you where it broke.** UplinkLog traces the route from the NAS to the internet once a day and after every outage, finds your home router and the provider's first hop, and asks both whether they still answer on every check. Each outage is put down to the **home network** (router silent), the **broadband line** (router fine, provider hop silent), the **provider network** (line fine, internet unreachable) or **DNS** (internet fine, names do not resolve).
- **Speed tests on a schedule.** Download and upload with four parallel streams, at the hours you choose (default 04:00 and 21:00, off-peak and evening peak). Servers: Cloudflare, Alibaba Cloud, Tsinghua TUNA or USTC mirrors, your own address, or automatic (the fastest). A data limit per test keeps the usage predictable. Enter your plan's speed to see how often you get less than you pay for.
- **Monthly report.** Uptime, number and total length of outages, the longest one, offline time by cause, outages by hour of day (evening problems stand out), day-by-day table, latency, packet loss and speed. Print it or save it as PDF; outages and speed tests also export to CSV.
- **Notifications.** When the connection comes back (with the outage length and cause), slow speed tests, public IP changes, and optional daily and monthly summaries. ntfy, Gotify, Telegram, Bark, DingTalk, Feishu/Lark, WeCom, ServerChan, PushPlus, Discord, Slack, email (SMTP) and a generic JSON webhook. While the internet is down only channels inside your home network (a self-hosted ntfy or Gotify, a local mail server) can deliver the first "connection lost" message.
- **Public IP watch.** Notices when your provider gives you a new public address (useful for DDNS and port forwarding). The address can be hidden on screen.
- **Notes on outages.** Add a repair ticket number or what you found to any outage.
- **Three languages.** English, Simplified Chinese and Traditional Chinese for the interface and the notifications.

## Screenshots

| | |
|---|---|
| ![Outages](docs/screenshots/02-outages.png) | ![Speed tests](docs/screenshots/03-speed.png) |
| ![Monthly report](docs/screenshots/04-report.png) | ![Settings](docs/screenshots/06-settings.png) |
| ![Chinese interface](docs/screenshots/08-overview-zh.png) | ![Phone](docs/screenshots/09-phone.png) |

The full monthly report: [04b-report-full.png](docs/screenshots/04b-report-full.png).

## Install on a TerraMaster NAS

Install **UplinkLog** from the TOS 7 App Center, then open it from the desktop (port 18256).

The administrator password is generated on first start and written to
`DockerAppData/plainkit-uplinklog/login/admin-password.txt` (user name `admin`). Change it under **Settings → Password**. Forgot it? Create an empty file named `reset-password` in the same folder and restart the app; a new password is written there.

## Run with Docker anywhere else

```yaml
services:
  uplinklog:
    image: plainkit/uplinklog:1.0.0
    container_name: uplinklog
    restart: unless-stopped
    user: "1000:1000"
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    ports:
      - "18256:8080"
    volumes:
      - ./data:/data
      - ./login:/login
```

No extra rights are needed: ping uses unprivileged ICMP sockets, which Docker allows by default (`net.ipv4.ping_group_range`). On systems that forbid them, UplinkLog falls back to TCP checks; the router can then be watched by entering its address in Settings, and the provider hop is not checked.

## What it sends where

- The check targets you configure (by default four public DNS servers by ping and two "generate_204" connectivity pages by HTTP), every 30 seconds. About 1 KB per check round.
- DNS lookups of the names you configure, through the NAS's own DNS server.
- Speed tests to the chosen server, at the scheduled hours only, up to the data limit you set (default 300 MB each way).
- The public IP address check every 10 minutes (myip.ipip.net, api.ipify.org, icanhazip.com or ifconfig.me, first that answers). Set the interval to 0 to turn it off.
- The notification services you add. Nothing else: no telemetry, no update check, and the web interface loads nothing from outside.

## Security

- All data stays in the `data` folder (one SQLite database).
- Runs as an unprivileged user (UID 1000) with a read-only root file system and no Linux capabilities. It needs no access to the Docker socket, shared folders or the host network.
- Passwords are stored as scrypt hashes; sessions are HttpOnly SameSite=Strict cookies; state-changing requests need a custom header, so other web sites cannot trigger them; login attempts are rate limited.
- Notification secrets are never sent back to the browser. The settings backup does contain them: keep it private.

## Development

Plain Python 3 standard library, no third-party packages; the web interface is plain HTML, CSS and JavaScript without a build step.

```
app/server.py   web server, JSON API, login
app/engine.py   check rounds, outage detection, schedules, notifications
app/probe.py    ping, hop probes, TCP, HTTP, DNS, route tracing, public IP
app/speed.py    download and upload speed test
app/report.py   statistics and the monthly report
app/notify.py   notification channels
app/db.py       SQLite storage
app/static/     web interface (index.html, app.js, i18n.js, style.css)
tests/          unit and API tests:  python -m unittest discover -s tests
```

Build a multi-architecture image:

```
docker buildx build --platform linux/amd64,linux/arm64 -t plainkit/uplinklog:1.0.0 --push .
```

Bug reports and ideas: [GitHub Issues](https://github.com/xietoutou/uplinklog/issues).

## License

MIT, see [LICENSE](LICENSE).

---

## 简体中文

**家里宽带的断网记录本。** UplinkLog 运行在常年开机的 NAS 上（为 TerraMaster TOS 7 编写），每 30 秒检测一次家里的外网连接，记录每次断网的开始、结束时间和可能的原因，保存延迟、丢包和测速历史，并生成可以打印、也可以拿给运营商看的月度报告。

- **记录每次断网**：每 30 秒检测多个外网目标（ping、TCP 或 HTTP，默认包括阿里 DNS、DNSPod、Cloudflare 和 Google），只有所有目标连续失败指定次数才算断网，不会因为某一台服务器慢而误报；确认期间每 10 秒复查一次，开始和结束时间更准确。
- **判断断在哪一段**：每天以及每次断网后追踪一次从 NAS 到外网的路由，找出家用路由器和运营商第一跳，每次检测都确认它们是否还在响应。每次断网都会归类为**家庭网络**（路由器无响应）、**宽带线路**（路由器正常、运营商第一跳无响应）、**运营商网络**（线路正常但连不上外网）或 **DNS**（能上网但无法解析域名）。
- **定时测速**：4 路并发测下载和上传，默认每天 4 点和 21 点（闲时和晚高峰）各测一次；可选 Cloudflare、阿里云镜像、清华 TUNA、中科大镜像、自定义地址或自动选最快的服务器；每次测速有流量上限。填写套餐速率后可以看到有多少次没跑满。
- **月度报告**：在线率、断网次数和总时长、最长一次、按原因统计、按小时分布（晚高峰问题一目了然）、每日明细、延迟、丢包和网速；可打印或保存为 PDF，断网记录和测速结果可导出 CSV。
- **通知**：网络恢复（附断网时长和原因）、网速偏低、公网 IP 变化，以及可选的日报和月报。支持钉钉、飞书、企业微信、Server 酱、PushPlus、Bark、ntfy、Gotify、Telegram、Discord、Slack、邮件和通用 Webhook。断网期间只有局域网内的渠道（自建 ntfy、Gotify 或本地邮件服务器）能收到「已断网」消息。
- **公网 IP 监测**：运营商更换公网地址时提醒（方便 DDNS 和端口转发用户），界面上可以隐藏地址。
- **断网备注**：可以给每次断网加备注，例如报修单号。
- **三种语言**：界面和通知支持英文、简体中文、繁体中文。

安装后从 TOS 桌面打开（端口 18256）。管理员用户名 `admin`，首次启动生成的密码在 `DockerAppData/plainkit-uplinklog/login/admin-password.txt`。忘记密码时，在同一文件夹新建名为 `reset-password` 的空文件并重启应用即可生成新密码。

所有数据只保存在 NAS 上，没有任何统计上报。应用以普通用户（UID 1000）运行，根文件系统只读，不需要任何特权，也不访问 Docker 套接字、共享文件夹或主机网络。
