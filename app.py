#!/usr/bin/env python3
"""opsdash: single-page ops dashboard for Brett's homelab.

Standard library only. Reads OpenObserve (O2), Gotify and the media apps on
Suzy, caches one JSON snapshot, and serves it plus a static page.
Config (secrets, hosts) lives in config.json, which is never committed.
"""
import base64
import concurrent.futures as cf
import json
import os
import re
import threading
from datetime import datetime
import time
import traceback
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.environ.get("OPSDASH_CONFIG", os.path.join(HERE, "config.json"))))
UA = CFG.get("user_agent", "opsdash/1.0 (+https://ops.gatewayy.net)")
FAST_EVERY = int(CFG.get("refresh_seconds", 30))
SLOW_EVERY = 600  # 24 h aggregates: workers totals, WAN sparkline

STATE = {"generated": 0, "tiles": {}, "attention": [], "errors": {}}
SLOW = {"at": 0, "data": {}}
LOCK = threading.Lock()


# ---------------------------------------------------------------- helpers
def http_json(url, headers=None, data=None, timeout=10):
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "null")


def _o2_auth():
    o = CFG["o2"]
    return {"Authorization": "Basic " + base64.b64encode(f'{o["user"]}:{o["pass"]}'.encode()).decode()}


def o2(sql, minutes=5, stype="logs", size=1000):
    end = int(time.time() * 1_000_000)
    q = {"query": {"sql": sql, "start_time": end - minutes * 60_000_000,
                   "end_time": end, "from": 0, "size": size}}
    r = http_json(f'{CFG["o2"]["url"]}/api/default/_search?type={stype}', _o2_auth(), q, timeout=20)
    return r.get("hits", [])


def o2_api(path):
    return http_json(f'{CFG["o2"]["url"]}{path}', _o2_auth())


def suzy(port, path, headers=None, timeout=8):
    return http_json(f'{CFG["suzy"]}:{port}{path}', headers, timeout=timeout)


def latest_by(rows, key):
    out = {}
    for r in rows:
        k = r.get(key)
        if k is None:
            continue
        if k not in out or r["_timestamp"] > out[k]["_timestamp"]:
            out[k] = r
    return out


def item(sev, text, source, since=None, link=None, host=None, tag=None):
    """One Needs-attention row. `host` lets rows about a silent host fold into its DOWN row;
    `tag` is "down" (a host stopped reporting) or "nodata" (a source went quiet), else None."""
    return {"sev": sev, "text": text, "source": source, "since": since, "link": link,
            "host": host, "tag": tag}


def now_us():
    return int(time.time() * 1_000_000)


def link(name):
    return CFG.get("links", {}).get(name)


def parse_ts(s):
    """RFC 3339 with optional nanoseconds and Z/offset -> epoch seconds."""
    s = s.replace("Z", "+00:00")
    m = re.match(r"(.{19})(\.\d+)?([+-]\d\d:\d\d)$", s)
    frac = (m.group(2) or ".0")[:7]
    return datetime.fromisoformat(m.group(1) + frac + m.group(3)).timestamp()


def alert_host(name):
    """The host an O2 alert is about, from its name (suzy_cpu_hot, container_reporter_silent_vps)."""
    alias = CFG.get("host_alias", {"vps": "iridium"})
    for h in set(CFG.get("hosts", ["iridium", "osmium", "claude-box", "suzy", "mac"])) | set(alias):
        if re.search(rf"(^|_){re.escape(h)}($|_)", name.lower()):
            return alias.get(h, h)
    return None


# ---------------------------------------------------------------- collectors
def c_alerts():
    """O2 alerts whose condition matched within their last evaluation window."""
    lst = o2_api("/api/v2/default/alerts?page_size=500").get("list", [])
    firing, att = [], []
    n = now_us()
    for a in lst:
        if not a.get("enabled"):
            continue
        tc = a.get("trigger_condition") or {}
        mult = 3600 if tc.get("frequency_type") == "hours" else 60
        window = (int(tc.get("period") or 5) * 60 + int(tc.get("frequency") or 1) * mult + 120) * 1_000_000
        ls = a.get("last_satisfied_at") or 0
        if ls and n - ls <= window:
            name = a["name"]
            crit = any(w in name for w in ("crit", "down", "offline", "silent", "hot"))
            firing.append(name)
            att.append(item("crit" if crit else "warn", f"O2 alert {name}", "O2", ls, link("o2_alerts"),
                            host=alert_host(name)))
    return {"total": len([a for a in lst if a.get("enabled")]), "firing": firing}, att


def c_hosts():
    cpu = {r["host_name"]: 1 - r["idle"] for r in o2(
        "SELECT host_name, avg(value) AS idle FROM \"system_cpu_utilization\" WHERE state='idle' GROUP BY host_name",
        3, "metrics")}
    mem = {r["host_name"]: r["v"] for r in o2(
        "SELECT host_name, avg(value) AS v FROM \"system_memory_utilization\" WHERE state='used' GROUP BY host_name",
        3, "metrics")}
    fs = o2("SELECT host_name, mountpoint, max(value) AS v FROM \"system_filesystem_utilization\" "
            "GROUP BY host_name, mountpoint", 5, "metrics")
    seen = {r["host_name"]: r["ts"] for r in o2(
        "SELECT host_name, max(_timestamp) AS ts FROM \"system_memory_utilization\" GROUP BY host_name",
        60, "metrics")}
    rootmp = {"mac": "/System/Volumes/Data", "suzy": "/mnt/cache"}
    disk, mounts = {}, {}
    for r in fs:
        mounts.setdefault(r["host_name"], {})[r["mountpoint"]] = r["v"]
    for h, m in mounts.items():
        mp = rootmp.get(h, "/")
        if mp in m:
            disk[h] = m[mp]
    order = CFG.get("hosts", ["iridium", "osmium", "claude-box", "suzy", "mac"])
    alias = CFG.get("host_alias", {"vps": "iridium"})
    sleepy = set(CFG.get("sleepy_hosts", ["mac"]))
    rows, att = [], []
    n = now_us()
    for h in set(seen) | set(cpu):
        label = alias.get(h, h)
        age = (n - seen[h]) / 1e6 if seen.get(h) else None
        stale = age is None or age > 300
        row = {"host": label, "cpu": None if stale else cpu.get(h), "mem": None if stale else mem.get(h),
               "disk": disk.get(h), "age_s": age, "stale": stale, "sleepy": h in sleepy}
        rows.append(row)
        if stale and h not in sleepy:
            att.append(item("crit", f"{label} is down: no metrics for {int((age or 3600) // 60)} min", "O2",
                            seen.get(h), host=label, tag="down"))
        for k, warn, crit in (("cpu", .85, .95), ("mem", .90, .95), ("disk", .85, .92)):
            v = row[k]
            if v is not None and v >= warn:
                att.append(item("crit" if v >= crit else "warn", f"{label}: {k} {v * 100:.0f}%", "O2", host=label))
    rows.sort(key=lambda r: order.index(r["host"]) if r["host"] in order else 99)
    sm = mounts.get("suzy", {})
    for mp in ("/mnt/disk1", "/mnt/disk2", "/mnt/disk3", "/mnt/cache"):
        v = sm.get(mp)
        if v is not None and v >= .85:
            att.append(item("crit" if v >= .92 else "warn", f"Suzy {mp}: {v * 100:.0f}% full", "O2", host="suzy"))
    return {"rows": rows, "suzy_mounts": sm}, att


SUZY_EVERY = 300  # suzy-temps.sh cron interval (writes suzy_temps and suzy_disks)
DISK_WARN_C, DISK_CRIT_C = 55, 60
NVME_WEAR_WARN = 90  # bay turns amber; Needs attention only from NVME_WEAR_ATTN
NVME_WEAR_ATTN = 95
BAY_ORDER = ["parity", "parity2"] + [f"disk{i}" for i in range(1, 29)] + ["cache", "cache2", "cache3", "cache4"]


def bay_state(d):
    """A drive bay's light, after Vantage's NAS bays (MIT, (c) 2026 levi-xy): failing first,
    then warn, then healthy; unknown when there is no SMART data. Reasons say why."""
    crit, warn = [], []
    g = lambda k: d.get(k) or 0
    if d.get("status") and d["status"] != "DISK_OK":
        crit.append(f'Unraid {d["status"].replace("DISK_", "").lower()}')
    if g("pending"):
        crit.append(f'{g("pending")} pending')
    if g("uncorrectable"):
        crit.append(f'{g("uncorrectable")} uncorrectable')
    if d.get("failed_attrs"):
        crit.append(f'SMART failing: {d["failed_attrs"]}')
    if g("nvme_crit_warning"):
        crit.append(f'NVMe critical warning 0x{g("nvme_crit_warning"):02x}')
    if g("nvme_media_errors"):
        crit.append(f'{g("nvme_media_errors")} media errors')
    if d.get("nvme_spare_pct") is not None and d["nvme_spare_pct"] <= 10:
        crit.append(f'spare {d["nvme_spare_pct"]}%')
    used = d.get("nvme_used_pct")
    if used is not None and used >= 100:
        crit.append(f"{used}% worn")
    elif used is not None and used >= NVME_WEAR_WARN:
        warn.append(f"{used}% worn")
    if g("errors"):
        warn.append(f'{g("errors")} read errors')
    if g("reallocated"):
        warn.append(f'{g("reallocated")} reallocated')
    if g("crc"):
        warn.append(f'{g("crc")} CRC errors (cable?)')
    t = d.get("temp")
    if t is not None and t >= DISK_CRIT_C:
        crit.append(f"{t * 9 / 5 + 32:.0f} °F")
    elif t is not None and t >= DISK_WARN_C:
        warn.append(f"{t * 9 / 5 + 32:.0f} °F")
    if crit:
        state = "failing"
    elif warn:
        state = "warn"
    elif d.get("smart_age_s") is None:
        state = "unknown"
    else:
        state = "healthy"
    return state, crit, warn


def c_suzy():
    temps = latest_by(o2("SELECT * FROM \"suzy_temps\" ORDER BY _timestamp DESC", 10, size=200), "sensor")
    t = {k: v.get("value") for k, v in temps.items()}
    att = []
    pkg = t.get("CPU Temp")
    if pkg is not None and pkg >= 85:
        att.append(item("crit" if pkg >= 95 else "warn", f"Suzy CPU {pkg * 9 / 5 + 32:.0f} °F", "O2", host="suzy"))
    disks = {k: v.get("value") for k, v in temps.items() if v.get("kind") == "disk"}
    fans = {k: v.get("value") for k, v in temps.items() if v.get("kind") == "fan"}

    rows = latest_by(o2("SELECT * FROM \"suzy_disks\" ORDER BY _timestamp DESC", 15, size=100), "slot")
    grew = SLOW["data"].get("realloc_growth") or {}
    bays = []
    for slot, d in rows.items():
        state, crit, warn = bay_state(d)
        size_tb = (d.get("size_kib") or 0) * 1024 / 1e12
        bays.append({"slot": slot, "state": state, "why": crit + warn, "temp": d.get("temp"),
                     "spundown": bool(d.get("spundown")), "size_tb": size_tb, "model": d.get("model"),
                     "nvme": d.get("nvme_used_pct") is not None, "power_on_h": d.get("power_on_h"),
                     "smart_age_s": d.get("smart_age_s")})
        # failing reasons other than heat (heat is reported from suzy_temps below; don't say it twice)
        hard = [w for w in crit if "°F" not in w]
        if hard:
            att.append(item("crit", f'Suzy {slot}: {", ".join(hard)}', "SMART", d["_timestamp"], host="suzy"))
        used = d.get("nvme_used_pct")
        if used is not None and NVME_WEAR_ATTN <= used < 100:
            att.append(item("warn", f"Suzy {slot}: NVMe {used}% worn, plan the replacement", "SMART", host="suzy"))
        if grew.get(slot):
            att.append(item("warn", f'Suzy {slot}: reallocated sectors +{grew[slot]} in 24 h '
                                    f'(now {d.get("reallocated")})', "SMART", host="suzy"))
        if g_err := (d.get("errors") or 0):
            att.append(item("warn", f"Suzy {slot}: {g_err} read errors (Unraid)", "Unraid", host="suzy"))
    bays.sort(key=lambda b: BAY_ORDER.index(b["slot"]) if b["slot"] in BAY_ORDER else 99)
    for d, v in disks.items():
        if v is not None and v >= DISK_WARN_C:
            att.append(item("crit" if v >= DISK_CRIT_C else "warn", f"Suzy {d} {v * 9 / 5 + 32:.0f} °F", "O2",
                            host="suzy"))
    newest = max([r["_timestamp"] for r in list(rows.values()) + list(temps.values())] or [0]) / 1e6
    if not rows:
        att.append(item("warn", "Suzy: no disk report for 15 min (suzy-temps.sh cron)", "O2", host="suzy",
                        tag="nodata"))
    return {"cpu_temp": pkg, "mb_temp": t.get("MB Temp"), "disk_temps": disks, "fans": fans, "bays": bays,
            "_asof": newest or None, "_every": SUZY_EVERY}, att


def c_containers():
    rows = o2("SELECT * FROM \"containers\" ORDER BY _timestamp DESC", 4, size=2000)
    last = {}
    for r in rows:
        last[r["host"]] = max(last.get(r["host"], 0), r["_timestamp"])
    cur = [r for r in rows if r["_timestamp"] == last.get(r["host"])]
    alias = CFG.get("host_alias", {"vps": "iridium"})
    running = sum(1 for r in cur if r.get("state") == "running")
    down = [r for r in cur if r.get("down")]
    att = [item("crit", f'{alias.get(r["host"], r["host"])}: container {r["container"]} '
                        f'{r.get("status") or r.get("state")}', "O2", r["_timestamp"],
                host=alias.get(r["host"], r["host"])) for r in down]
    top = o2("SELECT container_name, host_name, avg(value) AS cpu FROM \"container_cpu_utilization\" "
             "GROUP BY container_name, host_name ORDER BY cpu DESC LIMIT 6", 3, "metrics")
    names = "','".join(t["container_name"].replace("'", "") for t in top)
    mem = {}
    if names:
        mem = {r["container_name"]: r["m"] for r in o2(
            "SELECT container_name, avg(value) AS m FROM \"container_memory_usage_total\" "
            f"WHERE container_name IN ('{names}') GROUP BY container_name", 3, "metrics")}
    per_host = {}
    for r in cur:
        h = alias.get(r["host"], r["host"])
        per_host[h] = per_host.get(h, 0) + (1 if r.get("state") == "running" else 0)
    return {"running": running, "total": len(cur), "per_host": per_host,
            "down": [r["container"] for r in down],
            "top": [{"name": t["container_name"], "host": alias.get(t["host_name"], t["host_name"]),
                     "cpu": t["cpu"], "mem": mem.get(t["container_name"])} for t in top]}, att


def c_unifi():
    rows = o2("SELECT * FROM \"unifi_state\" ORDER BY _timestamp DESC", 4, size=400)
    if not rows:
        return {"stale": True}, [item("crit", "UniFi: no state scrape for 4 min", "O2", None, link("unifi"),
                                      host="suzy", tag="nodata")]
    ts = max(r["_timestamp"] for r in rows)
    cur = [r for r in rows if r["_timestamp"] == ts]
    devs = [r for r in cur if r.get("kind") == "device"]
    health = {r["subsystem"]: r for r in cur if r.get("kind") == "health"}
    att = []
    for d in devs:
        if d.get("state") != 1:
            att.append(item("crit", f'UniFi: {d["name"]} state {d.get("state")}', "O2", ts, link("unifi")))
    for s, h in health.items():
        if h.get("status") not in (None, "ok"):
            att.append(item("warn", f"UniFi {s}: {h.get('status')}", "O2", ts, link("unifi")))

    def last(metric):
        r = o2(f"SELECT value FROM \"{metric}\" WHERE name='Newton' ORDER BY _timestamp DESC LIMIT 1", 5, "metrics")
        return r[0]["value"] if r else None
    gw = next((d for d in devs if d.get("type") == "udm" and not d.get("uplink_parent")), None)
    www = health.get("www") or {}
    try:
        switches, patt = unifi_ports({d["name"]: d for d in devs if d.get("type") == "usw"})
        att.extend(patt)
    except Exception as e:
        switches = {"error": str(e)}
    return {"switches": switches, "_asof": ts / 1e6, "_every": 60,
            "rx": last("unpoller_device_wan_receive_rate_bytes"),
            "tx": last("unpoller_device_wan_transmit_rate_bytes"),
            "isp": (health.get("wan") or {}).get("isp_name"),
            "latency": www.get("latency"), "drops": www.get("drops"),
            "wan_uptime": gw.get("uptime") if gw else None,
            "clients": sum(d.get("num_sta") or 0 for d in devs if d.get("type") == "udm"),
            "devices": [{"name": d["name"], "type": d.get("type"), "state": d.get("state"),
                         "clients": d.get("num_sta"), "signal": d.get("uplink_signal"),
                         "uplink": d.get("uplink_type"), "temp": d.get("cpu_temp"),
                         "upgradable": d.get("upgradable")}
                        for d in sorted(devs, key=lambda d: (d.get("type") != "udm", d["name"]))]}, att


# Switch front panels, after Vantage's switch panel (MIT, (c) 2026 levi-xy). UnPoller only
# exports ports that have link, so a port missing from a switch's newest scrape is down.
# model -> (copper ports, combo/SFP+ uplink ports)
PORT_LAYOUT = {"USWED36": (8, [9])}  # USW Flex 2.5G 8: 8 x 2.5GbE + 10G SFP+/RJ45 combo
PORT_UTIL_WARN = 0.8


def unifi_ports(sw_devs):
    def newest(metric, cols="name, port_num, value"):
        rows = o2(f'SELECT {cols}, _timestamp FROM "{metric}" ORDER BY _timestamp DESC', 3, "metrics", size=500)
        top = {}
        for r in rows:
            top[r["name"]] = max(top.get(r["name"], 0), r["_timestamp"])
        return {(r["name"], int(r["port_num"])): r for r in rows if r["_timestamp"] == top.get(r["name"])}
    speed = newest("unpoller_device_port_port_speed_bps")
    rx = newest("unpoller_device_port_receive_rate_bytes")
    tx = newest("unpoller_device_port_transmit_rate_bytes")
    cl = o2("SELECT name, sw_name, sw_port, _timestamp FROM \"unpoller_client_uptime_seconds\" "
            "WHERE wired = 'true' ORDER BY _timestamp DESC", 3, "metrics", size=500)
    cl_ts = max([c["_timestamp"] for c in cl] or [0])
    clients = {}
    for c in cl:
        if c["_timestamp"] == cl_ts and c.get("sw_port"):
            clients.setdefault((c["sw_name"], int(c["sw_port"])), set()).add(c["name"])
    errs = SLOW["data"].get("port_errors") or {}
    out, att = {}, []
    for name, d in sorted(sw_devs.items()):
        seen = sorted(p for (n, p) in speed if n == name)
        copper, combo = PORT_LAYOUT.get(d.get("model"), (max(seen or [0]), []))
        ports = []
        for p in list(range(1, copper + 1)) + combo:
            s = speed.get((name, p))
            r_, t_ = (rx.get((name, p)) or {}).get("value"), (tx.get((name, p)) or {}).get("value")
            util = ((r_ or 0) + (t_ or 0)) * 8 / s["value"] if s and s["value"] else None
            e = errs.get(f"{name}|{p}") or 0
            names = sorted(clients.get((name, p), ()))
            ports.append({"n": p, "up": bool(s), "speed": s and s["value"], "rx": r_, "tx": t_, "util": util,
                          "err24": e, "combo": p in combo, "clients": names})
            if e:
                att.append(item("warn", f"UniFi {name} port {p}: {e} errors in 24 h", "UniFi", link=link("unifi")))
            if util is not None and util >= PORT_UTIL_WARN:
                att.append(item("warn", f"UniFi {name} port {p}: {util * 100:.0f}% of link speed", "UniFi",
                                link=link("unifi")))
        out[name] = {"model": d.get("model"), "ports": ports}
    return out, att


def c_sites():
    rows = o2("SELECT * FROM \"kuma_status\" ORDER BY _timestamp DESC", 8, size=1000)
    cur = latest_by(rows, "monitor_id")
    mons, att = [], []
    for m in cur.values():
        st = m.get("status")
        sev = "ok" if st == 1 else ("info" if st == 3 else ("warn" if st == 2 else "crit"))
        mons.append({"name": m.get("monitor_name"), "target": m.get("target"), "sev": sev,
                     "ms": m.get("response_ms"), "status": m.get("status_text")})
        if sev in ("crit", "warn"):
            att.append(item(sev, f'Kuma: {m.get("monitor_name")} {m.get("status_text")}', "Kuma",
                            m["_timestamp"], link("kuma")))
    rank = {"crit": 0, "warn": 1, "info": 2, "ok": 3}
    mons.sort(key=lambda x: (rank[x["sev"]], (x["name"] or "").lower()))
    return {"monitors": mons, "workers": SLOW["data"].get("workers")}, att


def c_home():
    w = o2("SELECT * FROM \"weather\" ORDER BY _timestamp DESC LIMIT 1", 15)
    t = latest_by(o2("SELECT * FROM \"trmnl\" ORDER BY _timestamp DESC", 60, size=50), "device_id")
    att = []
    wx = w[0] if w else None
    if not wx:
        att.append(item("warn", "Tempest: no observation for 15 min", "O2", None, link("weather"), tag="nodata"))
    panels = sorted(({"name": p.get("panel"), "pct": p.get("percent"), "min": p.get("minutes_since_ping"),
                      "v": p.get("voltage")} for p in t.values()), key=lambda p: p["name"] or "")
    keys = ("temp", "feels", "rh", "wind", "gust", "dir", "baro", "baro_trend", "rain_day", "battery",
            "day_hi", "day_lo", "uv")
    return {"wx": wx and {k: wx.get(k) for k in keys}, "wx_ts": wx and wx["_timestamp"], "panels": panels}, att


def c_gotify():
    g = CFG["gotify"]
    h = {"X-Gotify-Key": g["token"]}
    apps = {a["id"]: a["name"] for a in http_json(f'{g["url"]}/application', h)}
    msgs = http_json(f'{g["url"]}/message?limit=50', h).get("messages", [])
    cutoff = time.time() - 86400
    out = []
    for m in msgs:
        try:
            t = parse_ts(m["date"])
        except Exception:
            continue
        if t >= cutoff and (m.get("priority") or 0) >= 5:
            out.append({"app": apps.get(m["appid"], "?"), "title": m.get("title"), "prio": m.get("priority"),
                        "ts": int(t * 1_000_000)})
    # group repeats so flapping alerts stand out: strip words that only say which way it flipped
    def key(m):
        t = re.sub(r"\(\s*\d+\s*°?\s*[FC]\)", "", m["title"] or "")
        t = re.sub(r"\b(above|below|up|down|returned to normal temperature|is hot|is|notice|warning|alert)\b",
                   "", t, flags=re.I)
        t = re.sub(r"[^\w\s:.-]", "", t)
        return m["app"] + " · " + re.sub(r"\s+", " ", t).strip(" -:·")
    groups = {}
    for m in out:
        g = groups.setdefault(key(m), {"source": key(m), "n": 0, "last": 0, "prio": 0})
        g["n"] += 1
        g["last"] = max(g["last"], m["ts"])
        g["prio"] = max(g["prio"], m["prio"] or 0)
    top = sorted(groups.values(), key=lambda g: (-g["n"], -g["last"]))[:7]
    return {"recent": out[:8], "count24": len(out), "groups": top, "sources": len(groups)}, []


def c_irc():
    ircd = o2("SELECT * FROM \"osmium_ircd\" ORDER BY _timestamp DESC LIMIT 1", 5)
    znc = o2("SELECT * FROM \"osmium_znc\" ORDER BY _timestamp DESC", 4, size=100)
    att = []
    i = ircd[0] if ircd else None
    if not i:
        att.append(item("crit", "Osmium: no ircd stats for 5 min", "O2", host="osmium", tag="nodata"))
    else:
        if not i.get("ircd_running"):
            att.append(item("crit", "Osmium: ircd not running", "O2", i["_timestamp"], host="osmium"))
        elif not i.get("uplink_up"):
            att.append(item("crit", "Osmium: no uplink to AfterNET hub", "O2", i["_timestamp"], host="osmium"))
    summ = latest_by([z for z in znc if z.get("kind") == "summary"], "kind").get("summary")
    nets = latest_by([z for z in znc if z.get("kind") == "network"], "network")
    keep = ("clients_tls", "clients_plain", "clients_local_sockets", "uplink_up", "uplink_rtt_ms",
            "ircd_running", "ircd_uptime_s", "ircd_rss_mb", "ircd_open_fds")
    return {"ircd": i and {k: i.get(k) for k in keep},
            "znc": summ and {k: summ.get(k) for k in ("networks_configured", "networks_connected",
                                                      "clients_attached", "znc_uptime_s", "znc_running")},
            "networks": sorted(({"name": n, "up": bool(v.get("connected")), "rtt": v.get("rtt_ms")}
                                for n, v in nets.items()), key=lambda x: x["name"].lower())}, att


# Plungarr retries blocked imports every 5 min, so only report one that outlasts two passes.
IMPORT_BLOCKED_GRACE = 600
BLOCKED_SINCE = {}  # app -> {download id: epoch s first seen importBlocked}


def past_import_grace(name, recs, now=None):
    """Drop queue records that have been importBlocked for less than the grace period."""
    now = time.time() if now is None else now
    old, seen, keep = BLOCKED_SINCE.get(name, {}), {}, []
    for r in recs:
        if r.get("trackedDownloadState") == "importBlocked":
            k = r.get("downloadId") or r.get("id")
            seen[k] = old.get(k, now)
            if now - seen[k] < IMPORT_BLOCKED_GRACE:
                continue
        keep.append(r)
    BLOCKED_SINCE[name] = seen
    return keep


def arr(name, ver):
    a = CFG["arr"][name]
    h = {"X-Api-Key": a["key"]}
    health = suzy(a["port"], f"/api/{ver}/health", h)
    res = {"name": name, "health": [x for x in health if x.get("type") in ("warning", "error")]}
    if name != "prowlarr":
        q = suzy(a["port"], f"/api/{ver}/queue?pageSize=100", h)
        recs = q.get("records", [])
        res["queue"] = q.get("totalRecords", len(recs))
        res["stuck"] = [{"title": r.get("title"), "state": r.get("trackedDownloadState"),
                         "status": r.get("trackedDownloadStatus"),
                         "why": next((msg for m in r.get("statusMessages", []) for msg in m.get("messages", [])), "")}
                        for r in past_import_grace(name, recs)
                        if r.get("trackedDownloadStatus") in ("warning", "error")]
    return res


_PLEX_SLOW = {"t": 0, "data": {}}


def plex_slow(t):
    """Server name/version and library counts; these barely change, so refresh every 10 min."""
    if time.time() - _PLEX_SLOW["t"] < 600:
        return _PLEX_SLOW["data"]
    data = {}
    try:
        info = suzy(t["port"], f'/api/v2?apikey={t["key"]}&cmd=get_server_info')["response"]["data"]
        data["name"], data["version"] = info.get("pms_name"), info.get("pms_version")
    except Exception:
        pass
    try:
        libs = suzy(t["port"], f'/api/v2?apikey={t["key"]}&cmd=get_libraries')["response"]["data"]
        counts = {}
        for lb in libs:
            kind = lb.get("section_type")
            n = int(lb.get("child_count") if kind in ("show", "artist") and lb.get("child_count") else lb.get("count") or 0)
            key = {"movie": "movies", "show": "episodes", "artist": "tracks"}.get(kind, kind)
            counts[key] = counts.get(key, 0) + n
        data["libraries"] = counts
    except Exception:
        pass
    _PLEX_SLOW.update(t=time.time(), data=data)
    return data


def c_media():
    att, out = [], {"arrs": [], "streams": [], "sab": None, "abs": None, "abs_status": None, "libation": None, "errors": []}
    for name, ver in (("sonarr", "v3"), ("radarr", "v3"), ("lidarr", "v1"), ("prowlarr", "v1")):
        if name not in CFG.get("arr", {}):
            continue
        try:
            r = arr(name, ver)
            out["arrs"].append(r)
            for h in r["health"]:
                att.append(item("crit" if h["type"] == "error" else "warn",
                                f'{name.title()}: {h.get("message")}', name.title()))
            for s in r.get("stuck", []):
                why = f' — {s["why"]}' if s.get("why") else ""
                att.append(item("warn", f'{name.title()}: {s["title"]} ({s["state"]}){why}', name.title(),
                                None, link(name)))
        except Exception as e:
            out["errors"].append(f"{name}: {e}")
            att.append(item("warn", f"{name.title()} unreachable: {e}", "opsdash", host="suzy"))
    try:
        t = CFG["tautulli"]
        d = suzy(t["port"], f'/api/v2?apikey={t["key"]}&cmd=get_activity')["response"]["data"]
        for s in d.get("sessions", []):
            out["streams"].append({"user": s.get("friendly_name"), "title": s.get("full_title"),
                                   "decision": s.get("transcode_decision"), "quality": s.get("quality_profile"),
                                   "state": s.get("state"), "player": s.get("player")})
        out["bandwidth"] = d.get("total_bandwidth")
        ps = {"transcode": int(d.get("stream_count_transcode") or 0),
              "direct_stream": int(d.get("stream_count_direct_stream") or 0),
              "direct_play": int(d.get("stream_count_direct_play") or 0),
              "bandwidth": d.get("total_bandwidth"), "wan": d.get("wan_bandwidth")}
        out["plex"] = ps
        st = suzy(t["port"], f'/api/v2?apikey={t["key"]}&cmd=server_status')["response"]["data"]
        ps["connected"] = bool(st.get("connected"))
        if not ps["connected"]:
            att.append(item("crit", "Plex unreachable from Tautulli (server_status connected = false)", "Plex",
                            None, link("plex")))
        lim = int(CFG.get("plex_transcode_warn", 0) or 0)
        if lim and ps["transcode"] >= lim:
            att.append(item("warn", f'Plex: {ps["transcode"]} transcodes at once', "Plex", None, link("tautulli")))
        ps.update(plex_slow(t))
    except Exception as e:
        out["errors"].append(f"tautulli: {e}")
        att.append(item("warn", f"Tautulli unreachable (Plex data stale): {e}", "Tautulli", None, link("tautulli"),
                        host="suzy"))
    try:
        s = CFG["sab"]
        q = suzy(s["port"], f'/api?mode=queue&output=json&apikey={s["key"]}')["queue"]
        out["sab"] = {"status": q.get("status"), "speed": q.get("speed"), "items": int(q.get("noofslots") or 0),
                      "left": q.get("sizeleft"), "paused": q.get("paused")}
    except Exception as e:
        out["errors"].append(f"sabnzbd: {e}")
    try:
        a = CFG["abs"]
        h = {"Authorization": f'Bearer {a["token"]}'}
        d = suzy(a["port"], "/api/users/online", h)
        names = {u.get("id"): u.get("username") for u in d.get("usersOnline", [])}
        methods = {0: "direct play", 1: "direct stream", 2: "transcode", 3: "local"}
        out["abs"] = []
        for s in d.get("openSessions", []):
            dev = s.get("deviceInfo") or {}
            dur, cur = s.get("duration") or 0, s.get("currentTime") or 0
            out["abs"].append({"user": names.get(s.get("userId"), "?"), "title": s.get("displayTitle"),
                               "author": s.get("displayAuthor"), "method": methods.get(s.get("playMethod"), ""),
                               "pct": round(100 * cur / dur) if dur else None,
                               "device": dev.get("clientName") or dev.get("deviceName") or dev.get("model")
                               or s.get("mediaPlayer")})
        out["abs_status"] = {"online": len(d.get("usersOnline", []))}
        inbox_id = a.get("inbox_library")
        if inbox_id:
            r = suzy(a["port"], f"/api/libraries/{inbox_id}/items?limit=1", h)
            out["abs_status"]["inbox"] = r.get("total")
    except Exception as e:
        out["errors"].append(f"audiobookshelf: {e}")
        att.append(item("warn", f"Audiobookshelf unreachable: {e}", "Audiobookshelf", None, link("abs"), host="suzy"))
    try:
        r = o2('SELECT * FROM "libation" ORDER BY _timestamp DESC', 120, size=1)
        lib = r[0] if r else None
        out["libation"] = lib
        if not lib:
            att.append(item("warn", "Libation watcher silent for 2 h (no rows in O2 `libation`)", "Libation",
                            host="suzy", tag="nodata"))
        else:
            truthy = lambda v: v in (True, "true", 1, "1")
            if truthy(lib.get("failing")):
                att.append(item("crit", "Libation: downloads failing (license denied / throttled / error)", "Libation"))
            if truthy(lib.get("stale")):
                att.append(item("warn", "Libation: no scan in 7+ h", "Libation"))
            if not truthy(lib.get("running")):
                att.append(item("crit", "Libation container not running", "Libation"))
    except Exception as e:
        out["errors"].append(f"libation: {e}")
    return out, att


# ---------------------------------------------------------------- slow (24 h)
def refresh_slow():
    data = {}
    try:
        r = o2("SELECT count(*) AS n, sum(CASE WHEN http_response_status_code >= 500 THEN 1 ELSE 0 END) AS e "
               "FROM \"workers\" WHERE http_response_status_code IS NOT NULL", 1440)
        data["workers"] = r[0] if r else None
    except Exception as e:
        data["workers_error"] = str(e)
    try:
        data["wan_spark"] = [{"t": r["t"], "rx": r["v"]} for r in o2(
            "SELECT histogram(_timestamp, '20 minute') AS t, avg(value) AS v FROM "
            "\"unpoller_device_wan_receive_rate_bytes\" WHERE name='Newton' GROUP BY t ORDER BY t",
            1440, "metrics")]
    except Exception as e:
        data["wan_spark_error"] = str(e)
    try:
        # UniFi's www "drops" is a running counter; the useful number is how much it grew
        r = o2("SELECT max(drops) - min(drops) AS d FROM \"unifi_state\" WHERE kind='health' AND subsystem='www'", 1440)
        data["www_drops_24h"] = r[0]["d"] if r else None
    except Exception as e:
        data["www_drops_error"] = str(e)
    try:
        # a standing reallocated count is shown on the bay; only growth goes to Needs attention
        data["realloc_growth"] = {r["slot"]: int(r["d"]) for r in o2(
            "SELECT slot, max(reallocated) - min(reallocated) AS d FROM \"suzy_disks\" "
            "WHERE reallocated IS NOT NULL GROUP BY slot", 1440) if r.get("d")}
    except Exception as e:
        data["realloc_error"] = str(e)
    try:
        # switch port rx + tx errors gained in 24 h: sum of the increases, so a counter dropping to 0 when a
        # switch reboots isn't counted (max - min reported old errors as new ones, 2026-12-22)
        errs = {}
        for m in ("unpoller_device_port_receive_errors_total", "unpoller_device_port_transmit_errors_total"):
            for r in o2("SELECT name, port_num, sum(CASE WHEN prev IS NULL THEN 0 WHEN value >= prev THEN value - prev "
                        "ELSE value END) AS d FROM (SELECT name, port_num, value, lag(value) OVER (PARTITION BY name, "
                        f"port_num ORDER BY _timestamp) AS prev FROM \"{m}\") GROUP BY name, port_num",
                        1440, "metrics", size=500):
                k = f'{r["name"]}|{r["port_num"]}'
                errs[k] = errs.get(k, 0) + int(r.get("d") or 0)
        data["port_errors"] = {k: v for k, v in errs.items() if v}
    except Exception as e:
        data["port_errors_error"] = str(e)
    SLOW["data"] = data
    SLOW["at"] = time.time()


COLLECTORS = {"alerts": c_alerts, "hosts": c_hosts, "suzy": c_suzy, "containers": c_containers,
              "unifi": c_unifi, "sites": c_sites, "home": c_home, "gotify": c_gotify, "media": c_media,
              "irc": c_irc}


# Freshness, problem folding and first-seen times follow Vantage (github.com/levi-xy/vantage,
# MIT, (c) 2026 levi-xy): a value is fresh while it is younger than 2 x its interval + 30 s;
# past that the tile shows it "as of" its time with threshold colours turned neutral.
FRESH_GRACE = 30
LAST = {}        # collector -> {"data": tile data, "ok": epoch s of its last success}
FIRST_SEEN = {}  # attention key -> epoch us when opsdash first saw it


def freshness(name, now):
    prev = LAST.get(name)
    if not prev:
        return {"state": "missing"}
    d = prev["data"] if isinstance(prev["data"], dict) else {}
    if now - prev["ok"] > 2 * FAST_EVERY + FRESH_GRACE:  # the collector itself keeps failing
        return {"state": "stale", "asof": prev["ok"]}
    src, every = d.get("_asof"), d.get("_every")
    if src and every and now - src > 2 * every + FRESH_GRACE:  # it works, but its source went quiet
        return {"state": "stale", "asof": src}
    return {"state": "fresh", "asof": src or prev["ok"]}


def fold(att):
    """Rows about a host that is down join that host's DOWN row: one problem, not five."""
    down = {a["host"] for a in att if a.get("tag") == "down" and a.get("host")}
    out, folded = [], {}
    for a in att:
        if a.get("host") in down and a.get("tag") != "down":
            folded.setdefault(a["host"], []).append(a["text"])
        else:
            out.append(a)
    for a in out:
        if a.get("tag") == "down" and folded.get(a["host"]):
            a["folded"] = folded[a["host"]]
    return out


def stamp(att):
    """Give rows without a start time the time opsdash first saw them (numbers in the text
    don't make it a new problem: 'cpu 87%' and 'cpu 91%' are the same one)."""
    global FIRST_SEEN
    now, seen = now_us(), {}
    for a in att:
        k = (a["source"], re.sub(r"\d+(\.\d+)?", "#", a["text"]))
        seen[k] = FIRST_SEEN.get(k, now)
        if not a.get("since"):
            a["since"], a["since_seen"] = seen[k], True
    FIRST_SEEN = seen


def refresh():
    if time.time() - SLOW["at"] > SLOW_EVERY:
        try:
            refresh_slow()
        except Exception:
            traceback.print_exc()
    tiles, att, errors = {}, [], {}
    with cf.ThreadPoolExecutor(max_workers=len(COLLECTORS)) as ex:
        futs = {ex.submit(fn): name for name, fn in COLLECTORS.items()}
        for f in cf.as_completed(futs):
            name = futs[f]
            try:
                tiles[name], a = f.result()
                LAST[name] = {"data": tiles[name], "ok": time.time()}
                att.extend(a)
            except Exception as e:
                errors[name] = f"{type(e).__name__}: {e}"
                prev = LAST.get(name)
                if prev:  # keep showing the last good data; freshness() marks it once it is old
                    tiles[name] = prev["data"]
                note = " (tile shows its last good data)" if prev else ""
                att.append(item("warn", f"opsdash collector '{name}' failed: {e}{note}", "opsdash", tag="nodata"))
    tiles["unifi"] = dict(tiles.get("unifi") or {}, spark=SLOW["data"].get("wan_spark"),
                          drops24=SLOW["data"].get("www_drops_24h"))
    now = time.time()
    fresh = {name: freshness(name, now) for name in COLLECTORS}
    att = fold(att)
    stamp(att)
    rank = {"crit": 0, "warn": 1}
    att.sort(key=lambda x: (rank.get(x["sev"], 2), x.get("since") or float("inf"), x["text"]))
    with LOCK:
        STATE.update(generated=int(now), tiles=tiles, attention=att, errors=errors, fresh=fresh,
                     links=CFG.get("links", {}), refresh=FAST_EVERY)
    heartbeat(att, errors)


HEARTBEAT = {"at": 0}


def heartbeat(att, errors):
    """Tell Uptime Kuma (push monitor 'opsdash heartbeat') this refresh finished, so a stuck or
    stopped opsdash is noticed from outside (Vantage's /healthz idea, without an Access token)."""
    url = CFG.get("kuma_push")
    # at most every 2 min: each push is a Kuma DB write, and iridium's disk IO is the constraint
    # (claude/vps-runbook.md → Disk IO); the monitor allows 300 s + 1 retry
    if not url or time.time() - HEARTBEAT["at"] < 115:
        return
    HEARTBEAT["at"] = time.time()
    crit = sum(1 for a in att if a["sev"] == "crit")
    msg = f"{len(COLLECTORS) - len(errors)}/{len(COLLECTORS)} collectors ok, {crit} critical, {len(att)} items"
    # every collector failing means the page shows nothing current: report that as down
    status = "down" if len(errors) == len(COLLECTORS) else "up"
    try:
        q = urllib.parse.urlencode({"status": status, "msg": msg})
        urllib.request.urlopen(urllib.request.Request(f"{url}?{q}", headers={"User-Agent": UA}), timeout=10).read()
    except Exception as e:
        print(f"kuma push failed: {e}", flush=True)


def loop():
    while True:
        t0 = time.time()
        time.sleep(max(5, FAST_EVERY - (time.time() - t0)))
        try:
            refresh()
        except Exception:
            traceback.print_exc()


# ---------------------------------------------------------------- http
STATIC = os.path.join(HERE, "static")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json"}


class H(BaseHTTPRequestHandler):
    server_version = "opsdash"
    sys_version = ""

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("CDN-Cache-Control", "no-store")  # never let Cloudflare's edge keep a copy
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = urllib.parse.urlparse(self.path).path
        if p == "/healthz":
            ok = time.time() - STATE["generated"] < FAST_EVERY * 4
            return self.send(200 if ok else 503, b"ok" if ok else b"stale", "text/plain")
        if p == "/api/state":
            with LOCK:
                body = json.dumps(STATE).encode()
            return self.send(200, body, "application/json")
        if p == "/robots.txt":
            return self.send(200, b"User-agent: *\nDisallow: /\n", "text/plain")
        if p == "/":
            p = "/index.html"
        f = os.path.normpath(os.path.join(STATIC, p.lstrip("/")))
        if not f.startswith(STATIC + os.sep) or not os.path.isfile(f):
            return self.send(404, b"not found", "text/plain")
        with open(f, "rb") as fh:
            return self.send(200, fh.read(), TYPES.get(os.path.splitext(f)[1], "application/octet-stream"),
                             "no-cache")


if __name__ == "__main__":
    refresh()
    threading.Thread(target=loop, daemon=True).start()
    addr = (CFG.get("listen", "127.0.0.1"), int(CFG.get("port", 21095)))
    print(f"opsdash on http://{addr[0]}:{addr[1]}", flush=True)
    ThreadingHTTPServer(addr, H).serve_forever()
