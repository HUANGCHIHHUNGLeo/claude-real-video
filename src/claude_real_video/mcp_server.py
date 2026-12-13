"""MCP server for claude-real-video.

Exposes the crv pipeline over the Model Context Protocol so any MCP client
(Claude Desktop, Claude Code, Cursor, ...) can ask for a video to be watched:
scene-aware deduplicated keyframes plus a timestamped transcript, processed
entirely on the user's machine.

Run directly:            crv-mcp
Claude Code:             claude mcp add crv -- crv-mcp
Claude Desktop config:   {"mcpServers": {"crv": {"command": "crv-mcp"}}}

Requires the optional dependency group:  pip install 'claude-real-video[mcp]'
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import sys
import tempfile
import time
from pathlib import Path

try:  # mcp >= 2.0
    from mcp.server.mcpserver import MCPServer as _ServerClass, Image
except ImportError:
    try:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP as _ServerClass, Image
    except ImportError:  # pragma: no cover
        print(
            "The MCP server needs the optional 'mcp' dependency.\n"
            "Install it with: pip install 'claude-real-video[mcp]'",
            file=sys.stderr,
        )
        sys.exit(1)

try:
    from mcp.types import AudioContent
except ImportError:  # older MCP 1.x
    AudioContent = None

from . import core, reread

# Analyses are cached per source under one root so repeated questions about the
# same video (or a follow-up get_frames call) never re-download or re-extract.
CACHE_ROOT = reread.CACHE_ROOT

# Frame images are resized before being returned inline: MCP responses travel
# through the model's context window, so full-resolution frames would blow the
# token budget for zero visual gain.
FRAME_MAX_SIDE = 768
DEFAULT_FRAME_BATCH = 12
TRANSCRIPT_CHAR_CAP = 20_000

mcp_app = _ServerClass("claude-real-video")


def _out_dir_for(source: str) -> Path:
    return reread.cache_dir(source, CACHE_ROOT)


def _sorted_frames(frames_dir: Path) -> list[Path]:
    def key(p: Path):
        nums = re.findall(r"\d+", p.stem)
        return (int(nums[-1]) if nums else 0, p.name)

    return sorted(
        (p for p in frames_dir.iterdir() if p.suffix.lower() in {".jpg", ".jpeg", ".png"}),
        key=key,
    )


def _frame_image(path: Path) -> Image:
    from PIL import Image as PILImage

    with PILImage.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((FRAME_MAX_SIDE, FRAME_MAX_SIDE))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82)
    return Image(data=buf.getvalue(), format="jpeg")


def _read_capped(path: Path, cap: int) -> str:
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) <= cap:
        return text
    return text[:cap] + f"\n…[transcript truncated at {cap} characters — read {path} for the rest]"


@mcp_app.tool()
def watch_video(
    source: str,
    max_frames: int = DEFAULT_FRAME_BATCH,
    language: str = "auto",
    transcribe: bool = True,
    prompt: str | None = None,
) -> list:
    """Actually watch a video: download (URL) or read (local path), extract
    scene-aware deduplicated keyframes and a timestamped transcript, all
    locally. Returns keyframe images and the transcript with its source.
    If there is no transcript, reports whether no speech was detected,
    transcription was disabled or it failed, with the reason. Use get_frames
    for more keyframes, read_video to revisit any moment in the original,
    or listen_audio to hear the soundtrack.

    Args:
        source: Video URL (YouTube, Instagram, ...) or a local file path.
        max_frames: How many keyframes to return inline (1-24, default 12).
        language: Transcript language hint, e.g. "auto", "en", "zh".
        transcribe: Set false to skip audio transcription (frames only).
        prompt: Whisper vocabulary hint for names, jargon and spellings, e.g.
            "kubectl, etcd". Applies to the whole clip on faster-whisper and
            openai-whisper >= 20250625, to the first 30 s on other backends.
            Ignored when the video's own subtitles are used.
    """
    max_frames = max(1, min(24, max_frames))
    out_dir = _out_dir_for(source)
    manifest = out_dir / "MANIFEST.txt"
    transcript_path = out_dir / "transcript.txt"
    # Keep one directory per source for get_transcript, get_frames and replay.
    # Older, unprompted analyses have no digest. Overwrite clears transcript*.
    prompt_file = out_dir / "transcript.prompt.sha256"
    prompt_key = hashlib.sha256(prompt.encode("utf-8")).hexdigest() if prompt else ""
    cached_key = prompt_file.read_text(encoding="ascii") if prompt_file.exists() else ""

    note = core.read_transcript_note(manifest) if manifest.is_file() else ""
    skipped = note.startswith("skipped by user")
    was_cached = bool(note) and cached_key == prompt_key and skipped == (not transcribe)
    if note.startswith("ok (") and not transcript_path.is_file():
        was_cached = False
    # A surviving manifest cannot restore an evicted download. Make the
    # recovery suggested by read_video/listen_audio actually fetch it again.
    remote = source.startswith(("http://", "https://"))
    if was_cached and remote:
        was_cached = reread.cached_video(out_dir) is not None
    if was_cached:
        result_note = "cached analysis (already processed earlier)"
    else:
        # Don't erase the only remaining copy if a changed hint needs a refresh.
        if not remote and not Path(source).is_file() and reread.cached_video(out_dir):
            raise FileNotFoundError(source)
        out_dir.parent.mkdir(parents=True, exist_ok=True)
        r = core.process(
            source,
            str(out_dir),
            lang=language,
            do_transcribe=transcribe,
            prompt=prompt,
            overwrite=True,
        )
        if prompt_key:
            prompt_file.write_text(prompt_key, encoding="ascii")
        note = r.transcript_note
        result_note = f"duration {r.duration}s, {r.frame_count} keyframes kept"

    # Index outside the cached/fresh split: a video whose indexing failed last
    # time (or that predates the memory feature) gets backfilled on the next
    # call instead of staying invisible to search_memory forever. remember()
    # replaces rather than duplicates, so re-indexing a cached analysis is free.
    if not os.environ.get("CRV_NO_MEMORY"):
        try:
            from . import memory as _memory
            if not was_cached or _memory.lookup(source) is None:
                params = {"language": language, "transcribe": transcribe}
                if prompt:
                    params["prompt"] = prompt
                _memory.remember(out_dir, source=source, tool="crv", params=params)
        except Exception as e:  # noqa: BLE001
            # Swallowing this silently made the user believe the video was
            # remembered when it was not — say so in the response instead.
            result_note += f" | note: not indexed for search ({e})"

    frames = _sorted_frames(out_dir / "frames")

    parts: list = []
    header = [
        f"claude-real-video analysis of: {source}",
        f"({result_note})",
        f"keyframes: {len(frames)} total, showing 1-{min(max_frames, len(frames))} "
        f"(call get_frames with start_index for more)",
        f"output dir: {out_dir}",
        f"transcript: {note}",
    ]
    if note.startswith("ok (") and transcript_path.is_file():
        header.append("--- timestamped transcript ---")
        header.append(_read_capped(transcript_path, TRANSCRIPT_CHAR_CAP))
    parts.append("\n".join(header))
    parts.extend(_frame_image(p) for p in frames[:max_frames])
    return parts


@mcp_app.tool()
def get_frames(source: str, start_index: int = 1, count: int = DEFAULT_FRAME_BATCH) -> list:
    """Fetch more keyframes from a video already analysed with watch_video.

    Args:
        source: The same URL or path given to watch_video.
        start_index: 1-based index of the first frame to return.
        count: How many frames to return (1-24).
    """
    count = max(1, min(24, count))
    out_dir = _out_dir_for(source)
    frames_dir = out_dir / "frames"
    if not frames_dir.is_dir():
        return [f"No analysis found for this source — call watch_video first. (looked in {out_dir})"]
    frames = _sorted_frames(frames_dir)
    if not frames:
        return ["The analysis exists but holds no frames — re-run watch_video."]
    start = max(1, start_index) - 1
    batch = frames[start : start + count]
    if not batch:
        return [f"start_index {start_index} is past the end — this video has {len(frames)} keyframes."]
    parts: list = [
        f"keyframes {start + 1}-{start + len(batch)} of {len(frames)} for: {source}"
    ]
    parts.extend(_frame_image(p) for p in batch)
    return parts


def _read_parts(source: str, start: float, end: float, **options) -> list:
    try:
        with tempfile.TemporaryDirectory() as tmp:
            clip = reread.read(source, start, end, Path(tmp), root=CACHE_ROOT, **options)
            parts = [f"Source range [{clip.start}, {clip.end}) seconds for {source}"]
            for path, timestamp in clip.frames:
                parts.extend([f"Source timestamp: {timestamp}s",
                              Image(data=path.read_bytes(), format="jpeg")])
            if clip.audio:
                data = clip.audio.read_bytes()
                if AudioContent is not None:
                    parts.append(AudioContent(type="audio", mimeType="audio/wav",
                                              data=base64.b64encode(data).decode("ascii")))
                else:
                    folder = _out_dir_for(source)
                    folder.mkdir(parents=True, exist_ok=True)
                    saved = folder / f"clip_{start}_{end}.wav"
                    saved.write_bytes(data)
                    parts.append(f"Original audio (mono WAV, SDK lacks AudioContent): {saved}")
            return parts
    except (ValueError, OSError, RuntimeError) as e:
        return [f"Cannot read this range: {e}"]


@mcp_app.tool()
def read_video(source: str, start: float, end: float, fps: float = 2,
               max_frames: int = 12, width: int = 640, crop: list[int] | None = None,
               audio: bool = False) -> list:
    """Re-read the original video, including frames skipped by watch_video.
    Returns a source timestamp before each image and optionally a WAV clip.

    Args:
        source: Local path or the exact URL previously passed to watch_video.
        start: Inclusive source seconds, at least 0.
        end: Exclusive source seconds, at most 30 seconds after start.
        fps: Samples per second, greater than 0 and at most 30.
        max_frames: 1-24. Sampling spans the range even when capped.
        width: Output width in pixels (16-1280). Height also capped at 1280.
        crop: Optional [x, y, width, height] in source pixels before scaling.
        audio: Include the soundtrack of the same range.
    """
    return _read_parts(source, start, end, fps=fps, max_frames=max_frames,
                       width=width, crop=crop, audio=audio)


@mcp_app.tool()
def listen_audio(source: str, start: float, end: float) -> list:
    """Hear the original soundtrack as mono WAV without extracting images.
    Use a local path or previously watched URL. Give source seconds from
    start (inclusive) to end (exclusive), up to 30 seconds per call.
    """
    return _read_parts(source, start, end, audio_only=True)


@mcp_app.tool()
def search_memory(query: str, limit: int = 12, kind: str = "any") -> list:
    """Search everything crv has ever watched — spoken words and on-screen text —
    and get back the video, the timestamp and the matching line. Use this instead
    of watch_video when the answer might already be on disk, or when the question
    spans several videos ("which video mentioned pricing?").

    Args:
        query: What to look for, in any language.
        limit: Max hits to return (1-50).
        kind: "any", "speech" (spoken), "onscreen" (text on screen), or "note".
    """
    from . import memory as _memory

    if not (query or "").strip():
        return ["Give me something to look for — an empty query is not a wildcard here."]
    limit = max(1, min(50, limit))
    try:
        hits = _memory.search(query, limit=limit, kind=None if kind == "any" else kind)
    except _memory.SchemaTooNew as e:
        return [f"Memory index unavailable: {e}"]
    if not hits:
        seen = _memory.stats()["videos"]
        return [f'No match for "{query}" across {seen} watched video(s). '
                f"Call watch_video on a new source, or try a shorter phrase."]
    lines = [f'{len(hits)} hit(s) for "{query}":']
    current = None
    for h in hits:
        if h.source != current:
            lines.append(f"\n{h.source}   (analysis: {h.out_dir})")
            current = h.source
        lines.append(f"  [{h.stamp()}] {h.kind}: {h.text}")
    return ["\n".join(lines)]


@mcp_app.tool()
def list_watched() -> list:
    """List every video crv has already watched, newest first, with how long it
    was and how many searchable lines it produced. Cheap way to check whether a
    video needs watching again before spending time on it.
    """
    from . import memory as _memory

    rows = _memory.videos(limit=100)
    if not rows:
        return ["Nothing watched yet — call watch_video on a URL or a local file."]
    out = [f"{len(rows)} most recent video(s) in memory ({_memory.stats()['lines']} searchable lines):"]
    for v in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(v["watched_at"]))
        dur = f"{v['duration']:.0f}s" if v["duration"] else "unknown length"
        out.append(f"  {when}  {dur}  {v['lines']} lines  {v['source']}")
    return ["\n".join(out)]


@mcp_app.tool()
def get_transcript(source: str, max_chars: int = TRANSCRIPT_CHAR_CAP) -> list:
    """Return the full timestamped transcript of a video already analysed, without
    re-sending any frames. Use when you only need the words (quoting, searching a
    long talk) and the images would waste context.

    Args:
        source: The same URL or path given to watch_video.
        max_chars: Truncate beyond this many characters (default 20000).
    """
    out_dir = _out_dir_for(source)
    path = out_dir / "transcript.txt"
    manifest = out_dir / "MANIFEST.txt"
    note = core.read_transcript_note(manifest) if manifest.exists() else ""
    if note and not note.startswith("ok ("):
        return [f"transcript: {note}"]
    if not path.is_file():
        if note:
            return ["Cached transcript is missing — call watch_video again."]
        return [f"No transcript for this source — call watch_video first. (looked in {out_dir})"]
    cap = max(1000, min(200_000, int(max_chars)))   # was unbounded upward
    header = f"transcript for: {source}"
    if note:
        header += f"\ntranscript: {note}"
    return [header + "\n\n" + _read_capped(path, cap)]


def main() -> None:
    mcp_app.run()


if __name__ == "__main__":
    main()
