#!/usr/bin/env python3
"""Kick live watcher: rolling 720p buffer + chat/audio spike detection -> OpenShorts.

Per enabled streamer in config.yaml:
  * polls the Kick channel API; while live, records with streamlink | ffmpeg
    into 2-min .ts chunks (deleted after keep_minutes) and writes 1-second
    audio RMS loudness lines;
  * reads chat over Kick's Centrifugo websocket and fires a spike when the
    messages in the last 5 s reach 2x the rolling baseline (60 s cooldown),
    or 1.5x when audio loudness also jumps (secondary signal);
  * on a spike, cuts ~3 min around it from the buffer and submits it to the
    OpenShorts API (upload + process). Nothing is ever posted: clips wait
    for manual review on the /history page.
Recording and cuts pause while free disk is below disk.pause_below_gb.
"""
import asyncio
import collections
import datetime as dt
import json
import logging
import os
import shutil
import signal
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

import websockets
import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import stack  # noqa: E402  (stacked gameplay-over-facecam renders)
import twitch  # noqa: E402  (Twitch: Helix live status + anonymous read-only chat)
import cutqueue  # noqa: E402  (the editable queue of cuts waiting for OpenShorts)

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = yaml.safe_load(open(os.environ.get("WATCHER_CONFIG", os.path.join(HERE, "config.yaml"))))
for _k, _v in CFG["paths"].items():           # relative paths are relative to this folder
    CFG["paths"][_k] = _v if os.path.isabs(_v) else os.path.join(HERE, _v)
VENV_BIN = os.path.join(HERE, ".venv", "bin")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
KICK_HEADERS = {"User-Agent": UA, "Accept": "application/json", "Origin": "https://kick.com",
                "Content-Type": "application/json"}
TERMINAL = {"completed", "failed", "error", "cancelled", "canceled", "not_found"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("watcher")

STREAMERS_FILE = os.path.join(HERE, "streamers.yaml")   # edited by the web Streamers page
STATUS_FILE = os.path.join(HERE, "status.json")         # read by the web Streamers page

disk_paused = False
active = {}                   # slug -> Streamer currently being watched
pending_jobs = set()          # OpenShorts job ids we submitted that are not finished
scheduled_cuts = 0            # spikes waiting out after_seconds before they are cut
cut_queue: asyncio.Queue = None


# ---------------------------------------------------------------- helpers
def kick_get(path):
    """GET kick.com/api/... via curl (Kick's edge is picky about client fingerprints)."""
    out = subprocess.run(["curl", "-s", "-m", "15", "-A", UA, "-H", "Accept: application/json",
                          f"https://kick.com/api{path}"], capture_output=True, text=True)
    return json.loads(out.stdout) if out.stdout.strip().startswith("{") else None


def kick_web_post(path, body):
    req = urllib.request.Request("https://web.kick.com/api" + path, data=json.dumps(body).encode(),
                                 headers=KICK_HEADERS, method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def os_api(method, path, body=None, data=None, headers=None, timeout=60):
    url = CFG["openshorts"]["api"] + path
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, {"detail": e.read()[:300].decode(errors="replace")}


def free_gb():
    return shutil.disk_usage(CFG["paths"]["buffer_dir"]).free / 1e9


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


# ---------------------------------------------------------------- per streamer
class Streamer:
    def __init__(self, cfg):
        self.slug = cfg["slug"]                       # internal key (buffer folder, status, facecam)
        self.platform = cfg.get("platform", "kick")
        self.login = cfg.get("login") or self.slug    # the channel name on that platform
        self.credit = cfg.get("credit") or self.login
        self.url = (f"https://www.twitch.tv/{self.login}" if self.platform == "twitch"
                    else f"https://kick.com/{self.login}")
        self.buf = os.path.join(CFG["paths"]["buffer_dir"], self.slug)
        os.makedirs(self.buf, exist_ok=True)
        self.loud_file = os.path.join(self.buf, "loudness.log")
        self.live = False
        self.channel_id = self.chatroom_id = None
        self.rec_proc = None
        sp = CFG["spike"]
        self.msgs = collections.deque()                 # chat receipt times
        self.samples = collections.deque()              # (t, count in window) once per second
        self.loud = collections.deque()                 # (t, rms dB)
        self.chat_since = None
        self.last_fire = 0.0
        self.last_spike = None
        self.last_cut_t = 0.0          # spike time of the last cut we queued
        self.title = None
        self.viewers = None
        self.tasks = []
        self.win = sp["window_seconds"]

    # ---- live status + recorder
    async def live_loop(self):
        while True:
            try:
                live = await self.fetch_live()
                if live != self.live:
                    log.info("[%s] %s", self.slug, f"LIVE ({self.platform}): {self.title}" if live else "offline")
                self.live = live
                want_rec = live and not disk_paused
                running = self.rec_proc and self.rec_proc.returncode is None
                if want_rec and not running:
                    await self.start_recorder()
                elif not want_rec and running:
                    self.stop_recorder("offline" if not live else "disk low")
            except Exception as e:  # noqa: BLE001 - keep polling whatever happens
                log.warning("[%s] live check failed: %s", self.slug, e)
            await asyncio.sleep(CFG["record"]["live_poll_seconds"])

    async def fetch_live(self):
        """Update title/viewers/chat ids from the platform; True when live."""
        if self.platform == "twitch":
            st = await asyncio.to_thread(twitch.stream, self.login)
            self.title, self.viewers = (st or {}).get("title"), (st or {}).get("viewer_count")
            self.channel_id = self.chatroom_id = self.login
            return st is not None
        info = await asyncio.to_thread(kick_get, f"/v2/channels/{self.login}")
        ls = (info or {}).get("livestream") or {}
        self.title, self.viewers = ls.get("session_title"), ls.get("viewer_count")
        if info:
            self.channel_id, self.chatroom_id = info.get("id"), (info.get("chatroom") or {}).get("id")
        return bool(info and info.get("livestream"))

    async def start_recorder(self):
        r = CFG["record"]
        seg = os.path.join(self.buf, "%Y%m%d-%H%M%S.ts")
        if os.path.exists(self.loud_file):
            os.remove(self.loud_file)       # the reader must not follow the previous run's file
        self.loud.clear()
        cmd = (f"{VENV_BIN}/streamlink --stdout --retry-open 3 --hls-live-edge 3 '{self.url}' '{r['quality']}' "
               f"| ffmpeg -hide_banner -loglevel error -i pipe:0 "
               f"-map 0:v:0 -map 0:a:0 -c copy -f segment -segment_time {r['chunk_seconds']} "
               f"-reset_timestamps 1 -strftime 1 '{seg}' "
               f"-map 0:a:0 -af asetnsamples=n=48000:p=0,astats=metadata=1:reset=1,"
               f"ametadata=print:key=lavfi.astats.Overall.RMS_level:direct=1:file='{self.loud_file}' -f null -")
        self.rec_proc = await asyncio.create_subprocess_shell(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True,
            env={**os.environ, "TZ": "UTC"})
        log.info("[%s] recorder started (pid %s)", self.slug, self.rec_proc.pid)
        asyncio.create_task(self._watch_recorder(self.rec_proc))
        asyncio.create_task(self.loudness_reader(self.rec_proc))

    async def _watch_recorder(self, proc):
        err = await proc.stderr.read()
        await proc.wait()
        tail = err.decode(errors="replace").strip().splitlines()[-2:]
        log.info("[%s] recorder exited %s %s", self.slug, proc.returncode, tail)

    def stop_recorder(self, why):
        if self.rec_proc and self.rec_proc.returncode is None:
            try:
                os.killpg(self.rec_proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            log.info("[%s] recorder stopped (%s)", self.slug, why)

    async def loudness_reader(self, proc):
        # ffmpeg (re)creates the file; follow it while this recorder runs.
        for _ in range(30):
            if os.path.exists(self.loud_file):
                break
            await asyncio.sleep(1)
        try:
            f = open(self.loud_file)
        except FileNotFoundError:
            return
        partial = ""
        with f:
            while proc.returncode is None:
                chunk = f.readline()
                if not chunk:
                    if os.path.getsize(self.loud_file) < f.tell():   # truncated underneath us
                        f.seek(0)
                        partial = ""
                    await asyncio.sleep(0.5)
                    continue
                partial += chunk
                if not partial.endswith("\n"):        # ffmpeg wrote half a line; wait for the rest
                    continue
                line, partial = partial, ""
                if "RMS_level=" not in line:
                    continue
                v = line.split("=", 1)[1].strip()
                try:
                    db = -90.0 if v in ("-inf", "inf", "nan") else max(float(v), -90.0)
                except ValueError:
                    continue
                self.loud.append((time.time(), db))
                while self.loud and self.loud[0][0] < time.time() - 300:
                    self.loud.popleft()

    # ---- chat
    async def chat_loop(self):
        while True:
            if not (self.live and self.channel_id and self.chatroom_id):
                self.chat_since = None
                await asyncio.sleep(5)
                continue
            try:
                await self._chat_session()
            except Exception as e:  # noqa: BLE001 - reconnect on any failure (token expiry included)
                log.info("[%s] chat reconnect: %s", self.slug, str(e)[:120])
            await asyncio.sleep(3)

    async def _chat_session(self):
        if self.platform == "twitch":
            if self.chat_since is None:
                self.chat_since = time.time()
            log.info("[%s] chat connected (twitch #%s, anonymous read-only)", self.slug, self.login)
            await twitch.chat(self.login, lambda: self.msgs.append(time.time()), lambda: self.live)
            return
        cid = str(uuid.uuid4())
        conn = await asyncio.to_thread(kick_web_post, f"/v1/realtime/channels/{self.channel_id}/chat/connection", {
            "client": {"id": cid, "type": "web"},
            "capabilities": {"accepted_providers": [{"provider": "pusher"}, {"provider": "centrifugo"}]}})
        c = next(x for x in conn["data"]["connections"] if x["provider"] == "centrifugo")
        token = (await asyncio.to_thread(kick_web_post, "/v1/realtime/auth/connection", {"client_id": cid}))["data"]["token"]
        async with websockets.connect(c["credentials"]["url"], open_timeout=15, max_size=2**22,
                                      additional_headers={"Origin": "https://kick.com", "User-Agent": UA}) as ws:
            await ws.send(json.dumps({"id": 1, "connect": {"token": token, "name": "js"}}))
            await ws.send(json.dumps({"id": 2, "subscribe": {"channel": f"chatrooms.{self.chatroom_id}.v2"}}))
            if self.chat_since is None:
                self.chat_since = time.time()
            log.info("[%s] chat connected (chatroom %s)", self.slug, self.chatroom_id)
            async for raw in ws:
                for line in str(raw).splitlines():
                    if not line.strip():
                        continue
                    m = json.loads(line)
                    if m == {}:
                        await ws.send("{}")             # centrifugo ping -> pong
                        continue
                    if m.get("error") or m.get("disconnect"):
                        raise RuntimeError(json.dumps(m)[:200])
                    pub = (m.get("push") or {}).get("pub")
                    if not pub:
                        continue
                    d = pub.get("data")
                    if isinstance(d, str):
                        d = json.loads(d)
                    if isinstance(d, dict) and d.get("event") == "App\\Events\\ChatMessageEvent":
                        self.msgs.append(time.time())
                if not self.live:
                    return

    # ---- detection, once per second
    async def detect_loop(self):
        sp = CFG["spike"]
        while True:
            await asyncio.sleep(1)
            now = time.time()
            while self.msgs and self.msgs[0] < now - self.win:
                self.msgs.popleft()
            count = len(self.msgs)
            self.samples.append((now, count))
            while self.samples and self.samples[0][0] < now - sp["baseline_minutes"] * 60:
                self.samples.popleft()
            if not self.chat_since or now - self.chat_since < sp["warmup_seconds"] or not self.live:
                continue
            older = [c for t, c in self.samples if t < now - self.win]
            if len(older) < 30:
                continue
            base = max(statistics.fmean(older), 0.5)
            audio_up, a_now, a_base = self.audio_spike(now)
            need = max(sp["min_messages"], sp["multiplier"] * base)
            need_audio = max(sp["min_messages"], sp["audio_assisted_multiplier"] * base)
            fired = count >= need or (audio_up and count >= need_audio)
            if int(now) % 300 == 0:
                log.info("[%s] status chat_5s=%d baseline_5s=%.2f need=%.1f audio_db=%s audio_base_db=%s audio_samples=%d",
                         self.slug, count, base, need, a_now, a_base, len(self.loud))
            if fired and now - self.last_fire >= sp["cooldown_seconds"]:
                self.last_fire = now
                sig = {"chat_5s": count, "baseline_5s": round(base, 2), "ratio": round(count / base, 2),
                       "audio_db": a_now, "audio_baseline_db": a_base, "audio_spike": audio_up}
                log.info("[%s] SPIKE %s", self.slug, sig)
                self.last_spike = {"time": utc_now().isoformat(timespec="seconds"), **sig}
                self.on_spike(now, sig)

    def audio_spike(self, now):
        recent = [d for t, d in self.loud if t >= now - 3]
        older = [d for t, d in self.loud if t < now - 3]
        if len(recent) < 2 or len(older) < 30:
            return False, None, None
        a_now, a_base = statistics.fmean(recent), statistics.median(older)
        return a_now - a_base >= CFG["spike"]["audio_db_over_baseline"], round(a_now, 1), round(a_base, 1)

    def on_spike(self, t, sig):
        c = CFG["cut"]
        window = c["before_seconds"] + c["after_seconds"]
        overlap = window - (t - self.last_cut_t)
        if overlap > window / 2:
            log.info("[%s] spike merged: its cut would overlap the previous one by %ds", self.slug, int(overlap))
            return
        if disk_paused:
            log.warning("[%s] spike skipped: disk below %s GB", self.slug, CFG["disk"]["pause_below_gb"])
            return
        waiting = len(cutqueue.snapshot()["items"]) + cut_queue.qsize() + scheduled_cuts
        if waiting >= max_waiting():
            log.warning("[%s] spike skipped: %d cuts already waiting (queue full)", self.slug, waiting)
            return
        self.last_cut_t = t
        asyncio.create_task(self._schedule_cut(t, sig))

    async def _schedule_cut(self, t, sig):
        global scheduled_cuts
        scheduled_cuts += 1
        try:
            await asyncio.sleep(CFG["cut"]["after_seconds"] + 8)   # let the buffer catch up past the spike
            await cut_queue.put((self, t, sig))
        finally:
            scheduled_cuts -= 1

    def start(self):
        self.tasks = [asyncio.create_task(self.live_loop()), asyncio.create_task(self.chat_loop()),
                      asyncio.create_task(self.detect_loop()), asyncio.create_task(self.facecam_loop())]

    async def facecam_loop(self):
        """Find this streamer's webcam on live footage soon after they go live, then
        every 20 min, so every streamer has a box (or "no webcam") before any clip."""
        while True:
            await asyncio.sleep(90)
            chunks = self.segments()
            if self.live and len(chunks) >= 2:
                try:
                    r = await asyncio.to_thread(stack.detect_for, self.slug, chunks[-2][1])
                    log.info("[%s] webcam check: %s", self.slug,
                             f"box {r.get('box')}" if r.get("has_facecam") else r.get("last_check", "none"))
                except Exception as e:  # noqa: BLE001 - try again next round
                    log.warning("[%s] webcam check failed: %s", self.slug, e)
                await asyncio.sleep(20 * 60 - 90)

    def stop(self, why):
        self.stop_recorder(why)
        for t in self.tasks:
            t.cancel()
        self.tasks = []

    def snapshot(self):
        now = time.time()
        recording = bool(self.rec_proc and self.rec_proc.returncode is None)
        return {"slug": self.slug, "platform": self.platform, "login": self.login,
                "credit": self.credit, "url": self.url, "live": self.live,
                "title": self.title, "viewers": self.viewers, "recording": recording,
                "chat_connected": self.chat_since is not None,
                "chat_5s": len([t for t in self.msgs if t >= now - self.win]),
                "audio_db": round(self.loud[-1][1], 1) if self.loud else None,
                "last_spike": self.last_spike}

    def segments(self):
        segs = []
        for name in sorted(os.listdir(self.buf)):
            if name.endswith(".ts"):
                try:
                    start = dt.datetime.strptime(name[:-3], "%Y%m%d-%H%M%S").replace(tzinfo=dt.timezone.utc).timestamp()
                except ValueError:
                    continue
                segs.append((start, os.path.join(self.buf, name)))
        return segs


# ---------------------------------------------------------------- cutting + submitting
def make_cut(st: Streamer, t):
    c = CFG["cut"]
    ws_, we = t - c["before_seconds"], t + c["after_seconds"]
    segs = st.segments()
    chosen = []
    for i, (start, path) in enumerate(segs):
        end = segs[i + 1][0] if i + 1 < len(segs) else time.time()
        if end > ws_ and start < we:
            chosen.append((start, path))
    if not chosen:
        raise RuntimeError("no buffered video covers the spike")
    os.makedirs(CFG["paths"]["cuts_dir"], exist_ok=True)
    stamp = dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    out = os.path.join(CFG["paths"]["cuts_dir"], f"{st.slug}_{stamp}.mp4")
    lst = out + ".txt"
    with open(lst, "w") as f:
        for _, p in chosen:
            f.write(f"file '{p}'\n")
    offset = max(0.0, ws_ - chosen[0][0])
    dur = we - max(ws_, chosen[0][0])
    try:
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
                        "-i", lst, "-ss", f"{offset:.2f}", "-t", f"{dur:.2f}", "-c", "copy",
                        "-movflags", "+faststart", out], check=True, timeout=300)
    finally:
        os.remove(lst)
    return out, stamp


def max_waiting():
    return int(CFG["cut"].get("max_waiting", 8))


def submit(path, settings=None):
    st, body = os_api("POST", "/api/uploads", {"filename": os.path.basename(path)})
    if st != 200:
        raise RuntimeError(f"upload slot {st}: {body}")
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        st, put = os_api("PUT", f"/api/uploads/{body['upload_id']}", data=f,
                         headers={"Content-Length": str(size), "Content-Type": "video/mp4"}, timeout=600)
    if st != 200:
        raise RuntimeError(f"upload {st}: {put}")
    o = {**CFG["openshorts"], **{k: v for k, v in (settings or {}).items() if v is not None}}
    req = {"upload_id": body["upload_id"], "acknowledged": True, "output_format": o["output_format"],
           "target_clips": o["target_clips"], "clip_min_seconds": o["clip_min_seconds"],
           "clip_max_seconds": o["clip_max_seconds"]}
    for k in ("source_start", "source_end"):          # trim of the cut chosen on the Queue page
        if o.get(k) is not None:
            req[k] = o[k]
    st, job = os_api("POST", "/api/process", req)
    if st != 200 or not job.get("job_id"):
        raise RuntimeError(f"process {st}: {job}")
    return job["job_id"]


def enqueue_cut(st, t, sig, top=False):
    """Cut ~3 min around t from the buffer, grab a thumbnail at the spike and add
    it to the cut queue. Returns the queue id (None when the queue is full)."""
    path, stamp = make_cut(st, t)
    thumb = path[:-4] + ".jpg"
    for at in (CFG["cut"]["before_seconds"], 1.0):    # the spike, or the start if the cut is short
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{at:.1f}", "-i", path,
                        "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "4", thumb], timeout=60)
        if os.path.exists(thumb) and os.path.getsize(thumb) > 0:
            break
    item = {"slug": st.slug, "platform": st.platform, "login": st.login, "credit": st.credit,
            "channel_url": st.url, "signals": sig,
            "spike_time": dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "cut": os.path.basename(path), "thumb": os.path.basename(thumb) if os.path.exists(thumb) else None,
            "spike_offset": CFG["cut"]["before_seconds"]}
    qid = cutqueue.add(item, top=top, max_waiting=None if top else max_waiting())
    if not qid:
        os.remove(path)
        if os.path.exists(thumb):
            os.remove(thumb)
    return qid


async def cut_worker():
    while True:
        st, t, sig = await cut_queue.get()
        try:
            qid = await asyncio.to_thread(enqueue_cut, st, t, sig)
            log.info("[%s] cut queued (%s)", st.slug, qid or "queue full, dropped")
        except Exception as e:  # noqa: BLE001 - one failed cut must not stop the worker
            log.error("[%s] cut failed: %s", st.slug, e)
        finally:
            cut_queue.task_done()


def openshorts_busy():
    """True while a clip is not completely finished: one of our jobs is queued or
    processing inside OpenShorts, or a finished one is still being stacked /
    viral-edited. Only then is the next cut sent, so clips are done one by one."""
    if stacking:
        return True
    for jid in list(pending_jobs):
        try:
            st, body = os_api("GET", f"/api/status/{jid}")
        except Exception:  # noqa: BLE001 - can't tell: wait rather than pile on
            return True
        if st == 200 and str(body.get("status")) in ("queued", "processing", "pending", "running"):
            return True
        if st == 200 and str(body.get("status")) == "completed" and jid not in finished_jobs:
            return True          # finished, but the job loop has not stacked it yet
    return False


async def submit_loop():
    """Feed OpenShorts the top of the cut queue, one job at a time."""
    while True:
        await asyncio.sleep(5)
        try:
            if disk_paused or await asyncio.to_thread(openshorts_busy):
                continue
            item = cutqueue.pop_next()
            if not item:
                continue
            path = os.path.join(CFG["paths"]["cuts_dir"], item["cut"])
            try:
                job_id = await asyncio.to_thread(submit, path, item.get("settings"))
            except Exception as e:  # noqa: BLE001 - put it back on top and retry later
                item["errors"] = item.get("errors", 0) + 1
                log.error("[%s] submit failed (%d): %s", item["slug"], item["errors"], e)
                if item["errors"] < 3:
                    cutqueue.add(item, top=True)
                continue
            pending_jobs.add(job_id)
            rec = {k: item.get(k) for k in ("slug", "platform", "login", "credit", "channel_url",
                                            "spike_time", "signals")}
            rec = {"job_id": job_id, "streamer": rec.pop("slug"), **rec,
                   "settings": item.get("settings"), "submitted": utc_now().isoformat(timespec="seconds")}
            with open(CFG["paths"]["jobs_log"], "a") as f:
                f.write(json.dumps(rec) + "\n")
            for k in ("cut", "thumb"):        # OpenShorts keeps its own copy of the upload
                if item.get(k) and os.path.exists(os.path.join(CFG["paths"]["cuts_dir"], item[k])):
                    os.remove(os.path.join(CFG["paths"]["cuts_dir"], item[k]))
            log.info("[%s] submitted job %s from the queue", item["slug"], job_id)
        except Exception as e:  # noqa: BLE001
            log.error("submit loop error: %s", e)


_stack_lock = None


stacking = set()          # finished jobs whose webcam layout / viral edit is not done yet


async def stack_job(jid):
    """Gameplay-on-top / facecam-below render of a finished job, one at a time.
    While any job is in `stacking`, no new cut is sent to OpenShorts."""
    global _stack_lock
    _stack_lock = _stack_lock or asyncio.Lock()
    stacking.add(jid)
    try:
        async with _stack_lock:
            rep = await asyncio.to_thread(stack.render_job, jid)
            ok = sum(1 for r in rep.values() if r.get("stacked")) if isinstance(rep, dict) else 0
            log.info("job %s stacked %d/%d clips (webcam layout + viral edit done)", jid, ok, len(rep or {}))
    except Exception as e:  # noqa: BLE001 - OpenShorts' own render is still there
        log.error("job %s stacking failed: %s", jid, e)
    finally:
        stacking.discard(jid)


finished_jobs = set()


def adopt_recent_jobs(hours=2):
    """Pick up jobs other processes submitted (trigger.py / Clip now) so they are
    tracked, counted toward the queue limit and stacked when they finish."""
    cutoff = utc_now() - dt.timedelta(hours=hours)
    try:
        with open(CFG["paths"]["jobs_log"]) as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if (r["job_id"] not in finished_jobs
                            and dt.datetime.fromisoformat(r["submitted"]) > cutoff):
                        pending_jobs.add(r["job_id"])
                except (ValueError, KeyError):
                    continue
    except FileNotFoundError:
        pass


def adopt_unstacked(hours=24):
    """Finished watcher jobs that never got their webcam layout (e.g. the job
    loop was down) are taken back so they are stacked before anything new."""
    cutoff = utc_now() - dt.timedelta(hours=hours)
    try:
        with open(CFG["paths"]["jobs_log"]) as f:
            for line in f:
                try:
                    r = json.loads(line)
                    jid = r["job_id"]
                    if dt.datetime.fromisoformat(r["submitted"]) <= cutoff:
                        continue
                except (ValueError, KeyError):
                    continue
                d = os.path.join(stack.OUTPUT_DIR, jid)
                if (os.path.isdir(d) and not os.path.exists(os.path.join(d, "stacked.json"))
                        and any("_clip_" in n for n in os.listdir(d))):
                    finished_jobs.discard(jid)
                    pending_jobs.add(jid)
    except FileNotFoundError:
        pass


async def jobs_loop():
    adopt_unstacked()
    while True:
        adopt_recent_jobs()
        for jid in list(pending_jobs):
            try:
                st, body = await asyncio.to_thread(os_api, "GET", f"/api/status/{jid}")
            except Exception as e:  # noqa: BLE001 - OpenShorts busy or restarting: ask again next round
                log.warning("status of job %s unavailable: %s", jid, str(e)[:120])
                continue
            status = "not_found" if st == 404 else str(body.get("status", ""))
            if status in TERMINAL:
                pending_jobs.discard(jid)
                finished_jobs.add(jid)
                if cutqueue.take_discard(jid):
                    await asyncio.to_thread(stack.delete_job, jid)
                    log.info("job %s discarded as requested", jid)
                    continue
                n = len((body.get("result") or {}).get("clips") or [])
                log.info("job %s %s (%d clips)", jid, status, n)
                if status == "completed" and n:
                    stacking.add(jid)                  # counts as busy right away
                    asyncio.create_task(stack_job(jid))
        await asyncio.sleep(20)


def load_streamer_list():
    """streamers.yaml (managed from the web page) wins over config.yaml's list."""
    if os.path.exists(STREAMERS_FILE):
        with open(STREAMERS_FILE) as f:
            return (yaml.safe_load(f) or {}).get("streamers") or []
    return CFG.get("streamers") or []


def reconcile():
    """Start watchers for newly enabled streamers, stop removed/disabled ones."""
    want = {}
    for s in load_streamer_list():
        slug = str(s.get("slug") or "").strip().lower()
        if slug and s.get("enabled", True):
            want[slug] = s
    for slug in list(active):
        if slug not in want:
            active.pop(slug).stop("disabled")
            log.info("[%s] no longer watched", slug)
    for slug, cfg in want.items():
        if slug in active:
            active[slug].credit = cfg.get("credit") or slug
        else:
            st = Streamer({**cfg, "slug": slug})
            active[slug] = st
            st.start()
            log.info("[%s] now watched (credit @%s)", slug, st.credit)


async def manage_loop():
    last = None
    while True:
        try:
            m = os.path.getmtime(STREAMERS_FILE) if os.path.exists(STREAMERS_FILE) else 0
            if m != last:
                last = m
                reconcile()
        except Exception as e:  # noqa: BLE001 - a bad edit must not kill the watcher
            log.error("could not apply streamer list: %s", e)
        await asyncio.sleep(5)


async def status_loop():
    while True:
        try:
            snap = {"updated": utc_now().isoformat(timespec="seconds"), "disk_free_gb": round(free_gb(), 1),
                    "disk_paused": disk_paused, "pending_jobs": sorted(pending_jobs),
                    "stacking": sorted(stacking),
                    "queued_cuts": cut_queue.qsize(), "streamers": {k: v.snapshot() for k, v in active.items()}}
            tmp = STATUS_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(snap, f)
            os.replace(tmp, STATUS_FILE)
        except Exception as e:  # noqa: BLE001
            log.warning("status write failed: %s", e)
        await asyncio.sleep(3)


def sweep_buffers():
    """Delete chunks older than keep_minutes for every streamer folder, including
    ones that were disabled or removed (their own cleanup task is gone)."""
    keep = CFG["record"]["keep_minutes"] * 60
    root = CFG["paths"]["buffer_dir"]
    for d in os.listdir(root):
        path = os.path.join(root, d)
        if not os.path.isdir(path):
            continue
        for name in os.listdir(path):
            p = os.path.join(path, name)
            if name.endswith(".ts") and time.time() - os.path.getmtime(p) > keep:
                os.remove(p)


async def disk_loop():
    global disk_paused
    d = CFG["disk"]
    while True:
        try:
            sweep_buffers()
        except OSError as ex:
            log.warning("buffer sweep failed: %s", ex)
        gb = free_gb()
        if not disk_paused and gb < d["pause_below_gb"]:
            disk_paused = True
            log.warning("free disk %.1f GB < %s GB: pausing recording and cuts", gb, d["pause_below_gb"])
            for s in active.values():
                s.stop_recorder("disk low")
        elif disk_paused and gb > d["resume_above_gb"]:
            disk_paused = False
            log.info("free disk %.1f GB: resuming", gb)
        await asyncio.sleep(30)


async def supervise(loop_fn):
    """Run a background loop forever: an unexpected error is logged and the loop
    restarted, instead of the task dying silently while the rest keeps going."""
    while True:
        try:
            await loop_fn()
            return
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("%s crashed; restarting it in 10 s", loop_fn.__name__)
            await asyncio.sleep(10)


async def main():
    global cut_queue
    cut_queue = asyncio.Queue()
    os.makedirs(CFG["paths"]["buffer_dir"], exist_ok=True)
    # Re-adopt jobs submitted in the last 2 h so the queue limit survives restarts;
    # jobs_loop drops the ones that already finished.
    adopt_recent_jobs()
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sg in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sg, stop.set)
    tasks = [asyncio.create_task(supervise(f)) for f in
             (cut_worker, jobs_loop, disk_loop, manage_loop, status_loop, submit_loop)]
    await stop.wait()
    for s in active.values():
        s.stop("shutdown")
    for t in tasks:
        t.cancel()


if __name__ == "__main__":
    asyncio.run(main())
