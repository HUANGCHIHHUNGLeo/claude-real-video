# claude-real-video

**CRV: the video intelligence engine for AI agents**

Let your AI agent watch a video: see the frames, read what was said, rewind to any moment, hear the audio. Free, open source, and it runs on your machine.

[![PyPI](https://img.shields.io/pypi/v/claude-real-video)](https://pypi.org/project/claude-real-video/) [![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](https://pypi.org/project/claude-real-video/) [![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE) [![HN front page](https://img.shields.io/badge/Hacker%20News-front%20page-orange)](https://news.ycombinator.com/item?id=48766005)

## Get started

```bash
pip install "claude-real-video[whisper]"
npx skills add HUANGCHIHHUNGLeo/claude-real-video   # adds the skill to Claude Code, Cursor, Codex, Copilot, Gemini CLI & 50+ agent hosts
```

Then paste a video link into your agent and ask about it. No API key, no account. (Just want the command line? `crv "<url>"` works with only the pip install.) crv is the short name for claude-real-video.

Windows: if `crv` isn't found after installing, run `python -m claude_real_video` instead (same options).

Claude Code plugin marketplace (enable auto-update in /plugin → Marketplaces if you want it):

```
/plugin marketplace add HUANGCHIHHUNGLeo/claude-real-video
/plugin install claude-real-video@claude-real-video
```

## What your agent gets, free

| Your agent can... | How |
|---|---|
| See the video | Scene-aware keyframes, near-duplicates dropped, every frame timestamped |
| Know what was said | A timestamped transcript from Whisper, run locally |
| Rewind to check a detail | `read_video` pulls fresh frames from any stretch of the original and can crop in |
| Hear it | `listen_audio` hands back the original audio for that stretch |
| Run it for nothing | MIT licensed. crv itself needs no API key and no account |

The video is processed on your machine. Your agent's model may still cost money, and an MCP client may send the returned frames, audio and text to its model provider. Hearing audio directly needs a client and model that accept it.

![demo](https://raw.githubusercontent.com/HUANGCHIHHUNGLeo/claude-real-video/master/docs/demo.gif)

> Same 58-second clip: fixed 1 fps sampling = **58 frames**. crv keeps the **26 that actually differ** — and `--grid` packs them into **3 contact sheets**. Fewer tokens, nothing missed.

[![Can Claude watch a video? Same question to ChatGPT, Gemini and Claude](https://img.youtube.com/vi/QRuh1oByT3M/hqdefault.jpg)](https://youtu.be/QRuh1oByT3M)

**▶ [100-second demo](https://youtu.be/QRuh1oByT3M):** ChatGPT and Gemini can watch video, Claude can't. Here's what Claude answers once crv turns the video into frames plus a timestamped transcript.

[![LLM Real Video — Give Your LLM Eyes (60-second film)](https://img.youtube.com/vi/sw6_8E-57w4/maxresdefault.jpg)](https://youtu.be/sw6_8E-57w4)

**▶ [The 60-second pixel film — sound on](https://youtu.be/sw6_8E-57w4)** ([mp4 on GitHub](https://github.com/HUANGCHIHHUNGLeo/claude-real-video/releases/download/v0.7.16/crv-999-film-60s.mp4)) · an AI agent searches "how can an LLM truly understand video?", finds a key, and unlocks vision.

[![crv 60s demo](https://raw.githubusercontent.com/HUANGCHIHHUNGLeo/claude-real-video/master/docs/crv-demo-poster.jpg)](https://github.com/HUANGCHIHHUNGLeo/claude-real-video/releases/download/v0.7.15/crv-demo-60s.mp4)

60-second real demo — real install, real run, real viewer.

> ▶ **New: the 40-second film** — [*my AI agent learned to watch videos (and stopped working)*](https://youtu.be/xFqPtcju_xo)

## What it does

CRV gives an agent a first look at a video, then lets it rewind to verify a
detail. It extracts scene-aware keyframes, removes near-duplicates and aligns
them with a timestamped transcript. The agent can then request fresh frames
from the original video, hear a few seconds of the soundtrack, or do both.
Processing runs locally. An MCP client may send the returned images, audio
and text to its model provider.

```bash
crv "https://www.youtube.com/watch?v=..."
# → crv-out/frames/*.jpg  +  frames.json (per-frame timestamps)  +  transcript.txt/.json  +  MANIFEST.txt
```

Drop the frames and `MANIFEST.txt` into your model, or connect the
[MCP server](#mcp-server-claude-desktop--cursor--any-mcp-client) for follow-up reads.

**Revisit a moment.** To check a brief change on screen at 1:12 and hear
what was said, read the next three seconds at four frames per second.

```bash
crv read demo.mp4 --from 1:12 --to 1:15 --fps 4 --audio -o detail
crv listen demo.mp4 --from 1:12 --to 1:15 -o sound
```

`read` writes JPEGs in `frames/`, their source times in `frames.json` and,
with `--audio`, an `audio.wav`. Use `--crop X Y WIDTH HEIGHT` to focus on a
region before resizing with `--width`. `listen` writes only `audio.wav` and
its source range in `audio.json`. Choose an empty output folder (defaults
are `crv-read` and `crv-listen`). Both commands accept a local file or a
previously watched URL whose download is still cached.

**No terminal needed** — run `crv-web` and a local page opens (Traditional Chinese / Simplified Chinese / English): paste a YouTube or Reels link or a file path, click Analyze, open the result viewer. Video analysis and output generation run on your machine — the source video never gets uploaded. (If you then paste the extracted frames or transcript into a cloud LLM, that data goes to that provider.)

Want to eyeball what the model will see first? Add `--viewer` — it writes a local `viewer.html` (video + keyframe grid + transcript) you can double-click open. No network, no extra installs.

**Only part of a video matters** (a 10-minute screen share inside a 90-minute call): `--from 28:00 --to 43:00`. ffmpeg seeks instead of decoding the whole file, Whisper only hears the window, and the frame budget is spent inside it — but every timestamp crv reports is still a source timecode you can quote to a colleague.

**The meaning is small text** (a terminal, a spreadsheet, an IDE): `--frame-width 1600`. Frame *selection* is the hard part and crv already does it; at 640px on a 1920-wide screen recording the right moment gets found and then the detail that made it worth finding is thrown away.

**Slow-changing content** (animation tutorials, gradual morphs, slow pans): add `--adaptive` — frames are picked against their rolling neighbourhood instead of a fixed threshold, so a 2-3s squash-and-stretch that never spikes any single frame still gets captured.

**Text-heavy content** (lecture slides, screen recordings, talking-head explainers): add `--text-anchors` — extra frames are forced at subtitle-cue timestamps, so each spoken segment gets a matching visual even when the scene barely changes. Needs a sidecar `.srt`/`.vtt` or an embedded subtitle track — captions burned into the pixels can't be detected. At most one forced frame per second; scene detection is untouched.

**Multi-speaker content** (interviews, podcasts, meetings): add `--speakers` — every transcript line gets a speaker label (`[SPEAKER_00]`, `[SPEAKER_01]`, …) so the model can follow who said what. Runs a local diarization model (45 MB, downloads once, no account or token needed). Install with `pip install "claude-real-video[speakers]"`.

Not doing LLM work? It also works as a **general-purpose video keyframe extractor** —
scene-change detection + dedup, no ML models to download.

**Using Claude Code — or any coding agent?** One command installs the skill
(works with Claude Code, Cursor, Codex, Copilot, Gemini CLI and other
[agentskills.io](https://agentskills.io)-compatible hosts):

```bash
pip install "claude-real-video[whisper]"
npx skills add HUANGCHIHHUNGLeo/claude-real-video
```

Then just paste a video link into your agent and ask about it.

<details>
<summary>Manual install (clone + copy)</summary>

```bash
git clone https://github.com/HUANGCHIHHUNGLeo/claude-real-video.git
mkdir -p ~/.claude/skills && cp -r claude-real-video/skills/claude-real-video ~/.claude/skills/
```

</details>

**Tell it *why* you're watching, and keep what it finds:**

```bash
crv "https://youtu.be/..." --why "find the pricing strategy" --kb ~/notes
```

`--why` makes the analysis focus on what you care about instead of a generic summary;
`--kb` saves the result as a dated note in your own notes folder, so it doesn't die in `crv-out`.

**New in 0.10.x** — analyse only the part that matters:

```bash
crv long-meeting.mp4 --from 28:00 --to 43:00
```

`--from` / `--to` cut a window out of a long video: ffmpeg seeks instead of decoding
the whole file, the transcript and frame budget follow the window, and every reported
timestamp is still a source timecode you can quote back to the original.

## 中文說明

讓 Claude（或其他 AI）真的看懂一支影片：把影片依畫面變化拆成關鍵畫面、去掉重複，再加上逐字稿，交給 AI 讀。可以直接貼 YouTube、Instagram Reel、TikTok 連結或本機影片檔，全部在你的電腦上處理，影片不會上傳。

安裝：`pip install "claude-real-video[whisper]"`，需要先裝好 ffmpeg。完整中文介紹：https://leoaido.com/crv-pro/zh/

---

## Measured numbers

Real run on a 3-minute 640x360 video (benchmark/jfk-rice.mp4), Mac mini M4, local CPU, frames + dedup only (`--no-transcribe`). Image tokens estimated with Anthropic's `(width x height) / 750` — 307 tokens/frame at 640x360.

| Mode | Frames kept | Wall time | Est. image tokens |
|------|------------|-----------|-------------------|
| default (scene-change + 1s floor) | 170 (from 180 extracted) | 23.5 s | ~52k |
| `--max-frames 80` | 80 | 23.4 s | ~25k |
| `--adaptive` (catches slow morphs) | 270 | 36.8 s | ~83k |

**Dedup v0.7.16 — small-subject fast action no longer disappears.** A percentage comparator is structurally blind to a subject that covers <1% of the frame (it can never change 8% of the pixels). Found in a user's 2,181-video batch run; fixed with a third "action channel". Synthetic repro — static 1280x720 shot, a 40x90 px subject (0.4% of frame) moves fast only in the last 10 of 65 frames:

| | Frames kept | Action frames survived |
|---|---|---|
| v0.7.15 | 2 | 1 / 10 |
| v0.7.16 | 11 | **10 / 10** — full trajectory |

## Why not just sample frames?

Most "let an LLM watch a video" scripts (and Gemini's static mode) grab frames
at a **fixed interval** — e.g. one per second. That over-samples a static
screencast and under-samples a fast-cut reel. `claude-real-video` is smarter:

| | fixed-interval sampling | **claude-real-video** |
|---|---|---|
| Frame selection | every N seconds | **scene-change detection** + density floor |
| Repeated shots (A-B-A cuts) | sent again every time | **sliding-window dedup** sends each shot once |
| Static slide (10 min) | ~600 near-identical frames | **collapses to 1** (dedup) |
| Fast-cut reel | misses frames between samples | catches each visual change |
| Audio | often ignored | Whisper transcript w/ language detect |
| Where the processing happens | often in someone's cloud | **on your machine** (you choose what to share with an LLM afterwards) |
| Input | usually local file only | **URL (yt-dlp) or local file** |

You feed the model *fewer, more meaningful* frames — cheaper context, better
understanding.

---

## Install

```bash
pip install "claude-real-video[whisper]"   # recommended: frames + dedup + audio transcription
pip install claude-real-video              # core only (frames + dedup)
```

pip extras never install themselves — without `[whisper]` there is **no speech-to-text**
(videos that ship their own subtitles still get a transcript).

### System requirement: ffmpeg

`ffmpeg` / `ffprobe` are used for frame extraction and audio, and aren't
pip-installable. Install them once:

| OS | command |
|---|---|
| **macOS** | `brew install ffmpeg` |
| **Linux** | `sudo apt install ffmpeg` (or your distro's package manager) |
| **Windows** | `winget install Gyan.FFmpeg` — or `choco install ffmpeg` — or [download a build](https://www.gyan.dev/ffmpeg/builds/) and add its `bin\` folder to your `PATH` |

Verify it's on your `PATH`:

```bash
ffmpeg -version
```

Transcription uses the `whisper` CLI (installed by the `[whisper]` extra, or
`pip install openai-whisper`). Whisper also relies on ffmpeg.

**Faster + hallucination-proof transcripts (recommended):** install the `[fast]`
extra and crv automatically switches to
[faster-whisper](https://github.com/SYSTRAN/faster-whisper) — same models, same
output files, several times faster, and gated by Silero VAD (voice-activity
detection): music-only or silent audio yields an honest "no speech" note instead
of whisper's classic invented caption. No new flags to learn:

```bash
pip install 'claude-real-video[fast]'
```

If both are installed, faster-whisper wins; if it ever fails, crv falls back
to the `whisper` CLI on its own.

**Apple Silicon (M1–M4): GPU transcription.** Install the `[mlx]` extra and crv
runs Whisper on the Mac's GPU through
[mlx-whisper](https://github.com/ml-explore/mlx-examples/tree/main/whisper) —
a 21-minute talk that takes ~6 minutes on faster-whisper finishes in about a
minute on an M4, with the same transcript. The Silero VAD gate still runs
first, so music or silence never turns into invented captions; if the gate or
mlx cannot run, crv drops back to faster-whisper, then the CLI. Contributed by
[@blazejp83](https://github.com/blazejp83) (#28).

```bash
pip install 'claude-real-video[mlx]'
```

Works on **macOS, Windows, and Linux** — Python 3.10+.

---

## Usage

```bash
# A YouTube / Instagram / TikTok / ... link
crv "https://www.instagram.com/reel/XXXX/"

# A local file, English transcript, output to ./out
crv lecture.mp4 -o out --lang en

# Frames only, no transcription
crv clip.mp4 --no-transcribe

# A login-gated video (your own / authorised use): pass a Netscape cookie file
crv "https://..." --cookies cookies.txt
```

`python -m claude_real_video ...` works as an alias for `crv` too.

### Options

| flag | default | meaning |
|---|---|---|
| `-o, --out` | `crv-out` | output directory |
| `--overwrite` | off | replace a previous analysis living in the output directory (without this, a non-empty output dir is refused to avoid mixing videos) |
| `--scene` | `0.30` | scene-change sensitivity (lower = more frames) |
| `--fps-floor` | `1.0` | at least one frame every N seconds |
| `--from` / `--to` | whole file | analyse only part of a video (`90`, `1:30`, `0:01:30.5`). Reported timestamps stay **source** timecodes — a window shifts the analysis, not the clock — and the frame budget plus the transcript follow the window instead of the whole file |
| `--frame-width` | `640` | width of extracted frames, aspect kept. Raise it when the meaning *is* small text (terminals, spreadsheets, dense dashboards); larger frames multiply output size and model cost |
| `--max-frames` | auto: `clamp(150, window×1.5, 600)` | hard cap on total frames (explicit value always wins) |
| `--adaptive` | off | adaptive scene detection: catches slow morphs (2-3s squash/stretch, gradual pans) a fixed threshold misses, by comparing each frame against its rolling neighbourhood |
| `--text-anchors` | off | force extra frames at subtitle-cue timestamps (sidecar `.srt`/`.vtt` or embedded track) — for videos where meaning changes faster than pixels; at most one forced frame per second |
| `--speakers` | off | label every transcript line with the speaker (`[SPEAKER_00]` …) via local diarization — needs `pip install "claude-real-video[speakers]"`, 45 MB model downloads once |
| `--lang` | `auto` | Whisper language (`en`, `zh`, `auto`, ...) |
| `--prompt TEXT` | — | Vocabulary hint for Whisper: names, jargon and spellings the speech is likely to contain (`--prompt "kubectl, etcd, Grafana"`). Biases spelling, not an instruction. Whole clip on faster-whisper / openai-whisper ≥ 20250625, first 30 s on other backends; ignored when the video's own subtitles are used |
| `--prompt-file FILE` | — | Same, read from a UTF-8 file (e.g. a project glossary, one term per line) |
| `--whisper-model` | `base` | Whisper model for transcription (`tiny`/`base`/`small`/`medium`/`large`/`turbo` — base is fast; **want sharper transcripts? `--whisper-model turbo` is one flag away**: a pruned large-v3 — much faster than `large` with a minor quality trade-off, one-time 1.6GB download, ~6GB memory) |
| `--dedup-threshold` | `8` | % of pixels that must change for a frame to count as new; higher = fewer frames (the settled-local detector's gate scales with it too) |
| `--dedup-window` | `4` | compare against the last N kept frames — a shot the model already saw doesn't come back after a cutaway (`1` = consecutive-only) |
| `--report` | off | keep dropped frames in `./dropped` + write `report.html` visualising every keep/drop decision |
| `--no-transcribe` | off | skip audio |
| `--keep-audio` | off | save `audio.m4a` for the selected window, or the full soundtrack if no window is set |
| `--viewer` | off | also write `viewer.html` — browse the video, keyframes and transcript in one local page (double-click to open) |
| `--grid` | off | also tile the kept frames into 3x3 contact sheets (`./grids`) — consecutive frames side by side help the model follow motion and progression |
| `--why` | – | why you're watching, e.g. `--why "find the pricing strategy"` — written into `MANIFEST.txt` so the model analyses with that lens instead of a generic summary |
| `--kb` | – | also save the analysis as a dated markdown note into this folder (your Obsidian vault, notes dir, ...) — so it joins your knowledge base instead of dying in `crv-out` |
| `--cookies` | – | Netscape cookie file for login-gated sources |
| `--cookies-from-browser` | – | read login cookies straight from your own browser — `chrome`, `safari`, `firefox` or `edge` (your own account only) |

---

### What `--grid` output looks like

One contact sheet = nine consecutive keyframes, in order, filenames on each cell — the model reads a sequence, not scattered stills:

![contact sheet example](https://raw.githubusercontent.com/HUANGCHIHHUNGLeo/claude-real-video/master/docs/grid_example.jpg)


## Memory — ask across everything you've watched

Every analysis is indexed locally (transcript lines + on-screen text, with timestamps),
so a question can span your whole library instead of one output folder:

```bash
crv-ask "pricing strategy"   # → which video, which second, the exact line
crv-ask 定價                  # CJK works — trigram FTS with a substring fallback
crv-ask --list               # everything you've watched, newest first
crv-ask --stats              # where the index lives, how big it is
crv-ask --prune 200          # keep the newest 200 videos, reclaim the space
```

Re-running the same source with the same options doesn't re-process — crv says
"already watched" and points at the existing analysis (0.04s vs several seconds
measured). Different options, or `--overwrite`, re-analyse as usual.

Everything stays local: one SQLite file at `~/.crv/memory.db` (override with
`CRV_MEMORY_DB`), user-only permissions, no embeddings, no network. The first time
anything is indexed, crv prints one line saying so. Don't want it at all?
`CRV_NO_MEMORY=1`.

## MCP server (Claude Desktop / Cursor / any MCP client)

Connect an MCP client to watch a video, search previous analyses and
replay a specific moment. The server runs on your machine.

```bash
pip install 'claude-real-video[mcp]'
```

Claude Code:

```bash
claude mcp add crv -- crv-mcp
```

Claude Desktop — add to `claude_desktop_config.json`:

```json
{ "mcpServers": { "crv": { "command": "crv-mcp" } } }
```

### MCP tools

| Tool | What it returns |
| --- | --- |
| `watch_video(source, max_frames, language, transcribe, prompt=None)` | Timestamped transcript and the first batch of deduplicated keyframes. Downloads URLs and caches the original. |
| `get_frames(source, start_index, count)` | Another page of already selected keyframes. |
| `read_video(source, start, end, fps=2, max_frames=12, width=640, crop=None, audio=False)` | Fresh images from the original, each preceded by its source timestamp. Set `audio=True` to hear that same range. |
| `listen_audio(source, start, end)` | The source range and a WAV clip, without images. |
| `get_transcript(source, max_chars)` | Saved transcription status and available text, without frames. |
| `search_memory(query, limit, kind)` | Matching lines and timestamps across watched videos. |
| `list_watched()` | Recently watched videos and their analysis locations. |

Use `watch_video("demo.mp4", prompt="kubectl, etcd, Grafana")` to help
Whisper spell names and jargon. Pass the vocabulary as text, just like
`--prompt`. The hint covers the whole clip on faster-whisper and
openai-whisper ≥ 20250625 and the first 30 seconds on other backends.
CRV ignores it when using existing subtitles. Adding, changing or removing
the hint refreshes the cached analysis for that source.

`watch_video` and `get_transcript` report the same status as the CLI and
`MANIFEST.txt`. Look for `ok` with the source (`whisper` or `platform subtitles`),
`no speech detected`, `skipped by user` (`transcribe=False` or `--no-transcribe`),
or `failed` with a short reason. You can still inspect the frames after a
transcription failure.

For example, `read_video("demo.mp4", 72, 75, fps=4, audio=True)` checks the
same moment as the CLI example. Use source seconds, including the start and
excluding the end. Read up to **30 seconds** at a time, at more than 0 and
up to **30 fps**, with **1–24 frames**. When capped, samples span the range.
Sparse sources may yield fewer frames. Set `crop=[x, y, width, height]` in
source pixels. The requested width is 16–1280 pixels, with aspect ratio
preserved and height capped at 1280. The same limits apply to the CLI.

Both tools use local files directly or reuse a cached download. For a URL,
pass the exact string used with `watch_video`. If the download is gone, call
`watch_video` again. The default MCP cache is `~/.cache/crv-mcp`
(`CRV_MCP_CACHE` overrides it). Audio travels as mono 24 kHz WAV via
`AudioContent`. Older SDKs without that type return a local WAV path.
The client and model must support audio to listen inline.

mcp-name: io.github.HUANGCHIHHUNGLeo/claude-real-video

Verified end-to-end on Claude Code (the model described a test video's frames
correctly through the tool). Claude Desktop and Cursor speak the same MCP
stdio protocol — config above; open an issue if anything misbehaves.

### Private addresses

By default `watch_video` does not download from hosts with a loopback or private network
address. It looks up the host of an http or https URL and refuses the URL if one of its
addresses is private. The http and https requests that follow during the download, such
as redirects, embedded players and playlist segments, go through the same check.

To watch videos from your own network, turn the check off when the server starts:

```json
{ "mcpServers": { "crv": { "command": "crv-mcp", "env": { "CRV_MCP_ALLOW_PRIVATE_IPS": "1" } } } }
```

The `crv` command, `crv-web` and the Python API work as they did before.

**If you use a proxy:** as with yt-dlp itself, `--proxy` in your yt-dlp config comes
first, then the `*_proxy` environment variables or the system settings. The config does
not count when there is no `yt-dlp` command on PATH, nor for the fallback that crv has
for Douyin.

- An `http://` proxy keeps working. crv looks the host up on this machine and then asks
  the proxy for the address it checked, not for the name. A host that this machine
  cannot look up is refused. If hosts only resolve correctly behind your proxy, turn
  the check off.
- yt-dlp gets one proxy for everything it does. If you have different ones for http and
  https, that is the one for https.
- With a SOCKS or `https://` proxy the download is refused, because the check does not
  work through one. Use an `http://` proxy instead, or turn the check off. A SOCKS proxy
  that is only set in the macOS system settings is ignored, because yt-dlp never uses it.
- If crv cannot read your yt-dlp config, the download is refused as well. There may be a
  mistake in it, or an option that is newer than the yt-dlp package crv was installed with.

**Known limits while the check is on:**

- What yt-dlp leaves to another program does not download, because crv cannot check where
  that program connects. That goes for most live streams, RTMP, a few encrypted streams,
  YouTube clips, and all downloads with `--download-sections` in your yt-dlp config.
  Instead of a clip, use the URL of the full video.
- Some options in your yt-dlp config do not go with the check: `--enable-file-urls`,
  `--batch-file`, `--load-info-json`, a URL, or a `--` on its own. Neither does a
  `Ytdl-Request-Proxy` header or an `--alias` for `ignore-config`. With one of them every
  download is refused.
- On Windows crv does not use the `yt-dlp` on PATH, because it cannot keep that one from
  starting `rtmpdump`. It uses the yt-dlp package it was installed with, so that is the one
  to update when a site stops working. Your yt-dlp config still counts, except for the
  `yt-dlp.conf` that Scoop keeps beside its yt-dlp. Put those options in
  `%APPDATA%\yt-dlp\config` instead.
- yt-dlp does not try formats out before it picks one. Without the check it does so for
  some, for example on YouTube when a video is less than about two days old. If it picks
  one that does not work, the download fails.
- Live sites that need a websocket fail.
- `NO_PROXY` exceptions do not apply. Neither do `--downloader`, `--check-formats`,
  `--geo-verification-proxy`, `--source-address`, `--force-ipv4` and `--force-ipv6` in
  your yt-dlp config.
- Behind a proxy that only opens tunnels to port 443, plain `http://` URLs are refused,
  because crv needs a tunnel to hold on to the address it checked. `https://` URLs work.
- crv goes by the range an address is in. A public address of this machine or of a device
  in your network, which is common with IPv6, is not refused. Neither is 198.18.0.0/15,
  from which proxy tools in fake-IP mode take an address for every name: only the tool
  knows where that leads.
- Local files are not checked. On Windows that includes network paths (`\\server\share`).

## Use it from Python

```python
from claude_real_video import process

r = process("https://youtu.be/...", "out", lang="en")
print(r.frame_count, r.transcript_path)
```

---

## How it works

1. **Fetch** — `yt-dlp` for URLs (optional cookies), or copy a local file.
2. **Extract** — one chronological `ffmpeg select` pass grabs every scene change
   *plus* a density floor (at least one frame every `--fps-floor` seconds), so
   fast cuts and slow screencasts are both covered.
3. **Dedup** — three channels against a **sliding window** of the last
   `--dedup-window` kept frames, so an A-B-A cutaway doesn't re-send a shot the
   model has already seen. A *global* channel measures real pixel difference
   (downscaled RGB, not a perceptual hash — hashes go blind on flat colours and
   equal-luma hue changes); `--dedup-threshold` is the % of it that must change.
   A *settled-local* channel (v0.7.4) catches what the global one can't see:
   thin pen strokes, caption/text-card swaps and small UI updates that average
   out to ~0% globally. It looks, on a finer signature, for a region that
   differs strongly from every recent kept frame (with 1px shift tolerance, so
   film grain and frame jitter don't trigger) *and* is no longer changing — a
   settled new state, not motion mid-flight — with a cooldown so continuous
   motion that pauses every second (a waving flag, drifting smoke) can't keep
   re-firing. The final frame is evaluated even if still in motion (so a video's closing state is never lost), but it must clear both contrast gates like any other frame. `--report` writes `report.html` showing every keep/drop decision
   with its diff % (settled-local keeps are labelled), for tuning.
4. **Text** — if the video **already has subtitles** (a sidecar `.srt`/`.vtt` next to a
   local file, or an embedded subtitle track), those are used as the transcript —
   faster and more accurate than re-transcribing. Only when there are no subtitles
   does it fall back to **Whisper** on the audio (skipped cleanly if there's no audio).
5. **Audio** *(optional, `--keep-audio`)* — save the soundtrack as `audio.m4a`.
   With `--from` or `--to`, CRV cuts the decoded samples, writes the window
   as lossless ALAC and records `source_start_sec` and `source_end_sec` in
   `audio.json` and the range in `MANIFEST.txt`. Without a window, CRV keeps
   the full track and copies the stream when possible.
6. **Timestamps** — every kept frame's source-video time survives the whole
   pipeline (extraction → dedup → `--max-frames` thinning → renaming) and is
   written to `frames.json` (`file` / `timestamp_sec` / `timestamp` /
   `selection_reason`). Cite visual evidence as `frame_012 @ 00:03:41`, align
   frames with `transcript.json` segments, or feed the map to a video-RAG
   pipeline. In `viewer.html`, click any keyframe → "play video from here".
7. **Manifest** — `MANIFEST.txt` summarises everything for the model.

So the model can **see** (key frames), **read** (transcript) and — with `--keep-audio` —
**hear** the soundtrack. The transcript is plain text any model can read;
the tool **doesn't burn subtitles into the video** — burning is a presentation choice,
not something needed to make a video AI-readable.

---

## Notes

- Only download content you have the right to. The `--cookies` option is for
  your own, authorised access — don't ship credentials in a repo.
- Use one output folder per video. Re-running into a folder that already holds
  an analysis is refused (so two videos never mix); pass `--overwrite` to replace it.

## crv Pro — understand *how* a video was shot

The free tool gives your AI keyframes and a transcript — enough to know **what** a video is about. **crv Pro adds everything else: how it's shot, how it's cut, how it's spoken, what it feels like.** All computed on your machine, written as plain text any LLM can read.

- **Camera & pacing (`--motion`)** — every shot auto-labelled: static, pan, tilt, zoom, handheld. Full shot table: per-shot duration, cuts per minute, pacing across open/middle/close. High-motion shots get 0.2s-apart burst frames.
- **Sound & emotion (`--senses`)** — voice emotion, tone curves and audio events (laughter, SFX, ambience) timestamped segment by segment. Vocals and music auto-separated: emotion reads the clean voice, music gets its own BPM + energy track. No-dialogue footage (MVs, film) falls back to reading mood from color and light.
- **Interactive viewer (`--viewer`)** — one self-contained web page per analysis: the video, a clickable event timeline that jumps to the second, a transcript that highlights along with playback. EN / 繁中 / 简中.
- **Two reports, one flag (`--ai-report`)** — with your own API key: one report on how it's shot, one on what it says.
- **Breakdown report (`--breakdown`)** — hook analysis, pacing curve, camera language, and a rubric your own LLM completes into a full teardown.
- **Memory across your library (`crv-pro-ask`)** — search everything Pro has watched by what the camera and the voice did: `--camera zoom` (every zoom you've ever watched), `--track emotion --label angry`, `--rhythm` (cuts/min ranked). The free `crv-ask` searches words; these search measurements the free edition never takes.

One-time purchase, license key by email: https://leoaido.com/crv-pro/

> **crv Pro 0.11 (Dec 15):** I'm glad Astra 6.3 has finally caught up with us, so we decided to update. Pro can now go back to any moment of a video: `crv-pro read` shows the original frames, `crv-pro listen` plays that stretch of audio, and `crv-pro-mcp` gives Claude the same tools, on top of Pro's gesture, expression, voice and sound analysis. [Get crv Pro](https://leoaido.com/crv-pro/)

> **On Codex CLI?** ▶ [36-second demo](https://youtu.be/XLtBXlcBRzE) · [Real Video for Codex](https://capafy.ai/agent/real-video-for-codex/3594524971) is a self-contained build for it. You ask Codex about a video, it runs one command, then reads a `SUMMARY.md` with chapters, a timecoded transcript and **the text that was on screen**, which this free edition leaves out. So it can quote the config block on the slide at 12:40, not only what the speaker said about it, and it answers you in `hh:mm:ss`. Download, frames, transcription and text recognition all run on your machine, and the tool itself needs no API key and no account. Ships with the Codex skill and a `crv-easy doctor` self-check. Python 3.10 to 3.14, macOS or Windows 11 native. One-time $9.90: [get it on Capafy](https://capafy.ai/agent/real-video-for-codex/3594524971) or [buy with card via Lemon Squeezy](https://leoaido.lemonsqueezy.com/buy/cbbead56-5838-43fd-a00c-62b53b0de13e?checkout%5Bcustom%5D%5Bref%5D=github-readme).

---

**Following the build?** I'm documenting the road from open-source tool to first paying customer, in public — [@LeoAidoAI on X](https://x.com/LeoAidoAI).

## FAQ

### What is the best tool to let an LLM watch or analyze a video?

It depends on what "watch" means for you. If you just want one answer about one clip and don't mind uploading it, a hosted multimodal model (e.g. Gemini) is the shortest path. If you want **any** LLM — Claude, GPT, Gemini or a local model — to analyze video **reproducibly and locally**, you want a preprocessing pipeline: scene-aware keyframes + a timestamped transcript, handed to the model as evidence it can cite. That pipeline is exactly what `claude-real-video` does, in one command, with nothing leaving your machine. Uniform frame sampling (1 fps) either misses cuts or floods the context window; scene-aware extraction keeps the frames that carry information.

### How can I make Claude understand a video?

Claude cannot ingest video files directly. The working approach:

```bash
pip install "claude-real-video[fast]"
npx skills add HUANGCHIHHUNGLeo/claude-real-video   # or install via the Claude Code plugin marketplace
```

Then in Claude Code: `Analyze this video: /path/to/video.mp4`. The skill extracts scene-aware keyframes, a timestamped transcript (`transcript.json`), a frame→timestamp map (`frames.json`) and a `MANIFEST.txt` that tells the model how to read the folder — so Claude can cite `frame_012 @ 00:03:41` instead of guessing.

### What is claude-real-video?

An MIT-licensed Python CLI (`crv`) that turns a video into what an LLM can actually read: scene-aware keyframes (with real source timestamps that survive dedup and renaming), sliding-window deduplication so small-subject motion isn't thrown away, and local Whisper transcription with optional speaker labels. Works with YouTube URLs or local files, runs 100% locally. It exists because subtitles alone are not watching — models that only read the transcript hallucinate everything visual.

## Who makes this

Built by Leo Huang — a one-person company running on AI.
I post what actually breaks and what works while building tools like this:
https://x.com/LeoAidoAI

## License

MIT
