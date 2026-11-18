#!/usr/bin/env python3
"""Manual clip: cut the last ~3 min of a streamer's buffer now and send it to OpenShorts.

Usage: .venv/bin/python -I trigger.py <slug>
Uses the same cut/submit code and config as the watcher; the job shows up on
/history tagged with the streamer's credit and "manual" as the signal.
"""
import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import watcher as w  # noqa: E402

slug = sys.argv[1] if len(sys.argv) > 1 else None
streamers = w.load_streamer_list()          # streamers.yaml (Streamers page) or config.yaml
cfg = next((s for s in streamers if s["slug"] == slug), None)
if not cfg:
    sys.exit(f"usage: trigger.py <slug>  (slugs: {[s['slug'] for s in streamers]})")
st = w.Streamer(cfg)
# Treat "now minus the after-window" as the moment so the whole cut is already buffered.
t = time.time() - w.CFG["cut"]["after_seconds"] - 5
path, _ = w.make_cut(st, t)
try:
    job_id = w.submit(path)
finally:
    os.remove(path)
rec = {"job_id": job_id, "streamer": st.slug, "platform": st.platform, "login": st.login,
       "credit": st.credit, "channel_url": st.url,
       "spike_time": dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
       "signals": {"manual": True}, "submitted": w.utc_now().isoformat(timespec="seconds")}
with open(w.CFG["paths"]["jobs_log"], "a") as f:
    f.write(json.dumps(rec) + "\n")
print(json.dumps(rec))
