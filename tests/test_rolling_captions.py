"""YouTube's auto-generated captions scroll, and the transcript must not.

The .vtt keeps two rows on screen: a line is spoken in one cue (with a timing tag
per word), shown alone in a 10 ms cue, then shown again above the next line. Read
cue by cue, every line lands in the transcript three times.
"""
import json

from claude_real_video.core import existing_subtitles

ROLLING = """WEBVTT
Kind: captions
Language: en

00:00:00.080 --> 00:00:02.310 align:start position:0%
~
today<00:00:00.400><c> we</c><00:00:00.640><c> are</c><00:00:01.120><c> fixing</c><00:00:01.600><c> a</c><00:00:01.760><c> bike</c>

00:00:02.310 --> 00:00:02.320 align:start position:0%
today we are fixing a bike
~

00:00:02.320 --> 00:00:04.150 align:start position:0%
today we are fixing a bike
with<00:00:02.560><c> a</c><00:00:02.800><c> flat</c><00:00:03.120><c> tyre</c>

00:00:04.150 --> 00:00:04.160 align:start position:0%
with a flat tyre
~

00:00:04.160 --> 00:00:05.030 align:start position:0%
with a flat tyre
okay

00:00:05.030 --> 00:00:05.040 align:start position:0%
okay
~

00:00:05.040 --> 00:00:06.150 align:start position:0%
okay
okay

00:00:06.150 --> 00:00:06.160 align:start position:0%
okay
~

00:00:09.000 --> 00:00:10.000 align:start position:0%
~
okay
""".replace("~", " ")   # an empty row on screen is a line holding one space


def _transcript(tmp_path, body, *window):
    """What a URL run gets from the captions yt-dlp left next to the download."""
    (tmp_path / "source.en.vtt").write_text(body, encoding="utf-8")
    assert existing_subtitles("https://example.com/v", str(tmp_path / "source.mp4"),
                              str(tmp_path), *window)
    segments = json.loads((tmp_path / "transcript.json").read_text(encoding="utf-8"))["segments"]
    return (tmp_path / "transcript.txt").read_text(encoding="utf-8").splitlines(), segments


def test_each_spoken_line_appears_once_at_the_time_it_is_spoken(tmp_path):
    lines, segments = _transcript(tmp_path, ROLLING)
    # "okay" is said three times: twice in a row, and again after a pause.
    assert lines == ["today we are fixing a bike", "with a flat tyre", "okay", "okay", "okay"]
    assert [(s["start"], s["end"], s["text"]) for s in segments] == [
        (0.08, 2.31, "today we are fixing a bike"),
        (2.32, 4.15, "with a flat tyre"),
        (4.16, 5.03, "okay"),
        (5.04, 6.15, "okay"),
        (9.0, 10.0, "okay")]


def test_a_window_gets_each_line_once_too(tmp_path):
    lines, _ = _transcript(tmp_path, ROLLING, 2.5, 4.0)
    assert lines == ["with a flat tyre"]


def test_lines_repeated_in_ordinary_captions_are_kept(tmp_path):
    body = ("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nNo.\n\n"
            "00:00:02.000 --> 00:00:03.000\nNo.\nNot again.\n")
    lines, segments = _transcript(tmp_path, body)
    assert lines == ["No.", "No.", "Not again."]
    assert [s["text"] for s in segments] == ["No.", "No. Not again."]
