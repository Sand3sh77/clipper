#!/usr/bin/env python3
"""Facecam store + stacked renders for finished OpenShorts jobs.

  stack.py detect <slug>      find the facecam on the newest buffered chunk
  stack.py render <job_id>    render stacked_*_clip_N.mp4 for every clip of a job
  stack.py recaption [ids]    re-render stacked/viral files with the current captions

The watcher calls the same functions on its own: detection once per live
session (or when the Streamers page asks for a re-detect), rendering whenever
one of its jobs completes.
"""
import fcntl
import glob
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import layout  # noqa: E402
import viral  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
FACECAM_FILE = os.path.join(HERE, "facecam.json")
PREVIEW_DIR = os.path.join(HERE, "facecam")
OUTPUT_DIR = os.environ.get("OS_OUTPUT_DIR", "/var/lib/docker/volumes/openshorts_os_output/_data")
UPLOADS_DIR = os.environ.get("OS_UPLOADS_DIR", "/var/lib/docker/volumes/openshorts_os_uploads/_data")
JOBS_LOG = os.path.join(HERE, "jobs.jsonl")


def load_facecams():
    try:
        with open(FACECAM_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_facecam(slug, entry):
    data = load_facecams()
    data[slug] = entry
    tmp = FACECAM_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, FACECAM_FILE)


def detect_for(slug, video):
    """Streamer-level check on live footage. A miss (camera off for a moment)
    keeps the last good box so clips can still be matched against it."""
    os.makedirs(PREVIEW_DIR, exist_ok=True)
    prev = load_facecams().get(slug) or {}
    preview = os.path.join(PREVIEW_DIR, f"{slug}.jpg")
    res = layout.detect_facecam(video, preview + ".new.jpg")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if res.get("has_facecam"):
        os.replace(preview + ".new.jpg", preview)
        entry = {**res, "detected_at": now, "checked_at": now}
    else:
        entry = {**prev, "has_facecam": bool(prev.get("box")), "checked_at": now,
                 "last_check": f"no live webcam ({res.get('votes')})"}
        if not prev.get("box"):
            entry.update({"has_facecam": False, "box": None, "no_webcam": True})
    entry.pop("yes_boxes", None)
    save_facecam(slug, entry)
    return entry


def streamer_of(job_id):
    try:
        with open(JOBS_LOG) as f:
            for line in f:
                r = json.loads(line)
                if r.get("job_id") == job_id:
                    return r.get("streamer")
    except FileNotFoundError:
        pass
    return None


def render_job(job_id, slug=None, force=False):
    """Stack every clip whose own frames show a live facecam; the others keep
    OpenShorts' render. Returns {clip_n: result} and writes stacked.json."""
    slug = slug or streamer_of(job_id)
    job_dir = os.path.join(OUTPUT_DIR, job_id)
    metas = glob.glob(os.path.join(job_dir, "*_metadata.json"))
    if not metas:
        return []
    with open(metas[0]) as f:
        meta = json.load(f)
    base = os.path.basename(metas[0])[:-len("_metadata.json")]
    src = os.path.join(UPLOADS_DIR, meta.get("source_video") or "")
    if not os.path.isfile(src):
        raise FileNotFoundError(f"source video gone: {src}")
    words = [w for s in (meta.get("transcript") or {}).get("segments") or []
             for w in (s.get("words") or [])]
    # One render per job at a time: the watcher and a manual backfill can race.
    lock = open(os.path.join(job_dir, ".stack.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        return _render_clips(job_id, job_dir, meta, base, src, words, slug, force)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _render_clips(job_id, job_dir, meta, base, src, words, slug, force):
    try:  # keep what earlier runs recorded (box, votes) for clips not re-rendered
        with open(os.path.join(job_dir, "stacked.json")) as f:
            previous = {int(k): v for k, v in json.load(f).items()}
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        previous = {}
    report = {}
    for n, short in enumerate(meta.get("shorts") or [], 1):
        out = os.path.join(job_dir, f"stacked_{base}_clip_{n}.mp4")
        if os.path.exists(out) and not force:
            report[n] = previous.get(n) or {"stacked": True, "file": os.path.basename(out)}
            _viral(job_dir, base, n, short, src, words, report[n], force)
            continue
        start, end = float(short["start"]), float(short["end"])
        preview = os.path.join(PREVIEW_DIR, f"{slug}.jpg") if slug else None
        if preview:
            os.makedirs(PREVIEW_DIR, exist_ok=True)
        cam = layout.detect_facecam(src, preview + ".new.jpg" if preview else None, start, end)
        prior = (load_facecams().get(slug) or {}).get("box") if slug else None
        if not cam.get("has_facecam") and prior and any(layout.iou(prior, b) >= 0.5 for b in cam.get("yes_boxes", [])):
            # Only one frame agreed, but it is where this streamer's webcam always is.
            cam = {"has_facecam": True, "box": prior, "votes": cam["votes"] + " + streamer box"}
        if not cam.get("has_facecam"):
            report[n] = {"stacked": False, "reason": f"no live facecam in this clip ({cam.get('votes')})"}
            continue
        if slug and os.path.exists(preview + ".new.jpg"):  # latest good box + preview for the Streamers page
            os.replace(preview + ".new.jpg", preview)
            save_facecam(slug, {**cam, "detected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                "from_job": job_id})
        geo = layout.render_stacked(src, start, end, cam["box"], words, out)
        os.chmod(out, 0o644)
        report[n] = {"stacked": True, "file": os.path.basename(out), "box": cam["box"], "votes": cam["votes"],
                     "top_h": geo["top_h"], "cam_h": geo["cam_h"]}
        _viral(job_dir, base, n, short, src, words, report[n], force)
    with open(os.path.join(job_dir, "stacked.json"), "w") as f:
        json.dump(report, f, indent=1)
    os.chmod(os.path.join(job_dir, "stacked.json"), 0o644)
    return report


def delete_job(job_id):
    """Remove a finished project: its output folder and the uploaded source."""
    import shutil
    if not re_job(job_id):
        raise ValueError("bad job id")
    shutil.rmtree(os.path.join(OUTPUT_DIR, job_id), ignore_errors=True)
    for f in glob.glob(os.path.join(UPLOADS_DIR, f"{job_id}_*")):
        os.remove(f)


def delete_clip(job_id, n):
    """Remove every render of clip n (raw, captioned, stacked, viral)."""
    if not re_job(job_id):
        raise ValueError("bad job id")
    job_dir = os.path.join(OUTPUT_DIR, job_id)
    removed = 0
    for f in glob.glob(os.path.join(job_dir, f"*_clip_{int(n)}.mp4*")):
        os.remove(f)
        removed += 1
    return removed


def re_job(job_id):
    import re
    return re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", job_id or "")


def _viral(job_dir, base, n, short, src, words, entry, force):
    """Viral edit next to the stacked clip (needs the webcam box of that clip)."""
    out = os.path.join(job_dir, f"viral_{base}_clip_{n}.mp4")
    if os.path.exists(out) and not force:
        entry.setdefault("viral", os.path.basename(out))
        return
    if not entry.get("box"):  # older record without the box: ask again for this clip
        cam = layout.detect_facecam(src, None, float(short["start"]), float(short["end"]))
        if not cam.get("has_facecam"):
            return
        entry.update({"box": cam["box"], "votes": cam["votes"]})
    try:
        r = viral.render_viral(src, float(short["start"]), float(short["end"]), entry["box"], words,
                               short.get("viral_hook_text"), out)
        os.chmod(out, 0o644)
        entry.update({"viral": os.path.basename(out), "peak": r["peak"], "music": r["music"]})
    except Exception as e:  # noqa: BLE001 - the stacked clip is still there
        entry["viral_error"] = str(e)[-300:]


def recaption_job(job_id):
    """Re-render the stacked and viral versions of a job with the current caption
    code, reusing the webcam boxes already recorded (no new Claude calls)."""
    job_dir = os.path.join(OUTPUT_DIR, job_id)
    try:
        with open(os.path.join(job_dir, "stacked.json")) as f:
            rep = {int(k): v for k, v in json.load(f).items()}
        meta_path = glob.glob(os.path.join(job_dir, "*_metadata.json"))[0]
    except (FileNotFoundError, IndexError, json.JSONDecodeError, ValueError):
        return 0
    with open(meta_path) as f:
        meta = json.load(f)
    src = os.path.join(UPLOADS_DIR, meta.get("source_video") or "")
    if not os.path.isfile(src):
        return 0
    words = [w for s in (meta.get("transcript") or {}).get("segments") or [] for w in (s.get("words") or [])]
    shorts = meta.get("shorts") or []
    done = 0
    lock = open(os.path.join(job_dir, ".stack.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        for n, r in rep.items():
            if not (r.get("stacked") and r.get("box")) or not (0 < n <= len(shorts)):
                continue
            stacked = os.path.join(job_dir, r["file"])
            if not os.path.exists(stacked):
                continue                                   # clip was deleted
            sh = shorts[n - 1]
            layout.render_stacked(src, float(sh["start"]), float(sh["end"]), r["box"], words, stacked)
            done += 1
            if r.get("viral") and os.path.exists(os.path.join(job_dir, r["viral"])):
                viral.render_viral(src, float(sh["start"]), float(sh["end"]), r["box"], words,
                                   sh.get("viral_hook_text"), os.path.join(job_dir, r["viral"]), peak=r.get("peak"))
                done += 1
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    return done


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "recaption":
        jobs = sys.argv[2:] or sorted(os.path.basename(os.path.dirname(p))
                                      for p in glob.glob(os.path.join(OUTPUT_DIR, "*", "stacked.json")))
        for jid in jobs:
            try:
                print(jid[:8], recaption_job(jid), "file(s) re-rendered", flush=True)
            except Exception as ex:  # noqa: BLE001 - e.g. the project was deleted meanwhile
                print(jid[:8], "skipped:", str(ex).splitlines()[0][:120], flush=True)
        sys.exit(0)
    if len(sys.argv) < 3 or sys.argv[1] not in ("detect", "render"):
        sys.exit(__doc__)
    if sys.argv[1] == "detect":
        chunks = sorted(glob.glob(os.path.join(HERE, "buffer", sys.argv[2], "*.ts")))
        if len(chunks) < 2:
            sys.exit("need at least two buffered chunks (the newest one is still being written)")
        print(json.dumps(detect_for(sys.argv[2], chunks[-2])))
    else:
        t0 = time.time()
        rep = render_job(sys.argv[2], force="--force" in sys.argv)
        print(json.dumps({"clips": rep, "secs": round(time.time() - t0, 1)}))
