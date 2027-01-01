"""A subtitle file beside the video is not always UTF-8, and must not lose text for it."""
import json

import pytest

from claude_real_video.core import _subtitle_cue_times, existing_subtitles

SPANISH = ("1\r\n00:00:01,000 --> 00:00:02,500\r\nEl año que viene será más fácil\r\n\r\n"
           "2\r\n00:00:03,000 --> 00:00:04,000\r\n«¿QUÉ…?»\r\n")
LINES = ["El año que viene será más fácil", "«¿QUÉ…?»"]


def _transcript(tmp_path, data):
    (tmp_path / "clip.srt").write_bytes(data)
    clip, out = str(tmp_path / "clip.mp4"), tmp_path / "out"
    out.mkdir()
    assert existing_subtitles(clip, clip, str(out))
    segments = json.loads((out / "transcript.json").read_text(encoding="utf-8"))["segments"]
    return (out / "transcript.txt").read_text(encoding="utf-8").splitlines(), segments


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1252", "utf-16"])
def test_accents_survive_whatever_the_file_is_saved_in(tmp_path, encoding):
    lines, segments = _transcript(tmp_path, SPANISH.encode(encoding))
    assert lines == LINES
    assert [s["text"] for s in segments] == LINES


def test_utf_16_cues_are_found_for_text_anchors(tmp_path):
    (tmp_path / "clip.srt").write_bytes(SPANISH.encode("utf-16"))
    clip = str(tmp_path / "clip.mp4")
    assert _subtitle_cue_times(clip, clip, str(tmp_path)) == [1.0, 3.0]


def test_one_broken_byte_does_not_turn_utf_8_into_something_else(tmp_path):
    lines, _ = _transcript(tmp_path, SPANISH.encode("utf-8").replace(b"viene", b"vi\xffene"))
    assert lines == LINES


def test_chinese_code_page_is_not_read_as_accents(tmp_path):
    body = "1\n00:00:01,000 --> 00:00:02,000\n今天我們來看這個影片 ok\n".encode("big5")
    lines, _ = _transcript(tmp_path, body)
    assert not any("\x80" <= c <= "\xff" for c in "".join(lines))
