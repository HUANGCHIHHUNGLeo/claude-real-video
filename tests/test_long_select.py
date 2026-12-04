"""Issue #32: --adaptive on a long clip used to hand ffmpeg one select filter of
hundreds of OR'd eq(n,...) terms. ffmpeg 9.0.2 refuses a flat chain of about 100
terms ("Error while parsing expression" / "Cannot allocate memory", exit 244),
so a 10-minute clip failed outright. --text-anchors built the same flat chain.
"""
import re
import shutil
import subprocess

import pytest

from claude_real_video import core


def _longest_flat_chain(expr: str) -> int:
    """Most `+`-joined terms at any single parenthesis level of `expr`."""
    counts, depth, longest = {0: 1}, 0, 1
    for ch in expr:
        if ch == "(":
            depth += 1
            counts[depth] = 1
        elif ch == ")":
            depth -= 1
        elif ch == "+":
            counts[depth] += 1
            longest = max(longest, counts[depth])
    return longest


def test_select_expression_never_has_a_long_flat_chain():
    for n in (1, 31, 32, 33, 600, 5000):
        expr = core._select_frames_expr(list(range(n)))
        assert _longest_flat_chain(expr) <= core._SELECT_GROUP
        assert sorted(int(x) for x in re.findall(r"eq\(n,(\d+)\)", expr)) == list(range(n))


@pytest.fixture(scope="module")
def long_clip(tmp_path_factory):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg not installed")
    path = tmp_path_factory.mktemp("long") / "ten_minutes.mp4"
    # 10 minutes at 5 fps, tiny frame: 3000 frames, encodes in about a second.
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", "testsrc=duration=600:size=160x120:rate=5",
         "-c:v", "mpeg4", "-q:v", "10", str(path)],
        check=True, capture_output=True)
    return str(path)


def test_adaptive_on_a_ten_minute_clip(long_clip, tmp_path):
    # A 1 s floor on 600 s picks ~600 frames: the case that exited 244 before.
    count, times = core.extract_frames_adaptive(long_clip, str(tmp_path / "f"), 1.0)
    assert count >= 590
    assert len(times) == count
    assert all(b > a for a, b in zip(times, times[1:]))
    assert times[-1] > 590


def test_split_passes_match_a_single_pass(long_clip, tmp_path, monkeypatch):
    one = core.extract_frames_adaptive(long_clip, str(tmp_path / "one"), 1.0,
                                       start=60, end=300)
    monkeypatch.setattr(core, "_SELECT_FRAMES_PER_PASS", 70)
    split = core.extract_frames_adaptive(long_clip, str(tmp_path / "split"), 1.0,
                                         start=60, end=300)
    assert split == one
    assert one[0] > 3 * 70          # really took several passes
    assert one[1][0] >= 60          # times are back on the source clock
    names = sorted(p.name for p in (tmp_path / "split").glob("raw_*.jpg"))
    assert names == [f"raw_{i:05d}.jpg" for i in range(1, split[0] + 1)]


def test_text_anchors_on_a_ten_minute_clip(long_clip, tmp_path):
    anchors = list(range(0, 3000, 15))    # 200 caption anchors, one every 3 s
    count, times = core.extract_frames(long_clip, str(tmp_path / "a"), 0.9, 1000.0,
                                       anchors=anchors)
    assert count >= len(anchors)
    assert len(times) == count
