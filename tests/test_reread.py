"""Revisit a moment on the original clock, including frames dedup removed."""
import json
import shutil
import subprocess

import pytest

from claude_real_video import core


@pytest.fixture
def movie(tmp_path):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg not installed")
    # Identical frames and a lossless waveform with a non-packet-aligned cut.
    path = tmp_path / "static.mov"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=160x120:r=10:d=4.5",
        "-f", "lavfi", "-i", "sine=frequency=441:sample_rate=48000:duration=4.5",
        "-c:v", "mpeg4", "-c:a", "pcm_s16le", str(path),
    ], check=True)
    return path


def _samples(path):
    return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-"])


@pytest.mark.parametrize("start,end", [(2.123125, 2.546), (None, 1.125), (4.1, None), (None, None)])
def test_keep_audio(movie, tmp_path, start, end):
    out = tmp_path / "watch"
    result = core.process(str(movie), str(out), start=start, end=end,
                          do_transcribe=False, keep_audio=True)
    a, b = start or 0.0, end or 4.5
    if start is None and end is None:
        assert abs(core._duration(result.audio_path) - b) < 0.03
        assert not (out / "audio.json").exists()
        return
    assert _samples(result.audio_path) == _samples(movie)[round(a * 48000) * 2:round(b * 48000) * 2]
    assert json.loads((out / "audio.json").read_text()) == {
        "file": "audio.m4a", "source_start_sec": a, "source_end_sec": b,
    }
    assert f"audio source range: {a}s - {b}s" in (out / "MANIFEST.txt").read_text(encoding="utf-8")
