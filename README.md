# clipper

Live Kick stream clipper on one VPS. [OpenShorts](https://github.com/mutonby/openshorts)
(MIT) does clip selection, 9:16 reframing and captions; this repo adds the glue.

- `main`: unmodified OpenShorts at upstream `07967c3` in `openshorts/`.
- `northstar`: everything below.

## Pieces

| Path | What | Runs as |
|---|---|---|
| `openshorts/docker-compose.override.yml` | localhost-only ports 8510-8512, CPU/RAM caps, image code + volumes, fixed `br-openshorts` network | `docker compose -p openshorts up -d` |
| `llm-bridge/` | OpenAI-compatible endpoint backed by headless Claude Code (moment picker) | `clipper-llm-bridge` |
| `watcher/` | Kick recorder, chat/audio spike detection, cuts to OpenShorts | `clipper-watcher` (CPUQuota=200%, MemoryMax=4G) |
| `history/` | job history + direct YouTube upload at `/history` | `clipper-history` |
| `deploy/` | systemd units, Caddy site, firewall rule | |

## Setup

1. `cd openshorts && cp .env.example.northstar .env && chmod 600 .env`, then
   `docker compose -p openshorts build && docker compose -p openshorts up -d`.
2. `cp llm-bridge/bridge.env.example llm-bridge/bridge.env` (chmod 600, same
   token as `LLM_API_KEY`), apply `deploy/firewall.md`.
3. `cd watcher && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`,
   edit `config.yaml` (only streamers with clipping programs).
4. Copy `deploy/systemd/*.service` to `/etc/systemd/system/`, `systemctl daemon-reload`,
   enable `clipper-llm-bridge clipper-watcher clipper-history`.
5. Append `deploy/caddy/northstar.caddy` to the Caddyfile with a real
   `caddy hash-password` hash, `caddy validate`, `systemctl reload caddy`.
6. YouTube: OAuth "Web application" client with redirect
   `https://northstar.aigeeks.dev/history/oauth/callback`, saved as
   `~/clipper/youtube/client_secret.json` (chmod 600), then Connect YouTube on `/history`.

Manual clip: `cd watcher && .venv/bin/python -I trigger.py <slug>`.

Never committed: `.env`, `bridge.env`, `youtube/`, recordings, `jobs.jsonl`.
