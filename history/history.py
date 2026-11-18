#!/usr/bin/env python3
"""Read-only clip history for OpenShorts: lists every job in the output volume.

Self-hosted OpenShorts has no job list; the dashboard only remembers the job
its own browser started. This page reads the jobs straight from the output
directory (each job folder holds *_metadata.json + the rendered clips), numbers
them in creation order and links clips through the dashboard's /videos/ proxy.

Optional: watcher/jobs.jsonl lines {"job_id","streamer","credit",
"spike_time","channel_url"} annotate jobs created by the live watcher.

Env: HISTORY_HOST (127.0.0.1), HISTORY_PORT (8513), OUTPUT_DIR, WATCHER_JOBS.
"""
import glob
import html
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I drops the script dir
import queue_page  # noqa: E402
import seo  # noqa: E402
import streamers as sm  # noqa: E402
import youtube as yt  # noqa: E402

sys.path.insert(1, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "watcher"))
import stack  # noqa: E402  (delete helpers)

CUTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "watcher", "cuts")
CUT_RE = re.compile(r"^[A-Za-z0-9_.-]+\.(mp4|jpg)$")

HOST = os.environ.get("HISTORY_HOST", "127.0.0.1")
PORT = int(os.environ.get("HISTORY_PORT", "8513"))
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/var/lib/docker/volumes/openshorts_os_output/_data")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCHER_JOBS = os.environ.get("WATCHER_JOBS", os.path.join(REPO, "watcher", "jobs.jsonl"))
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
        # clip number -> file: stacked (gameplay over facecam) > captioned > raw
        clips = {}
        clips_rank = {}
        virals = {}
        for f in files:
            m = CLIP_RE.search(f)
            if not m:
                continue
            n = int(m.group(1))
            if f.startswith("viral_"):          # offered next to the clip, never instead of it
                virals[n] = f
                continue
            rank = 2 if f.startswith("stacked_") else 1 if f.startswith("subtitled_") else 0
            if n not in clips or rank > clips_rank[n]:
                clips[n], clips_rank[n] = f, rank
        created = min((os.path.getmtime(os.path.join(path, f)) for f in files), default=os.path.getmtime(path))
        jobs.append({"id": name, "created": created, "updated": os.path.getmtime(path),
                     "meta": meta, "clips": clips, "viral": virals,
                     "stacked": _stacked_report(path)})
    jobs.sort(key=lambda j: j["created"])
    for i, j in enumerate(jobs, 1):
        j["serial"] = i
    return jobs


def clip_info(j, n, note):
    """(file path, short metadata, title, description) for clip n of job j."""
    shorts = j["meta"].get("shorts") or []
    s = shorts[n - 1] if 0 < n <= len(shorts) and isinstance(shorts[n - 1], dict) else {}
    title = s.get("video_title_for_youtube_short") or f"Clip {n}"
    desc = s.get("video_description_for_tiktok") or ""
    credit = note.get("credit") or note.get("streamer")
    if credit:
        desc = f"{desc}\n\nCredit: @{credit}" + (f" {note['channel_url']}" if note.get("channel_url") else "")
    return os.path.join(OUTPUT_DIR, j["id"], j["clips"][n]), s, title, desc


def _stacked_report(job_path):
    try:
        with open(os.path.join(job_path, "stacked.json")) as f:
            return {int(k): v for k, v in json.load(f).items()}
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        return {}


def fmt_t(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def fmt_s(s):
    try:
        s = float(s)
    except (TypeError, ValueError):
        return "?"
    return f"{int(s // 60)}:{int(s % 60):02d}"


def viral_link(j, n):
    f = j.get("viral", {}).get(n)
    if not f:
        return ""
    return f'<a class="btn" href="/videos/{j["id"]}/{quote(f)}" target="_blank" rel="noopener">▶ Viral edit</a>'


def layout_note(j, n):
    r = j.get("stacked", {}).get(n)
    if j["clips"][n].startswith("stacked_"):
        return ' · <span class="chip">gameplay + facecam</span>'
    if r and not r.get("stacked"):
        return f' · <span title="{e(r.get("reason", ""))}">center crop (no live facecam)</span>'
    return ""


def render(jobs, notes, msg=""):
    total_clips = sum(len(j["clips"]) for j in jobs)
    queue_page.prefetch([j["id"] for j in jobs if not j["clips"]])   # one parallel round, cached
    done = yt.uploads()
    if not yt.configured():
        ytbar = '<span class="sub">YouTube: needs client_secret.json + YOUTUBE_REDIRECT_URI</span>'
    elif yt.connected():
        ytbar = '<span class="chip">YouTube connected</span>'
    else:
        ytbar = '<a class="btn" href="/history/oauth/start">Connect YouTube</a>'
    flash = f'<div class="flash">{e(msg)}</div>' if msg else ""
    out = [f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Clip History</title>
<style>
:root{{--bg:#f6f6f4;--card:#fff;--fg:#1d1d1b;--muted:#6b6b66;--line:#e2e2dc;--accent:#2f6fde;--chip:#eef1f7}}
@media (prefers-color-scheme:dark){{:root{{--bg:#141414;--card:#1e1e1e;--fg:#ececea;--muted:#9a9a94;--line:#2e2e2e;--accent:#7aa7ff;--chip:#262a33}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
header{{position:sticky;top:0;z-index:2;background:var(--bg);border-bottom:1px solid var(--line);padding:12px 16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}}
header h1{{font-size:18px;margin:0}}header .sub{{color:var(--muted);font-size:13px}}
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
.flash{{background:var(--chip);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin:0 0 16px;white-space:pre-wrap}}
form{{display:inline}}.ok{{color:#2e9e5b;font-size:13px}}
.btn.primary{{background:var(--accent);color:#fff;border-color:var(--accent)}}.btn:disabled{{opacity:.6}}
.btn.danger{{color:#d23b3b}}.proc{{margin:10px 0 0;padding:10px 12px;border-radius:8px;background:var(--chip);font-size:14px}}.proc.bad{{color:#d23b3b}}
{sm.NAV_CSS}{queue_page.STATUS_CSS}
</style></head><body>
<header><h1>Clip history</h1><span class="sub">{len(jobs)} jobs · {total_clips} clips · kept {RETENTION_S // 86400} days</span>
{ytbar}{sm.nav("history")}</header>{queue_page.status_bar()}<main>{flash}"""]
    if not jobs:
        out.append('<p class="empty">No jobs yet.</p>')
    for j in reversed(jobs):
        meta, note = j["meta"], notes.get(j["id"], {})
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
<button class="btn" data-job="{j['id']}" onclick="openEditor(this.dataset.job)">Open in editor</button>
<form method="post" action="/history/delete" onsubmit="return confirm('Delete this whole project and all its clips?')">
<input type="hidden" name="job" value="{j['id']}"><button class="btn danger">Delete project</button></form></div>""")
        if not j["clips"]:
            st = queue_page._os_status(j["id"])
            if st and st.get("status") in ("processing", "queued"):
                label = (f"⚙ {queue_page.stage_of(st)} · {queue_page._elapsed(st)}" if st.get("status") == "processing"
                         else "waiting inside OpenShorts")
                out.append(f'<p class="proc">{e(label)}. Clips appear here when it is done; the page refreshes itself.</p>')
            elif st and st.get("status") in ("failed", "error"):
                out.append(f'<p class="proc bad">Failed: {e(queue_page.failure_reason(st))}</p>')
        if j["clips"]:
            out.append('<div class="clips">')
            for n in sorted(j["clips"]):
                f = j["clips"][n]
                _, s, title, desc = clip_info(j, n, note)
                url = f"/videos/{j['id']}/{quote(f)}"
                score = s.get("predicted_score")
                key = f"{j['id']}/{n}"
                queued = {q["key"]: q for q in yt.queue()}
                if key in queued:
                    ytbtn = (f'<span class="chip">⏳ Queued for YouTube</span>'
                             f'<form method="post" action="/history/upload/cancel"><input type="hidden" name="job" value="{j["id"]}">'
                             f'<input type="hidden" name="n" value="{n}"><button class="btn">Cancel</button></form>')
                elif key in done:
                    vid = e(done[key]["video_id"])
                    ytbtn = (f'<a class="btn ok" href="https://studio.youtube.com/video/{vid}/edit" target="_blank" '
                             f'rel="noopener">✓ On YouTube ({e(done[key].get("privacy", "private"))}) — open in Studio</a>')
                elif yt.connected():
                    # One click: generated SEO copy, viral edit when there is one.
                    ver = "viral" if j.get("viral", {}).get(n) else "plain"
                    ytbtn = (f'<form method="post" action="/history/upload" onsubmit="const b=this.querySelector(\'button\');'
                             f'b.disabled=true;b.textContent=\'Uploading… (up to a minute)\'">'
                             f'<input type="hidden" name="job" value="{j["id"]}"><input type="hidden" name="n" value="{n}">'
                             f'<input type="hidden" name="version" value="{ver}">'
                             f'<button class="btn primary">Upload to YouTube</button></form>'
                             f'<a class="btn" href="/history/youtube?{urlencode({"job": j["id"], "n": n})}">edit first</a>')
                else:
                    ytbtn = (f'<a class="btn" href="/history/youtube?{urlencode({"job": j["id"], "n": n})}">'
                             f'YouTube post preview</a>')
                out.append(f"""<div class="clip"><video src="{url}" controls preload="metadata" playsinline></video>
<h3>{n}. {e(str(title))}</h3>
<p>{fmt_s(s.get('start'))}–{fmt_s(s.get('end'))}{f' · score {e(str(score))}' if score is not None else ''}{layout_note(j, n)}</p>
{f'<p>Hook: {e(str(s["viral_hook_text"]))}</p>' if s.get("viral_hook_text") else ''}
<div class="row"><button class="btn" data-desc="{e(desc)}" onclick="copyDesc(this)">Copy description</button>
<a class="btn" href="{url}" download>Download</a>{viral_link(j, n)}{ytbtn}
<form method="post" action="/history/delete" onsubmit="return confirm('Delete this clip (all its versions)?')">
<input type="hidden" name="job" value="{j['id']}"><input type="hidden" name="n" value="{n}">
<button class="btn danger" title="Delete this clip">Delete clip</button></form></div></div>""")
            out.append("</div>")
        out.append("</section>")
    out.append("""</main><script>
function openEditor(id){try{localStorage.setItem('openshorts_session',JSON.stringify({jobId:id,status:'processing',timestamp:Date.now()}));}catch(e){}location.href='/';}
function copyDesc(b){navigator.clipboard.writeText(b.dataset.desc).then(()=>{const t=b.textContent;b.textContent='Copied';setTimeout(()=>b.textContent=t,1200)});}
</script>""" + queue_page.LIVE_JS + "</body></html>")
    return "".join(out)


def render_yt_form(j, n, note, refresh=False):
    path, s, _, _ = clip_info(j, n, note)
    streamer = str(note.get("credit") or note.get("streamer") or "streamer")
    m = seo.generate(f"{j['id']}/{n}", j["meta"], s, streamer, note.get("channel_url"), refresh=refresh)
    url = f"/videos/{j['id']}/{quote(j['clips'][n])}"
    vfile = j.get("viral", {}).get(n)
    vurl = f"/videos/{j['id']}/{quote(vfile)}" if vfile else None
    connected = yt.connected()
    choice = "" if not vurl else f"""<label>Version</label>
<div class="ver"><label><input type="radio" name="version" value="viral" checked onchange="pv.src='{vurl}'"> Viral edit (hook, zooms, sound effects)</label>
<label><input type="radio" name="version" value="plain" onchange="pv.src='{url}'"> Plain</label></div>"""
    src = "written by Claude" if m.get("source") == "claude" else "template (Claude unavailable)"
    q = urlencode({"job": j["id"], "n": n})
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>YouTube Post</title>
<style>
:root{{--bg:#f6f6f4;--card:#fff;--fg:#1d1d1b;--muted:#6b6b66;--line:#e2e2dc;--accent:#2f6fde;--chip:#eef1f7}}
@media (prefers-color-scheme:dark){{:root{{--bg:#141414;--card:#1e1e1e;--fg:#ececea;--muted:#9a9a94;--line:#2e2e2e;--accent:#7aa7ff;--chip:#262a33}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
header{{position:sticky;top:0;background:var(--bg);border-bottom:1px solid var(--line);padding:12px 16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap;z-index:2}}
header h1{{font-size:18px;margin:0}}{sm.NAV_CSS}
main{{max-width:1000px;margin:0 auto;padding:16px;display:grid;grid-template-columns:minmax(200px,300px) 1fr;gap:20px}}
@media (max-width:720px){{main{{grid-template-columns:1fr}}}}
video{{width:100%;aspect-ratio:9/16;background:#000;border-radius:10px}}
label{{display:block;font-size:12px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;margin:14px 0 4px}}
input,textarea{{width:100%;font:inherit;font-size:14px;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg)}}
textarea{{min-height:190px;resize:vertical}}.muted{{color:var(--muted);font-size:12px}}
.btn{{border:1px solid var(--line);background:transparent;color:var(--accent);border-radius:7px;padding:7px 14px;font:inherit;font-size:14px;cursor:pointer;text-decoration:none;display:inline-block}}
.btn.primary{{background:var(--accent);color:#fff;border-color:var(--accent)}}.btn:disabled{{opacity:.5;cursor:not-allowed}}
.row{{display:flex;gap:8px;flex-wrap:wrap;margin-top:16px;align-items:center}}
.ver label{{display:block;text-transform:none;letter-spacing:0;font-size:14px;color:var(--fg);font-weight:400;margin:4px 0}}
.ver input{{width:auto;margin-right:6px}}
</style></head><body>
<header><h1>YouTube post · #{j['serial']} clip {n}</h1>{sm.nav("history")}</header>
<main><div><video id="pv" src="{vurl or url}" controls playsinline preload="metadata"></video>
<p class="muted">@{e(streamer)} · audio language: {e(str(m.get("audio_language") or "?"))} · copy {e(src)}</p></div>
<form method="post" action="/history/upload" onsubmit="const b=this.querySelector('button[type=submit]');b.disabled=true;b.textContent='Uploading…'">
<input type="hidden" name="job" value="{j['id']}"><input type="hidden" name="n" value="{n}">
{choice}
<label for="t">Title <span id="tc"></span></label>
<input id="t" name="title" maxlength="100" value="{e(m['title'])}" oninput="tc.textContent=this.value.length+'/100'">
<label for="d">Description</label>
<textarea id="d" name="description" maxlength="4900">{e(m['description'])}</textarea>
<p class="muted">The first three hashtags show above the title. The credit line is kept even if removed.</p>
<label for="g">Tags (comma separated)</label>
<input id="g" name="tags" value="{e(', '.join(m['tags']))}">
<div class="row"><button type="submit" class="btn primary"{'' if connected else ' disabled'}>Upload to YouTube (private)</button>
<a class="btn" href="/history/youtube?{q}&refresh=1">Rewrite with Claude</a>
<a class="btn" href="/history#job-{j['serial']}">Back</a></div>
{'' if connected else '<p class="muted">Connect YouTube on the Clip history page to enable upload.</p>'}
</form></main><script>tc.textContent=t.value.length+'/100'</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def redirect(self, to):
        self.send_response(303)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def back(self, msg, code=400):
        if "application/json" in (self.headers.get("Accept") or ""):
            return self.send_json(code, {"ok": code == 200, "queued": code == 202, "message": msg})
        self.redirect("/history?" + urlencode({"msg": msg}))

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/history/oauth/start":
            if not yt.configured():
                return self.back("YouTube is not configured: add youtube/client_secret.json and set YOUTUBE_REDIRECT_URI.")
            return self.redirect(yt.auth_url())
        if u.path == "/history/oauth/callback":
            if q.get("error"):
                return self.back(f"Google sign-in cancelled: {q['error']}")
            try:
                yt.finish_auth(q.get("code", ""), q.get("state", ""))
            except Exception as ex:  # noqa: BLE001 - show the reason on the page
                return self.back(f"YouTube connect failed: {ex}")
            return self.back("YouTube connected. Uploads go up as private; make them public in YouTube Studio.")
        if u.path == "/history/streamers":
            return self.send_html(sm.render(q.get("msg", "")))
        m = re.match(r"^/videos/([0-9a-f-]{36})/([A-Za-z0-9_.-]+\.mp4)$", u.path)
        if m:
            # Clip files are served here, not by OpenShorts: its file handler leaked
            # descriptors (sockets + files of replaced videos) until it hit the limit.
            p = os.path.join(OUTPUT_DIR, m.group(1), m.group(2))
            if not JOB_RE.match(m.group(1)) or not os.path.isfile(p):
                self.send_error(404)
                return
            return self.send_file(p, "video/mp4")
        if u.path == "/history/status.json":
            return self.send_json(200, queue_page.status_json())
        if u.path == "/history/queue":
            return self.send_html(queue_page.render(q.get("msg", ""), sm.nav("queue"), sm.NAV_CSS))
        if u.path.startswith("/history/cut/"):
            name = u.path.rsplit("/", 1)[1]
            p = os.path.join(CUTS_DIR, name)
            if not CUT_RE.match(name) or not os.path.isfile(p):
                self.send_error(404)
                return
            return self.send_file(p, "video/mp4" if name.endswith(".mp4") else "image/jpeg")
        m = re.match(r"^/history/facecam/([a-z0-9_-]+)\.jpg$", u.path)
        if m:
            p = sm.facecam_jpeg(m.group(1))
            if not p:
                self.send_error(404)
                return
            with open(p, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path == "/history/youtube":
            job_id, n = q.get("job", ""), q.get("n", "")
            j = next((x for x in load_jobs() if x["id"] == job_id), None) if JOB_RE.match(job_id) else None
            if not j or not n.isdigit() or int(n) not in j["clips"]:
                return self.back("That clip no longer exists.")
            return self.send_html(render_yt_form(j, int(n), watcher_notes().get(job_id, {}), q.get("refresh") == "1"))
        if u.path == "/api/history":
            return self.send_json(200, sm.api_history(load_jobs(), watcher_notes(), yt.uploads()))
        if u.path == "/api/projects":
            return self.send_json(200, sm.api_projects(load_jobs(), watcher_notes()))
        if u.path.rstrip("/") not in ("/history", ""):
            self.send_error(404)
            return
        body = render(load_jobs(), watcher_notes(), q.get("msg", "")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, html_text):
        body = html_text.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype):
        """Static file with byte-range support so the browser can seek in videos."""
        size = os.path.getsize(path)
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = urlparse(self.path).path
        # The browser re-sends the site password on cross-site requests, so
        # only accept ones that come from this site's own pages.
        src = urlparse(self.headers.get("Origin") or self.headers.get("Referer") or "")
        if not src.netloc or src.netloc != self.headers.get("Host"):
            self.send_error(403, "cross-site request refused")
            return
        m = re.match(r"^/api/projects/([0-9a-f-]{36})/restore$", path)
        if m:
            code, obj = sm.api_restore(m.group(1), load_jobs(), watcher_notes())
            return self.send_json(code, obj)
        n_len = int(self.headers.get("Content-Length") or 0)
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(min(n_len, 32768)).decode()).items()}
        if path == "/history/streamers":
            msg = sm.handle_post(form)
            return self.redirect("/history/streamers?" + urlencode({"msg": msg}))
        if path == "/history/queue":
            msg = queue_page.handle_post(form)
            anchor = f"#q-{form.get('id')}" if form.get("action") in ("up", "down", "edit") else ""
            return self.redirect("/history/queue" + (("?" + urlencode({"msg": msg})) if msg else "") + anchor)
        if path == "/history/delete":
            job_id, n = form.get("job", ""), form.get("n", "")
            if not JOB_RE.match(job_id):
                return self.back("Bad delete request.")
            if n.isdigit():
                removed = stack.delete_clip(job_id, int(n))
                yt.dequeue(f"{job_id}/{n}")
                return self.back(f"Deleted clip {n} ({removed} file(s)).", 200)
            stack.delete_job(job_id)
            for item in yt.queue():
                if item["key"].startswith(job_id + "/"):
                    yt.dequeue(item["key"])
            return self.back("Deleted the project and all its clips.", 200)
        if path == "/history/upload/cancel":
            yt.dequeue(f"{form.get('job', '')}/{form.get('n', '')}")
            return self.back("Removed from the YouTube queue.", 200)
        if path != "/history/upload":
            self.send_error(404)
            return
        job_id, n = form.get("job", ""), form.get("n", "")
        if not JOB_RE.match(job_id) or not n.isdigit():
            return self.back("Bad upload request.")
        j = next((x for x in load_jobs() if x["id"] == job_id), None)
        if not j or int(n) not in j["clips"]:
            return self.back("That clip no longer exists.")
        note = watcher_notes().get(job_id, {})
        path, s, _, _ = clip_info(j, int(n), note)
        if form.get("version") == "viral" and j.get("viral", {}).get(int(n)):
            path = os.path.join(OUTPUT_DIR, job_id, j["viral"][int(n)])
        streamer = str(note.get("credit") or note.get("streamer") or "streamer")
        gen = seo.generate(f"{job_id}/{n}", j["meta"], s, streamer, note.get("channel_url"))
        title = (form.get("title") or gen["title"]).strip()[:100]
        desc = (form.get("description") or gen["description"]).strip()
        if note.get("credit") or note.get("streamer"):
            credit = f"Credit: @{streamer}"
            if credit.lower() not in desc.lower():         # clipping programs require the credit
                desc = f"{desc}\n\n{credit}" + (f" (live on {seo.platform_name(note['channel_url'])}: {note['channel_url']})" if note.get("channel_url") else "")
        tags = [t.strip() for t in (form.get("tags") or ", ".join(gen["tags"])).split(",") if t.strip()]
        key = f"{job_id}/{n}"
        try:
            vid = yt.upload(key, path, title, desc[:4900], tags, audio_lang=gen.get("audio_language"))
        except yt.LimitReached:
            yt.enqueue({"key": key, "path": path, "title": title, "description": desc[:4900], "tags": tags,
                        "audio_lang": gen.get("audio_language"), "label": f"#{j['serial']} clip {n}"})
            return self.back(f"YouTube's upload limit is reached for now, so #{j['serial']} clip {n} is queued. "
                             f"It uploads automatically (retried every {QUEUE_RETRY_S // 60} min) as soon as "
                             f"YouTube allows; {len(yt.queue())} clip(s) waiting.", 202)
        except Exception as ex:  # noqa: BLE001 - show the reason on the page
            return self.back(f"Upload failed for #{j['serial']} clip {n}: {ex}")
        msg = f"Uploaded #{j['serial']} clip {n} as private: https://youtu.be/{vid}"
        if "application/json" in (self.headers.get("Accept") or ""):
            return self.send_json(200, {"ok": True, "message": msg, "video_id": vid,
                                        "studio_url": f"https://studio.youtube.com/video/{vid}/edit"})
        self.redirect("/history?" + urlencode({"msg": msg}) + f"#job-{j['serial']}")


QUEUE_RETRY_S = int(os.environ.get("YOUTUBE_QUEUE_RETRY_SECONDS", "1800"))


def queue_worker():
    """Retry queued YouTube uploads until the channel's limit lets them through."""
    while True:
        yt.STATE["next_try"] = time.time() + QUEUE_RETRY_S
        time.sleep(QUEUE_RETRY_S)
        if yt.queue() and yt.connected():
            try:
                done, left, err = yt.drain()
                print(f"youtube queue: uploaded {done}, {left} left" + (f" ({err})" if err else ""), flush=True)
            except Exception as ex:  # noqa: BLE001 - try again next round
                print(f"youtube queue error: {ex}", flush=True)


if __name__ == "__main__":
    import threading
    threading.Thread(target=queue_worker, daemon=True).start()
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
