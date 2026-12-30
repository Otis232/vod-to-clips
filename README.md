# vod-to-clips

Turn a long stream or video into captioned vertical clips for Shorts, Reels and TikTok. It runs on your own computer, with no account and no subscription.

1. **`prep`** downloads the video (or copies a local file), transcribes it, and lists the moments where the audio jumps well above the surrounding minute.
2. **You pick the moments** and write them in a small `clips.json`. You can do this by hand, or let an AI assistant do it: [SKILL.md](SKILL.md) is a ready-made guide for Claude Code.
3. **`render`** cuts each clip, reframes it to 1080x1920, and burns in the hook and word-by-word captions.

## Install

You need Python 3.10+ and [ffmpeg](https://ffmpeg.org/) on your PATH.

```
pip install -r requirements.txt
```

On Windows, `winget install Gyan.FFmpeg` installs ffmpeg. The first `prep` also downloads a Whisper speech model.

It has only been used on Windows so far. Captions use the Arial Black font; if you don't have it, set another `font` in `config.json`.

## Quick start

```
python scripts/clip.py prep "my-stream.mp4" --name mystream
```

This makes `~/clips/mystream/` with `transcript.txt` and `spikes.txt` (the loud moments). Read those, then write `~/clips/mystream/clips.json`:

```json
{
  "clips": [
    {"id": "01", "start": "1:02:03.5", "end": "1:02:20", "hook": "He had [one shot] left"}
  ]
}
```

```
python scripts/clip.py render mystream
```

Finished clips land in `~/clips/mystream/out/`.

For a long video, prepare part of it with `--section 1:00:00-2:00:00`. `prep` also accepts a video URL.

## Layouts

Set with `--layout`, in `clips.json`, or in a preset.

| Layout | What it does |
|---|---|
| `blur` (default) | Whole frame in the middle, blurred copy behind |
| `stack` | Facecam on top, gameplay below. Needs a facecam box |
| `crop` | Straight 9:16 centre crop |
| `headline` | Whole landscape frame on black, with the hook above it |

To find a facecam box, run `python scripts/clip.py frame mystream --at 12:34`, measure the facecam in the saved picture, and add `[x, y, width, height]` to a preset in `config.json`.

## Options for each clip

| Field | Effect |
|---|---|
| `hook` | Text at the top. Words in `[brackets]` are coloured |
| `headline: true` | Keeps the hook up for the whole clip |
| `tighten: 0.8` | Cuts pauses between words longer than 0.8 seconds |
| `cold_open: ["58:05", "58:06.8"]` | Plays that moment first, then flashes back to the start |
| `captions: false` | Turns word captions off |
| `labels`, `ranklist` | Rank labels and a side list for top-5 videos |
| `grade` | `false` for untouched colour, or your own ffmpeg filter |

Swear words are starred in captions and bleeped by default. Set `"censor": false` in `config.json` to turn that off.

## Please note

Only clip footage you own or have permission to use, and follow the rules of the site it comes from.

Whisper gets names and slang wrong, so watch each clip before you post it.

## Contributing

Issues and pull requests are welcome. Testing on macOS and Linux would help most.

## Licence

[MIT](LICENSE)
