"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pct = (v) => (v == null ? "—" : Math.round(v * 100) + "%");
const sevOf = (v, w, c) => (v == null ? "ok" : v >= c ? "crit" : v >= w ? "warn" : "ok");
const mbps = (bps) => (bps == null ? "—" : ((bps * 8) / 1e6).toFixed(bps * 8 >= 1e8 ? 0 : 1));
const gb = (b) => (b == null ? "—" : b >= 1e9 ? (b / 1e9).toFixed(1) + " G" : Math.round(b / 1e6) + " M");
const dur = (s) => { if (s == null) return "—"; s = Math.max(0, s); if (s < 90) return Math.round(s) + " s"; if (s < 5400) return Math.round(s / 60) + " min"; if (s < 172800) return Math.round(s / 3600) + " h"; return (s / 86400).toFixed(1) + " d"; };
const ago = (us) => (us ? dur(Date.now() / 1000 - us / 1e6) : "");
const L = (url, html) => (url ? `<a href="${esc(url)}" target="_blank" rel="noopener">${html}</a>` : html);

// ---- theme: auto / dark / light, remembered per browser
const THEMES = ["auto", "dark", "light"];
function applyTheme(t) {
  if (t === "auto") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.setAttribute("data-theme", t);
  $("theme").textContent = t;
}
let theme = "auto";
try { theme = localStorage.getItem("opsdash-theme") || "auto"; } catch (e) {}
applyTheme(theme);
$("theme").addEventListener("click", () => {
  theme = THEMES[(THEMES.indexOf(theme) + 1) % THEMES.length];
  applyTheme(theme);
  try { localStorage.setItem("opsdash-theme", theme); } catch (e) {}
});

const bar = (label, v, w = 0.85, c = 0.92) => {
  const s = sevOf(v, w, c);
  return `<div class="br"><span>${esc(label)}</span><div class="bar ${s}"><i style="width:${Math.min(100, (v || 0) * 100).toFixed(1)}%"></i></div><span class="mono ${s === "ok" ? "" : s}">${pct(v)}</span></div>`;
};

function renderAttention(st) {
  const a = st.attention || [];
  const crit = a.filter((x) => x.sev === "crit").length, warn = a.filter((x) => x.sev === "warn").length;
  const kuma = (st.tiles.sites?.monitors || []).length, alerts = st.tiles.alerts?.total || 0;
  const pills = [];
  if (crit) pills.push(`<span class="pill crit">${crit} critical</span>`);
  if (warn) pills.push(`<span class="pill warn">${warn} warning${warn > 1 ? "s" : ""}</span>`);
  pills.push(`<span class="pill">${kuma} monitors · ${alerts} alerts armed</span>`);
  $("pills").innerHTML = pills.join("");
  $("attention").classList.toggle("hot", crit > 0);
  $("att-list").innerHTML = a.length
    ? `<div class="list">${a.map((x) => `<div class="r att ${x.sev}"><span class="txt"><b class="${x.sev}">${x.sev.toUpperCase()}</b>${L(x.link, esc(x.text))}</span><span class="mono">${ago(x.since)}</span></div>`).join("")}</div>`
    : `<div class="allgood">Nothing needs you. All checks normal.</div>`;
}

function renderPushes(st) {
  const g = st.tiles.gotify || {};
  const n = g.count24 ?? 0;
  // more than ~2 an hour on average means something is too chatty
  $("push-sub").innerHTML = L(st.links?.gotify, `<span class="${n > 48 ? "warn" : "ok"}">${n} from ${g.sources ?? 0} sources</span>`);
  const groups = g.groups || [];
  $("push").innerHTML = groups.length
    ? `<table><thead><tr><th>noisiest</th><th class="n">count</th><th class="n">last</th></tr></thead><tbody>${groups.map((x) => `<tr><td>${esc(x.source)}</td><td class="n ${x.n >= 6 ? "warn" : ""}">${x.n}</td><td class="n">${ago(x.last)}</td></tr>`).join("")}</tbody></table><div class="mono dim">amber = 6+ repeats in 24 h: likely flapping, tune the alert</div>`
    : `<div class="allgood">No pushes in 24 h.</div>`;
}

function renderIrc(st) {
  const t = st.tiles.irc || {}, i = t.ircd, z = t.znc;
  if (!i) { $("irc-sub").innerHTML = `<span class="crit">no data</span>`; $("irc").innerHTML = ""; return; }
  const ok = i.ircd_running && i.uplink_up;
  $("irc-sub").innerHTML = `<span class="${ok ? "ok" : "crit"}">${i.ircd_running ? (i.uplink_up ? "linked" : "no uplink") : "ircd down"} · up ${dur(i.ircd_uptime_s)}</span>`;
  const nets = t.networks || [];
  $("irc").innerHTML = `
    <div class="big">
      <div><div class="mono dim">clients</div><div class="v">${(i.clients_tls || 0) + (i.clients_plain || 0)}</div></div>
      <div><div class="mono dim">TLS</div><div class="v">${Math.round(((i.clients_tls || 0) / Math.max(1, (i.clients_tls || 0) + (i.clients_plain || 0))) * 100)}%</div></div>
      <div><div class="mono dim">hub rtt</div><div class="v">${i.uplink_rtt_ms == null ? "—" : Math.round(i.uplink_rtt_ms)} <small>ms</small></div></div>
    </div>
    <div class="r"><span>ZNC</span><span class="mono ${z && z.networks_connected < z.networks_configured ? "warn" : ""}">${z ? `${z.networks_connected}/${z.networks_configured} networks · ${z.clients_attached} clients attached` : "no data"}</span></div>
    <div class="sites">${nets.map((n) => `<span class="${n.up ? "" : "crit"}"><i class="dot ${n.up ? "" : "crit"}"></i>${esc(n.name)}${n.rtt ? ` <span class="mono dim">${Math.round(n.rtt)} ms</span>` : ""}</span>`).join("")}</div>
    <div class="mono dim">ircd ${i.ircd_rss_mb?.toFixed(1)} MB · ${i.ircd_open_fds} fds</div>`;
}

function renderSuzy(st) {
  const h = (st.tiles.hosts?.rows || []).find((r) => r.host === "suzy") || {};
  const s = st.tiles.suzy || {}, m = st.tiles.hosts?.suzy_mounts || {};
  const t = s.cpu_temp;
  $("suzy-sub").innerHTML = h.stale ? `<span class="crit">no data</span>` : `<span class="ok">reporting</span>`;
  const dt = s.disk_temps || {};
  $("suzy").innerHTML = `
    <div class="big">
      <div><div class="mono dim">CPU</div><div class="v ${sevOf(h.cpu, .85, .95)}">${pct(h.cpu)}</div></div>
      <div><div class="mono dim">MEM</div><div class="v ${sevOf(h.mem, .9, .95)}">${pct(h.mem)}</div></div>
      <div><div class="mono dim">CPU °F</div><div class="v ${t >= 95 ? "crit" : t >= 85 ? "warn" : ""}">${t == null ? "—" : Math.round(t * 9 / 5 + 32)}</div></div>
    </div>
    <div class="list">
      ${["disk1", "disk2", "disk3"].map((d) => bar(d, m["/mnt/" + d])).join("")}
      ${bar("cache", m["/mnt/cache"])}
    </div>
    <div class="mono dim">disk °F ${["parity", "disk1", "disk2", "disk3", "cache", "cache2"].filter((k) => dt[k] != null).map((k) => `${k} <span class="${dt[k] >= 60 ? "crit" : dt[k] >= 55 ? "warn" : ""}">${Math.round(dt[k] * 9 / 5 + 32)}</span>`).join(" · ")}</div>`;
}

function renderHosts(st) {
  const rows = st.tiles.hosts?.rows || [];
  const up = rows.filter((r) => !r.stale).length;
  $("hosts-sub").innerHTML = L(st.links?.beszel, `<span class="${up < rows.length ? "warn" : "ok"}">${up} / ${rows.length} reporting</span>`);
  $("hosts").innerHTML = `<table><thead><tr><th>host</th><th class="n">cpu</th><th class="n">mem</th><th class="n">disk</th></tr></thead><tbody>${rows.map((r) => r.stale
    ? `<tr><td>${esc(r.host)}</td><td colspan="3" class="n ${r.sleepy ? "" : "crit"}" style="width:auto">${r.sleepy ? "asleep" : "silent"} · ${dur(r.age_s)}</td></tr>`
    : `<tr><td>${esc(r.host)}</td><td class="n ${sevOf(r.cpu, .85, .95)}">${pct(r.cpu)}</td><td class="n ${sevOf(r.mem, .9, .95)}">${pct(r.mem)}</td><td class="n ${sevOf(r.disk, .85, .92)}">${pct(r.disk)}</td></tr>`).join("")}</tbody></table>`;
}

function spark(points) {
  if (!points || points.length < 2) return "";
  const vs = points.map((p) => p.rx || 0), max = Math.max(...vs, 1);
  const pts = vs.map((v, i) => `${((i / (vs.length - 1)) * 360).toFixed(1)},${(46 - (v / max) * 42).toFixed(1)}`).join(" ");
  return `<svg class="spark" viewBox="0 0 360 48" preserveAspectRatio="none" role="img" aria-label="WAN download over 24 hours, peak ${mbps(max)} Mb/s"><polyline points="${pts}"/></svg><div class="r mono dim"><span>24 h ↓</span><span>peak ${mbps(max)} Mb/s</span></div>`;
}

function renderUnifi(st) {
  const u = st.tiles.unifi || {};
  if (u.stale) { $("unifi-sub").innerHTML = `<span class="crit">no data</span>`; $("unifi").innerHTML = ""; return; }
  $("unifi-sub").innerHTML = L(st.links?.unifi, `<span class="ok">${esc(u.isp || "WAN")} · up ${dur(u.wan_uptime)}</span>`);
  $("unifi").innerHTML = `
    <div class="big">
      <div><div class="mono dim">↓ now</div><div class="v">${mbps(u.rx)} <small>Mb/s</small></div></div>
      <div><div class="mono dim">↑ now</div><div class="v">${mbps(u.tx)} <small>Mb/s</small></div></div>
      <div><div class="mono dim">latency</div><div class="v">${u.latency ?? "—"} <small>ms</small></div></div>
    </div>
    ${spark(u.spark)}
    <div class="list">${(u.devices || []).map((d) => `<div class="r"><span class="${d.state === 1 ? "" : "crit"}">${esc(d.name)}</span><span class="mono">${d.state === 1 ? "online" : "state " + esc(d.state)} · ${d.clients ?? 0} clients${d.signal != null ? " · " + d.signal + " dBm" : ""}${d.upgradable ? ' · <span class="warn">update</span>' : ""}</span></div>`).join("")}</div>
    <div class="mono dim">${u.clients ?? 0} clients · <span class="${u.drops24 > 0 ? "warn" : ""}">${u.drops24 == null ? "—" : u.drops24} internet drops in 24 h</span></div>`;
}

function renderMedia(st) {
  const m = st.tiles.media || {};
  const streams = (m.streams || []).length + (m.abs || []).length;
  $("media-sub").innerHTML = L(st.links?.tautulli, `<span class="ok">${streams} stream${streams === 1 ? "" : "s"}</span>`);
  const rows = [];
  (m.streams || []).forEach((s) => rows.push(`<div class="r"><span>Plex · ${esc(s.user)} · ${esc(s.title)}</span><span class="mono">${esc(s.decision)}${s.quality ? " · " + esc(s.quality) : ""}</span></div>`));
  (m.abs || []).forEach((s) => rows.push(`<div class="r"><span>ABS · ${esc(s.user)} · ${esc(s.title)}${s.author ? " — " + esc(s.author) : ""}</span><span class="mono">${[s.method, s.pct != null ? s.pct + " %" : "", s.device].filter(Boolean).map(esc).join(" · ")}</span></div>`));
  if (!rows.length) rows.push(`<div class="dim">Nothing playing</div>`);
  const arrs = (m.arrs || []).map((a) => {
    const issues = (a.health || []).length, stuck = (a.stuck || []).length;
    const bits = [];
    if (a.queue != null) bits.push(`queue ${a.queue}`);
    if (issues) bits.push(`<span class="warn">${issues} health</span>`);
    if (stuck) bits.push(`<span class="warn">${stuck} stuck</span>`);
    if (!bits.length) bits.push("ok");
    return `<div class="r"><span>${L(st.links?.[a.name], esc(a.name[0].toUpperCase() + a.name.slice(1)))}</span><span class="mono">${bits.join(" · ")}</span></div>`;
  });
  const px = m.plex;
  if (px) {
    const bits = [];
    bits.push(px.connected === false ? '<span class="crit">unreachable</span>' : "ok");
    const live = [["transcode", px.transcode], ["direct stream", px.direct_stream], ["direct play", px.direct_play]]
      .filter(([, n]) => n).map(([k, n]) => `${n} ${k}`);
    if (live.length) bits.push(live.join(", "));
    if (px.bandwidth) bits.push(`${(px.bandwidth / 1000).toFixed(1)} Mbps`);
    const lib = px.libraries || {};
    const fmt = (n) => Number(n).toLocaleString();
    const libTxt = [lib.movies ? `${fmt(lib.movies)} movies` : "", lib.episodes ? `${fmt(lib.episodes)} episodes` : ""].filter(Boolean).join(" · ");
    if (!live.length && libTxt) bits.push(libTxt);  // idle: show library size; playing: keep the row short
    const title = [px.name, px.version ? `PMS ${px.version}` : "", libTxt].filter(Boolean).join(" · ");
    arrs.unshift(`<div class="r" title="${esc(title)}"><span>${L(st.links?.plex, "Plex")}</span><span class="mono">${bits.join(" · ")}</span></div>`);
  }
  if (m.sab) arrs.push(`<div class="r"><span>SABnzbd</span><span class="mono">${esc(m.sab.status)}${m.sab.items ? " · " + m.sab.items + " items · " + esc(m.sab.left) + " left" : ""}</span></div>`);
  if (m.abs_status) arrs.push(`<div class="r"><span>${L(st.links?.abs, "Audiobookshelf")}</span><span class="mono">${m.abs_status.online} online${m.abs_status.inbox != null ? " · " : ""}${m.abs_status.inbox ? `<span class="warn">${m.abs_status.inbox} in Libation Inbox</span>` : m.abs_status.inbox === 0 ? "inbox empty" : ""}</span></div>`);
  const lb = m.libation;
  if (lb) {
    const t = (v) => v === true || v === "true" || v === 1;
    const bits = [];
    if (!t(lb.running)) bits.push('<span class="crit">not running</span>');
    else if (t(lb.failing)) bits.push('<span class="crit">downloads failing</span>');
    else if (t(lb.stale)) bits.push('<span class="warn">no scan 7+ h</span>');
    else bits.push("ok");
    if (lb.last_scan_min != null) bits.push(`scan ${dur(lb.last_scan_min * 60)} ago`);
    if (lb.downloaded_24h) bits.push(`${lb.downloaded_24h} downloaded 24 h`);
    arrs.push(`<div class="r"><span>Libation</span><span class="mono">${bits.join(" · ")}</span></div>`);
  }
  (m.errors || []).forEach((e) => arrs.push(`<div class="r"><span class="warn">${esc(e)}</span></div>`));
  $("media").innerHTML = `<div class="list">${rows.join("")}</div><div class="sep"></div><div class="list">${arrs.join("")}</div>`;
}

function renderSites(st) {
  const s = st.tiles.sites || {}, mons = s.monitors || [];
  const bad = mons.filter((x) => x.sev === "crit" || x.sev === "warn").length;
  $("sites-sub").innerHTML = L(st.links?.kuma, bad ? `<span class="crit">${bad} down</span>` : `<span class="ok">${mons.length} up</span>`);
  const w = s.workers;
  const wl = w && w.n ? `Workers 24 h: ${Number(w.n).toLocaleString()} req · <span class="${w.e / w.n > 0.01 ? "warn" : ""}">${((w.e / w.n) * 100).toFixed(2)}% 5xx</span>` : "Workers 24 h: —";
  const cell = (m) => `<span title="${esc(m.target)} · ${esc(m.status)}${m.ms > 0 ? " · " + m.ms + " ms" : ""}" class="${m.sev === "ok" || m.sev === "info" ? "" : m.sev}"><i class="dot ${m.sev}"></i>${esc(m.name)}</span>`;
  const problems = mons.filter((m) => m.sev === "crit" || m.sev === "warn");
  const slow = mons.filter((m) => m.sev === "ok" && m.ms > 1500).sort((a, b) => b.ms - a.ms).slice(0, 3);
  const open = $("sites-all")?.open ? " open" : "";
  $("sites").innerHTML = (problems.length ? `<div class="sites">${problems.map(cell).join("")}</div>` : `<div class="allgood">All ${mons.length} monitors up.</div>`) +
    (slow.length ? `<div class="mono dim">slowest: ${slow.map((m) => `${esc(m.name)} ${m.ms} ms`).join(" · ")}</div>` : "") +
    `<div class="mono dim">${wl}</div>` +
    `<details class="pushes" id="sites-all"${open}><summary class="dim">All monitors</summary><div class="sites" style="margin-top:8px">${mons.map(cell).join("")}</div></details>`;
}

function renderContainers(st) {
  const c = st.tiles.containers || {};
  $("ctr-sub").innerHTML = (c.down || []).length ? `<span class="crit">${c.down.length} down</span>` : `<span class="ok">${c.running ?? 0} running</span>`;
  $("ctr").innerHTML = `<table><thead><tr><th>top by cpu</th><th class="n">host</th><th class="n">cpu</th><th class="n">mem</th></tr></thead><tbody>${(c.top || []).map((t) => `<tr><td>${esc(t.name)}</td><td class="n">${esc(t.host)}</td><td class="n">${t.cpu == null ? "—" : t.cpu.toFixed(1) + "%"}</td><td class="n">${gb(t.mem)}</td></tr>`).join("")}</tbody></table>
  <div class="mono dim">${Object.entries(c.per_host || {}).map(([h, n]) => `${esc(h)} ${n}`).join(" · ")}${(c.down || []).length ? ' · <span class="crit">down: ' + c.down.map(esc).join(", ") + "</span>" : ""}</div>`;
}

function renderHome(st) {
  const h = st.tiles.home || {}, w = h.wx;
  $("home-sub").innerHTML = L(st.links?.weather, w ? `<span class="ok">${ago(h.wx_ts)} ago</span>` : `<span class="warn">station silent</span>`);
  const card = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"];
  $("home").innerHTML = (w ? `<div class="r" style="align-items:baseline"><span class="v" style="font:28px/1.2 'JetBrains Mono',ui-monospace,Menlo,monospace">${Math.round(w.temp)}°F</span><span class="mono">feels ${Math.round(w.feels)}° · hi ${Math.round(w.day_hi)} / lo ${Math.round(w.day_lo)}</span></div>
    <div class="mono dim">wind ${w.wind?.toFixed(0)} mph ${card[Math.round((w.dir || 0) / 45) % 8]} · gust ${w.gust?.toFixed(0)} · RH ${Math.round(w.rh)}% · ${w.baro?.toFixed(2)} inHg${w.rain_day ? " · rain " + w.rain_day.toFixed(2) + " in" : ""}</div>` : "") +
    `<div class="list">
      ${w ? `<div class="r"><span>Tempest battery</span><span class="mono ${w.battery < 2.4 ? "warn" : ""}">${w.battery?.toFixed(2)} V</span></div>` : ""}
      ${(h.panels || []).map((p) => `<div class="r"><span>${esc(p.name)}</span><span class="mono ${p.pct < 20 ? "warn" : ""} ${p.min > 90 ? "crit" : ""}">${p.pct == null ? "—" : Math.round(p.pct) + "%"} · ${p.min ?? "?"} min ago</span></div>`).join("")}
    </div>`;
}

let last = 0;
async function tick() {
  try {
    const r = await fetch("/api/state", { cache: "no-store", credentials: "same-origin" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    const st = await r.json();
    last = st.generated;
    // one broken tile must not blank the rest
    const failed = [];
    for (const fn of [renderAttention, renderSuzy, renderHosts, renderUnifi, renderMedia, renderSites,
                      renderContainers, renderHome, renderIrc, renderPushes]) {
      try { fn(st); } catch (e) { failed.push(fn.name + ": " + e.message); console.error(fn.name, e); }
    }
    if (failed.length) $("pills").insertAdjacentHTML("afterbegin", `<span class="pill crit">render error: ${esc(failed.join("; "))}</span>`);
  } catch (e) {
    $("pills").innerHTML = `<span class="pill crit">dashboard backend unreachable: ${esc(e.message)}</span>`;
  }
  const age = last ? Date.now() / 1000 - last : null;
  $("refreshed").innerHTML = last ? `updated ${new Date(last * 1000).toLocaleTimeString()}${age > 120 ? ` <span class="crit">(${dur(age)} old)</span>` : ""}` : "loading…";
}
tick();
setInterval(tick, 30000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) tick(); });
