"""Bounded reads from original media, shared by the CLI and MCP server."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import wave
from dataclasses import dataclass
from pathlib import Path

from . import core

CACHE_ROOT = Path(os.environ.get("CRV_MCP_CACHE", "~/.cache/crv-mcp")).expanduser()


def cache_dir(source: str, root: Path) -> Path:
    return root / hashlib.sha1(source.encode("utf-8")).hexdigest()[:16]


def cached_video(folder: Path) -> Path | None:
    # yt-dlp may change the extension. Never pick subtitles, metadata or
    # incomplete downloads when source.mp4 has been evicted.
    for ext in ("mp4", "webm", "mkv", "mov", "m4v", "avi", "flv", "ts", "mpeg", "ogv"):
        path = folder / f"source.{ext}"
        if path.is_file() and path.stat().st_size:
            return path
    return None


def resolve_video(source: str, root: Path) -> Path:
    remote = source.startswith(("http://", "https://"))
    if not remote:
        local = Path(source).expanduser()
        if local.is_file():
            return local.resolve()
    cached = cached_video(cache_dir(source, root))
    if cached:
        return cached.resolve()

    # CLI analyses can live anywhere. A reused output directory may now
    # hold a different video, so check its manifest before trusting the row.
    if not os.environ.get("CRV_NO_MEMORY"):
        from . import memory
        try:
            row = memory.lookup(source) if memory.DB_PATH.is_file() else None
            if row:
                folder = Path(row["out_dir"])
                manifest = (folder / "MANIFEST.txt").read_text(encoding="utf-8")
                if f"source: {source}" in manifest.splitlines():
                    cached = cached_video(folder)
                    if cached:
                        return cached.resolve()
        except (OSError, sqlite3.Error, memory.SchemaTooNew):
            pass
    raise FileNotFoundError(
        "Original video unavailable locally or missing from cache. "
        "Restore the local file or call watch_video again to refresh the download.")


@dataclass
class Clip:
    start: float
    end: float
    frames: list[tuple[Path, float]]
    audio: Path | None


def _frames(video: str, out: Path, start: float, end: float, fps: float,
            max_frames: int, width: int, crop: list[int] | None) -> list[tuple[Path, float]]:
    # First real frame in each time bucket, even for VFR. The fps filter
    # would fabricate a new clock and duplicate frames on sparse inputs.
    rate = min(fps, max_frames / (end - start))
    bucket = f"floor((t-{start})*{rate}+1e-9)"
    previous = f"floor((prev_selected_t-{start})*{rate}+1e-9)"
    # Let select compare times directly. trim alone rounds to the nearest
    # time-base tick, which can include a frame just before start.
    filters = [f"trim=end={end + 1:.6f}",
               f"select='gte(t+1e-9,{start})*lt(t+1e-9,{end})*(isnan(prev_selected_t)+gt({bucket},{previous}))'"]
    if crop:
        x, y, w, h = crop
        filters.append(f"crop={w}:{h}:{x}:{y}:exact=1")
    filters += [f"scale={width}:1280:force_original_aspect_ratio=decrease", "showinfo"]
    folder = out / "frames"
    folder.mkdir()
    result = core._run([
        "ffmpeg", "-hide_banner", "-nostats", *core._window_input(video, start),
        "-map", "0:v:0", "-vf", ",".join(filters), core._vfr_flag(), "passthrough",
        "-frames:v", str(max_frames), "-q:v", "3", str(folder / "frame_%03d.jpg"),
    ])
    if result.returncode:
        raise RuntimeError(f"Could not read video frames. {result.stderr[-500:]}")
    files = sorted(folder.glob("frame_*.jpg"))
    if not files:
        raise ValueError("No video frames in this range. Try a wider range.")
    # showinfo's pts_time rounds to a few significant digits on older builds.
    # Multiply integer presentation timestamps by their actual time base.
    base = re.search(r"config in time_base:\s*(\d+)/(\d+)", result.stderr)
    pts = re.findall(r"\bn:\s*\d+\s+pts:\s*(-?\d+)", result.stderr)
    if not base or len(pts) != len(files):
        raise RuntimeError("Could not match source timestamps to the extracted frames.")
    num, den = map(int, base.groups())
    return [(path, int(t) * num / den) for path, t in zip(files, pts)]


def read(source: str, start: float, end: float, out: Path, *, fps: float = 2,
         max_frames: int = 12, width: int = 640, crop: list[int] | None = None,
         audio: bool = False, audio_only: bool = False, root: Path = CACHE_ROOT) -> Clip:
    if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
        raise ValueError("Use finite source seconds with 0 <= start < end.")
    if end - start > 30:
        raise ValueError("Range exceeds 30 seconds. Split it into shorter reads.")
    if not 0 < fps <= 30:
        raise ValueError("fps must be greater than 0 and at most 30.")
    if type(max_frames) is not int or not 1 <= max_frames <= 24:
        raise ValueError("max_frames must be between 1 and 24.")
    if type(width) is not int or not 16 <= width <= 1280:
        raise ValueError("width must be between 16 and 1280 pixels.")
    if crop is not None and (len(crop) != 4 or any(type(v) is not int for v in crop)
                             or min(crop) < 0 or min(crop[2:]) < 1):
        raise ValueError("crop must be [x, y, width, height] in pixels with positive dimensions.")

    video = str(resolve_video(source, root))
    duration = core._duration(video)
    if duration and end > duration:
        raise ValueError(f"Range exceeds the source duration of {duration}s.")
    if crop:
        probe = core._run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                           "-show_entries", "stream=width,height:stream_side_data=rotation",
                           "-of", "json", video])
        streams = json.loads(probe.stdout).get("streams", [])
        if not streams:
            raise ValueError("No video stream to crop.")
        stream = streams[0]
        w, h = stream["width"], stream["height"]
        if any(side.get("rotation", 0) % 180 for side in stream.get("side_data_list", [])):
            w, h = h, w
        x, y, cw, ch = crop
        if x + cw > w or y + ch > h:
            raise ValueError(f"crop is outside the {w}x{h} source frame.")

    if (audio or audio_only) and not core._has_audio(video):
        raise ValueError("This video has no audio track. Request frames with audio=false.")
    out.mkdir(parents=True, exist_ok=True)
    frames = [] if audio_only else _frames(video, out, start, end, fps, max_frames, width, crop)
    wav = None
    if audio or audio_only:
        wav = out / "audio.wav"
        core.extract_audio_window(video, str(wav), start, end)
        with wave.open(str(wav), "rb") as f:
            if not f.getnframes():
                raise ValueError("No audio samples in this range.")
            if f.getnframes() + 1 < (end - start) * f.getframerate():
                raise ValueError("The audio track ends before the requested end. Try a shorter range.")
    return Clip(start, end, frames, wav)
