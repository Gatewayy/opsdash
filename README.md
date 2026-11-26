# opsdash

Single-page ops dashboard for a homelab: one Python container, standard library only.

It reads what's already collected — OpenObserve (host, container, UniFi, Uptime Kuma,
weather and TRMNL streams, plus alert state), Gotify, and the *arr / Tautulli / SABnzbd /
Audiobookshelf APIs — caches one JSON snapshot every 30 s and serves it with a static page.

- Grey = normal, amber = warning, red = act now. "Needs attention" collects firing O2
  alerts, Kuma monitors that are down, silent hosts, high CPU/memory/disk, hot disks,
  *arr health warnings and stuck imports, and collector failures.
- Light/dark/auto theme, responsive from phone to desktop.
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
