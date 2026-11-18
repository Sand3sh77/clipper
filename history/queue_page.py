"""Queue page (/history/queue) and the status bar shown on every page.

What is processing right now comes from OpenShorts (/api/status of the jobs
the watcher is tracking); what waits comes from watcher/queue.json, which this
page edits through cutqueue (reorder, sort, trim/settings, delete). Raw cuts
can be previewed before they are processed.
"""
import html
import json
import os
import sys
import time
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCHER_DIR = os.path.join(REPO, "watcher")
sys.path.insert(0, WATCHER_DIR)
import cutqueue  # noqa: E402
import youtube as yt  # noqa: E402  (history/youtube.py: the YouTube upload queue)

OPENSHORTS_API = os.environ.get("OPENSHORTS_API", "http://127.0.0.1:8510")
STATUS_FILE = os.path.join(WATCHER_DIR, "status.json")
JOBS_LOG = os.path.join(WATCHER_DIR, "jobs.jsonl")
e = html.escape

STAGES = [("Transcrib", "transcribing speech"), ("Analyzing", "picking the best moments"),
          ("scene", "finding scene cuts"), ("framed", "framing the clips"), ("Framing", "framing the clips"),
          ("Burning subtitles", "burning in captions"), ("Captions burned", "burning in captions"),
          ("ready", "finishing"), ("queued", "waiting for OpenShorts")]


_status_cache = {}          # job_id -> (fetched_at, status dict or None)
_FINAL = ("completed", "failed", "error", "cancelled")


def _fetch_status(job_id):
    try:
        with urllib.request.urlopen(f"{OPENSHORTS_API}/api/status/{job_id}", timeout=2) as r:
            return json.load(r)
    except Exception:  # noqa: BLE001 - unknown job, or OpenShorts busy: treat as unknown for now
        return None


def _os_status(job_id):
    """OpenShorts job status, cached: finished jobs for good, running ones for 10 s,
    unknown ones for 60 s. A busy OpenShorts can no longer stall a page."""
    hit = _status_cache.get(job_id)
    if hit:
        at, st = hit
        if (st and st.get("status") in _FINAL) or time.time() - at < (10 if st else 60):
            return st
    st = _fetch_status(job_id)
    _status_cache[job_id] = (time.time(), st)
    return st


def prefetch(job_ids):
    """Warm the cache for many jobs at once, in parallel."""
    from concurrent.futures import ThreadPoolExecutor
    todo = [j for j in job_ids if not (_status_cache.get(j) and (
        (_status_cache[j][1] or {}).get("status") in _FINAL or time.time() - _status_cache[j][0] < 10))]
    if todo:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for j, st in zip(todo, ex.map(_fetch_status, todo)):
                _status_cache[j] = (time.time(), st)


def _job_notes():
    notes = {}
    try:
        with open(JOBS_LOG) as f:
            for line in f:
                try:
                    r = json.loads(line)
                    notes[r["job_id"]] = r
                except (ValueError, KeyError):
                    continue
    except FileNotFoundError:
        pass
    return notes


def failure_reason(st):
    """The most readable error line of a failed job."""
    import re as _re
    lines = [str(x).replace("❌", "").strip() for x in (st or {}).get("logs") or [] if "❌" in str(x)]
    lines = [l for l in lines if _re.search(r"[A-Za-z]{3}", l)]
    return lines[-1][:220] if lines else "no usable moments found"


def stage_of(st):
    logs = [str(x) for x in (st or {}).get("logs") or []]
    for line in reversed(logs[-6:]):
        for key, label in STAGES:
            if key.lower() in line.lower():
                return label
    return "working"


def in_openshorts():
    """Jobs the watcher tracks that OpenShorts has not finished: [(job_id, status, note)]."""
    try:
        with open(STATUS_FILE) as f:
            pending = json.load(f).get("pending_jobs") or []
    except (FileNotFoundError, json.JSONDecodeError):
        pending = []
    notes, out = _job_notes(), []
    prefetch(pending)
    for jid in pending:
        st = _os_status(jid)
        if st and st.get("status") in ("processing", "queued"):
            out.append((jid, st, notes.get(jid, {})))
    out.sort(key=lambda x: (x[1].get("status") != "processing", (x[1].get("queue") or {}).get("position") or 0))
    return out


def stacking_now():
    """[(job_id, note)] being given the webcam layout + viral edit by the watcher."""
    try:
        with open(STATUS_FILE) as f:
            ids = json.load(f).get("stacking") or []
    except (FileNotFoundError, json.JSONDecodeError):
        ids = []
    notes = _job_notes()
    return [(j, notes.get(j, {})) for j in ids]


def _elapsed(st):
    times = (st or {}).get("log_times") or []
    if not times:
        return ""
    began = float(times[1] if len(times) > 1 else times[0])   # [0] is "queued", [1] is when work began
    m = int((time.time() - began) // 60)
    return f"{m} min" if m else "just started"


def status_bar():
    """One line for the top of every page."""
    running = in_openshorts()
    finishing = stacking_now()
    waiting = len(cutqueue.snapshot()["items"])
    if not running and not finishing and not waiting and not yt.queue():
        return '<div class="statusbar idle">Idle: nothing processing or waiting.</div>'
    parts = []
    for jid, st, note in running[:1]:
        if st.get("status") == "processing":
            parts.append(f'⚙ Processing <b>@{e(str(note.get("credit") or note.get("streamer") or "?"))}</b> '
                         f'({e(stage_of(st))}, {e(_elapsed(st))})')
    for jid, note in finishing[:1]:
        parts.append(f'🎬 Adding webcam layout + viral edit for <b>@{e(str(note.get("credit") or note.get("streamer") or "?"))}</b>')
    extra = len(running) - (1 if any("Processing" in p for p in parts) else 0)
    if extra > 0:
        parts.append(f"{extra} more inside OpenShorts")
    parts.append(f"{waiting} cut{'s' if waiting != 1 else ''} waiting")
    ytq = len(yt.queue())
    if ytq:
        parts.append(f"{ytq} waiting for YouTube")
    return f'<div class="statusbar">{" · ".join(parts)} · <a href="/history/queue" target="_top">open queue →</a></div>'


def status_json():
    """Small, cheap snapshot for the pages' live status line."""
    running = in_openshorts()
    waiting = len(cutqueue.snapshot()["items"])
    done = 0
    try:
        out_dir = os.environ.get("OUTPUT_DIR", "/var/lib/docker/volumes/openshorts_os_output/_data")
        done = sum(1 for d in os.listdir(out_dir) if os.path.isfile(os.path.join(out_dir, d, "stacked.json")))
    except OSError:
        pass
    # "sig" changes when something finishes or the queue changes, not every second
    sig = f"{sorted(j for j, _, _ in running)}|{waiting}|{done}|{len(yt.queue())}"
    return {"bar": status_bar(), "sig": sig}


# Live status line + "refresh" banner instead of reloading the whole page.
LIVE_JS = """<div id="fresh" class="fresh" hidden>Something finished or the queue changed.
<button class="btn sm primary" onclick="location.reload()">Refresh</button></div>
<script>(function(){let first=null;async function tick(){try{const r=await fetch('/history/status.json',{cache:'no-store'});
const d=await r.json();const b=document.querySelector('.statusbar');if(b)b.outerHTML=d.bar;
if(first===null)first=d.sig;else if(d.sig!==first)document.getElementById('fresh').hidden=false;}catch(e){}}
tick();setInterval(tick,10000);})();</script>"""

STATUS_CSS = """.fresh{position:fixed;right:16px;bottom:16px;z-index:9;background:var(--card);border:1px solid var(--line);
border-radius:10px;padding:10px 12px;box-shadow:0 4px 18px rgba(0,0,0,.15);font-size:14px;display:flex;gap:10px;align-items:center}
.fresh[hidden]{display:none}
.statusbar{background:var(--chip);border-bottom:1px solid var(--line);padding:8px 16px;font-size:13px}
.statusbar.idle{color:var(--muted)}.statusbar a{color:var(--accent);text-decoration:none}"""


def _fmt_ago(ts):
    s = time.time() - float(ts)
    return f"{int(s)}s ago" if s < 90 else f"{int(s // 60)} min ago" if s < 5400 else f"{s / 3600:.1f} h ago"


def _strength(sig):
    if (sig or {}).get("manual"):
        return "Clip now"
    r = f'{sig.get("ratio", "?")}× chat'
    return r + (" + audio" if sig.get("audio_spike") else "")


def handle_post(form):
    a, qid = form.get("action", ""), form.get("id", "")
    if a == "remove":
        return "Removed from the queue." if cutqueue.remove(qid) else "Already gone."
    if a in ("up", "down", "top", "bottom"):
        cutqueue.move(qid, a)
        return ""
    if a == "sort":
        key = form.get("key", "strength")
        if key in ("strength", "newest", "oldest", "streamer"):
            cutqueue.sort(key)
            return f"Sorted by {key}."
    if a == "edit":
        def num(k, lo, hi, cast=float):
            v = (form.get(k) or "").strip()
            if v == "":
                return None
            return max(lo, min(hi, cast(v)))
        try:
            st = {"target_clips": num("target_clips", 1, 5, int) or 2,
                  "clip_min_seconds": num("clip_min_seconds", 5, 170) or 15,
                  "clip_max_seconds": num("clip_max_seconds", 10, 180) or 60,
                  "source_start": num("source_start", 0, 600), "source_end": num("source_end", 1, 600)}
        except ValueError:
            return "Numbers only, please."
        if st["clip_max_seconds"] < st["clip_min_seconds"] + 5:
            return "Max length must be at least 5 s above min length."
        if st["source_start"] is not None and st["source_end"] is not None and st["source_end"] <= st["source_start"] + 10:
            return "Trim end must be at least 10 s after trim start."
        return "Saved." if cutqueue.update_settings(qid, st) else "That cut is already processing."
    if a in ("yt_up", "yt_down", "yt_top"):
        yt.move_queued(form.get("key", ""), a[3:])
        return ""
    if a == "yt_remove":
        yt.dequeue(form.get("key", ""))
        return "Removed from the YouTube queue (the clip itself is kept)."
    if a == "yt_retry":
        if not yt.queue():
            return "Nothing waiting for YouTube."
        import threading
        threading.Thread(target=yt.drain, daemon=True).start()
        return "Trying the YouTube queue now; refresh in a minute to see what went up."
    if a == "discard":
        cutqueue.discard_when_done(form.get("job", ""))
        return "This job's clips will be thrown away when it finishes."
    return "Unknown action."


def render(msg, nav_html, nav_css):
    q = cutqueue.snapshot()
    running = in_openshorts()
    discard = set(q.get("discard") or [])
    run_html = []
    for jid, note in stacking_now():
        run_html.append(f'<div class="item run"><div><b>@{e(str(note.get("credit") or note.get("streamer") or "?"))}</b> · spike '
                        f'{e(str(note.get("spike_time", "")))}<div class="muted">🎬 OpenShorts is done; finding the webcam, '
                        f'rendering gameplay-over-webcam and the viral edit. The next cut starts after this.</div></div></div>')
    for jid, st, note in running:
        who = e(str(note.get("credit") or note.get("streamer") or "?"))
        if st.get("status") == "processing":
            state = f'⚙ {e(stage_of(st))} · {e(_elapsed(st))}'
        else:
            pos = (st.get("queue") or {}).get("position")
            state = f"inside OpenShorts' own queue{f' (#{pos})' if pos else ''}, can't be reordered"
        btn = ('<span class="chip">will be discarded</span>' if jid in discard else
               f'<form method="post"><input type="hidden" name="action" value="discard"><input type="hidden" name="job" value="{jid}">'
               f'<button class="btn danger" onclick="return confirm(\'Throw away the clips of this job when it finishes?\')">Discard when done</button></form>')
        run_html.append(f'<div class="item run"><div><b>@{who}</b> · spike {e(str(note.get("spike_time", "")))} · '
                        f'{e(_strength(note.get("signals")))}<div class="muted">{state}</div></div>{btn}</div>')
    items_html = []
    for i, it in enumerate(q["items"], 1):
        qid = e(it["id"])
        s = it.get("settings") or {}
        cut_url = f"/history/cut/{e(it['cut'])}" if it.get("cut") else ""
        thumb = (f'<img src="/history/cut/{e(it["thumb"])}" alt="frame at the spike" loading="lazy">'
                 if it.get("thumb") else '<div class="nothumb">no preview</div>')
        trim = ""
        if s.get("source_start") is not None or s.get("source_end") is not None:
            trim = f' · trim {s.get("source_start") or 0:g}–{s.get("source_end") or "end"}s'

        def mv(action, label, title):
            return (f'<form method="post"><input type="hidden" name="action" value="{action}"><input type="hidden" name="id" value="{qid}">'
                    f'<button class="btn sm" title="{title}">{label}</button></form>')
        items_html.append(f"""<div class="item" id="q-{qid}">
<div class="pos">{i}</div>
<details class="pv"><summary>{thumb}<span class="play">▶ preview cut</span></summary>
<video src="{cut_url}" controls preload="none" playsinline></video></details>
<div class="info"><b>@{e(str(it.get("credit") or it.get("slug")))}</b> <span class="chip">{e(it.get("platform", "kick").title())}</span>
<div class="muted">{e(_strength(it.get("signals")))} · spike {e(str(it.get("spike_time", "")))} · queued {e(_fmt_ago(it["created"]))}</div>
<div class="muted">{s.get("target_clips", 2)} clip(s), {s.get("clip_min_seconds", 15):g}–{s.get("clip_max_seconds", 60):g}s{trim}</div>
<details class="edit"><summary>Edit</summary><form method="post" class="grid">
<input type="hidden" name="action" value="edit"><input type="hidden" name="id" value="{qid}">
<label>Clips <input name="target_clips" type="number" min="1" max="5" value="{s.get('target_clips', 2)}"></label>
<label>Min s <input name="clip_min_seconds" type="number" min="5" max="170" value="{s.get('clip_min_seconds', 15):g}"></label>
<label>Max s <input name="clip_max_seconds" type="number" min="10" max="180" value="{s.get('clip_max_seconds', 60):g}"></label>
<label>Trim from s <input name="source_start" type="number" min="0" max="600" step="1" value="{'' if s.get('source_start') is None else f"{s['source_start']:g}"}" placeholder="0"></label>
<label>Trim to s <input name="source_end" type="number" min="1" max="600" step="1" value="{'' if s.get('source_end') is None else f"{s['source_end']:g}"}" placeholder="end"></label>
<button class="btn primary">Save</button></form>
<p class="muted small">The spike is at {it.get("spike_offset", 150):g}s in the cut. Trim to just the part you want and the clips are picked from that.</p></details>
</div>
<div class="acts">{mv("top", "⤒", "Process next")}{mv("up", "▲", "Move up")}{mv("down", "▼", "Move down")}
<form method="post"><input type="hidden" name="action" value="remove"><input type="hidden" name="id" value="{qid}">
<button class="btn sm danger" onclick="return confirm('Delete this cut from the queue?')" title="Delete">✕</button></form></div>
</div>""")
    ytq = yt.queue()
    yt_html = []
    for i, it in enumerate(ytq, 1):
        key = e(it["key"])
        ver = "viral edit" if os.path.basename(it.get("path", "")).startswith("viral_") else "plain"
        err = f'<div class="muted bad">last error: {e(str(it["last_error"])[:160])}</div>' if it.get("last_error") else ""

        def ymv(action, label, title):
            return (f'<form method="post"><input type="hidden" name="action" value="{action}"><input type="hidden" name="key" value="{key}">'
                    f'<button class="btn sm" title="{title}">{label}</button></form>')
        yt_html.append(f"""<div class="item ytq"><div class="pos">{i}</div>
<div class="info"><b>{e(str(it.get("title", "")))}</b>
<div class="muted">{e(str(it.get("label", "")))} · {ver} · queued {e(str(it.get("queued", "")))}</div>{err}</div>
<div class="acts">{ymv("yt_top", "⤒", "Upload first")}{ymv("yt_up", "▲", "Move up")}{ymv("yt_down", "▼", "Move down")}
<form method="post"><input type="hidden" name="action" value="yt_remove"><input type="hidden" name="key" value="{key}">
<button class="btn sm danger" onclick="return confirm('Remove from the YouTube queue? The clip stays in Clip history.')" title="Remove">✕</button></form></div></div>""")
    nt, st_ = yt.STATE.get("next_try"), yt.STATE
    yt_info = []
    if st_.get("running"):
        yt_info.append("uploading now…")
    elif nt and ytq:
        yt_info.append(f"next automatic try in {max(0, int((nt - time.time()) // 60))} min")
    if st_.get("last_try"):
        yt_info.append(f"last try {_fmt_ago(st_['last_try'])}: {st_.get('last_result')}")
    yt_bar = (f'<div class="sorts"><form method="post"><input type="hidden" name="action" value="yt_retry">'
              f'<button class="btn sm primary">Try now</button></form><span class="muted">{e(" · ".join(yt_info))}</span></div>'
              if ytq else "")
    sorts = "".join(f'<form method="post"><input type="hidden" name="action" value="sort"><input type="hidden" name="key" value="{k}">'
                    f'<button class="btn sm">{label}</button></form>'
                    for k, label in (("strength", "Strongest first"), ("newest", "Newest first"),
                                     ("oldest", "Oldest first"), ("streamer", "By streamer")))
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Clip Queue</title>
<style>
:root{{--bg:#f6f6f4;--card:#fff;--fg:#1d1d1b;--muted:#6b6b66;--line:#e2e2dc;--accent:#2f6fde;--chip:#eef1f7;--bad:#d23b3b}}
@media (prefers-color-scheme:dark){{:root{{--bg:#141414;--card:#1e1e1e;--fg:#ececea;--muted:#9a9a94;--line:#2e2e2e;--accent:#7aa7ff;--chip:#262a33;--bad:#ff6b6b}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
header{{position:sticky;top:0;background:var(--bg);border-bottom:1px solid var(--line);padding:12px 16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap;z-index:2}}
header h1{{font-size:18px;margin:0}}{nav_css}{STATUS_CSS}
main{{max-width:1000px;margin:0 auto;padding:16px}}h2{{font-size:15px;margin:22px 0 8px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em}}
.muted{{color:var(--muted);font-size:13px}}.small{{font-size:12px}}.chip{{display:inline-block;background:var(--chip);border-radius:999px;padding:1px 9px;font-size:12px}}
.item{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px;margin-bottom:10px;display:grid;grid-template-columns:28px 200px 1fr auto;gap:12px;align-items:start}}
.item.run{{display:flex;justify-content:space-between;align-items:center}}
.pos{{font-weight:700;font-size:18px;color:var(--muted);text-align:center;padding-top:4px}}
.pv summary{{list-style:none;cursor:pointer;position:relative}}.pv summary::-webkit-details-marker{{display:none}}
.pv img,.nothumb{{width:200px;aspect-ratio:16/9;object-fit:cover;border-radius:7px;display:block;background:#000}}
.nothumb{{display:grid;place-items:center;color:#aaa;font-size:12px}}
.play{{position:absolute;left:6px;bottom:6px;background:rgba(0,0,0,.7);color:#fff;font-size:12px;padding:2px 8px;border-radius:6px}}
.pv video{{width:200px;margin-top:6px;border-radius:7px}}.pv[open] video{{width:100%;max-width:420px}}
.acts{{display:flex;gap:4px;flex-wrap:wrap;justify-content:flex-end;max-width:170px}}form{{display:inline}}
.btn{{border:1px solid var(--line);background:transparent;color:var(--accent);border-radius:7px;padding:5px 11px;font:inherit;font-size:13px;cursor:pointer}}
.btn.sm{{padding:3px 9px}}.btn.danger{{color:var(--bad)}}.btn.primary{{background:var(--accent);color:#fff;border-color:var(--accent)}}
.edit summary{{cursor:pointer;color:var(--accent);font-size:13px;margin-top:6px}}
.grid{{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px;align-items:end}}
.grid label{{font-size:12px;color:var(--muted);display:flex;flex-direction:column;gap:2px}}
.grid input{{width:84px;font:inherit;font-size:14px;padding:4px 6px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg)}}
.flash{{background:var(--chip);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-bottom:12px}}
.sorts{{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px}}
.item.ytq{{grid-template-columns:28px 1fr auto}}.bad{{color:var(--bad)}}
@media (max-width:720px){{.item{{grid-template-columns:24px 1fr}}.pv{{grid-column:2}}.info{{grid-column:1 / -1}}.acts{{grid-column:1 / -1;justify-content:flex-start;max-width:none}}}}
</style></head><body>
<header><h1>Clip queue</h1>{nav_html}</header>{status_bar()}<main>
{f'<div class="flash">{e(msg)}</div>' if msg else ''}
<h2>Processing ({len(running) + len(stacking_now())})</h2>
<p class="muted small">One clip at a time: OpenShorts picks the moments, then the webcam layout and viral edit are made, and only then does the next cut start.</p>
{''.join(run_html) or '<p class="muted">Nothing processing.</p>'}
<h2>Waiting ({len(q["items"])})</h2>
<div class="sorts"><span class="muted">Sort:</span>{sorts}</div><p class="muted small">Top of the list is processed next. One cut takes about 7-10 minutes.</p>
{''.join(items_html) or '<p class="muted">No cuts waiting. Spikes and Clip now add them here.</p>'}
<h2>Waiting for YouTube ({len(ytq)})</h2>
<p class="muted small">Clips you pressed Upload on while YouTube's daily upload limit was reached. They go up in this order, automatically, as soon as YouTube allows.</p>
{yt_bar}
{''.join(yt_html) or '<p class="muted">Nothing waiting for YouTube.</p>'}
</main>{LIVE_JS}</body></html>"""
