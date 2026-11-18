# clipper

Live Kick and Twitch stream clipper. [OpenShorts](https://github.com/mutonby/openshorts) (MIT)
picks moments, transcribes and captions; this repo adds the live-stream glue.

- `main`: unmodified OpenShorts at upstream `07967c3` in `openshorts/`.
- Working branch: everything below.

## Pieces

| Path | What | Runs as |
|---|---|---|
| `openshorts/docker-compose.override.yml` | localhost-only ports 8510-8512, CPU/RAM caps, image code + volumes, fixed `br-openshorts` network | `docker compose -p openshorts up -d` |
| `openshorts/dashboard/src` | dashboard patches: Projects tab and Streamers tab when self-hosted | (Vite dev server) |
| `llm-bridge/` | OpenAI-compatible endpoint backed by headless Claude Code (text + images) | `clipper-llm-bridge` |
| `watcher/` | Kick/Twitch recorder, chat/audio spike detection, cuts to OpenShorts, stacked and viral renders | `clipper-watcher` (CPUQuota=200%, MemoryMax=4G) |
| `history/` | clip history, streamer management, YouTube upload with generated SEO copy | `clipper-history` |
| `deploy/` | systemd units, Caddy site, firewall rule | |

## Flow

1. `watcher` records each enabled streamer (`watcher/streamers.yaml`, edited from the
   Streamers page) into 2-min chunks kept for 30 min, and reads chat.
2. A chat spike (2x the rolling baseline, or 1.5x plus a loudness jump) cuts ~3 min
   around it and sends it to OpenShorts. Overlapping spikes are merged; at most 3
   jobs wait at a time.
3. When OpenShorts finishes, each clip is re-rendered 9:16 with gameplay on top, the
   streamer's webcam below (found by Claude on frames of that clip) and captions on
   the seam. Clips without a live webcam keep OpenShorts' render.
4. Clips are reviewed on the history page or the dashboard's Projects tab. YouTube
   uploads are manual, private, with Claude-written title, description and tags.

## Setup

1. `cd openshorts && cp .env.example.clipper .env && chmod 600 .env`, then
   `docker compose -p openshorts build && docker compose -p openshorts up -d`.
2. `cp llm-bridge/bridge.env.example llm-bridge/bridge.env` (chmod 600, same token
   as `LLM_API_KEY`), apply `deploy/firewall.md`.
3. `cd watcher && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`,
   `cp config.example.yaml config.yaml`; add streamers on the Streamers page.
4. Copy `deploy/systemd/*.service` to `/etc/systemd/system/` (adjust paths and
   `YOUTUBE_REDIRECT_URI`), `systemctl daemon-reload`, enable
   `clipper-llm-bridge clipper-watcher clipper-history`.
5. Add `deploy/caddy/clipper.caddy` to the Caddyfile with your domain and a
   `caddy hash-password` hash, `caddy validate`, `systemctl reload caddy`.
6. Twitch (optional): create an application at https://dev.twitch.tv/console and put
   `TWITCH_CLIENT_ID=` / `TWITCH_CLIENT_SECRET=` in `watcher/twitch.env` (chmod 600).
   Live status uses the official Helix API with that app; chat is read with Twitch's
   anonymous read-only IRC login.
7. YouTube: OAuth "Web application" client with redirect
   `https://<your-domain>/history/oauth/callback`, saved as
   `youtube/client_secret.json` (chmod 600), then Connect YouTube on the history page.

Manual clip: `cd watcher && .venv/bin/python -I trigger.py <slug>`.
Stack a finished job by hand: `.venv/bin/python -I stack.py render <job_id>`.

Only add streamers who run a clipping program, and keep the credit line in every post.
Never committed: `.env`, `bridge.env`, `youtube/`, recordings, `jobs.jsonl`,
`streamers.yaml`, `config.yaml`, webcam previews.
