/* UplinkLog web interface. Plain JavaScript, no build step, no external requests. */
(function () {
  "use strict";

  var LANGS = { "en": "English", "zh-CN": "简体中文", "zh-TW": "繁體中文" };
  var CAUSES = ["local", "line", "isp", "internet", "dns"];
  var lang = pickLang();
  var data = null;         // last /api/state
  var view = "overview";
  var pollTimer = null;
  var speedTimer = null;
  var chartRange = "24h";
  var outMonth = "";
  var repMonth = "";

  function pickLang() {
    var saved = localStorage.getItem("uplinklog.lang");
    if (saved && LANGS[saved]) return saved;
    var nav = navigator.languages || [navigator.language || "en"];
    for (var i = 0; i < nav.length; i++) {
      var l = String(nav[i]).toLowerCase();
      if (l.indexOf("zh") === 0) return (l.indexOf("tw") > 0 || l.indexOf("hk") > 0 || l.indexOf("mo") > 0 || l.indexOf("hant") > 0) ? "zh-TW" : "zh-CN";
      if (l.indexOf("en") === 0) return "en";
    }
    return "en";
  }

  function t(key, vars) {
    var dict = window.UL_I18N[lang] || window.UL_I18N.en;
    var s = dict[key];
    if (s === undefined) s = window.UL_I18N.en[key];
    if (s === undefined) s = key;
    if (vars) Object.keys(vars).forEach(function (k) { s = s.split("{" + k + "}").join(String(vars[k])); });
    return s;
  }

  // ------------------------------------------------------------ DOM helpers
  function h(tag, attrs) {
    var el = document.createElement(tag);
    attrs = attrs || {};
    Object.keys(attrs).forEach(function (k) {
      var v = attrs[k];
      if (v === null || v === undefined || v === false) return;
      if (k === "text") el.textContent = v;
      else if (k === "class") el.className = v;
      else if (k.slice(0, 2) === "on") el.addEventListener(k.slice(2), v);
      else if (k === "value") el.value = v;
      else if (k === "checked") el.checked = !!v;
      else el.setAttribute(k, v === true ? "" : v);
    });
    for (var i = 2; i < arguments.length; i++) add(el, arguments[i]);
    return el;
  }
  function add(el, c) {
    if (c === null || c === undefined || c === false) return;
    if (Array.isArray(c)) { c.forEach(function (x) { add(el, x); }); return; }
    el.appendChild(typeof c === "string" || typeof c === "number" ? document.createTextNode(String(c)) : c);
  }
  function svg(tag, attrs, text) {
    var el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    Object.keys(attrs || {}).forEach(function (k) { el.setAttribute(k, attrs[k]); });
    if (text !== undefined) el.textContent = text;
    return el;
  }
  function toast(msg, bad) {
    var el = document.getElementById("toast");
    el.textContent = msg;
    el.className = "show" + (bad ? " bad" : "");
    clearTimeout(toast._t);
    toast._t = setTimeout(function () { el.className = ""; }, bad ? 5000 : 2500);
  }

  // ------------------------------------------------------------ API
  function api(method, path, body) {
    var opts = { method: method, headers: { "X-Requested-With": "UplinkLog" }, credentials: "same-origin" };
    if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    return fetch(path, opts).then(function (r) {
      if (r.status === 401 && path !== "/api/login") { showLogin(); throw new Error("login"); }
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) { var e = new Error(j.error || ("HTTP " + r.status)); e.status = r.status; throw e; }
        return j;
      });
    });
  }
  function fail(e) { if (e && e.message !== "login") toast(t("error") + ": " + e.message, true); }

  // ------------------------------------------------------------ formatting
  function fmtDur(sec, full) {
    sec = Math.max(0, Math.round(sec || 0));
    var d = Math.floor(sec / 86400), hh = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
    var parts = [], sp = lang === "en" ? " " : "";
    if (d) parts.push(d + sp + t("days_short"));
    if (hh) parts.push(hh + sp + t("hours_short"));
    if (m) parts.push(m + sp + t("minutes_short"));
    if (s && (full || !parts.length)) parts.push(s + sp + t("seconds_short"));
    if (!parts.length) parts.push("0" + sp + t("seconds_short"));
    return parts.slice(0, 2).join(lang === "en" ? " " : "");
  }
  // All times are shown in the time zone of the NAS (Settings), so the report,
  // the charts and the notifications agree.
  function tzo(o) {
    if (data && data.timezone) { try { new Intl.DateTimeFormat("en", { timeZone: data.timezone }); o.timeZone = data.timezone; } catch (e) { /* unknown to this browser */ } }
    return o;
  }
  function fmtTime(ts) { return new Date(ts * 1000).toLocaleString(lang, tzo({ year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })); }
  function fmtClock(ts) { return new Date(ts * 1000).toLocaleTimeString(lang, tzo({ hour: "2-digit", minute: "2-digit" })); }
  function fmtDay(ts) { return new Date(ts * 1000).toLocaleDateString(lang, tzo({ month: "numeric", day: "numeric" })); }
  function pct(v, digits) {
    if (v === null || v === undefined) return "–";
    if (v >= 99.9995) return "100%";
    return v.toFixed(digits !== undefined ? digits : (v >= 99 ? 3 : 2)).replace(/0+$/, "").replace(/\.$/, "") + "%";
  }
  function ms(v) { return v === null || v === undefined ? "–" : (v < 1 ? "<1" : (v < 10 ? v.toFixed(1) : Math.round(v))) + " ms"; }
  function num(v) { return v >= 100 ? String(Math.round(v)) : v.toFixed(1); }
  function mbps(v) { return v === null || v === undefined ? "–" : (v >= 100 ? Math.round(v) : v.toFixed(1)) + " " + t("mbps"); }
  function monthLabel(m) {
    var p = m.split("-");
    return new Date(+p[0], +p[1] - 1, 1).toLocaleDateString(lang, { year: "numeric", month: "long" });
  }

  // ------------------------------------------------------------ login
  function showLogin() {
    stopPoll();
    closeAllDialogs();
    var app = document.getElementById("app");
    app.className = "";
    app.textContent = "";
    var err = h("div", { class: "err" });
    var user = h("input", { type: "text", name: "username", autocomplete: "username", value: "admin" });
    var pass = h("input", { type: "password", name: "password", autocomplete: "current-password" });
    var btn = h("button", { class: "primary", type: "submit", text: t("sign_in") });
    var form = h("form", {
      class: "login", onsubmit: function (ev) {
        ev.preventDefault();
        btn.disabled = true; err.textContent = "";
        api("POST", "/api/login", { username: user.value, password: pass.value })
          .then(function () { start(); })
          .catch(function (e) { err.textContent = e.message; btn.disabled = false; pass.select(); });
      }
    },
      h("div", { class: "brand" }, h("img", { src: "/static/icon.svg", alt: "" }), "UplinkLog"),
      h("p", { text: t("tagline") }),
      h("label", { text: t("username") }), user,
      h("label", { text: t("password") }), pass,
      btn, err,
      h("p", { class: "hint", text: t("login_hint") }),
      langSelect());
    app.appendChild(h("div", { class: "login-wrap" }, form));
    setTimeout(function () { pass.focus(); }, 50);
  }

  function langSelect() {
    var sel = h("select", {
      class: "lang", "aria-label": "Language", onchange: function () {
        lang = sel.value; localStorage.setItem("uplinklog.lang", lang);
        document.documentElement.lang = lang;
        if (data) render(); else showLogin();
      }
    });
    Object.keys(LANGS).forEach(function (k) { sel.appendChild(h("option", { value: k, text: LANGS[k] })); });
    sel.value = lang;
    return sel;
  }

  // ------------------------------------------------------------ shell
  function start() {
    document.documentElement.lang = lang;
    var hv = (location.hash || "").replace("#", "");
    if (["overview", "outages", "speed", "report"].indexOf(hv) >= 0) view = hv;
    load().then(function () { startPoll(); });
  }
  function load() {
    return api("GET", "/api/state").then(function (j) {
      data = j;
      if (!j.timezone_set && !load.tzTried) {
        // First visit: take the time zone of this browser, the NAS is usually in the same place.
        load.tzTried = true;
        var tz = "";
        try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { tz = ""; }
        if (tz && tz !== j.timezone) {
          return api("PUT", "/api/settings", { timezone: tz }).then(function () { return api("GET", "/api/state"); })
            .then(function (j2) { data = j2; render(); }, function () { render(); });
        }
      }
      render();
    }).catch(fail);
  }
  function refreshState() {
    return api("GET", "/api/state").then(function (j) {
      data = j;
      if (view === "overview") render(); else updateHeader();
    }).catch(fail);
  }
  function startPoll() {
    stopPoll();
    pollTimer = setInterval(function () { if (!document.hidden && !document.querySelector("dialog[open]")) refreshState(); }, 15000);
  }
  function stopPoll() { if (pollTimer) clearInterval(pollTimer); pollTimer = null; }

  function go(v) { view = v; history.replaceState(null, "", "#" + v); render(); }

  function statusKey() {
    if (!data) return "unknown";
    if (data.status === "offline") return "offline";
    if (data.status === "online" && data.fail_streak) return "unstable";
    return data.status === "online" ? "online" : "unknown";
  }

  function updateHeader() {
    var el = document.getElementById("hdr-status");
    if (!el) return;
    el.textContent = "";
    var k = statusKey();
    add(el, [h("span", { class: "dot " + k }), t("st_" + k)]);
  }

  function render() {
    var app = document.getElementById("app");
    app.className = "";
    var scrollY = window.scrollY;
    app.textContent = "";
    var tabs = h("nav", { class: "tabsbar" });
    ["overview", "outages", "speed", "report"].forEach(function (v) {
      tabs.appendChild(h("button", { class: view === v ? "on" : "", text: t("tab_" + v), onclick: function () { go(v); } }));
    });
    var top = h("header", { class: "top" }, h("div", { class: "top-inner" },
      h("div", { class: "brand" }, h("img", { src: "/static/icon.svg", alt: "" }), "UplinkLog"),
      h("span", { class: "hdr-status", id: "hdr-status" }),
      tabs,
      h("div", { class: "spacer" }),
      h("div", { class: "actions" },
        h("button", { text: t("notifications") + (data.channels ? " (" + data.channels + ")" : ""), onclick: openChannels }),
        h("button", { text: t("events"), onclick: openEvents }),
        h("button", { text: t("settings"), onclick: openSettings }),
        langSelect(),
        h("button", { class: "ghost", text: t("sign_out"), onclick: function () { api("POST", "/api/logout", {}).then(function () { data = null; showLogin(); }).catch(fail); } }))));
    app.appendChild(top);
    var main = h("main", { class: "view-" + view });
    app.appendChild(main);
    updateHeader();
    if (view === "overview") renderOverview(main);
    else if (view === "outages") renderOutages(main);
    else if (view === "speed") renderSpeed(main);
    else renderReport(main);
    main.appendChild(h("footer", { text: t("footer", { v: data.version }) }));
    window.scrollTo(0, scrollY);
  }

  // ------------------------------------------------------------ overview
  function renderOverview(main) {
    var now = Date.now() / 1000;
    var k = statusKey();
    var line2 = "";
    if (k === "online") line2 = data.since_kind === "online" ? t("online_for", { t: fmtDur(now - data.since) }) : t("online_since_start", { t: fmtDur(now - data.since) });
    else if (k === "offline") line2 = t("offline_since", { time: fmtClock(data.outage ? data.outage.started : data.since), t: fmtDur(now - (data.outage ? data.outage.started : data.since)) });
    else if (k === "unstable") line2 = t("unstable_text");
    else line2 = t("unknown_text");
    var checkBtn = h("button", {
      text: t("check_now"), onclick: function () {
        checkBtn.disabled = true; checkBtn.textContent = t("checking");
        api("POST", "/api/check", {}).then(function () { return load(); }).catch(fail).then(function () { checkBtn.disabled = false; });
      }
    });
    var banner = h("div", { class: "banner " + k },
      h("span", { class: "dot big " + k }),
      h("div", { class: "grow" },
        h("div", { class: "b1", text: t("st_" + k) }),
        h("div", { class: "b2", text: line2 }),
        k === "offline" && data.outage ? h("div", { class: "b3", text: t("cause") + ": " + t("c_" + data.outage.cause) }) : null),
      checkBtn);
    main.appendChild(banner);

    var ls = data.last_speed;
    var ip = data.public_ip_minutes ? (data.public_ip || "…") : t("ip_off");
    main.appendChild(h("div", { class: "stats" },
      stat(pct(data.today.uptime), t("today_uptime")),
      stat(String(data.d30.outages), t("outages_30")),
      stat(fmtDur(data.d30.downtime), t("offline_30")),
      stat(ms(data.round ? data.round.latency : null), t("latency_now")),
      stat(data.today.loss === null ? "–" : pct(data.today.loss, 2), t("loss_today")),
      stat(ls && ls.down_mbps !== null ? "↓" + num(ls.down_mbps) + (ls.up_mbps !== null ? "  ↑" + num(ls.up_mbps) : "") : "–", t("last_speed") + " · " + t("mbps"), ls ? fmtTime(ls.ts) : ""),
      stat(ip, t("public_ip"), null, "mono-v")));

    main.appendChild(pathCard());

    var tl = h("div");
    main.appendChild(h("section", { class: "card" }, h("h3", { text: t("timeline") }), tl, h("div", { class: "hint", text: t("timeline_hint") })));
    var chartBox = h("div");
    var tabs = h("div", { class: "tabs" });
    ["24h", "7d", "30d"].forEach(function (r) {
      tabs.appendChild(h("button", {
        class: chartRange === r ? "on" : "", text: t("r" + r), onclick: function () {
          chartRange = r;
          Array.prototype.forEach.call(tabs.children, function (b) { b.className = ""; });
          this.className = "on"; loadChart(chartBox);
        }
      }));
    });
    main.appendChild(h("section", { class: "card" }, h("div", { class: "card-head" }, h("h3", { text: t("chart_latency") }), tabs), chartBox,
      h("div", { class: "legend" }, h("span", { class: "lg lat" }), t("latency"), h("span", { class: "lg loss" }), t("loss"), h("span", { class: "lg out" }), t("st_offline"))));
    var daily = h("div");
    main.appendChild(h("section", { class: "card" }, h("h3", { text: t("daily_title") }), daily, h("div", { class: "hint", text: t("daily_hint") })));

    api("GET", "/api/history?range=24h").then(function (j) { tl.appendChild(timeline(j)); }).catch(fail);
    loadChart(chartBox);
    api("GET", "/api/daily?days=30").then(function (j) { daily.appendChild(dailyBars(j.days)); }).catch(fail);
  }

  function stat(v, k, sub, cls) {
    return h("div", { class: "stat" }, h("div", { class: "v " + (cls || ""), text: v }), h("div", { class: "k", text: k }), sub ? h("div", { class: "s", text: sub }) : null);
  }

  function pathCard() {
    var r = data.round || {};
    var p = data.path || {};
    var nodes = h("div", { class: "path" });
    function node(label, ip, state, rtt) {
      return h("div", { class: "node " + state },
        h("div", { class: "nl" }, h("span", { class: "dot " + (state === "ok" ? "online" : state === "bad" ? "offline" : "unknown") }), label),
        h("div", { class: "ni mono", text: ip || "" }),
        h("div", { class: "nr", text: rtt !== null && rtt !== undefined ? ms(rtt) : (state === "na" ? t("path_unknown") : state === "off" ? t("path_off") : state === "bad" ? t("fail") : "") }));
    }
    function arrow() { return h("div", { class: "arrow", text: "→" }); }
    nodes.appendChild(node(t("path_nas"), p.nas ? location.hostname : "", "ok", null));
    var rs = data.router_setting;
    var router = r.router;
    nodes.appendChild(arrow());
    nodes.appendChild(node(t("path_router"), router ? router.ip : (p.router ? p.router.ip : ""), rs === "off" ? "off" : router ? (router.ok ? "ok" : "bad") : "na", router && router.ok ? router.rtt : null));
    nodes.appendChild(arrow());
    var isp = r.isp;
    nodes.appendChild(node(t("path_isp"), isp ? isp.ip : (p.isp ? p.isp.ip : ""), rs === "off" ? "off" : isp ? (isp.ok ? "ok" : "bad") : "na", isp && isp.ok ? isp.rtt : null));
    nodes.appendChild(arrow());
    var tg = r.targets || [];
    var okN = tg.filter(function (x) { return x.ok; }).length;
    nodes.appendChild(node(t("path_internet"), tg.length ? okN + " / " + tg.length : "", !r.ts ? "na" : r.inet_ok ? "ok" : "bad", r.latency));

    var list = h("table", { class: "tbl compact" });
    var tb = h("tbody");
    tg.forEach(function (x) {
      tb.appendChild(h("tr", {}, h("td", {}, h("span", { class: "dot " + (x.ok ? "online" : "offline") })), h("td", { text: x.name }),
        h("td", { class: "hint", text: x.kind === "http" ? "HTTP" : x.kind === "tcp" ? "TCP" : (r.icmp ? "ping" : "TCP") }),
        h("td", { class: "num", text: x.ok ? ms(x.rtt) : t("fail") })));
    });
    (r.dns || []).forEach(function (x) {
      tb.appendChild(h("tr", {}, h("td", {}, h("span", { class: "dot " + (x.ok ? "online" : "offline") })), h("td", { text: x.name }),
        h("td", { class: "hint", text: "DNS" }), h("td", { class: "num", text: x.ok ? ms(x.rtt) : t("fail") })));
    });
    list.appendChild(tb);
    var detect = h("button", {
      class: "ghost small", text: t("detect_path"), onclick: function () {
        detect.disabled = true;
        api("POST", "/api/path", {}).then(function () { return api("POST", "/api/check", {}); }).then(load).catch(fail).then(function () { detect.disabled = false; });
      }
    });
    return h("section", { class: "card" },
      h("div", { class: "card-head" }, h("h3", { text: t("path_title") }), data.icmp ? detect : null),
      nodes,
      h("div", { class: "hint", text: data.icmp ? t("path_hint", { target: p.target || "1.1.1.1" }) : t("path_hint_noicmp") }),
      h("div", { class: "cols2" }, h("div", {}, h("h4", { text: t("targets") + " · " + t("dns") }), list)));
  }

  function timeline(j) {
    var slots = 288, W = 1000, H = 34;
    var now = Date.now() / 1000;
    var start = Math.floor(now / 300) * 300 - (slots - 1) * 300;
    var byT = {};
    j.points.forEach(function (p) { byT[p.t] = p; });
    var root = svg("svg", { viewBox: "0 0 " + W + " " + (H + 16), class: "timeline", preserveAspectRatio: "none", role: "img" });
    var w = W / slots;
    for (var i = 0; i < slots; i++) {
      var ts = start + i * 300;
      var p = byT[ts];
      var cls = !p ? "none" : p.ok >= 0.999 ? "ok" : p.ok <= 0.5 ? "bad" : "part";
      var r = svg("rect", { x: (i * w).toFixed(2), y: 0, width: Math.max(1, w - 0.6).toFixed(2), height: H, class: cls });
      if (p) r.appendChild(svg("title", {}, fmtClock(ts) + " · " + pct(p.ok * 100, 1) + (p.lat !== null ? " · " + ms(p.lat) : "")));
      root.appendChild(r);
    }
    for (var hh = 0; hh <= 24; hh += 6) {
      var ts2 = start + hh * 3600;
      if (hh === 24) ts2 = now;
      var x = (ts2 - start) / 300 * w;
      root.appendChild(svg("text", { x: hh === 0 ? 0 : hh === 24 ? W : x, y: H + 13, "text-anchor": hh === 0 ? "start" : hh === 24 ? "end" : "middle" }, fmtClock(ts2)));
    }
    return root;
  }

  function loadChart(box) {
    api("GET", "/api/history?range=" + chartRange).then(function (j) {
      box.textContent = "";
      box.appendChild(latencyChart(j));
    }).catch(fail);
  }

  function niceMax(v) {
    if (v <= 0) return 1;
    var p = Math.pow(10, Math.floor(Math.log10(v)));
    var n = v / p;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * p;
  }

  function latencyChart(j) {
    var W = 1000, H = 200, L = 44, R = 40, T = 22, B = 22;
    var now = Date.now() / 1000;
    var t0 = j.start, span = now - t0;
    var pts = j.points;
    if (pts.length && pts[0].t > t0) {
      t0 = Math.max(t0, pts[0].t - (j.range === "24h" ? 600 : 3600));
      if (now - t0 < 3600) t0 = now - 3600;
      span = now - t0;
    }
    var root = svg("svg", { viewBox: "0 0 " + W + " " + H, class: "chart", preserveAspectRatio: "none", role: "img" });
    if (!pts.length) { root.appendChild(svg("text", { x: W / 2, y: H / 2, "text-anchor": "middle" }, t("chart_empty"))); return root; }
    var maxLat = 1, maxLoss = 0;
    pts.forEach(function (p) { if (p.lat > maxLat) maxLat = p.lat; if (p.loss > maxLoss) maxLoss = p.loss; });
    maxLat = niceMax(maxLat * 1.1);
    var lossTop = Math.max(10, niceMax(maxLoss));
    function x(ts) { return L + (ts - t0) / span * (W - L - R); }
    function y(v) { return T + (1 - v / maxLat) * (H - T - B); }
    function yl(v) { return T + (1 - v / lossTop) * (H - T - B); }
    j.outages.forEach(function (o) {
      var a = x(Math.max(o.s, t0)), b = x(Math.min(o.e, now));
      root.appendChild(svg("rect", { x: a, y: T, width: Math.max(2, b - a), height: H - T - B, class: "out" }));
    });
    [0, 0.5, 1].forEach(function (f) {
      var yy = y(maxLat * f);
      root.appendChild(svg("line", { x1: L, x2: W - R, y1: yy, y2: yy, class: "grid-line" }));
      root.appendChild(svg("text", { x: L - 5, y: yy + 3, "text-anchor": "end" }, String(Math.round(maxLat * f))));
      root.appendChild(svg("text", { x: W - R + 5, y: yy + 3, "text-anchor": "start", class: "loss-t" }, Math.round(lossTop * f) + "%"));
    });
    var step = span <= 2 * 3600 ? 900 : span <= 8 * 3600 ? 3600 : span <= 86400 ? 4 * 3600 : span <= 7 * 86400 ? 86400 : 5 * 86400;
    for (var s = Math.ceil(t0 / step) * step; s < now; s += step) {
      root.appendChild(svg("text", { x: x(s), y: H - 6, "text-anchor": "middle" }, span <= 86400 ? fmtClock(s) : fmtDay(s)));
    }
    var bw = Math.max(1.5, (W - L - R) / (span / (j.range === "24h" ? 300 : 3600)) * 0.8);
    pts.forEach(function (p) {
      if (p.loss > 0) {
        var yy = yl(Math.min(p.loss, lossTop));
        root.appendChild(svg("rect", { x: x(p.t), y: yy, width: bw, height: H - B - yy, class: "lossbar" }));
      }
    });
    var path = "", prevT = null;
    var gap = j.range === "24h" ? 900 : 3 * 3600;
    pts.forEach(function (p) {
      if (p.lat === null || p.lat === undefined) { prevT = null; return; }
      var cmd = (prevT === null || p.t - prevT > gap) ? "M" : "L";
      path += cmd + x(p.t).toFixed(1) + " " + y(p.lat).toFixed(1) + " ";
      prevT = p.t;
    });
    if (path) root.appendChild(svg("path", { d: path, class: "lat" }));
    root.appendChild(svg("text", { x: 4, y: 11 }, "ms"));
    return root;
  }

  function dailyBars(days) {
    var W = 1000, H = 120, B = 20, T = 8;
    var maxMin = 1;
    days.forEach(function (d) { maxMin = Math.max(maxMin, d.downtime / 60); });
    maxMin = niceMax(maxMin);
    var root = svg("svg", { viewBox: "0 0 " + W + " " + H, class: "daily", preserveAspectRatio: "none", role: "img" });
    var w = W / days.length;
    days.forEach(function (d, i) {
      var mins = d.downtime / 60;
      var hh = mins > 0 ? Math.max(3, (H - B - T) * mins / maxMin) : 0;
      var cls = !d.monitored ? "none" : mins > 0 ? "bad" : "ok";
      var r = svg("rect", { x: i * w + 2, y: cls === "bad" ? H - B - hh : H - B - 3, width: w - 4, height: cls === "bad" ? hh : 3, class: cls });
      r.appendChild(svg("title", {}, d.date + " · " + (d.monitored ? pct(d.uptime) + " · " + fmtDur(d.downtime) + " · " + d.outages + "×" : "–")));
      root.appendChild(r);
      if (i % 5 === 0 || i === days.length - 1) root.appendChild(svg("text", { x: i * w + w / 2, y: H - 5, "text-anchor": "middle" }, fmtDay(d.start)));
    });
    root.appendChild(svg("text", { x: 4, y: T + 8 }, Math.round(maxMin) + " " + t("minutes_short")));
    return root;
  }

  // ------------------------------------------------------------ outages
  function monthSelect(current, months, onchange, withLatest) {
    var sel = h("select", { class: "lang", "aria-label": t("month"), onchange: function () { onchange(sel.value); } });
    if (withLatest) sel.appendChild(h("option", { value: "", text: t("all_recent") }));
    months.forEach(function (m) { sel.appendChild(h("option", { value: m, text: monthLabel(m) })); });
    sel.value = current;
    return sel;
  }

  function renderOutages(main) {
    var box = h("section", { class: "card" });
    main.appendChild(box);
    api("GET", "/api/outages" + (outMonth ? "?month=" + outMonth : "")).then(function (j) {
      box.appendChild(h("div", { class: "card-head" }, h("h3", { text: t("out_title") }),
        monthSelect(outMonth, j.months, function (v) { outMonth = v; render(); }, true),
        h("a", { class: "pill", href: "/api/export/outages.csv?month=" + (outMonth || j.months[0] || ""), download: "", text: t("download_csv") })));
      if (!j.outages.length) { box.appendChild(h("p", { class: "hint", text: t("out_none") })); return; }
      var tb = h("tbody");
      j.outages.forEach(function (o) {
        tb.appendChild(h("tr", {},
          h("td", {}, h("span", { class: "dot " + (o.ended ? "unknown" : "offline") }), " ", fmtTime(o.started)),
          h("td", { text: o.ended ? fmtTime(o.ended) : t("ongoing") }),
          h("td", { class: "num", text: fmtDur(o.duration, true) }),
          h("td", {}, h("span", { class: "cause " + o.cause, text: t("cs_" + o.cause) }), o.gap ? h("div", { class: "hint", text: t("gap") }) : null),
          h("td", { class: "note" }, o.note ? h("span", { text: o.note }) : null, " ",
            h("button", { class: "ghost small", text: "✎", "aria-label": t("add_note"), title: t("add_note"), onclick: function () { editNote(o); } }))));
      });
      box.appendChild(h("div", { class: "scroll" }, h("table", { class: "tbl" },
        h("thead", {}, h("tr", {}, h("th", { text: t("out_start") }), h("th", { text: t("out_end") }), h("th", { class: "num", text: t("out_dur") }), h("th", { text: t("out_cause") }), h("th", { text: t("out_note") }))), tb)));
    }).catch(fail);
  }

  function editNote(o) {
    var inp = h("input", { type: "text", value: o.note || "", maxlength: "300" });
    var d = dialog(t("note_title"), h("form", { onsubmit: function (e) { e.preventDefault(); save(); } }, h("p", { class: "hint", text: fmtTime(o.started) + " · " + fmtDur(o.duration, true) + " · " + t("cs_" + o.cause) }), inp, h("div", { class: "hint", text: t("note_hint") })),
      [h("button", { text: t("cancel"), onclick: function () { d.close(); } }), h("button", { class: "primary", text: t("save"), onclick: save })]);
    function save() { api("PUT", "/api/outages/" + o.id, { note: inp.value }).then(function () { d.close(); render(); }).catch(fail); }
    setTimeout(function () { inp.focus(); }, 50);
  }

  // ------------------------------------------------------------ speed
  function renderSpeed(main) {
    var head = h("section", { class: "card" });
    var chartCard = h("section", { class: "card" });
    var listCard = h("section", { class: "card" });
    main.appendChild(head); main.appendChild(chartCard); main.appendChild(listCard);
    Promise.all([api("GET", "/api/speedtests?days=90"), api("GET", "/api/settings")]).then(function (res) {
      var j = res[0], s = res[1];
      var st = h("span", { class: "hint" });
      var run = h("button", {
        class: "primary", text: t("sp_run"), onclick: function () {
          run.disabled = true;
          api("POST", "/api/speedtest", {}).then(function () { watchSpeed(st, run); }).catch(function (e) { run.disabled = false; fail(e); });
        }
      });
      var hours = s.speed_hours ? s.speed_hours.split(",").join(", ") : "";
      head.appendChild(h("div", { class: "card-head" }, h("h3", { text: t("sp_title") }), run, st));
      head.appendChild(h("p", { class: "hint", text: hours ? t("sp_hint", { hours: hours, mb: s.speed_max_mb }) : t("sp_hint_off") }));
      if (j.status.active) { run.disabled = true; watchSpeed(st, run); }
      var tests = j.tests.slice();
      chartCard.appendChild(h("h3", { text: t("sp_chart") }));
      chartCard.appendChild(speedChart(tests, data.contract_down));
      chartCard.appendChild(h("div", { class: "legend" }, h("span", { class: "lg down" }), t("sp_down"), h("span", { class: "lg up" }), t("sp_up"),
        data.contract_down ? [h("span", { class: "lg plan" }), t("sp_plan") + " " + mbps(data.contract_down)] : null));
      if (!tests.length) { listCard.appendChild(h("p", { class: "hint", text: t("sp_none") })); return; }
      var tb = h("tbody");
      tests.reverse().slice(0, 100).forEach(function (x) {
        tb.appendChild(h("tr", {},
          h("td", { text: fmtTime(x.ts) }),
          h("td", { class: "num", text: x.down_mbps !== null ? mbps(x.down_mbps) : t("sp_failed") }),
          h("td", { class: "num", text: mbps(x.up_mbps) }),
          h("td", { class: "num", text: ms(x.ping_ms) }),
          h("td", { text: (j.servers[x.server] || x.server) + (x.error ? " · " + x.error : "") }),
          h("td", { class: "hint", text: t("tr_" + x.trigger) })));
      });
      listCard.appendChild(h("div", { class: "card-head" }, h("h3", { text: t("sp_title") }),
        h("a", { class: "pill", href: "/api/export/speedtests.csv?month=" + new Date().toISOString().slice(0, 7), download: "", text: t("download_csv") })));
      listCard.appendChild(h("div", { class: "scroll" }, h("table", { class: "tbl" },
        h("thead", {}, h("tr", {}, h("th", { text: t("sp_when") }), h("th", { class: "num", text: t("sp_down") }), h("th", { class: "num", text: t("sp_up") }),
          h("th", { class: "num", text: t("sp_ping") }), h("th", { text: t("sp_server") }), h("th", { text: t("sp_trigger") }))), tb)));
    }).catch(fail);
  }

  function watchSpeed(st, run) {
    clearInterval(speedTimer);
    function tick() {
      api("GET", "/api/speedtests?days=1").then(function (j) {
        if (j.status.active) { st.textContent = t("sp_running", { p: t("ph_" + (j.status.phase || "select")) }); return; }
        clearInterval(speedTimer); speedTimer = null;
        st.textContent = ""; run.disabled = false;
        if (view === "speed") { load(); }
      }).catch(function (e) { clearInterval(speedTimer); fail(e); });
    }
    tick();
    speedTimer = setInterval(tick, 1500);
  }

  function speedChart(tests, plan) {
    var W = 1000, H = 200, L = 52, R = 12, T = 22, B = 22;
    var root = svg("svg", { viewBox: "0 0 " + W + " " + H, class: "chart", preserveAspectRatio: "none", role: "img" });
    var good = tests.filter(function (x) { return x.down_mbps !== null; });
    if (!good.length) { root.appendChild(svg("text", { x: W / 2, y: H / 2, "text-anchor": "middle" }, t("chart_empty"))); return root; }
    var now = Date.now() / 1000;
    var t0 = Math.max(now - 90 * 86400, good[0].ts - 3600), span = Math.max(3600, now - t0);
    var max = plan || 1;
    good.forEach(function (x) { max = Math.max(max, x.down_mbps || 0, x.up_mbps || 0); });
    max = niceMax(max * 1.08);
    function x(ts) { return L + (ts - t0) / span * (W - L - R); }
    function y(v) { return T + (1 - v / max) * (H - T - B); }
    [0, 0.5, 1].forEach(function (f) {
      var yy = y(max * f);
      root.appendChild(svg("line", { x1: L, x2: W - R, y1: yy, y2: yy, class: "grid-line" }));
      root.appendChild(svg("text", { x: L - 5, y: yy + 3, "text-anchor": "end" }, String(Math.round(max * f))));
    });
    if (plan) root.appendChild(svg("line", { x1: L, x2: W - R, y1: y(plan), y2: y(plan), class: "plan" }));
    var step = span <= 86400 ? 4 * 3600 : span <= 7 * 86400 ? 86400 : span <= 31 * 86400 ? 5 * 86400 : 15 * 86400;
    for (var s = Math.ceil(t0 / step) * step; s < now; s += step) root.appendChild(svg("text", { x: x(s), y: H - 6, "text-anchor": "middle" }, span <= 86400 ? fmtClock(s) : fmtDay(s)));
    ["down_mbps", "up_mbps"].forEach(function (k) {
      var d = "";
      good.forEach(function (p) { if (p[k] !== null) d += (d ? "L" : "M") + x(p.ts).toFixed(1) + " " + y(p[k]).toFixed(1) + " "; });
      if (d) root.appendChild(svg("path", { d: d, class: k === "down_mbps" ? "sp-down" : "sp-up" }));
      good.forEach(function (p) {
        if (p[k] === null) return;
        var c = svg("circle", { cx: x(p.ts), cy: y(p[k]), r: 3.2, class: k === "down_mbps" ? "pt-down" : "pt-up" });
        c.appendChild(svg("title", {}, fmtTime(p.ts) + " · " + mbps(p[k])));
        root.appendChild(c);
      });
    });
    root.appendChild(svg("text", { x: 4, y: 11 }, t("mbps")));
    return root;
  }

  // ------------------------------------------------------------ report
  function renderReport(main) {
    var box = h("div", { class: "report" });
    main.appendChild(box);
    api("GET", "/api/report" + (repMonth ? "?month=" + repMonth : "")).then(function (r) {
      repMonth = r.month;
      var s = r.summary;
      box.appendChild(h("div", { class: "card-head noprint" },
        monthSelect(r.month, r.months, function (v) { repMonth = v; render(); }, false),
        h("div", { class: "spacer" }),
        h("a", { class: "pill", href: "/api/export/outages.csv?month=" + r.month, download: "", text: t("download_csv") + " · " + t("tab_outages") }),
        h("button", { class: "primary", text: t("rp_print"), onclick: function () { window.print(); } })));
      var paper = h("section", { class: "card paper" });
      box.appendChild(paper);
      paper.appendChild(h("div", { class: "rp-head" },
        h("img", { src: "/static/icon.svg", alt: "" }),
        h("div", {}, h("h2", { text: t("rp_title") + " · " + monthLabel(r.month) }),
          h("div", { class: "hint", text: t("rp_generated", { t: fmtTime(r.generated), v: data.version }) }))));
      var firstDay = r.days.filter(function (d) { return d.monitored; })[0];
      if (!s.monitored) { paper.appendChild(h("p", { text: t("rp_nodata") })); return; }
      if (firstDay && firstDay.day > 1) paper.appendChild(h("p", { class: "hint", text: t("rp_partial", { d: fmtDay(firstDay.start) }) }));
      paper.appendChild(h("div", { class: "stats rp" },
        stat(pct(s.uptime), t("rp_uptime")),
        stat(String(s.outages), t("rp_outages")),
        stat(fmtDur(s.downtime, true), t("rp_downtime")),
        stat(s.outages ? fmtDur(s.longest, true) : "–", t("rp_longest")),
        stat(ms(s.latency), t("rp_latency")),
        stat(s.loss === null ? "–" : pct(s.loss, 2), t("rp_loss")),
        stat(String(s.blips), t("rp_blips"), t("rp_blips_hint")),
        stat(fmtDur(s.monitored), t("rp_monitored"))));
      if (s.speed_tests) {
        paper.appendChild(h("div", { class: "stats rp" },
          stat(String(s.speed_tests), t("rp_speed")),
          stat(mbps(s.down_avg), t("rp_down_avg")),
          stat(mbps(s.down_min), t("rp_down_min")),
          stat(mbps(s.up_avg), t("rp_up_avg")),
          r.contract_down ? stat(mbps(r.contract_down), t("rp_plan")) : null,
          r.contract_down ? stat(String(s.below_contract), t("rp_below")) : null));
      }
      // causes
      var causeRow = h("div", { class: "causes" });
      CAUSES.forEach(function (c) {
        if (s.by_cause[c]) causeRow.appendChild(h("span", { class: "cause " + c }, t("cs_" + c) + " · " + fmtDur(s.by_cause[c], true)));
      });
      if (s.downtime) paper.appendChild(h("div", {}, h("h4", { text: t("rp_causes") }), causeRow));
      // hours
      paper.appendChild(h("h4", { text: t("rp_hours") }));
      paper.appendChild(hourChart(r.hours));
      // days
      paper.appendChild(h("h4", { text: t("rp_days") }));
      var tb = h("tbody");
      var firstIdx = r.days.indexOf(firstDay);
      r.days.slice(Math.max(0, firstIdx)).forEach(function (d) {
        tb.appendChild(h("tr", { class: d.monitored ? "" : "dim" },
          h("td", { text: fmtDay(d.start) }),
          h("td", { class: "num", text: d.monitored ? pct(d.uptime) : "–" }),
          h("td", { class: "num", text: d.outages ? String(d.outages) : "" }),
          h("td", { class: "num", text: d.downtime ? fmtDur(d.downtime, true) : "" }),
          h("td", { class: "num", text: ms(d.latency) }),
          h("td", { class: "num", text: d.loss === null ? "–" : pct(d.loss, 2) }),
          h("td", { class: "num", text: d.down_avg !== null ? mbps(d.down_avg) : "" }),
          h("td", { class: "num", text: d.up_avg !== null ? mbps(d.up_avg) : "" })));
      });
      paper.appendChild(h("div", { class: "scroll" }, h("table", { class: "tbl days" },
        h("thead", {}, h("tr", {}, h("th", { text: t("rp_day") }), h("th", { class: "num", text: t("rp_uptime") }), h("th", { class: "num", text: t("rp_outages") }),
          h("th", { class: "num", text: t("rp_downtime") }), h("th", { class: "num", text: t("rp_latency") }), h("th", { class: "num", text: t("rp_loss") }),
          h("th", { class: "num", text: t("sp_down") }), h("th", { class: "num", text: t("sp_up") }))), tb)));
      // outages
      paper.appendChild(h("h4", { text: t("rp_list") }));
      if (!r.outages.length) paper.appendChild(h("p", { class: "hint", text: t("rp_none") }));
      else {
        var ob = h("tbody");
        r.outages.forEach(function (o) {
          ob.appendChild(h("tr", {}, h("td", { text: fmtTime(o.started) }), h("td", { text: o.ended ? fmtTime(o.ended) : t("ongoing") }),
            h("td", { class: "num", text: fmtDur(o.duration, true) }), h("td", { text: t("cs_" + o.cause) + (o.gap ? " *" : "") }), h("td", { text: o.note || "" })));
        });
        paper.appendChild(h("div", { class: "scroll" }, h("table", { class: "tbl" },
          h("thead", {}, h("tr", {}, h("th", { text: t("out_start") }), h("th", { text: t("out_end") }), h("th", { class: "num", text: t("out_dur") }), h("th", { text: t("out_cause") }), h("th", { text: t("out_note") }))), ob)));
        if (r.outages.some(function (o) { return o.gap; })) paper.appendChild(h("p", { class: "hint", text: "* " + t("gap") }));
      }
      if (r.ip_changes) paper.appendChild(h("p", { class: "hint", text: t("rp_ipchanges") + ": " + r.ip_changes }));
    }).catch(fail);
  }

  function hourChart(hours) {
    var W = 1000, H = 110, B = 18, T = 8;
    var max = 1;
    hours.forEach(function (x) { max = Math.max(max, x.count); });
    var root = svg("svg", { viewBox: "0 0 " + W + " " + H, class: "daily", preserveAspectRatio: "none", role: "img" });
    var w = W / 24;
    hours.forEach(function (x, i) {
      var hh = x.count ? Math.max(3, (H - B - T) * x.count / max) : 2;
      var r = svg("rect", { x: i * w + 3, y: H - B - hh, width: w - 6, height: hh, class: x.count ? "bad" : "ok" });
      r.appendChild(svg("title", {}, i + ":00 · " + x.count + "× · " + fmtDur(x.downtime)));
      root.appendChild(r);
      if (x.count) root.appendChild(svg("text", { x: i * w + w / 2, y: H - B - hh - 3, "text-anchor": "middle" }, String(x.count)));
      root.appendChild(svg("text", { x: i * w + w / 2, y: H - 4, "text-anchor": "middle" }, String(i)));
    });
    return root;
  }

  // ------------------------------------------------------------ dialogs
  function dialog(title, body, buttons, wide) {
    var dlg = h("dialog", { class: wide ? "wide" : "" });
    var close = function () { dlg.close(); };
    dlg.addEventListener("close", function () { dlg.remove(); });
    dlg.appendChild(h("div", { class: "dlg-head" }, h("h3", { text: title }), h("button", { class: "ghost", "aria-label": t("cancel"), text: "✕", onclick: close })));
    var bodyEl = h("div", { class: "dlg-body" }, body);
    dlg.appendChild(bodyEl);
    if (buttons && buttons.length) dlg.appendChild(h("div", { class: "dlg-foot" }, buttons));
    document.body.appendChild(dlg);
    dlg.showModal();
    return { dlg: dlg, close: close, body: bodyEl };
  }
  function closeAllDialogs() { Array.prototype.forEach.call(document.querySelectorAll("dialog"), function (d) { d.close(); }); }
  function field(label, input, hint) {
    return h("div", { class: "field" }, h("label", { text: label }), input, hint ? h("div", { class: "hint", text: hint }) : null);
  }

  // ------------------------------------------------------------ channels
  var FIELD_TYPES = { token: "password", bot_token: "password", secret: "password", sendkey: "password", password: "password", header_value: "password", webhook: "password" };
  var PLACEHOLDERS = {
    ntfy: { url: "http://192.168.1.10:8090/internet" }, gotify: { url: "http://192.168.1.10:8080" },
    bark: { url: "https://api.day.app/YOUR_KEY" }, telegram: { chat_id: "123456789" },
    dingtalk: { webhook: "https://oapi.dingtalk.com/robot/send?access_token=…" },
    feishu: { webhook: "https://open.feishu.cn/open-apis/bot/v2/hook/…" },
    wecom: { webhook: "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…" },
    email: { port: "587", security: "starttls" }
  };
  var FLAGS = ["on_down", "on_up", "on_speed", "on_ip", "on_report"];

  function openChannels() {
    var box = h("div");
    var d = dialog(t("channels_title"), box, null);
    var kinds = {};
    function refresh() {
      api("GET", "/api/channels").then(function (j) {
        kinds = j.kinds;
        box.textContent = "";
        box.appendChild(h("p", { class: "hint", text: t("channels_intro") }));
        if (!j.channels.length) box.appendChild(h("p", { text: t("no_channels") }));
        var ul = h("ul", { class: "list" });
        j.channels.forEach(function (c) {
          var res = h("span", { class: "hint" });
          ul.appendChild(h("li", {},
            h("span", { class: "dot " + (c.enabled ? "online" : "unknown") }),
            h("div", { class: "grow" }, h("div", { text: c.name }), h("div", { class: "sub", text: t("k_" + c.kind) })),
            res,
            h("button", {
              text: t("test"), onclick: function (e) {
                var b = e.target; b.disabled = true; res.textContent = "…";
                api("POST", "/api/channels/" + c.id + "/test", {}).then(function (r) {
                  b.disabled = false; res.textContent = r.ok ? t("test_ok") : t("test_fail", { e: r.error });
                }).catch(function (er) { b.disabled = false; res.textContent = ""; fail(er); });
              }
            }),
            h("button", { text: t("edit"), onclick: function () { editChannel(c, kinds, refresh); } }),
            h("button", {
              class: "danger", text: t("delete"), onclick: function () {
                if (!confirm(t("delete_confirm", { name: c.name }))) return;
                api("DELETE", "/api/channels/" + c.id).then(refresh).catch(fail);
              }
            })));
        });
        box.appendChild(ul);
        var sel = h("select", { class: "lang" });
        Object.keys(kinds).forEach(function (k) { sel.appendChild(h("option", { value: k, text: t("k_" + k) })); });
        box.appendChild(h("div", { class: "toolbar" }, sel, h("button", { class: "primary", text: t("add_channel"), onclick: function () { editChannel({ kind: sel.value }, kinds, refresh); } })));
      }).catch(fail);
    }
    d.dlg.addEventListener("close", load);
    refresh();
  }

  function editChannel(c, kinds, done) {
    var isNew = !c.id;
    var cfg = c.config || {};
    var name = h("input", { type: "text", value: c.name || t("k_" + c.kind), maxlength: "60" });
    var inputs = {};
    var form = h("form", { onsubmit: function (e) { e.preventDefault(); save(); } }, field(t("name"), name));
    (kinds[c.kind] || []).forEach(function (fname) {
      var input;
      if (fname === "security") {
        input = h("select", {}, h("option", { value: "starttls", text: "STARTTLS" }), h("option", { value: "ssl", text: "SSL/TLS" }), h("option", { value: "none", text: "—" }));
        input.value = cfg[fname] || "starttls";
      } else {
        input = h("input", { type: FIELD_TYPES[fname] || "text", value: cfg[fname] || (isNew && PLACEHOLDERS[c.kind] && fname === "port" ? PLACEHOLDERS[c.kind].port : ""), placeholder: (PLACEHOLDERS[c.kind] || {})[fname] || "", autocomplete: "off" });
      }
      inputs[fname] = input;
      form.appendChild(field(t("f_" + fname), input));
    });
    var flags = {};
    var flagRow = h("div", { class: "flags" });
    FLAGS.forEach(function (k) {
      flags[k] = h("input", { type: "checkbox", checked: isNew ? true : !!c[k] });
      flagRow.appendChild(h("label", { class: "check" }, flags[k], t(k)));
    });
    var enabled = h("input", { type: "checkbox", checked: isNew ? true : !!c.enabled });
    form.appendChild(h("section", { class: "block" }, flagRow, h("label", { class: "check" }, enabled, t("enabled"))));
    form.appendChild(h("button", { type: "submit", hidden: true }));
    var d = dialog(t("k_" + c.kind), form, [
      h("button", { text: t("cancel"), onclick: function () { d.close(); } }),
      h("button", { class: "primary", text: t("save"), onclick: save })]);
    function save() {
      var payload = { kind: c.kind, name: name.value, config: {}, enabled: enabled.checked };
      Object.keys(inputs).forEach(function (k) { payload.config[k] = inputs[k].value; });
      Object.keys(flags).forEach(function (k) { payload[k] = flags[k].checked; });
      var req = isNew ? api("POST", "/api/channels", payload) : api("PUT", "/api/channels/" + c.id, payload);
      req.then(function () { d.close(); toast(t("saved")); done(); }).catch(fail);
    }
  }

  // ------------------------------------------------------------ settings
  function openSettings() {
    var box = h("div");
    var d = dialog(t("settings_title"), box, null, true);
    d.dlg.addEventListener("close", load);
    api("GET", "/api/settings").then(function (s) {
      function num(k, min, max) { return h("input", { type: "number", min: String(min), max: String(max), value: s[k] }); }
      function chk(k) { return h("input", { type: "checkbox", checked: s[k] === "1" }); }
      var f = {
        interval: num("interval", 10, 600), timeout: num("timeout", 1, 10), failures: num("failures", 1, 20),
        targets: h("textarea", { rows: "7", spellcheck: "false", class: "mono" }),
        dns_names: h("input", { type: "text", value: s.dns_names }),
        router: h("input", { type: "text", value: s.router, placeholder: "auto" }),
        speed_hours: h("input", { type: "text", value: s.speed_hours, placeholder: "4,21" }),
        speed_server: h("select", {}),
        speed_custom_url: h("input", { type: "text", value: s.speed_custom_url, placeholder: "https://…" }),
        speed_seconds: num("speed_seconds", 3, 30), speed_max_mb: num("speed_max_mb", 10, 5000), speed_upload: chk("speed_upload"),
        contract_down: num("contract_down", 0, 100000), contract_up: num("contract_up", 0, 100000), speed_alert_pct: num("speed_alert_pct", 0, 100),
        public_ip_minutes: num("public_ip_minutes", 0, 1440), hide_ip: chk("hide_ip"),
        daily_report: chk("daily_report"), monthly_report: chk("monthly_report"), report_hour: num("report_hour", 0, 23),
        retention_days: num("retention_days", 30, 1000),
        timezone: h("input", { type: "text", value: s.timezone, placeholder: s.env_timezone || "UTC" }),
        language: h("select", {}, h("option", { value: "", text: t("lang_en") }), h("option", { value: "zh-CN", text: "简体中文" }), h("option", { value: "zh-TW", text: "繁體中文" }))
      };
      f.targets.value = s.targets;
      f.speed_server.appendChild(h("option", { value: "auto", text: t("srv_auto") }));
      Object.keys(s.servers).forEach(function (k) { f.speed_server.appendChild(h("option", { value: k, text: s.servers[k] })); });
      f.speed_server.appendChild(h("option", { value: "custom", text: t("srv_custom") }));
      f.speed_server.value = s.speed_server;
      f.language.value = s.language;
      function saveAll() {
        var payload = {};
        Object.keys(f).forEach(function (k) { payload[k] = f[k].type === "checkbox" ? (f[k].checked ? "1" : "0") : f[k].value; });
        return api("PUT", "/api/settings", payload).then(function () { toast(t("saved")); }).catch(fail);
      }
      function row() { return h("div", { class: "row" }, Array.prototype.slice.call(arguments)); }
      box.appendChild(h("section", { class: "block" }, h("h4", { text: t("s_checks") }),
        row(field(t("interval"), f.interval), field(t("timeout"), f.timeout), field(t("failures"), f.failures)),
        field(t("s_targets"), f.targets, t("targets_hint")),
        h("div", { class: "toolbar" }, h("button", { class: "small", text: t("reset_targets"), onclick: function () { f.targets.value = s.default_targets; } })),
        row(field(t("dns_names"), f.dns_names, t("dns_hint", { r: (s.resolvers || []).join(", ") })), field(t("router"), f.router, t("router_hint")))));
      box.appendChild(h("section", { class: "block" }, h("h4", { text: t("s_speed") }),
        row(field(t("speed_hours"), f.speed_hours), field(t("speed_server"), f.speed_server)),
        field(t("speed_custom_url"), f.speed_custom_url),
        row(field(t("speed_seconds"), f.speed_seconds), field(t("speed_max_mb"), f.speed_max_mb)),
        h("label", { class: "check" }, f.speed_upload, t("speed_upload")),
        row(field(t("contract_down"), f.contract_down), field(t("contract_up"), f.contract_up), field(t("speed_alert_pct"), f.speed_alert_pct))));
      box.appendChild(h("section", { class: "block" }, h("h4", { text: t("s_ip") }),
        row(field(t("public_ip_minutes"), f.public_ip_minutes), h("div", { class: "field" }, h("label", { text: "\u00a0" }), h("label", { class: "check" }, f.hide_ip, t("hide_ip"))))));
      box.appendChild(h("section", { class: "block" }, h("h4", { text: t("s_reports") }),
        h("label", { class: "check" }, f.daily_report, t("daily_report")),
        h("label", { class: "check" }, f.monthly_report, t("monthly_report")),
        row(field(t("report_hour"), f.report_hour), field(t("msg_language"), f.language))));
      box.appendChild(h("section", { class: "block" }, h("h4", { text: t("s_general") }),
        row(field(t("timezone"), f.timezone, t("timezone_hint", { z: s.env_timezone || "UTC" })), field(t("retention"), f.retention_days))));
      box.appendChild(h("div", { class: "toolbar sticky" }, h("div", { class: "spacer" }), h("button", { class: "primary", text: t("save"), onclick: saveAll })));

      var cur = h("input", { type: "password", autocomplete: "current-password" });
      var nw = h("input", { type: "password", autocomplete: "new-password", minlength: "10" });
      box.appendChild(h("section", { class: "block" }, h("h4", { text: t("change_password") }),
        row(field(t("current_password"), cur), field(t("new_password"), nw)),
        h("div", { class: "toolbar" }, h("button", {
          text: t("change_password"), onclick: function () {
            api("POST", "/api/password", { current: cur.value, new: nw.value }).then(function () { cur.value = ""; nw.value = ""; toast(t("password_changed")); }).catch(fail);
          }
        }))));
      var fileIn = h("input", { type: "file", accept: "application/json,.json", hidden: true });
      fileIn.addEventListener("change", function () {
        var file = fileIn.files[0];
        if (!file) return;
        file.text().then(function (txt) {
          var parsed;
          try { parsed = JSON.parse(txt); } catch (e) { toast(t("error"), true); return; }
          api("POST", "/api/import", parsed).then(function (j) { toast(t("imported", { s: j.settings, c: j.channels })); d.close(); }).catch(fail);
        });
      });
      box.appendChild(h("section", { class: "block" }, h("h4", { text: t("backup") }),
        h("div", { class: "hint", text: t("backup_hint") }),
        h("div", { class: "toolbar" }, h("a", { href: "/api/export", class: "pill", download: "uplinklog-settings.json", text: t("export") }),
          h("button", { text: t("import"), onclick: function () { fileIn.click(); } }), fileIn)));
    }).catch(fail);
  }

  // ------------------------------------------------------------ events
  function openEvents() {
    var box = h("div");
    dialog(t("events"), box, null);
    api("GET", "/api/events").then(function (j) {
      if (!j.events.length) { box.appendChild(h("p", { class: "hint", text: t("no_events") })); return; }
      var ul = h("ul", { class: "list" });
      j.events.forEach(function (e) {
        ul.appendChild(h("li", {}, h("span", { class: "ev-kind " + e.kind, text: t("ev_" + e.kind) }),
          h("div", { class: "grow" }, h("div", { text: e.text }), h("div", { class: "sub", text: fmtTime(e.ts) }))));
      });
      box.appendChild(ul);
    }).catch(fail);
  }

  // ------------------------------------------------------------ boot
  document.addEventListener("visibilitychange", function () { if (!document.hidden && data && view === "overview") refreshState(); });
  document.addEventListener("DOMContentLoaded", start);
})();
