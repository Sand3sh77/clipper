"""Viral edit of a stacked clip: hook text, punch-in zooms, camera shake and
original sound effects, plus an optional music bed you supply.

Sound: every effect is synthesized here with ffmpeg (sine sweeps, filtered
noise, decaying bass), so nothing third-party is mixed in. Music only comes
from watcher/music/ (fill it with tracks you hold a licence for, e.g. the
YouTube Audio Library); it is ducked whenever the streamer talks.

Timing: the punch-in lands on the loudest moment of the clip (the reaction),
found from the clip's own audio, with a riser leading into it and a bass hit
on it. A short punch-in and whoosh also open the clip under the hook text.
"""
import glob
import os
import random
import subprocess
import tempfile

import layout

HERE = os.path.dirname(os.path.abspath(__file__))
SFX_DIR = os.path.join(HERE, "sfx")
MUSIC_DIR = os.path.join(HERE, "music")
FPS = 30
ZOOM_PEAK, ZOOM_OPEN = 1.22, 1.12
SHAKE_PX = 14

# name -> ffmpeg source graph (48 kHz stereo, all synthesized)
SFX = {
    "boom": "aevalsrc='0.95*exp(-5*t)*sin(2*PI*(42+40*exp(-9*t))*t)+0.25*exp(-30*t)*(2*random(0)-1)'"
            ":s=48000:d=1.1,lowpass=f=900,pan=stereo|c0=c0|c1=c0",
    "whoosh": "anoisesrc=d=0.5:c=pink:a=0.7:r=48000,bandpass=f=1500:width_type=o:w=2.5,"
              "afade=t=in:d=0.22:curve=qsin,afade=t=out:st=0.22:d=0.28:curve=qsin,pan=stereo|c0=c0|c1=c0",
    "riser": "aevalsrc='0.32*(t/1.1)*sin(2*PI*(160*t+420*t*t))+0.12*(t/1.1)*(2*random(0)-1)'"
             ":s=48000:d=1.1,highpass=f=120,pan=stereo|c0=c0|c1=c0",
}


def ensure_sfx():
    os.makedirs(SFX_DIR, exist_ok=True)
    paths = {}
    for name, graph in SFX.items():
        p = os.path.join(SFX_DIR, f"{name}.wav")
        if not os.path.exists(p):
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", graph,
                            "-c:a", "pcm_s16le", p], check=True, timeout=60)
        paths[name] = p
    return paths


def loudest_moment(src, start, end):
    """Seconds from the clip start of its loudest 0.1 s, kept clear of both ends."""
    out = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-to", f"{end:.3f}",
                          "-i", src, "-vn", "-af",
                          "aresample=48000,asetnsamples=n=4800:p=0,astats=metadata=1:reset=1,"
                          "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-", "-f", "null", "-"],
                         capture_output=True, text=True, timeout=300).stdout
    levels, t = [], None
    for line in out.splitlines():
        if line.startswith("frame:"):
            t = float(line.split("pts_time:")[1]) if "pts_time:" in line else None
        elif "RMS_level=" in line and t is not None:
            v = line.split("=", 1)[1].strip()
            levels.append((t, -90.0 if v in ("-inf", "nan") else float(v)))
    dur = end - start
    usable = [(t, v) for t, v in levels if 1.6 <= t <= dur - 1.2] or levels
    return max(usable, key=lambda x: x[1])[0] if usable else dur / 2


def zoom_expr(peak):
    """Zoom factor as an ffmpeg expression of T (seconds, substituted by the
    caller): an opening punch that settles in 0.5 s, then a snap into the peak,
    a hold and an ease out."""
    open_ = f"if(lt(T,0.5),{ZOOM_OPEN}-({ZOOM_OPEN}-1)*T/0.5,1)"
    a, b, c = peak - 0.15, peak + 0.9, peak + 1.6
    peak_ = (f"if(between(T,{a:.3f},{peak:.3f}),1+({ZOOM_PEAK}-1)*(T-{a:.3f})/0.15,"
             f"if(between(T,{peak:.3f},{b:.3f}),{ZOOM_PEAK},"
             f"if(between(T,{b:.3f},{c:.3f}),{ZOOM_PEAK}-({ZOOM_PEAK}-1)*(T-{b:.3f})/0.7,1)))")
    return f"max({open_},{peak_})"


def render_viral(src, start, end, box, words, hook, out_path, peak=None):
    src_w, src_h = layout.probe(src)
    game, cam, top_h, cam_h = layout.plan(src_w, src_h, box)
    dur = end - start
    peak = loudest_moment(src, start, end) if peak is None else peak
    sfx = ensure_sfx()
    music = sorted(glob.glob(os.path.join(MUSIC_DIR, "*.mp3")) + glob.glob(os.path.join(MUSIC_DIR, "*.m4a"))
                   + glob.glob(os.path.join(MUSIC_DIR, "*.wav")))
    track = random.choice(music) if music else None
    z = zoom_expr(peak).replace("T", f"(in/{FPS})")
    shake = f"{SHAKE_PX}*sin(in*2.1)*between(in/{FPS},{peak:.3f},{peak + 0.45:.3f})"
    with tempfile.TemporaryDirectory(prefix="viral-") as tmp:
        ass = os.path.join(tmp, "subs.ass")
        layout.write_ass(ass, layout.caption_events(words, start, end), top_h, hook=hook)
        vf = (f"[0:v]fps={FPS},split=2[a][b];"
              f"[a]crop={game[2]}:{game[3]}:{game[0]}:{game[1]},scale={layout.OUT_W}:{top_h},"
              f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)+{shake}':y='ih/2-(ih/zoom/2)':d=1:"
              f"s={layout.OUT_W}x{top_h}:fps={FPS}[top];"
              f"[b]crop={cam[2]}:{cam[3]}:{cam[0]}:{cam[1]},scale={layout.OUT_W}:{cam_h}[cam];"
              f"[top][cam]vstack=inputs=2,setsar=1,ass={ass}:fontsdir={layout.FONTS_DIR}[v]")
        ms = lambda s: max(0, int(s * 1000))  # noqa: E731
        af = (f"[0:a]aresample=48000,asplit=2[voice][sc];"
              f"[1:a]asplit=2[w1][w2];[w1]volume=0.55,adelay={ms(0)}|{ms(0)}[wa];"
              f"[w2]volume=0.45,adelay={ms(peak - 0.2)}|{ms(peak - 0.2)}[wb];"
              f"[2:a]volume=0.5,adelay={ms(peak - 1.05)}|{ms(peak - 1.05)}[ri];"
              f"[3:a]volume=0.9,adelay={ms(peak)}|{ms(peak)}[bo];")
        mix_inputs = "[voice][wa][wb][ri][bo]"
        n = 5
        inputs = ["-i", sfx["whoosh"], "-i", sfx["riser"], "-i", sfx["boom"]]
        if track:
            inputs += ["-stream_loop", "-1", "-i", track]
            af += (f"[4:a]aresample=48000,volume=0.16,atrim=0:{dur:.3f}[mu];"
                   f"[mu][sc]sidechaincompress=threshold=0.04:ratio=8:attack=15:release=350[duck];")
            mix_inputs += "[duck]"
            n += 1
        else:
            af += "[sc]anullsink;"
        af += (f"{mix_inputs}amix=inputs={n}:duration=first:normalize=0,"
               f"alimiter=limit=0.95,atrim=0:{dur:.3f}[aout]")
        tmp_out = f"{out_path}.{os.getpid()}.part.mp4"
        subprocess.run(["nice", "-n", "10", "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", src, *inputs,
                        "-filter_complex", vf + ";" + af, "-map", "[v]", "-map", "[aout]",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-threads", "2",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
                        "-shortest", tmp_out], check=True, timeout=1200)
        os.replace(tmp_out, out_path)
    return {"peak": round(peak, 2), "music": os.path.basename(track) if track else None}
