#!/usr/bin/env python3
"""clip.py - turn a stream VOD into finished vertical clips.

  python clip.py prep   <url-or-file> --name NAME [--section 1:00:00-2:30:00] [--model small]
  python clip.py frame  NAME --at 12:34
  python clip.py render NAME [--preset STREAMER] [--layout blur|stack|crop|headline] [--only 01,03]

prep   -> <workdir>/NAME/{vod.mp4, audio.wav, transcript.json, transcript.txt, spikes.txt}
          (resumable: steps whose output already exists are skipped)
(you / Claude write <workdir>/NAME/clips.json)
render -> <workdir>/NAME/out/clip_XX.mp4 (1080x1920, captions + hook burned in)
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import wave
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent


def windows_fixes():
    """Work around common Windows problems. Each fix is a no-op where it isn't needed.
    - Miniconda ships msvcp140.dll 14.27; ctranslate2/onnxruntime (faster-whisper) need >= 14.40 and
      crash with an access violation on the old one. Loading Windows' copy first avoids that.
    - Antivirus HTTPS scanning (Norton) re-signs certificates; Python's bundle doesn't trust it, so yt-dlp
      and the Whisper model download fail. truststore makes Python use the Windows certificate store.
    - winget installs ffmpeg without putting it on PATH until the terminal restarts."""
    if os.name != "nt":
        return
    sys_dll = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "msvcp140.dll"
    if sys_dll.exists():
        import ctypes
        ctypes.WinDLL(str(sys_dll))
    try:
        import truststore
        truststore.inject_into_ssl()
    except ImportError:
        pass
    if shutil.which("ffmpeg") is None:
        pkgs = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
        for exe in sorted(pkgs.glob("Gyan.FFmpeg*/*/bin/ffmpeg.exe"), reverse=True):
            os.environ["PATH"] = str(exe.parent) + os.pathsep + os.environ["PATH"]
            break
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


windows_fixes()
W, H = 1080, 1920

# Where captions (bottom-centre, MarginV) and the hook (top-centre, MarginV) sit per layout.
LAYOUT_MARGINS = {
    "blur": {"caption": 560, "hook": 300},   # gameplay band sits in the middle
    "crop": {"caption": 420, "hook": 220},
    "stack": {"caption": 1060, "hook": 60},  # captions just under the facecam/gameplay seam
    "headline": {"caption": 420, "hook": 60},  # captions on the black band under the letterboxed video
}


# ---------------------------------------------------------------- helpers
def die(msg):
    print(f"\nERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def load_config():
    cfg_path = SKILL_DIR / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    cfg.setdefault("workdir", "~/clips")
    cfg.setdefault("default", {})
    cfg.setdefault("presets", {})
    return cfg


def job_dir(cfg, name):
    return Path(cfg["workdir"]).expanduser() / name


def need(tool):
    if shutil.which(tool) is None:
        die(f"'{tool}' not found on PATH. Install it (Windows: winget install Gyan.FFmpeg) and reopen the terminal.")


def run(cmd, cwd=None):
    print("  $", " ".join(str(c) for c in cmd))
    r = subprocess.run([str(c) for c in cmd], cwd=cwd)
    if r.returncode != 0:
        die(f"command failed ({r.returncode}): {cmd[0]}")


def parse_time(t):
    """'1:02:03.5', '02:03', '123.4' or a number -> seconds."""
    if isinstance(t, (int, float)):
        return float(t)
    parts = str(t).strip().split(":")
    secs = 0.0
    for p in parts:
        secs = secs * 60 + float(p)
    return secs


def fmt_time(s):
    s = max(0.0, s)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{sec:04.1f}"


def probe_size(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height", "-of", "json", str(path)],
        capture_output=True, text=True)
    try:
        s = json.loads(out.stdout)["streams"][0]
        return int(s["width"]), int(s["height"])
    except Exception:
        die(f"couldn't read video size of {path}")


def find_vod(d):
    for p in sorted(d.glob("vod.*")):
        if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".ts", ".mov"):
            return p
    return None


# ---------------------------------------------------------------- prep
def step_fetch(src, d, section):
    vod = find_vod(d)
    if vod:
        print(f"[1/4] VOD already here: {vod.name}")
        return vod
    local = Path(src).expanduser()
    if local.exists():
        print("[1/4] Using local file")
        target = d / f"vod{local.suffix.lower()}"
        if section:
            a, b = section.split("-")
            run(["ffmpeg", "-y", "-ss", a, "-to", b, "-i", local, "-c", "copy", target])
        else:
            shutil.copy2(local, target)
        return target
    import yt_dlp  # in-process, so the certificate fix in windows_fixes() applies to it too
    fmt = "bv*[height<=1080]+ba/b[height<=1080]/b"
    if section:
        # Ask yt-dlp for the stream URL, then let ffmpeg seek straight to the section and copy it without
        # re-encoding. yt-dlp's own --download-sections re-encodes from the start and can stall for ages.
        print(f"[1/4] Downloading {section} with ffmpeg (stream copy)")
        with yt_dlp.YoutubeDL({"format": fmt, "quiet": True, "noplaylist": True}) as ydl:
            info = ydl.extract_info(src, download=False)
        fmts = info.get("requested_formats") or [info]
        a, b = (parse_time(x) for x in section.split("-"))
        cmd = ["ffmpeg", "-y", "-v", "error", "-stats"]
        for f in fmts:
            cmd += ["-ss", f"{a}", "-i", f["url"]]
        # map only video/audio: Twitch HLS also carries a timed-ID3 data track that breaks the mp4 file
        maps = ["-map", "0:v:0?", "-map", "0:a:0?"] if len(fmts) == 1 else ["-map", "0:v:0", "-map", "1:a:0"]
        run(cmd + maps + ["-t", f"{b - a}", "-c", "copy", d / "vod.mp4"])
    else:
        print("[1/4] Downloading VOD with yt-dlp")
        code = 0
        try:
            yt_dlp.main(["--no-update", "-f", fmt, "--merge-output-format", "mp4",
                         "-o", str(d / "vod.%(ext)s"), src])
        except SystemExit as e:  # yt_dlp.main always exits
            code = e.code or 0
        if code:
            die(f"yt-dlp failed ({code})")
    vod = find_vod(d)
    if not vod:
        die("download finished but no vod file found")
    return vod


def step_audio(vod, d):
    wav = d / "audio.wav"
    if wav.exists():
        print("[2/4] audio.wav already here")
        return wav
    print("[2/4] Extracting audio")
    run(["ffmpeg", "-y", "-v", "error", "-i", vod, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav])
    return wav


def step_transcribe(wav, d, cfg, model_name):
    tj = d / "transcript.json"
    if tj.exists():
        print("[3/4] transcript.json already here")
        return json.loads(tj.read_text(encoding="utf-8"))
    print(f"[3/4] Transcribing with Whisper '{model_name}' (first run downloads the model; long VODs take a while)")
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        die("faster-whisper isn't installed. Run: pip install -r requirements.txt")
    model = WhisperModel(model_name, device=cfg.get("whisper_device", "cpu"),
                         compute_type=cfg.get("whisper_compute_type", "int8"))
    segments, info = model.transcribe(str(wav), word_timestamps=True, vad_filter=True)
    out = []
    for seg in segments:
        # prob lets render drop words Whisper only guessed at (crowd noise, crosstalk)
        words = [{"start": round(w.start, 2), "end": round(w.end, 2), "word": w.word.strip(),
                  "prob": round(w.probability, 2)}
                 for w in (seg.words or []) if w.word.strip()]
        out.append({"start": round(seg.start, 2), "end": round(seg.end, 2),
                    "text": seg.text.strip(), "words": words})
        print(f"    {fmt_time(seg.start)}  {seg.text.strip()[:70]}", flush=True)
    tj.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def write_transcript_txt(segments, d):
    lines = [f"[{fmt_time(s['start'])}] {s['text']}" for s in segments]
    (d / "transcript.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def text_between(segments, a, b):
    return " ".join(s["text"] for s in segments if s["end"] >= a and s["start"] <= b)


def step_spikes(wav, d, segments, win=0.5, threshold_db=8.0, min_gap=20.0, top=40):
    """Loud moments relative to the surrounding minute = reactions, screams, big plays."""
    import numpy as np
    print("[4/4] Finding loudness spikes")
    with wave.open(str(wav), "rb") as wf:
        rate = wf.getframerate()
        audio = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32)
    n = int(rate * win)
    frames = len(audio) // n
    if frames < 10:
        (d / "spikes.txt").write_text("(audio too short for spike detection)\n", encoding="utf-8")
        return []
    blocks = audio[: frames * n].reshape(frames, n)
    rms = np.sqrt(np.mean(blocks ** 2, axis=1)) + 1e-6
    db = 20 * np.log10(rms / 32768.0)
    half = int(60 / win)
    baseline = np.array([np.median(db[max(0, i - half): i + half + 1]) for i in range(frames)])
    score = db - baseline
    order = np.argsort(-score)
    picked = []
    for i in order:
        if score[i] < threshold_db or len(picked) >= top:
            break
        t = i * win
        if all(abs(t - p[0]) >= min_gap for p in picked):
            picked.append((t, float(score[i])))
    picked.sort()
    lines = ["# Loud moments vs the surrounding minute (bigger = louder reaction). "
             "Transcript shown from 10s before to 5s after."]
    for t, s in picked:
        ctx = text_between(segments, t - 10, t + 5)
        lines.append(f"[{fmt_time(t)}] +{s:.1f} dB | {ctx[:220]}")
    (d / "spikes.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"    {len(picked)} spikes")
    return picked


def cmd_prep(a, cfg):
    need("ffmpeg")
    d = job_dir(cfg, a.name)
    d.mkdir(parents=True, exist_ok=True)
    vod = step_fetch(a.source, d, a.section)
    wav = step_audio(vod, d)
    segments = step_transcribe(wav, d, cfg, a.model or cfg.get("whisper_model", "small"))
    write_transcript_txt(segments, d)
    step_spikes(wav, d, segments)
    (d / "meta.json").write_text(json.dumps({"source": a.source, "section": a.section, "vod": vod.name},
                                            indent=1), encoding="utf-8")
    print(f"\nDone. Next: read {d / 'spikes.txt'} and {d / 'transcript.txt'}, "
          f"write {d / 'clips.json'}, then run: python clip.py render {a.name}")


# ---------------------------------------------------------------- frame
def cmd_frame(a, cfg):
    need("ffmpeg")
    d = job_dir(cfg, a.name)
    vod = find_vod(d) or die(f"no vod in {d}; run prep first")
    t = parse_time(a.at)
    out = d / f"frame_{int(t)}.png"
    run(["ffmpeg", "-y", "-v", "error", "-ss", t, "-i", vod, "-frames:v", "1", out])
    w, h = probe_size(vod)
    print(f"\nSaved {out}  (source is {w}x{h}). Facecam box goes in config.json presets as [x, y, width, height] in these pixels.")


# ---------------------------------------------------------------- render
def ass_time(s):
    s = max(0.0, s)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs == 100:
        cs = 99
    return f"{int(h)}:{int(m):02d}:{int(sec):02d}.{cs:02d}"


def ass_escape(t):
    return t.replace("\\", "").replace("{", "(").replace("}", ")")


SWEARS = re.compile(r"\b(motherfuck\w*|fuck\w*|shit\w*|bitch\w*|asshole\w*|ass|pussy|pussies|dick\w*|"
                    r"cunt\w*|bastard\w*|damn\w*|goddamn\w*)\b", re.IGNORECASE)


def censor(text):
    """'FUCKING' -> 'F******': keeps the first letter so captions still read naturally."""
    return SWEARS.sub(lambda m: m.group(0)[0] + "*" * (len(m.group(0)) - 1), text)


def wrap(text, width=20):
    words, lines, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        lines.append(cur)
    return r"\N".join(lines)


ACCENT = r"\1c&H00E6FF&"  # the yellow used for the highlighted caption word


def highlight(text):
    """'[word]' -> accent-coloured word. Brackets, not asterisks, because censor() uses asterisks."""
    return re.sub(r"\[([^\]]+)\]", lambda m: "{" + ACCENT + "}" + m.group(1) + r"{\1c&HFFFFFF&}", text)


def build_ass(words, clip_start, dur, hook, opts, margins, labels=(), ranklist=False, headline=False,
              layout="blur"):
    font = opts.get("font", "Arial Black")
    # "big": large white text with a thick black outline, like the top Shorts; "box": the old small black-box hook
    big = opts.get("hook_style", "big") == "big"
    hook_style = ("Style: Hook,{font},92,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,9,0,8,60,60,{m},1"
                  if big else
                  "Style: Hook,{font},64,&H00FFFFFF,&H00FFFFFF,&H50000000,&H50000000,-1,0,0,0,100,100,0,0,3,16,0,8,80,80,{m},1"
                  ).format(font=font, m=margins['hook'])
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{font},80,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,7,3,2,60,60,{margins['caption']},1
{hook_style}
Style: Tag,{font},44,&H20FFFFFF,&H20FFFFFF,&H60000000,&H00000000,-1,0,0,0,100,100,0,0,1,4,0,2,60,60,110,1
Style: Label,{font},72,&H0000E6FF,&H0000E6FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,8,3,8,80,80,{margins['hook']},1
Style: Headline,{font},66,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,3,0,2,70,70,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ev = []
    clean = censor if opts.get("censor") else (lambda t: t)
    if opts.get("watermark"):  # e.g. a campaign's required on-screen text, shown the whole clip
        # headline layout: credit line sits just under the letterboxed video, like "@creator" on top clips
        pos = r"{\an8\pos(540,1270)}" if layout == "headline" else ""
        ev.append(f"Dialogue: 2,{ass_time(0)},{ass_time(dur)},Tag,,0,0,0,,{pos}{ass_escape(opts['watermark'])}")
    if hook:  # escape before wrapping, or ass_escape strips the \N line breaks
        text = highlight(wrap(ass_escape(clean(hook)), 26))
        if layout == "headline":  # headline on the black band above the video, for the whole clip
            ev.append(f"Dialogue: 1,{ass_time(0)},{ass_time(dur)},Headline,,0,0,0,,{{\\an2\\pos(540,610)}}{text}")
        else:
            end = dur if headline else min(opts.get("hook_seconds", 3.5), dur)
            # stack + whole-clip headline: sit it on the bottom edge of the facecam so it doesn't hide the face
            pos = r"{\an2\pos(540,636)}" if layout == "stack" and headline else ""
            if pos and big:  # the seam under the facecam is tight: a bit smaller, still outlined
                pos = r"{\an2\pos(540,636)\fs72}"
            width = (22 if pos else 16) if big else (30 if pos else 20)
            ev.append(f"Dialogue: 1,{ass_time(0)},{ass_time(end)},Hook,,0,0,0,,"
                      f"{pos}{highlight(wrap(ass_escape(clean(hook.upper())), width))}")
    for lb in labels:  # e.g. "#3" rank headers in a top-5 compilation; times are source times like the clip's
        a, b = parse_time(lb["start"]) - clip_start, parse_time(lb["end"]) - clip_start
        if b > 0 and a < dur:
            ev.append(f"Dialogue: 1,{ass_time(max(a, 0))},{ass_time(min(b, dur))},Label,,0,0,0,,"
                      f"{wrap(ass_escape(clean(lb['text'].upper())))}")
    if ranklist and labels:  # 1-5 down the left edge, current rank highlighted, so viewers know where they are
        ranks = [int(re.sub(r"\D", "", lb["text"]) or 0) for lb in labels]
        top = max(ranks)
        for lb, rank in zip(labels, ranks):
            a = max(parse_time(lb["start"]) - clip_start, 0)
            b = min(parse_time(lb["end"]) - clip_start, dur)
            if b <= 0 or a >= dur:
                continue
            a = 0 if lb is labels[0] else a  # the list is up from the first frame, even under the hook
            for k in range(1, top + 1):
                style = (r"\1c&H00E6FF&\1a&H00&\fs96" if k == rank
                         else r"\1c&HFFFFFF&\1a&H70&\fs72")
                y = 720 + (k - 1) * 130
                ev.append(f"Dialogue: 1,{ass_time(a)},{ass_time(b)},Label,,0,0,0,,"
                          f"{{\\an4\\pos(50,{y}){style}}}{k}.")
    # group words into short chunks; break on pauses
    per = max(1, int(opts.get("caption_words", 3)))
    chunks, cur = [], []
    for w in words:
        if cur and (len(cur) >= per or w["start"] - cur[-1]["end"] > 0.6):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    for ci, ch in enumerate(chunks):
        texts = [ass_escape(clean(re.sub(r"[.,]+$", "", w["word"]).upper())) for w in ch]
        next_start = chunks[ci + 1][0]["start"] if ci + 1 < len(chunks) else None
        for wi, w in enumerate(ch):
            a = w["start"]
            if wi + 1 < len(ch):
                b = ch[wi + 1]["start"]
            else:
                b = w["end"]
                if next_start is not None and next_start - b < 0.35:
                    b = next_start
            a, b = a - clip_start, b - clip_start
            if b <= 0 or a >= dur:
                continue
            parts = [(r"{\1c&H00E6FF&}" + t + r"{\1c&HFFFFFF&}") if k == wi else t for k, t in enumerate(texts)]
            ev.append(f"Dialogue: 0,{ass_time(max(a, 0))},{ass_time(min(b, dur))},Caption,,0,0,0,,{' '.join(parts)}")
    return head + "\n".join(ev) + "\n"


def video_filter(layout, src_w, src_h, facecam, ass_name, game_x=None, src="[0:v]"):
    if src != "[0:v]":  # a filter output can only be read once, so fan it out like an input
        fc = video_filter(layout, src_w, src_h, facecam, ass_name, game_x)
        n = fc.count("[0:v]")
        if n == 1:
            return fc.replace("[0:v]", src)
        for k in range(n):
            fc = fc.replace("[0:v]", f"[s{k}]", 1)
        return f"{src}split={n}" + "".join(f"[s{k}]" for k in range(n)) + ";" + fc
    if layout == "crop":
        fc = "[0:v]crop=ih*9/16:ih,scale=1080:1920,setsar=1[v0]"
    elif layout == "headline":
        # top-performing clip format: black canvas, whole frame letterboxed at 1080 wide, headline above it
        fc = ("[0:v]scale=1080:-2,setsar=1[fg];color=c=black:s=1080x1920:r=30[bg];"
              "[bg][fg]overlay=0:640:shortest=1,setsar=1[v0]")
    elif layout == "stack":
        if not facecam:
            die("layout 'stack' needs a facecam box [x,y,w,h] in the preset (use: clip.py frame NAME --at mm:ss)")
        x, y, w, h = [int(v) for v in facecam]
        if x + w > src_w or y + h > src_h:
            die(f"facecam box {facecam} is outside the {src_w}x{src_h} video")
        # game_x: left edge of the gameplay crop in source pixels (default: centred)
        gx = "" if game_x is None else f":{int(game_x)}:0"
        fc = (f"[0:v]crop={w}:{h}:{x}:{y},scale=1080:640:force_original_aspect_ratio=increase,"
              f"crop=1080:640,setsar=1[cam];"
              f"[0:v]crop=trunc(ih*1080/1280/2)*2:ih{gx},scale=1080:1280,setsar=1[game];"
              f"[cam][game]vstack=inputs=2[v0]")
    else:  # blur
        fc = ("[0:v]split=2[a][b];"
              "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=24:4[bg];"
              "[b]scale=1080:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v0]")
    # 'ass' hands libass the whole file; 'subtitles' goes through ffmpeg's demuxer, which dropped
    # the hook or watermark events on some clips
    return fc + f";[v0]ass={ass_name}[v]"


def keep_ranges(words, clip_start, dur, max_gap, pad=0.2):
    """Clip-relative spans to keep when cutting dead air: every pause between two words longer than
    max_gap is removed (leaving `pad` either side). Silence before the first and after the last word stays,
    because in gameplay that is often the play itself."""
    rel = sorted((w["start"] - clip_start, w["end"] - clip_start) for w in words)
    keep, cur = [], 0.0
    for (_, e1), (s2, _) in zip(rel, rel[1:]):
        if s2 - e1 > max_gap and e1 >= 0 and s2 <= dur:
            keep.append((cur, e1 + pad))
            cur = s2 - pad
    keep.append((cur, dur))
    return [(a, b) for a, b in keep if b - a > 0.05]


def remap(t, keep):
    """Clip-relative time -> time on the tightened timeline (times inside a cut snap to the next kept span)."""
    out = 0.0
    for a, b in keep:
        if t < a:
            return out
        if t <= b:
            return out + t - a
        out += b - a
    return out


def cmd_render(a, cfg):
    need("ffmpeg")
    d = job_dir(cfg, a.name)
    vod = find_vod(d) or die(f"no vod in {d}; run prep first")
    cj = d / "clips.json"
    if not cj.exists():
        die(f"{cj} not found - write it first (see SKILL.md for the format)")
    spec = json.loads(cj.read_text(encoding="utf-8"))
    clips = spec.get("clips", spec if isinstance(spec, list) else [])
    tj = d / "transcript.json"
    segments = json.loads(tj.read_text(encoding="utf-8")) if tj.exists() else []
    all_words = [w for s in segments for w in s.get("words", [])]

    opts = dict(cfg["default"])
    preset = a.preset or spec.get("preset")
    if preset:
        if preset not in cfg["presets"]:
            die(f"preset '{preset}' not in config.json")
        opts.update(cfg["presets"][preset])
    layout = a.layout or spec.get("layout") or opts.get("layout", "blur")
    if layout not in LAYOUT_MARGINS:
        die(f"unknown layout '{layout}' (use {', '.join(LAYOUT_MARGINS)})")
    src_w, src_h = probe_size(vod)
    if layout == "headline" and src_h > src_w:
        die("layout 'headline' letterboxes a landscape video; this one is vertical - "
            "use layout 'crop' with \"headline\": true instead")
    only = set(a.only.split(",")) if a.only else None

    out_dir = d / "out"
    out_dir.mkdir(exist_ok=True)
    index, rendered = [], 0
    for i, c in enumerate(clips, 1):
        cid = str(c.get("id", f"{i:02d}"))
        start, end = parse_time(c["start"]), parse_time(c["end"])
        dur = end - start
        if dur <= 0:
            print(f"  ! clip {cid}: end is before start - skipped")
            continue
        # index lists every clip, even ones --only skips re-rendering
        index.append(f"clip_{cid}.mp4 | {fmt_time(start)}-{fmt_time(end)} | hook: {c.get('hook', '')} "
                     f"| title idea: {c.get('title', '')} | note: {c.get('note', '')}")
        if only and cid not in only:
            continue
        if dur < 10 or dur > 90:
            print(f"  ! clip {cid}: {dur:.0f}s is outside 10-90s - rendering anyway, check campaign length rules")
        words = [w for w in all_words if w["end"] > start and w["start"] < end]
        spoken = words  # everything said, so bleeping still works on words that get no caption
        # captions: false = hook/quote only. Mumbled crowd or crosstalk captions read as noise and push swipes
        if not c.get("captions", opts.get("captions", True)):
            words = []
        min_prob = float(c.get("min_word_prob", opts.get("min_word_prob", 0)))
        if min_prob:  # only transcripts made after prob was saved carry it; older words are kept
            dropped = sum(1 for w in words if w.get("prob", 1) < min_prob)
            words = [w for w in words if w.get("prob", 1) >= min_prob]
            if dropped:
                print(f"  dropped {dropped} low-confidence caption word(s)")
        # tighten: cut pauses longer than N seconds (true = 0.8 s). Best for talking; risky for gameplay.
        tight = c.get("tighten", opts.get("tighten"))
        keep = keep_ranges(words, start, dur, 0.8 if tight is True else float(tight)) if tight else [(0, dur)]
        out_dur = sum(b - a for a, b in keep)
        # everything below works on the (possibly tightened) timeline, clip-relative
        rw = [dict(w, start=remap(w["start"] - start, keep), end=remap(w["end"] - start, keep)) for w in words]
        labels = [dict(lb, start=remap(parse_time(lb["start"]) - start, keep),
                       end=remap(parse_time(lb["end"]) - start, keep)) for lb in c.get("labels", ())]
        headline = c.get("headline", opts.get("headline", False))
        ass_name = f"clip_{cid}.ass"
        (d / ass_name).write_text(
            build_ass(rw, 0, out_dur, c.get("hook", ""), opts, LAYOUT_MARGINS[layout], labels,
                      c.get("ranklist", False), headline, layout),
            encoding="utf-8")
        out = out_dir / f"clip_{cid}.mp4"
        cut = f", {dur - out_dur:.1f}s of dead air cut" if len(keep) > 1 else ""
        print(f"\n[clip {cid}] {fmt_time(start)} -> {fmt_time(end)} ({out_dur:.0f}s{cut}) layout={layout}")
        vsrc, asrc, pre = "[0:v]", "[0:a]", ""
        if len(keep) > 1:  # trim each kept span and join them back up
            pre = "".join(f"[0:v]trim={a:.3f}:{b:.3f},setpts=PTS-STARTPTS[kv{k}];"
                          f"[0:a]atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS[ka{k}];" for k, (a, b) in enumerate(keep))
            pre += ("".join(f"[kv{k}][ka{k}]" for k in range(len(keep)))
                    + f"concat=n={len(keep)}:v=1:a=1[vc][ac];")
            vsrc, asrc = "[vc]", "[ac]"
        fc = pre + video_filter(layout, src_w, src_h, opts.get("facecam"), ass_name, opts.get("game_x"), vsrc)
        grade = c.get("grade", opts.get("grade"))
        if grade:  # lift dark, flat phone/stream footage so the first frame reads on a phone
            g = grade if isinstance(grade, str) else "eq=brightness=0.04:contrast=1.12:saturation=1.2:gamma=1.08,unsharp=5:5:0.5"
            fc = fc.replace(f";[v0]ass={ass_name}", f";[v0]{g},ass={ass_name}")
        banner_in = []
        if opts.get("banner"):  # a campaign's required logo image, e.g. a Twitch banner, shown the whole clip
            bn = opts["banner"]
            img = Path(bn["image"]).expanduser()
            img.exists() or die(f"banner image {img} not found")
            # an animated GIF (e.g. a brand's moving logo) loops for the whole clip; a still image is held
            loop = ["-stream_loop", "-1"] if img.suffix.lower() == ".gif" else ["-loop", "1"]
            banner_in = [*loop, "-i", img.resolve()]
            crop = f"crop={bn['crop']}," if bn.get("crop") else ""  # cut a big transparent canvas down to the logo
            x = bn.get("x", "(W-w)/2")
            fc = (fc[:-len("[v]")] + f"[vs];[1:v]{crop}scale={int(bn.get('width', 340))}:-2[bn];"
                  f"[vs][bn]overlay={x}:{int(bn.get('y', 1120))}:shortest=1[v]")
        audio_map = "[ac]" if len(keep) > 1 else "0:a:0?"
        said = [dict(w, start=remap(w["start"] - start, keep), end=remap(w["end"] - start, keep)) for w in spoken]
        bleeps = [(max(0.0, w["start"] - 0.05), min(out_dur, w["end"] + 0.05))
                  for w in said if opts.get("censor") and SWEARS.search(w["word"])]
        if bleeps:  # mute each swear and lay a 1 kHz tone over it
            on = "min(1," + "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in bleeps) + ")"
            fc += (f";{asrc}volume='1-{on}':eval=frame[am];"
                   f"sine=frequency=1000:sample_rate=48000:duration={out_dur:.2f},volume='0.25*{on}':eval=frame[bp];"
                   f"[am][bp]amix=inputs=2:normalize=0:duration=first[a]")
            audio_map = "[a]"
            print(f"  bleeping {len(bleeps)} word(s)")
        run(["ffmpeg", "-y", "-v", "error", "-stats", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", vod.resolve(),
             *banner_in, "-filter_complex", fc,
             "-map", "[v]", "-map", audio_map, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out.resolve()],
            cwd=d)
        if c.get("cold_open"):  # open on the payoff, then a white flash back to the start of the story
            ca, cb = (remap(parse_time(t) - start, keep) for t in c["cold_open"])
            if not 0 <= ca < cb <= out_dur:
                die(f"clip {cid}: cold_open must sit inside the clip's start/end")
            body = out.with_name(out.stem + "_body.mp4")
            out.replace(body)
            run(["ffmpeg", "-y", "-v", "error", "-i", body.resolve(), "-filter_complex",
                 f"[0:v]trim={ca:.3f}:{cb:.3f},setpts=PTS-STARTPTS[tv];[0:a]atrim={ca:.3f}:{cb:.3f},"
                 f"asetpts=PTS-STARTPTS[ta];[0:v]setpts=PTS-STARTPTS,fade=t=in:st=0:d=0.18:color=white[mv];"
                 f"[0:a]asetpts=PTS-STARTPTS[ma];[tv][ta][mv][ma]concat=n=2:v=1:a=1[v][a]",
                 "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                 "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out.resolve()])
            body.unlink()
            print(f"  cold open: {cb - ca:.1f}s of the payoff first")
        rendered += 1
    (out_dir / "index.txt").write_text("\n".join(index) + "\n", encoding="utf-8")
    print(f"\nRendered {rendered} clip(s) -> {out_dir}")


# ---------------------------------------------------------------- main
def main():
    p = argparse.ArgumentParser(description="Stream VOD -> vertical clips")
    sub = p.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("prep", help="download/copy, transcribe, find loud moments")
    pp.add_argument("source", help="VOD URL (Twitch/Kick/YouTube) or local video file")
    pp.add_argument("--name", required=True, help="short job name, e.g. mystream-0929")
    pp.add_argument("--section", help="only this part, e.g. 1:00:00-2:30:00")
    pp.add_argument("--model", help="whisper model: tiny, base, small, medium")
    pf = sub.add_parser("frame", help="save a still so you can find the facecam box")
    pf.add_argument("name")
    pf.add_argument("--at", default="60")
    pr = sub.add_parser("render", help="render clips.json into finished mp4s")
    pr.add_argument("name")
    pr.add_argument("--preset")
    pr.add_argument("--layout", choices=list(LAYOUT_MARGINS))
    pr.add_argument("--only", help="comma-separated clip ids, e.g. 01,03")
    a = p.parse_args()
    cfg = load_config()
    {"prep": cmd_prep, "frame": cmd_frame, "render": cmd_render}[a.cmd](a, cfg)


if __name__ == "__main__":
    main()
