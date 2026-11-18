"""Stacked 9:16 layout: gameplay on top, the streamer's facecam below, captions on the seam.

detect_facecam(): frames from the live buffer go to Claude (vision, through the
local bridge), which returns the webcam overlay's rectangle. Three frames are
asked and the median box is kept, so one bad answer does not move it.

render_stacked(): re-renders one clip OpenShorts picked, from the job's source
video, as 1080x1920:
  - top band: gameplay, a full-height crop around the centre, shifted away
    from the facecam so the webcam is not shown twice;
  - bottom band: the facecam box, widened to the band's aspect and enlarged;
  - captions from the transcript's word timings, 1-3 words at a time with the
    spoken word highlighted, centred on the line between the two bands.
"""
import base64
import json
import os
import re
import statistics
import subprocess
import tempfile
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
BRIDGE_ENV = os.path.join(REPO, "llm-bridge", "bridge.env")
FONTS_DIR = os.path.join(REPO, "openshorts", "fonts")
OUT_W, OUT_H = 1080, 1920
CAM_MIN_H, CAM_MAX_H = 540, 860          # bottom band height limits (px)
FONT, FONT_SIZE = "Montserrat ExtraBold", 74
HIGHLIGHT = "&H0000E5FF&"                # ASS BGR: yellow
MAX_WORDS, MAX_CHUNK_S, GAP_S = 3, 1.4, 0.6

CAM_PROMPT = ("This is a {w}x{h} frame from a live game stream. Is there a webcam/facecam overlay "
              "showing the streamer LIVE right now (a camera picture of a real person, not a game "
              "character)? A webcam window showing 'NO SIGNAL', a logo or a black box counts as NO. "
              "If yes give the rectangle of the WHOLE webcam window in pixels of this frame.")
CAM_SCHEMA = {"type": "object", "required": ["has_facecam", "x", "y", "w", "h"],
              "properties": {"has_facecam": {"type": "boolean"}, "x": {"type": "integer"},
                             "y": {"type": "integer"}, "w": {"type": "integer"}, "h": {"type": "integer"}}}


# ---------------------------------------------------------------- helpers
def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height", "-of", "json", path], capture_output=True, text=True)
    s = json.loads(out.stdout)["streams"][0]
    return int(s["width"]), int(s["height"])


def duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", path], capture_output=True, text=True)
    try:
        return float(out.stdout.strip())
    except ValueError:
        return 0.0


def _bridge():
    env = {}
    with open(BRIDGE_ENV) as f:
        for line in f:
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.split("#")[0].strip()
    return f"http://{env['BRIDGE_HOST']}:{env['BRIDGE_PORT']}/v1/chat/completions", env["BRIDGE_TOKEN"]


def _frame_jpeg(video, t, out):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t:.2f}", "-i", video,
                    "-frames:v", "1", "-q:v", "3", out], check=True, timeout=60)


def _ask_cam(jpeg_path, w, h):
    url, tok = _bridge()
    img = base64.b64encode(open(jpeg_path, "rb").read()).decode()
    body = {"model": "claude-haiku-5-5", "stream": False, "messages": [
        {"role": "system", "content": "You answer with a single JSON object and nothing else."},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + img}},
                                     {"type": "text", "text": CAM_PROMPT.format(w=w, h=h)}]}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "cam", "schema": CAM_SCHEMA}}}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(json.load(r)["choices"][0]["message"]["content"])


# ---------------------------------------------------------------- facecam detection
def detect_facecam(video, preview_path=None, start=None, end=None):
    """{'has_facecam', 'box': [x, y, w, h] as fractions of the frame, 'votes'}.
    With start/end, the frames are taken from inside that part of the video."""
    w, h = probe(video)
    start = start or 0.0
    end = end or max(duration(video), 3.0)
    span = max(end - start, 1.0)
    answers = []
    with tempfile.TemporaryDirectory(prefix="cam-") as tmp:
        for i, frac in enumerate((0.2, 0.5, 0.8)):
            jp = os.path.join(tmp, f"f{i}.jpg")
            _frame_jpeg(video, start + span * frac, jp)
            try:
                answers.append(_ask_cam(jp, w, h))
            except Exception:  # noqa: BLE001 - a failed frame is just a missing vote
                continue
    yes = [a for a in answers if a.get("has_facecam") and a.get("w", 0) > 0 and a.get("h", 0) > 0]
    yes_boxes = [[a["x"] / w, a["y"] / h, a["w"] / w, a["h"] / h] for a in yes]
    if len(yes) < 2:
        return {"has_facecam": False, "box": None, "votes": f"{len(yes)}/{len(answers)}", "yes_boxes": yes_boxes}
    x, y = statistics.median(a["x"] for a in yes), statistics.median(a["y"] for a in yes)
    bw, bh = statistics.median(a["w"] for a in yes), statistics.median(a["h"] for a in yes)
    # Sanity: a webcam overlay is neither a speck nor most of the screen.
    if not (0.05 <= bw / w <= 0.6 and 0.05 <= bh / h <= 0.6):
        return {"has_facecam": False, "box": None, "votes": f"{len(yes)}/{len(answers)} (implausible size)"}
    # Pull 2% inward so no game pixels from outside the window bleed into the band.
    x, y, bw, bh = x + bw * 0.02, y + bh * 0.02, bw * 0.96, bh * 0.96
    box = [max(0.0, x / w), max(0.0, y / h), min(1.0, bw / w), min(1.0, bh / h)]
    if preview_path:
        _frame_jpeg(video, start + span * 0.5, preview_path)
        px = [int(round(v)) for v in (box[0] * w, box[1] * h, box[2] * w, box[3] * h)]
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", preview_path, "-vf",
                        f"drawbox=x={px[0]}:y={px[1]}:w={px[2]}:h={px[3]}:color=yellow@0.9:t=5",
                        preview_path + ".tmp.jpg"], check=True, timeout=60)
        os.replace(preview_path + ".tmp.jpg", preview_path)
    return {"has_facecam": True, "box": [round(v, 4) for v in box], "votes": f"{len(yes)}/{len(answers)}"}


# ---------------------------------------------------------------- geometry
def iou(a, b):
    """Overlap of two [x, y, w, h] boxes (same units), 0..1."""
    ix = max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def _even(v):
    v = int(round(v))
    return v - v % 2


def plan(src_w, src_h, box):
    """Crop rectangles (x, y, w, h) in source pixels for the two bands, plus band heights."""
    bx, by, bw, bh = box[0] * src_w, box[1] * src_h, box[2] * src_w, box[3] * src_h
    cam_h = _even(min(CAM_MAX_H, max(CAM_MIN_H, OUT_W * bh / bw)))
    top_h = OUT_H - cam_h
    # Facecam crop: widen/heighten the box to the band's aspect around its centre.
    aspect = OUT_W / cam_h
    if bw / bh < aspect:
        cw, ch = min(src_w, bh * aspect), bh
    else:
        cw, ch = bw, min(src_h, bw / aspect)
    cx = min(max(0, bx + bw / 2 - cw / 2), src_w - cw)
    cy = min(max(0, by + bh / 2 - ch / 2), src_h - ch)
    cam = (_even(cx), _even(cy), _even(cw), _even(ch))
    # Gameplay crop: full height, band aspect, centred, then pushed away from the
    # facecam if they overlap horizontally.
    gw = min(src_w, src_h * OUT_W / top_h)
    gx = (src_w - gw) / 2
    if bx < gx + gw and bx + bw > gx:                      # overlap
        if bx + bw / 2 < src_w / 2:                        # cam on the left: move right
            gx = min(src_w - gw, bx + bw)
        else:                                              # cam on the right: move left
            gx = max(0, bx - gw)
    game = (_even(gx), 0, _even(gw), _even(src_h))
    return game, cam, top_h, cam_h


# ---------------------------------------------------------------- captions
def _ass_time(t):
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def _clean(word):
    return re.sub(r"[{}\\]", "", str(word)).strip().upper()


def caption_events(words, start, end):
    """[(t0, t1, [words], active_index)] relative to the clip start."""
    ws = [(float(x["start"]) - start, float(x["end"]) - start, _clean(x["word"]))
          for x in words if x.get("start") is not None and start <= float(x["start"]) < end and _clean(x["word"])]
    chunks, cur = [], []
    for w in ws:
        if cur and (len(cur) >= MAX_WORDS or w[0] - cur[-1][1] > GAP_S or w[1] - cur[0][0] > MAX_CHUNK_S):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    events = []
    for c in chunks:
        for i, w in enumerate(c):
            t1 = c[i + 1][0] if i + 1 < len(c) else min(w[1] + 0.25, end - start)
            events.append([w[0], max(t1, w[0] + 0.05), [x[2] for x in c], i])
    return clean_timeline(events, end - start)


def clean_timeline(events, total, lead=0.05, bridge=0.35, min_len=0.08):
    """One caption on screen at a time: sort by start, end each event exactly
    where the next one begins (Whisper word times overlap a little), bridge
    short gaps so the text does not flicker, and show everything `lead`
    seconds early because word times land slightly late."""
    events.sort(key=lambda x: x[0])
    out = []
    for i, (t0, t1, words, active) in enumerate(events):
        t0, t1 = max(0.0, t0 - lead), max(0.0, t1 - lead)
        if out and t0 < out[-1][1]:                 # starts before the previous ends
            t0 = out[-1][1]
        nxt = max(0.0, events[i + 1][0] - lead) if i + 1 < len(events) else None
        if nxt is not None and (t1 > nxt or nxt - t1 < bridge):
            t1 = nxt                                 # hand over exactly at the next caption
        t1 = min(t1, total)
        if t1 - t0 >= min_len:
            out.append((t0, t1, words, active))
        elif out and out[-1][2] == words:            # too short to show: let the previous one run on
            out[-1] = (out[-1][0], max(out[-1][1], t1), out[-1][2], out[-1][3])
    for k in range(len(out) - 1):                    # close any short gap left by dropped events
        if 0 < out[k + 1][0] - out[k][1] < bridge:
            out[k] = (out[k][0], out[k + 1][0], out[k][2], out[k][3])
    return out


def write_ass(path, events, seam_y, hook=None, hook_secs=2.2):
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {OUT_W}
PlayResY: {OUT_H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Seam,{FONT},{FONT_SIZE},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,0,0,0,0,100,100,1,0,1,7,2,5,40,40,0,1
Style: Hook,{FONT},64,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,3,16,0,8,90,90,170,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    for t0, t1, words, active in events:
        text = " ".join(("{\\c" + HIGHLIGHT + "}" + w + "{\\c&H00FFFFFF&}") if i == active else w
                        for i, w in enumerate(words))
        lines.append(f"Dialogue: 0,{_ass_time(t0)},{_ass_time(t1)},Seam,,0,0,0,,{{\\pos({OUT_W // 2},{seam_y})}}{text}")
    if hook:
        text = re.sub(r"[{}\\]", "", str(hook)).strip()
        lines.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(hook_secs)},Hook,,0,0,0,,{{\\fad(120,250)}}{text}")
    with open(path, "w") as f:
        f.write(head + "\n".join(lines) + "\n")


# ---------------------------------------------------------------- render
def render_stacked(src, start, end, box, words, out_path):
    src_w, src_h = probe(src)
    game, cam, top_h, cam_h = plan(src_w, src_h, box)
    with tempfile.TemporaryDirectory(prefix="stack-") as tmp:
        ass = os.path.join(tmp, "subs.ass")
        write_ass(ass, caption_events(words, start, end), top_h)
        vf = (f"[0:v]fps=30,split=2[a][b];"
              f"[a]crop={game[2]}:{game[3]}:{game[0]}:{game[1]},scale={OUT_W}:{top_h}[top];"
              f"[b]crop={cam[2]}:{cam[3]}:{cam[0]}:{cam[1]},scale={OUT_W}:{cam_h}[cam];"
              f"[top][cam]vstack=inputs=2,setsar=1,ass={ass}:fontsdir={FONTS_DIR}[v]")
        tmp_out = f"{out_path}.{os.getpid()}.part.mp4"   # unique per process
        subprocess.run(["nice", "-n", "10", "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", src,
                        "-filter_complex", vf, "-map", "[v]", "-map", "0:a:0?",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-threads", "2",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
                        tmp_out], check=True, timeout=900)
        os.replace(tmp_out, out_path)
    return {"game": game, "cam": cam, "top_h": top_h, "cam_h": cam_h}
