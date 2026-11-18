"""The cut queue: spikes waiting to be sent to OpenShorts, in the order they
will be processed. OpenShorts itself only ever gets one job at a time, so this
file is the real queue and can be reordered, edited and pruned from the web.

queue.json:
  {"items": [{id, slug, platform, login, credit, channel_url, spike_time,
              signals, cut, thumb, created, settings:{...}}, ...],
   "discard": [job_id, ...]}   # running jobs whose results are thrown away

Every read-modify-write holds an exclusive lock on queue.lock, because the
watcher and the history service both change it.
"""
import contextlib
import fcntl
import json
import os
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
QUEUE_FILE = os.path.join(HERE, "queue.json")
LOCK_FILE = os.path.join(HERE, "queue.lock")
CUTS_DIR = os.path.join(HERE, "cuts")
DEFAULT_SETTINGS = {"target_clips": 2, "clip_min_seconds": 15, "clip_max_seconds": 60,
                    "source_start": None, "source_end": None}


@contextlib.contextmanager
def locked():
    """Yield the queue dict; it is saved when the block exits without error."""
    with open(LOCK_FILE, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            try:
                with open(QUEUE_FILE) as f:
                    q = json.load(f)
            except (FileNotFoundError, json.JSONDecodeError):
                q = {}
            q.setdefault("items", [])
            q.setdefault("discard", [])
            yield q
            tmp = QUEUE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(q, f, indent=1)
            os.replace(tmp, QUEUE_FILE)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def snapshot():
    with locked() as q:
        return json.loads(json.dumps(q))


def add(item, top=False, max_waiting=None):
    """Append (or put on top) a cut; returns the id, or None when the queue is full."""
    item = {"id": uuid.uuid4().hex[:12], "created": time.time(),
            "settings": dict(DEFAULT_SETTINGS), **item}
    with locked() as q:
        if max_waiting is not None and not top and len(q["items"]) >= max_waiting:
            return None
        if top:
            q["items"].insert(0, item)
        else:
            q["items"].append(item)
    return item["id"]


def _remove_files(item):
    for k in ("cut", "thumb"):
        if item.get(k):
            with contextlib.suppress(FileNotFoundError):
                os.remove(os.path.join(CUTS_DIR, item[k]))


def remove(item_id):
    with locked() as q:
        keep = []
        for it in q["items"]:
            if it["id"] == item_id:
                _remove_files(it)
            else:
                keep.append(it)
        found = len(keep) != len(q["items"])
        q["items"] = keep
    return found


def move(item_id, where):
    """where: up | down | top | bottom"""
    with locked() as q:
        items = q["items"]
        i = next((k for k, it in enumerate(items) if it["id"] == item_id), None)
        if i is None:
            return False
        it = items.pop(i)
        j = {"up": max(0, i - 1), "down": min(len(items), i + 1), "top": 0, "bottom": len(items)}[where]
        items.insert(j, it)
    return True


def sort(key):
    """key: strength (chat ratio, audio as tie-break) | newest | oldest | streamer"""
    def strength(it):
        s = it.get("signals") or {}
        return (-(10 if s.get("manual") else float(s.get("ratio") or 0)), not s.get("audio_spike"))
    keys = {"strength": strength, "newest": lambda it: -it["created"], "oldest": lambda it: it["created"],
            "streamer": lambda it: (str(it.get("credit") or it.get("slug")).lower(), it["created"])}
    with locked() as q:
        q["items"].sort(key=keys[key])


def update_settings(item_id, settings):
    with locked() as q:
        for it in q["items"]:
            if it["id"] == item_id:
                it["settings"] = {**DEFAULT_SETTINGS, **it.get("settings", {}), **settings}
                return True
    return False


def pop_next():
    """Take the first item off the queue (its files stay until it is submitted)."""
    with locked() as q:
        return q["items"].pop(0) if q["items"] else None


def discard_when_done(job_id):
    with locked() as q:
        if job_id not in q["discard"]:
            q["discard"].append(job_id)


def take_discard(job_id):
    """True (and forgets it) when the job was marked to be thrown away."""
    with locked() as q:
        if job_id in q["discard"]:
            q["discard"].remove(job_id)
            return True
    return False
