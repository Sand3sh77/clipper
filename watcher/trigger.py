#!/usr/bin/env python3
"""Manual clip: cut the last ~3 min of a streamer's buffer now and put it at the top of the queue.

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
qid = w.enqueue_cut(st, t, {"manual": True}, top=True)   # Clip now jumps the queue
print(json.dumps({"queued": qid, "streamer": st.slug}))
