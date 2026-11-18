"""Streamers page (/history/streamers) and the self-hosted data behind the
dashboard's built-in History tab (/api/history, /api/projects, reopen).

The watcher reads watcher/streamers.yaml (reloaded within ~5 s) and writes
watcher/status.json every few seconds; this module edits the first and shows
the second. Nothing here posts anywhere.
"""
import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

import yaml

REPO_ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_, "watcher"))
import twitch  # noqa: E402  (official Helix API; chat is read by the watcher)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCHER_DIR = os.path.join(REPO, "watcher")
STREAMERS_FILE = os.path.join(WATCHER_DIR, "streamers.yaml")
STATUS_FILE = os.path.join(WATCHER_DIR, "status.json")
FACECAM_FILE = os.path.join(WATCHER_DIR, "facecam.json")
FACECAM_DIR = os.path.join(WATCHER_DIR, "facecam")
TRIGGER = [os.path.join(WATCHER_DIR, ".venv", "bin", "python"), "-I", os.path.join(WATCHER_DIR, "trigger.py")]
OPENSHORTS_API = os.environ.get("OPENSHORTS_API", "http://127.0.0.1:8510")
SLUG_RE = re.compile(r"^[a-z0-9_-]{2,40}$")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
e = html.escape


def nav(active):
    items = [("dashboard", "/", "Dashboard"), ("projects", "/#app?tab=history", "Projects"),
             ("history", "/history", "Clip history"), ("queue", "/history/queue", "Queue"),
             ("streamers", "/history/streamers", "Streamers")]
    return '<nav class="nav">' + "".join(
        f'<a href="{href}" target="_top"{" class=on" if key == active else ""}>{label}</a>' for key, href, label in items) + "</nav>"


NAV_CSS = """.nav{display:flex;gap:4px;flex-wrap:wrap;margin-left:auto}
.nav a{color:var(--muted);text-decoration:none;font-size:14px;padding:5px 10px;border-radius:7px}
.nav a:hover{color:var(--fg);background:var(--chip)}.nav a.on{color:var(--fg);background:var(--chip);font-weight:600}"""


# ---------------------------------------------------------------- streamer list
def load_list():
    try:
        with open(STREAMERS_FILE) as f:
            return (yaml.safe_load(f) or {}).get("streamers") or []
    except FileNotFoundError:
        return []


def save_list(items):
    if os.path.exists(STREAMERS_FILE):
        shutil.copy2(STREAMERS_FILE, STREAMERS_FILE + ".bak")
    tmp = STREAMERS_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write("# Managed from the Streamers page. Only add streamers who run a clipping program.\n")
        yaml.safe_dump({"streamers": items}, f, sort_keys=False)
    os.replace(tmp, STREAMERS_FILE)


def load_status():
    try:
        with open(STATUS_FILE) as f:
            st = json.load(f)
        age = time.time() - dt.datetime.fromisoformat(st["updated"]).timestamp()
        st["stale"] = age > 30
        return st
    except (FileNotFoundError, json.JSONDecodeError, KeyError, ValueError):
        return {"streamers": {}, "stale": True}


def parse_channel(text, platform="kick"):
    """(platform, login) from a link or name: kick.com/x, twitch.tv/x, twitch:x, @x or x."""
    t = (text or "").strip().lower()
    m = re.search(r"(kick\.com|twitch\.tv)/([a-z0-9_-]+)", t)
    if m:
        platform, t = ("twitch" if "twitch" in m.group(1) else "kick"), m.group(2)
    elif t.startswith(("twitch:", "kick:")):
        platform, t = t.split(":", 1)
    t = t.lstrip("@")
    ok = re.fullmatch(r"[a-z0-9_]{3,25}", t) if platform == "twitch" else SLUG_RE.match(t)
    return (platform, t) if ok else (platform, None)


def platform_of(entry):
    return entry.get("platform", "kick")


def login_of(entry):
    return entry.get("login") or entry.get("slug")


def channel_url(entry):
    return (f"https://www.twitch.tv/{login_of(entry)}" if platform_of(entry) == "twitch"
            else f"https://kick.com/{login_of(entry)}")


def parse_slug(text):
    t = (text or "").strip().lower()
    m = re.search(r"kick\.com/([a-z0-9_-]+)", t)
    t = m.group(1) if m else t.lstrip("@")
    return t if SLUG_RE.match(t) else None


def kick_channel(slug):
    out = subprocess.run(["curl", "-s", "-m", "15", "-A", UA, "-H", "Accept: application/json",
                          f"https://kick.com/api/v2/channels/{slug}"], capture_output=True, text=True)
    try:
        d = json.loads(out.stdout)
    except json.JSONDecodeError:
        return None
    return d if d.get("slug") else None


def clips_today():
    """slug -> jobs submitted today (UTC), from watcher/jobs.jsonl."""
    counts, today = {}, dt.datetime.now(dt.timezone.utc).date().isoformat()
    try:
        with open(os.path.join(WATCHER_DIR, "jobs.jsonl")) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if str(r.get("submitted", "")).startswith(today):
                    counts[r.get("streamer")] = counts.get(r.get("streamer"), 0) + 1
    except FileNotFoundError:
        pass
    return counts


def handle_post(form):
    """Apply one form action; returns the message to show."""
    action = form.get("action", "")
    items = load_list()
    if action == "add":
        platform, login = parse_channel(form.get("slug"), form.get("platform") or "kick")
        if not login:
            return "Enter a channel link or name, e.g. kick.com/somestreamer or twitch.tv/somestreamer."
        key = f"twitch-{login}" if platform == "twitch" else login
        if any(str(s.get("slug", "")).lower() == key for s in items):
            return f"{login} on {platform.title()} is already in the list."
        credit = (form.get("credit") or "").strip().lstrip("@")
        if platform == "twitch":
            if not twitch.configured():
                return ("Twitch needs your own Twitch developer app: add TWITCH_CLIENT_ID and "
                        "TWITCH_CLIENT_SECRET to watcher/twitch.env on the server.")
            try:
                u = twitch.user(login)
            except Exception as ex:  # noqa: BLE001 - show the reason
                return f"Twitch API error: {ex}"
            if not u:
                return f"Twitch has no channel called {login}."
            login = u["login"]
            items.append({"slug": f"twitch-{login}", "platform": "twitch", "login": login,
                          "credit": (credit or u.get("display_name") or login)[:60], "enabled": True})
        else:
            ch = kick_channel(login)
            if not ch:
                return f"Kick has no channel called {login} (or Kick did not answer)."
            items.append({"slug": ch["slug"], "credit": (credit or ch.get("slug"))[:60], "enabled": True})
        save_list(items)
        return f"Added {login} ({platform.title()}). Watching starts within a few seconds."
    slug = parse_slug(form.get("slug"))
    target = next((s for s in items if str(s.get("slug", "")).lower() == slug), None)
    if not target:
        return "That streamer is not in the list."
    if action == "toggle":
        target["enabled"] = not target.get("enabled", True)
        save_list(items)
        return f"{slug} {'enabled' if target['enabled'] else 'disabled'}."
    if action == "credit":
        credit = (form.get("credit") or "").strip().lstrip("@")
        if not credit:
            return "Credit cannot be empty."
        target["credit"] = credit[:60]
        save_list(items)
        return f"Credit for {slug} is now @{target['credit']}."
    if action == "remove":
        save_list([s for s in items if s is not target])
        return f"Removed {slug}. Its buffered video is deleted after 30 min."
    if action == "clip":
        r = subprocess.run(TRIGGER + [slug], capture_output=True, text=True, timeout=300, cwd=WATCHER_DIR)
        if r.returncode != 0:
            return f"Clip now failed: {(r.stderr or r.stdout).strip().splitlines()[-1][:200] if (r.stderr or r.stdout).strip() else 'unknown error'}"
        return (f"Put the last 3 minutes of {slug} at the top of the Queue. It is processed next "
                f"(about 7-10 min once the current job finishes).")
    return "Unknown action."


def fmt_ago(iso):
    try:
        s = time.time() - dt.datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return ""
    return f"{int(s)}s ago" if s < 90 else f"{int(s // 60)} min ago" if s < 5400 else f"{s / 3600:.1f} h ago"


def facecam_jpeg(slug):
    """Path of the preview frame with the detected webcam box, if any."""
    if not SLUG_RE.match(slug or ""):
        return None
    p = os.path.join(FACECAM_DIR, f"{slug}.jpg")
    return p if os.path.isfile(p) else None


def _facecams():
    try:
        with open(FACECAM_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _status_bar():
    import queue_page
    return queue_page.status_bar()


def _status_css():
    import queue_page
    return queue_page.STATUS_CSS


def render(msg=""):
    items, status, today, cams = load_list(), load_status(), clips_today(), _facecams()
    live_st = status.get("streamers") or {}
    rows = []
    for s in items:
        slug = str(s.get("slug", ""))
        on = s.get("enabled", True)
        st = live_st.get(slug, {})
        if not on:
            state = '<span class="chip">disabled</span>'
        elif status.get("stale"):
            state = '<span class="chip warn">watcher not running</span>'
        elif st.get("live"):
            state = ('<span class="chip live">● live</span> '
                     + ('<span class="chip">recording</span> ' if st.get("recording") else '<span class="chip warn">not recording</span> ')
                     + ('<span class="chip">chat</span>' if st.get("chat_connected") else ""))
        else:
            state = '<span class="chip">offline</span>'
        cam = cams.get(slug) or {}
        camhtml = (f'<a href="/history/facecam/{e(slug)}.jpg?t={e(str(cam.get("detected_at", "")))}" target="_blank" rel="noopener">'
                   f'<img class="cam" src="/history/facecam/{e(slug)}.jpg?t={e(str(cam.get("detected_at", "")))}" '
                   f'alt="Detected webcam box for {e(slug)}"></a><div class="muted small">webcam box · {e(fmt_ago(cam.get("detected_at")))}</div>'
                   if cam.get("has_facecam") and facecam_jpeg(slug) else
                   ('<div class="muted small">no webcam on stream: clips use the center crop</div>' if cam.get("no_webcam")
                    else '<div class="muted small">webcam: checking (about 2 min after going live)</div>'))
        title = f'<div class="muted small">{e(str(st.get("title") or ""))}{" · " + str(st["viewers"]) + " viewers" if st.get("viewers") else ""}</div>' if st.get("live") else ""
        sp = st.get("last_spike")
        spike = (f'{fmt_ago(sp["time"])} · {sp.get("ratio")}×' + (" + audio" if sp.get("audio_spike") else "")) if sp else "—"
        level = f'chat {st.get("chat_5s", 0)}/5s' + (f' · {st["audio_db"]} dB' if st.get("audio_db") is not None else "") if st.get("live") and on else ""
        def form(action, label, cls="btn", extra=""):
            return (f'<form method="post"><input type="hidden" name="action" value="{action}">'
                    f'<input type="hidden" name="slug" value="{e(slug)}">{extra}<button class="{cls}">{label}</button></form>')
        badge = ('<span class="chip tw">Twitch</span>' if platform_of(s) == "twitch" else '<span class="chip kk">Kick</span>')
        rows.append(f"""<tr><td>{badge} <a href="{e(channel_url(s))}" target="_blank" rel="noopener">{e(login_of(s))}</a>{title}{camhtml}</td>
<td><form method="post" class="credit"><input type="hidden" name="action" value="credit"><input type="hidden" name="slug" value="{e(slug)}">
@<input name="credit" value="{e(str(s.get('credit') or slug))}" size="12" aria-label="credit for {e(slug)}"><button class="btn sm">save</button></form></td>
<td>{state}<div class="muted small">{e(level)}</div></td><td>{e(spike)}</td><td>{today.get(slug, 0)}</td>
<td class="actions">{form("toggle", "Disable" if on else "Enable")}{form("clip", "Clip now") if on and st.get("recording") else ""}
{form("remove", "Remove", "btn danger", "") }</td></tr>""")
    q = status.get("pending_jobs") or []
    summary = (f'{len(items)} streamers · {sum(1 for s in items if s.get("enabled", True))} enabled · '
               f'{len(q)} job(s) in OpenShorts · {status.get("disk_free_gb", "?")} GB free'
               + (" · <b>recording paused: disk low</b>" if status.get("disk_paused") else ""))
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Streamers</title>
<style>
:root{{--bg:#f6f6f4;--card:#fff;--fg:#1d1d1b;--muted:#6b6b66;--line:#e2e2dc;--accent:#2f6fde;--chip:#eef1f7;--live:#d23b3b;--warn:#b7791f}}
@media (prefers-color-scheme:dark){{:root{{--bg:#141414;--card:#1e1e1e;--fg:#ececea;--muted:#9a9a94;--line:#2e2e2e;--accent:#7aa7ff;--chip:#262a33;--live:#ff6b6b;--warn:#e0a640}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
header{{position:sticky;top:0;background:var(--bg);border-bottom:1px solid var(--line);padding:12px 16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap;z-index:2}}
header h1{{font-size:18px;margin:0}}{NAV_CSS}{_status_css()}
main{{max-width:1100px;margin:0 auto;padding:16px}}.muted{{color:var(--muted)}}.small{{font-size:12px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:16px}}
table{{width:100%;border-collapse:collapse}}th,td{{text-align:left;padding:10px 8px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{font-size:12px;color:var(--muted);font-weight:600;text-transform:uppercase;letter-spacing:.04em}}
.chip.kk{{color:#2e9e5b;font-weight:600}}.chip.tw{{color:#9146ff;font-weight:600}}
select{{font:inherit;font-size:14px;padding:5px 8px;border:1px solid var(--line);border-radius:7px;background:var(--card);color:var(--fg)}}
.chip{{display:inline-block;background:var(--chip);border-radius:999px;padding:1px 9px;font-size:12px}}.chip.live{{color:var(--live);font-weight:600}}.chip.warn{{color:var(--warn)}}
form{{display:inline}}.actions form{{margin:0 4px 4px 0}}
.btn{{border:1px solid var(--line);background:transparent;color:var(--accent);border-radius:7px;padding:4px 10px;font:inherit;font-size:13px;cursor:pointer}}
.btn.sm{{padding:2px 7px;font-size:12px}}.btn.danger{{color:var(--live)}}.btn.primary{{background:var(--accent);color:#fff;border-color:var(--accent)}}
input{{font:inherit;font-size:14px;padding:5px 8px;border:1px solid var(--line);border-radius:7px;background:var(--card);color:var(--fg)}}
.add{{display:flex;gap:8px;flex-wrap:wrap;align-items:center}}
img.cam{{width:160px;border-radius:6px;margin-top:6px;display:block;border:1px solid var(--line)}}
.flash{{background:var(--chip);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-bottom:16px}}
@media (max-width:760px){{table,thead,tbody,tr,td{{display:block}}thead{{display:none}}tr{{border-bottom:1px solid var(--line);padding:8px 0}}td{{border:0;padding:4px 0}}}}
</style></head><body>
<header><h1>Streamers</h1>{nav("streamers")}</header>{_status_bar()}<main>
{f'<div class="flash">{e(msg)}</div>' if msg else ''}
<div class="card"><form method="post" class="add"><input type="hidden" name="action" value="add">
<select name="platform" aria-label="platform"><option value="kick">Kick</option><option value="twitch">Twitch</option></select>
<input name="slug" placeholder="kick.com/… or twitch.tv/… or name" required aria-label="channel link or name">
<input name="credit" placeholder="@credit (optional)" aria-label="credit handle">
<button class="btn primary">Add streamer</button></form>
<p class="muted small" style="margin:8px 0 0">Only add streamers who run a clipping program. The credit goes into every clip description.</p></div>
<p class="muted small">{summary}</p>
<div class="card"><table><thead><tr><th>Streamer</th><th>Credit</th><th>Status</th><th>Last spike</th><th>Clips today</th><th></th></tr></thead>
<tbody>{''.join(rows) or '<tr><td colspan="6" class="muted">No streamers yet. Add one above.</td></tr>'}</tbody></table></div>
</main><script>setTimeout(()=>{{if(!document.activeElement||document.activeElement.tagName!=='INPUT')location.replace('/history/streamers')}},15000)</script>
</body></html>"""


# ---------------------------------------------------------------- dashboard History tab (self-hosted)
def _iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds")


def api_history(jobs, notes, uploads=None):
    """Shape of the cloud /api/history: newest first, one entry per clip, plus
    clip_n / has_viral / youtube_id for the self-hosted YouTube button."""
    uploads = uploads or {}
    videos = []
    for j in reversed(jobs):
        shorts = j["meta"].get("shorts") or []
        for n in sorted(j["clips"]):
            s = shorts[n - 1] if 0 < n <= len(shorts) and isinstance(shorts[n - 1], dict) else {}
            url = f"/videos/{j['id']}/{urllib.request.quote(j['clips'][n])}"
            yt_done = uploads.get(f"{j['id']}/{n}") or {}
            videos.append({"id": f"{j['id']}-{n}", "job_id": j["id"], "clip_n": n,
                           "title": s.get("video_title_for_youtube_short") or f"Clip {n}",
                           "view_url": url, "download_url": url, "created_at": _iso(j["created"]),
                           "has_viral": bool(j.get("viral", {}).get(n)),
                           "youtube_id": yt_done.get("video_id")})
    return {"videos": videos}


def project_title(j, note):
    if note.get("streamer"):
        return f"#{j['serial']} · @{note.get('credit') or note['streamer']} · {note.get('spike_time', '')}"
    src = j["meta"].get("source_video") or ""
    src = src[len(j["id"]) + 1:] if src.startswith(j["id"] + "_") else src
    return f"#{j['serial']} · {src or 'project'}"


def api_projects(jobs, notes):
    return {"projects": [{"job_id": j["id"], "title": project_title(j, notes.get(j["id"], {})),
                          "created_at": _iso(j["created"])} for j in reversed(jobs) if j["clips"]]}


def api_restore(job_id, jobs, notes):
    """Hand the dashboard the finished job. The backend already reloads every
    completed job from disk at startup, so editing keeps working."""
    j = next((x for x in jobs if x["id"] == job_id), None)
    if not j:
        return 404, {"detail": "Project not found"}
    try:
        with urllib.request.urlopen(f"{OPENSHORTS_API}/api/status/{job_id}", timeout=15) as r:
            st = json.load(r)
    except urllib.error.HTTPError as ex:
        return (404 if ex.code == 404 else 502), {"detail": "OpenShorts does not know this project any more"}
    if st.get("status") != "completed" or not st.get("result"):
        return 409, {"detail": f"Project is {st.get('status')}"}
    return 200, {"job_id": job_id, "status": "completed", "result": st["result"], "project_state": None,
                 "title": project_title(j, notes.get(job_id, {}))}
