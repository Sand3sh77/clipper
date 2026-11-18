"""Direct YouTube upload (YouTube Data API v3, OAuth 2.0), standard library only.

Files in <repo>/youtube (owner-only; set YOUTUBE_DIR to move them):
  client_secret.json  OAuth "Web application" client from Google Cloud
  token.json          refresh token, written by the /history/oauth/callback flow
  uploads.json        {"<job_id>/<clip_n>": {"video_id", "uploaded"}} so nothing goes up twice
Uploads are private: unaudited API projects can only upload private videos.
"""
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
YT_DIR = os.environ.get("YOUTUBE_DIR", os.path.join(REPO, "youtube"))
CLIENT_FILE = os.path.join(YT_DIR, "client_secret.json")
TOKEN_FILE = os.path.join(YT_DIR, "token.json")
UPLOADS_FILE = os.path.join(YT_DIR, "uploads.json")
QUEUE_FILE = os.path.join(YT_DIR, "queue.json")
LIMIT_REASONS = ("uploadLimitExceeded", "quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded")
# Must match the OAuth client's authorized redirect URI, e.g.
# https://clips.example.com/history/oauth/callback
REDIRECT_URI = os.environ.get("YOUTUBE_REDIRECT_URI", "")
SCOPE = "https://www.googleapis.com/auth/youtube.upload"
PRIVACY = os.environ.get("YOUTUBE_PRIVACY", "private")
CATEGORY_GAMING = "20"

_lock = threading.Lock()
_states = {}          # oauth state -> issued at
_access = {"token": None, "exp": 0}


def _client():
    with open(CLIENT_FILE) as f:
        d = json.load(f)
    return d.get("web") or d.get("installed")


def configured():
    return os.path.exists(CLIENT_FILE) and bool(REDIRECT_URI)


def connected():
    return os.path.exists(TOKEN_FILE)


def _write_private(path, obj):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def auth_url():
    c = _client()
    state = secrets.token_urlsafe(24)
    _states[state] = time.time()
    q = {"client_id": c["client_id"], "redirect_uri": REDIRECT_URI, "response_type": "code",
         "scope": SCOPE, "access_type": "offline", "prompt": "consent",
         "include_granted_scopes": "true", "state": state}
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(q)


def _token_request(fields):
    c = _client()
    data = urllib.parse.urlencode({"client_id": c["client_id"], "client_secret": c["client_secret"], **fields}).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Google token endpoint {e.code}: {e.read()[:300].decode(errors='replace')}")


def finish_auth(code, state):
    issued = _states.pop(state or "", None)
    if not issued or time.time() - issued > 900:
        raise RuntimeError("Sign-in link expired or was not started here. Press Connect YouTube again.")
    tok = _token_request({"code": code, "grant_type": "authorization_code", "redirect_uri": REDIRECT_URI})
    if not tok.get("refresh_token"):
        raise RuntimeError("Google returned no refresh token. Remove the app at myaccount.google.com/permissions and connect again.")
    _write_private(TOKEN_FILE, {"refresh_token": tok["refresh_token"], "scope": tok.get("scope"),
                                "connected": time.strftime("%Y-%m-%d %H:%M:%S")})
    _access.update(token=tok.get("access_token"), exp=time.time() + int(tok.get("expires_in", 0)) - 60)


def _access_token():
    if _access["token"] and time.time() < _access["exp"]:
        return _access["token"]
    with open(TOKEN_FILE) as f:
        refresh = json.load(f)["refresh_token"]
    tok = _token_request({"refresh_token": refresh, "grant_type": "refresh_token"})
    _access.update(token=tok["access_token"], exp=time.time() + int(tok.get("expires_in", 3600)) - 60)
    return _access["token"]


def uploads():
    try:
        with open(UPLOADS_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


STATE = {"next_try": None, "last_try": None, "last_result": None, "running": False}


def move_queued(key, where):
    """where: up | down | top"""
    with _lock:
        items = queue()
        i = next((k for k, q in enumerate(items) if q["key"] == key), None)
        if i is None:
            return False
        it = items.pop(i)
        items.insert({"up": max(0, i - 1), "down": min(len(items), i + 1), "top": 0}[where], it)
        _save_queue(items)
    return True


class LimitReached(RuntimeError):
    """YouTube refused because of the channel's upload cap or the API quota."""


def queue():
    try:
        with open(QUEUE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _save_queue(items):
    _write_private(QUEUE_FILE, items)


def enqueue(item):
    with _lock:
        items = [q for q in queue() if q["key"] != item["key"]]
        items.append({**item, "queued": time.strftime("%Y-%m-%d %H:%M:%S")})
        _save_queue(items)


def dequeue(key):
    with _lock:
        _save_queue([q for q in queue() if q["key"] != key])


def drain():
    """Upload queued clips in order; stop at the first limit error. Returns (done, left, last_error)."""
    if STATE["running"]:
        return 0, len(queue()), "already uploading"
    STATE["running"] = True
    try:
        res = _drain()
    finally:
        STATE["running"] = False
    STATE["last_try"] = time.time()
    STATE["last_result"] = (f"uploaded {res[0]}, {res[1]} left" + (f" ({res[2]})" if res[2] else ""))
    return res


def _drain():
    done, err = 0, None
    for item in list(queue()):
        if item["key"] in uploads() or not os.path.exists(item["path"]):
            dequeue(item["key"])
            continue
        try:
            upload(item["key"], item["path"], item["title"], item["description"], item["tags"],
                   audio_lang=item.get("audio_lang"))
        except LimitReached as e:
            err = str(e)
            break
        except Exception as e:  # noqa: BLE001 - keep the item; record why it failed
            err = str(e)
            with _lock:
                items = queue()
                for q in items:
                    if q["key"] == item["key"]:
                        q["last_error"] = err[:300]
                _save_queue(items)
            continue
        dequeue(item["key"])
        done += 1
    return done, len(queue()), err


def _clean_title(t):
    t = " ".join(str(t).replace("<", "").replace(">", "").split())
    return (t[:97] + "...") if len(t) > 100 else (t or "Clip")


def upload(key, path, title, description, tags, audio_lang=None):
    """Resumable upload of one file. Returns the YouTube video id."""
    with _lock:
        done = uploads().get(key)
        if done:
            return done["video_id"]
        clean_tags, total = [], 0
        for t in tags:                                  # YouTube: 500 chars for all tags together
            t = " ".join(str(t).replace("<", "").replace(">", "").split())[:60]
            if t and total + len(t) + 1 <= 450:
                clean_tags.append(t)
                total += len(t) + 1
        snippet = {"title": _clean_title(title), "description": description[:4900],
                   "tags": clean_tags, "categoryId": CATEGORY_GAMING, "defaultLanguage": "en"}
        if audio_lang and re.fullmatch(r"[a-z]{2,3}", str(audio_lang)):
            snippet["defaultAudioLanguage"] = audio_lang
        meta = {"snippet": snippet,
                "status": {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": False}}
        size = os.path.getsize(path)
        hdr = {"Authorization": f"Bearer {_access_token()}", "Content-Type": "application/json; charset=UTF-8",
               "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)}
        req = urllib.request.Request(
            "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
            data=json.dumps(meta).encode(), headers=hdr, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                session = r.headers["Location"]
            with open(path, "rb") as f:
                put = urllib.request.Request(session, data=f, method="PUT", headers={
                    "Authorization": hdr["Authorization"], "Content-Type": "video/mp4", "Content-Length": str(size)})
                with urllib.request.urlopen(put, timeout=900) as r:
                    video = json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read()[:600].decode(errors="replace")
            if any(r in body for r in LIMIT_REASONS):
                raise LimitReached(f"YouTube limit reached ({e.code})")
            raise RuntimeError(f"YouTube {e.code}: {body[:400]}")
        rec = uploads()
        rec[key] = {"video_id": video["id"], "uploaded": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "privacy": PRIVACY}
        _write_private(UPLOADS_FILE, rec)
        return video["id"]
