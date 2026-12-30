---
name: vod-to-clips
description: Turns stream VODs or long videos (a URL or a local file) into finished vertical clips with captions and a hook. Use when the user wants to clip a stream, make Shorts from a long video, or find its best moments.
---

# VOD to clips

Everything runs through `scripts/clip.py`. Paths here are relative to this folder. Each job lives in `<workdir>/<name>/`; `workdir` is set in `config.json`.

Only clip footage the user owns or has permission to use. If you can't tell, ask.

## 1. Prep

```
python scripts/clip.py prep "<url or file>" --name <name> [--section 1:00:00-2:00:00]
```

It is resumable: run it again after a crash. On a CPU, do long streams an hour or two at a time.

## 2. Pick the moments

Read `spikes.txt` first, then the matching parts of `transcript.txt`.

- Each clip is one complete story: setup, tension, payoff.
- Start 2-5 seconds before the spike. End 1-2 seconds after the reaction settles.
- Aim for 10-20 seconds, and go longer only when the payoff needs it.
- Keep the hook to 7 words. It must be true, and raise a question that the clip answers. No emoji, because the caption font can't draw them.
- Don't overlap clips. A few strong ones beat many weak ones.
- The transcript can't see the screen. If you are guessing what happened, say so in `note`.

Write `<workdir>/<name>/clips.json`:

```json
{
  "preset": "example-streamer",
  "clips": [
    {"id": "01", "start": "1:02:03.5", "end": "1:02:20", "hook": "He had [one shot] left",
     "title": "1v3 clutch with one bullet", "note": "check it's the clutch, not a death"}
  ]
}
```

`preset` is optional. The README lists the layouts and the options for each clip. Use `tighten` only on talking clips, because in gameplay the quiet part is often the play.

## 3. Render and check

```
python scripts/clip.py render <name> [--preset <preset>] [--layout blur|stack|crop|headline] [--only 01,03]
```

Grab a frame near the start, middle and end of each clip and look at them. Then show the user `out/index.txt`, and ask them to watch every clip before posting.
