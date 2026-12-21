# opsdash

Single-page ops dashboard for a homelab: one Python container, standard library only.

It reads what's already collected — OpenObserve (host, container, UniFi, Uptime Kuma,
weather and TRMNL streams, plus alert state), Gotify, and the *arr / Tautulli / SABnzbd /
Audiobookshelf APIs — caches one JSON snapshot every 30 s and serves it with a static page.

- Grey = normal, amber = warning, red = act now. "Needs attention" collects firing O2
  alerts, Kuma monitors that are down, silent hosts, high CPU/memory/disk, hot disks,
  *arr health warnings and stuck imports, and collector failures.
- A host that stops reporting gets one DOWN row with its other problems folded in; a source
  that goes quiet is NO DATA, not a fault. Rows show when they started, oldest first.
- Each tile knows how fresh its data is: older than 2 × its interval + 30 s, it says
  "as of HH:MM" and its amber/red turn grey.
- Suzy's drive bays: one tray per disk with a status light from Unraid's slot state and its
  cached SMART data (stream `suzy_disks`, written by the Suzy temps cron; never wakes a disk).
- UniFi switch front panels from UnPoller's per-port metrics: link speed per port, the wired
  clients on it, amber for errors in 24 h or ≥ 80 % of link speed.
- With `kuma_push` set, every refresh pushes a heartbeat to an Uptime Kuma push monitor.
- Light/dark/auto theme, responsive from phone to desktop.
- Parts adapted from [Vantage](https://github.com/levi-xy/vantage) (MIT); see NOTICE.
- Endpoints: `/` (page), `/api/state` (JSON), `/healthz`.

## Config

`config.json` (never committed) holds URLs and API keys; `secrets/make-config.py` builds it.
Mounted read-only into the container at `/app/config.json`.

## Run

```
docker compose up -d --build
```

Publishes `127.0.0.1:21095` only; put a reverse proxy and authentication
(e.g. Cloudflare Access) in front of it. Do not expose it unauthenticated.
