#!/usr/bin/env python3
"""Read-only clip history for OpenShorts: lists every job in the output volume.

Self-hosted OpenShorts has no job list; the dashboard only remembers the job
its own browser started. This page reads the jobs straight from the output
directory (each job folder holds *_metadata.json + the rendered clips), numbers
them in creation order and links clips through the dashboard's /videos/ proxy.

Optional: ~/clipper/watcher/jobs.jsonl lines {"job_id","streamer","credit",
"spike_time","channel_url"} annotate jobs created by the Kick watcher.

Env: HISTORY_HOST (127.0.0.1), HISTORY_PORT (8513), OUTPUT_DIR, WATCHER_JOBS.
"""
import glob
import html
import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

HOST = os.environ.get("HISTORY_HOST", "127.0.0.1")
PORT = int(os.environ.get("HISTORY_PORT", "8513"))
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/var/lib/docker/volumes/openshorts_os_output/_data")
WATCHER_JOBS = os.environ.get("WATCHER_JOBS", "/root/clipper/watcher/jobs.jsonl")
RETENTION_S = int(os.environ.get("JOB_RETENTION_SECONDS", "604800"))
JOB_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
CLIP_RE = re.compile(r"_clip_(\d+)\.mp4$")
e = html.escape


def watcher_notes():
    notes = {}
    try:
        with open(WATCHER_JOBS) as f:
            for line in f:
                try:
                    d = json.loads(line)
                    if JOB_RE.match(str(d.get("job_id", ""))):
                        notes[d["job_id"]] = d
                except (json.JSONDecodeError, KeyError):
                    continue
    except FileNotFoundError:
        pass
    return notes


def load_jobs():
    jobs = []
    try:
        names = os.listdir(OUTPUT_DIR)
    except FileNotFoundError:
        return jobs
    for name in names:
        path = os.path.join(OUTPUT_DIR, name)
        if not JOB_RE.match(name) or not os.path.isdir(path):
            continue
        files = os.listdir(path)
        meta = {}
        metas = [f for f in files if f.endswith("_metadata.json")]
        if metas:
            try:
                with open(os.path.join(path, metas[0])) as f:
                    meta = json.load(f)
            except (OSError, json.JSONDecodeError):
                meta = {}
        # clip number -> file, preferring the captioned ("subtitled_") render
        clips = {}
        for f in files:
            m = CLIP_RE.search(f)
            if not m:
                continue
            n = int(m.group(1))
            if n not in clips or f.startswith("subtitled_"):
                clips[n] = f
        created = min((os.path.getmtime(os.path.join(path, f)) for f in files), default=os.path.getmtime(path))
        jobs.append({"id": name, "created": created, "updated": os.path.getmtime(path),
                     "meta": meta, "clips": clips})
    jobs.sort(key=lambda j: j["created"])
    for i, j in enumerate(jobs, 1):
        j["serial"] = i
    return jobs


def fmt_t(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def fmt_s(s):
    try:
        s = float(s)
    except (TypeError, ValueError):
        return "?"
    return f"{int(s // 60)}:{int(s % 60):02d}"


def render(jobs, notes):
    total_clips = sum(len(j["clips"]) for j in jobs)
    out = [f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Clip History</title>
<style>
:root{{--bg:#f6f6f4;--card:#fff;--fg:#1d1d1b;--muted:#6b6b66;--line:#e2e2dc;--accent:#2f6fde;--chip:#eef1f7}}
@media (prefers-color-scheme:dark){{:root{{--bg:#141414;--card:#1e1e1e;--fg:#ececea;--muted:#9a9a94;--line:#2e2e2e;--accent:#7aa7ff;--chip:#262a33}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
header{{position:sticky;top:0;z-index:2;background:var(--bg);border-bottom:1px solid var(--line);padding:12px 16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}}
header h1{{font-size:18px;margin:0}}header .sub{{color:var(--muted);font-size:13px}}header a{{margin-left:auto;color:var(--accent);text-decoration:none;font-size:14px}}
main{{max-width:1100px;margin:0 auto;padding:16px}}
.job{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin:0 0 16px}}
.jh{{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}}.serial{{font-weight:700;font-size:20px;font-variant-numeric:tabular-nums}}
.meta{{color:var(--muted);font-size:13px}}.chip{{background:var(--chip);border-radius:999px;padding:1px 9px;font-size:12px}}
.btn{{border:1px solid var(--line);background:transparent;color:var(--accent);border-radius:7px;padding:4px 10px;font:inherit;font-size:13px;cursor:pointer;text-decoration:none}}
.jh .btn{{margin-left:auto}}
.clips{{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:14px;margin-top:12px}}
.clip video{{width:100%;aspect-ratio:9/16;background:#000;border-radius:8px;display:block}}
.clip h3{{font-size:14px;margin:8px 0 2px}}.clip p{{margin:4px 0;font-size:13px;color:var(--muted)}}
.row{{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}}
.empty{{color:var(--muted);text-align:center;padding:48px 0}}
</style></head><body>
<header><h1>Clip history</h1><span class="sub">{len(jobs)} jobs · {total_clips} clips · kept {RETENTION_S // 86400} days</span>
<a href="/">Open dashboard →</a></header><main>"""]
    if not jobs:
        out.append('<p class="empty">No jobs yet.</p>')
    for j in reversed(jobs):
        meta, note = j["meta"], notes.get(j["id"], {})
        shorts = meta.get("shorts") or []
        src = meta.get("source_video") or ""
        src = src[len(j["id"]) + 1:] if src.startswith(j["id"] + "_") else src
        status = "done" if j["clips"] and meta else ("processing" if time.time() - j["updated"] < 1800 else "no clips")
        who = ""
        if note.get("streamer"):
            who = f'<span class="chip">@{e(str(note.get("credit") or note["streamer"]))}</span>'
        spike = f'<span class="meta">spike {e(str(note["spike_time"]))}</span>' if note.get("spike_time") else ""
        out.append(f"""<section class="job" id="job-{j['serial']}"><div class="jh">
<span class="serial">#{j['serial']}</span><span class="meta">{fmt_t(j['created'])}</span>{who}{spike}
<span class="chip">{e(status)}</span><span class="meta">{e(src)}</span>
<button class="btn" data-job="{j['id']}" onclick="openEditor(this.dataset.job)">Open in editor</button></div>""")
        if j["clips"]:
            out.append('<div class="clips">')
            for n in sorted(j["clips"]):
                f = j["clips"][n]
                s = shorts[n - 1] if 0 < n <= len(shorts) and isinstance(shorts[n - 1], dict) else {}
                url = f"/videos/{j['id']}/{quote(f)}"
                title = s.get("video_title_for_youtube_short") or f"Clip {n}"
                desc = s.get("video_description_for_tiktok") or ""
                credit = note.get("credit") or note.get("streamer")
                if credit:
                    desc = f"{desc}\n\nCredit: @{credit}" + (f" {note['channel_url']}" if note.get("channel_url") else "")
                score = s.get("predicted_score")
                out.append(f"""<div class="clip"><video src="{url}" controls preload="metadata" playsinline></video>
<h3>{n}. {e(str(title))}</h3>
<p>{fmt_s(s.get('start'))}–{fmt_s(s.get('end'))}{f' · score {e(str(score))}' if score is not None else ''}</p>
{f'<p>Hook: {e(str(s["viral_hook_text"]))}</p>' if s.get("viral_hook_text") else ''}
<div class="row"><button class="btn" data-desc="{e(desc)}" onclick="copyDesc(this)">Copy description</button>
<a class="btn" href="{url}" download>Download</a></div></div>""")
            out.append("</div>")
        out.append("</section>")
    out.append("""</main><script>
function openEditor(id){try{localStorage.setItem('openshorts_session',JSON.stringify({jobId:id,status:'processing',timestamp:Date.now()}));}catch(e){}location.href='/';}
function copyDesc(b){navigator.clipboard.writeText(b.dataset.desc).then(()=>{const t=b.textContent;b.textContent='Copied';setTimeout(()=>b.textContent=t,1200)});}
</script></body></html>""")
    return "".join(out)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.split("?")[0].rstrip("/") not in ("/history", ""):
            self.send_error(404)
            return
        body = render(load_jobs(), watcher_notes()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
