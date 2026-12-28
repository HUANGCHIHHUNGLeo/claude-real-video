"""Revisit a moment on the original clock, including frames dedup removed."""
import asyncio
import base64
import io
import json
import shutil
import subprocess
import sys
import wave
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from claude_real_video import core, reread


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


@pytest.mark.parametrize("options,reason", [
    ({"start": -1}, "start"),
    ({"start": 1}, "start"),
    ({"end": float("inf")}, "finite"),
    ({"end": 31}, "30 seconds"),
    ({"fps": float("nan")}, "fps"),
    ({"fps": 0}, "fps"),
    ({"fps": 31}, "fps"),
    ({"max_frames": 25}, "max_frames"),
    ({"max_frames": 0}, "max_frames"),
    ({"width": 0}, "width"),
    ({"width": 1281}, "width"),
    ({"crop": [-1, 0, 1, 1]}, "crop"),
    ({"crop": [0, 0, 0, 1]}, "crop"),
    ({"crop": [1, 2]}, "crop"),
])
def test_bounds_before_decoding(tmp_path, options, reason):
    with pytest.raises(ValueError, match=reason):
        reread.read("missing.mp4", out=tmp_path, **{"start": 0, "end": 1, **options})


def test_read_samples_source_time_and_caps_across_range(movie, tmp_path):
    clip = reread.read(str(movie), 0.11, 3.11, tmp_path, fps=30, max_frames=3,
                       width=320, crop=[2, 4, 80, 40])
    assert [t for _, t in clip.frames] == [0.2, 1.2, 2.2]
    assert clip.audio is None
    for path, _ in clip.frames:
        with Image.open(path) as image:
            assert image.size == (320, 160)
    with pytest.raises(ValueError, match="outside"):
        reread.read(str(movie), 0, 1, tmp_path, crop=[100, 0, 100, 10])
    with pytest.raises(ValueError, match="duration"):
        reread.read(str(movie), 0, 5, tmp_path)


def test_sparse_input_never_invents_frames(movie, tmp_path):
    clip = reread.read(str(movie), 0.2, 0.5, tmp_path, fps=30, width=1280, crop=[0, 0, 40, 120])
    assert [t for _, t in clip.frames] == [0.2, 0.3, 0.4]
    with Image.open(clip.frames[0][0]) as image:
        assert max(image.size) == 1280


def test_no_soundtrack(movie, tmp_path):
    silent = tmp_path / "silent.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(movie), "-an", "-c:v", "copy",
                    str(silent)], check=True)
    with pytest.raises(ValueError, match="no audio track"):
        reread.read(str(silent), 0, 1, tmp_path, audio_only=True)
    result = core.process(str(silent), str(tmp_path / "watch"))
    assert result.transcript_note == "no speech detected (no audio track)"


@pytest.fixture
def server(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from claude_real_video import mcp_server
    monkeypatch.setattr(mcp_server, "CACHE_ROOT", tmp_path / "cache")
    monkeypatch.setenv("CRV_NO_MEMORY", "1")
    return mcp_server


def _call(server, tool, **args):
    result = asyncio.run(server.mcp_app.call_tool(tool, args))
    return getattr(result, "content", result)  # 2.x CallToolResult or 1.x content list


@pytest.fixture
def whisper_model(monkeypatch):
    model = Mock()
    monkeypatch.setitem(sys.modules, "faster_whisper",
                        SimpleNamespace(WhisperModel=Mock(return_value=model)))
    monkeypatch.setattr(core, "_have_mlx_whisper", lambda: False)
    monkeypatch.setattr(core, "_have_faster_whisper", lambda: True)
    monkeypatch.setattr(core, "_whisper_available", lambda: False)
    monkeypatch.setattr(core, "_have", lambda tool: False)
    return model


def test_mcp_prompt_reaches_whisper_and_keys_cache(server, movie, whisper_model):
    source = str(movie)

    def transcribe(wav, **kwargs):
        text = kwargs.get("hotwords", "default spelling")
        return iter([SimpleNamespace(start=0, end=1, text=text)]), None

    whisper_model.transcribe.side_effect = transcribe

    for hint in (None, "kubectl", "etcd", None):
        options = {"prompt": hint} if hint else {}
        expected = hint or "default spelling"
        fresh = _call(server, "watch_video", source=source, **options)[0].text
        assert "cached analysis" not in fresh and expected in fresh
        cached = _call(server, "watch_video", source=source, **options)[0].text
        assert "cached analysis" in cached and expected in cached
        assert "transcript: ok (whisper)" in fresh and "transcript: ok (whisper)" in cached
        assert expected in server.get_transcript(source)[0]
    prompts = [call.kwargs.get("hotwords") for call in whisper_model.transcribe.call_args_list]
    assert prompts == [None, "kubectl", "etcd", None]


def test_mcp_subtitles_and_user_skip_do_not_share_a_cache_hit(server, movie):
    movie.with_suffix(".srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nSpoken words\n", encoding="utf-8")
    source = str(movie)
    for enabled in (True, False, True):
        result = server.watch_video(source, transcribe=enabled)[0]
        expected = "ok (platform subtitles)" if enabled else "skipped by user (--no-transcribe)"
        for text in (result, server.get_transcript(source)[0]):
            assert f"transcript: {expected}" in text
            assert ("Spoken words" in text) == enabled


def test_mcp_old_unprompted_cache_preserves_failure(server, tmp_path):
    source = str(tmp_path / "moved.mp4")
    folder = server._out_dir_for(source)
    (folder / "frames").mkdir(parents=True)
    (folder / "MANIFEST.txt").write_text(
        "transcript: (none — transcription failed)\n"
        f"{core.TRANSCRIPT_BEGIN}\ntranscript: no speech detected\n", encoding="utf-8")
    result = server.watch_video(source)[0]
    assert "cached analysis" in result
    assert "transcript: failed" in result and "no speech" not in result


@pytest.mark.parametrize("fail", [True, False])
def test_mcp_distinguishes_failure_from_silence(server, movie, whisper_model, fail):
    if fail:
        whisper_model.transcribe.side_effect = TypeError(
            "open() got an unexpected keyword argument 'metadata_errors'\n" + "x" * 500)
    else:
        whisper_model.transcribe.return_value = iter([]), None
    source = str(movie)
    fresh = _call(server, "watch_video", source=source)
    assert fresh[1].type == "image"
    cached = server.watch_video(source)[0]
    assert "cached analysis" in cached
    manifest = server._out_dir_for(source) / "MANIFEST.txt"
    note = core.read_transcript_note(manifest)
    if fail:
        assert note.startswith("failed") and "metadata_errors" in note
        assert len(note) < 220
    else:
        assert note == "no speech detected"
    for text in (fresh[0].text, cached, server.get_transcript(source)[0]):
        assert f"transcript: {note}" in text
        assert ("no speech" in text) != fail
        assert "x" * 500 not in text


def test_cli_failed_transcription_still_returns_frames(movie, tmp_path, monkeypatch, capsys):
    from claude_real_video import cli, memory

    monkeypatch.delenv("CRV_NO_MEMORY", raising=False)
    monkeypatch.setattr(memory, "DB_PATH", tmp_path / "memory.db")
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["crv", str(movie), "-o", str(out)])

    def broken(*args, **kwargs):
        raise RuntimeError("decoder failed")

    monkeypatch.setattr(core, "transcribe", broken)
    cli.main()
    assert list((out / "frames").glob("*.jpg"))
    assert "transcript: failed — decoder failed" in capsys.readouterr().out
    cli.main()
    cached = capsys.readouterr().out
    assert "Already watched" in cached and "transcript: failed — decoder failed" in cached


@pytest.mark.parametrize("exit_code, output, expected", [
    (0, "  \n", "no speech detected"),
    (0, None, "failed — whisper (exit 0): missing audio.txt"),
    (1, "partial", "failed — whisper (exit 1): model failed"),
])
def test_whisper_cli_empty_missing_and_partial_output(movie, tmp_path, monkeypatch,
                                                     exit_code, output, expected):
    out = tmp_path / "watch"
    run = core._run

    def fake_whisper(cmd):
        if cmd[0] != "whisper":
            return run(cmd)
        if output is not None:
            (out / "audio.txt").write_text(output, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, exit_code, "", "model failed" if exit_code else "")

    monkeypatch.setattr(core, "_have_mlx_whisper", lambda: False)
    monkeypatch.setattr(core, "_have_faster_whisper", lambda: False)
    monkeypatch.setattr(core, "_have", lambda tool: tool == "whisper")
    monkeypatch.setattr(core, "_run", fake_whisper)
    result = core.process(str(movie), str(out))
    assert result.transcript_note == expected
    assert result.transcript_path is None and result.frame_count
    assert not (out / "transcript.txt").exists()


def test_mcp_revisit_deduped_moment_and_listen(server, movie):
    source = str(movie)
    server.watch_video(source, transcribe=False)
    cached = server._out_dir_for(source)
    assert len(list((cached / "frames").glob("*.jpg"))) == 1
    # Simulate a local original moved after watching. Keep only the cached copy.
    movie.rename(movie.with_suffix(".moved"))
    with pytest.raises(FileNotFoundError):
        server.watch_video(source, prompt="kubectl")
    args = dict(source=source, start=2.125, end=3.125)
    parts = _call(server, "read_video", **args, fps=2, audio=True)
    assert [p.type for p in parts[:-1]] == ["text", "text", "image", "text", "image"]
    assert "2.2s" in parts[1].text and "2.7s" in parts[3].text
    assert base64.b64decode(parts[2].data).startswith(b"\xff\xd8")
    sound = _call(server, "listen_audio", **args)
    assert len(sound) == 2
    assert "[2.125, 3.125)" in sound[0].text
    if server.AudioContent is None:
        assert ".wav" in sound[-1].text
        return
    assert sound[-1].type == parts[-1].type == "audio"
    assert sound[-1].data == parts[-1].data
    with wave.open(io.BytesIO(base64.b64decode(sound[-1].data))) as wav:
        assert wav.getframerate() == wav.getnframes() == 24000
        assert any(wav.readframes(100))
    assert len(list((cached / "frames").glob("*.jpg"))) == 1


def test_mcp_evicted_download_and_rewatch(server, movie, monkeypatch):
    url = "https://example.org/video"
    folder = server._out_dir_for(url)
    folder.mkdir(parents=True)
    (folder / "MANIFEST.txt").write_text("old watch")
    (folder / "source.en.vtt").write_text("WEBVTT")
    (folder / "source.mp4.part").write_bytes(b"partial")
    for tool in ("read_video", "listen_audio"):
        parts = _call(server, tool, source=url, start=0, end=1)
        assert "call watch_video again" in parts[0].text

    def download(src, out_dir, **kwargs):
        assert src == url
        return shutil.copy(movie, folder / "source.webm")

    monkeypatch.setattr(core, "fetch_video", download)
    monkeypatch.setattr("claude_real_video.netguard._getaddrinfo", Mock(side_effect=OSError("no DNS here")))
    server.watch_video(url, transcribe=False)
    assert _call(server, "read_video", source=url, start=0, end=1)[2].type == "image"


def test_remembered_cli_download(tmp_path, movie, monkeypatch):
    from claude_real_video import memory
    monkeypatch.delenv("CRV_NO_MEMORY", raising=False)
    monkeypatch.setattr(memory, "DB_PATH", tmp_path / "memory.db")
    url = "https://example.org/previous"
    directory = tmp_path / "cli"
    directory.mkdir()
    shutil.copy(movie, directory / "source.mp4")
    manifest = directory / "MANIFEST.txt"
    manifest.write_text(f"source: {url}\n")
    memory.remember(directory, source=url)
    assert reread.resolve_video(url, tmp_path) == (directory / "source.mp4").resolve()
    manifest.write_text("source: different video\n")
    with pytest.raises(FileNotFoundError, match="watch_video"):
        reread.resolve_video(url, tmp_path)


def test_variable_rate_source_pts_survive_sampling(movie, tmp_path):
    vfr = tmp_path / "vfr.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(movie), "-an",
                    "-vf", "select='eq(n,0)+eq(n,5)+eq(n,12)+eq(n,18)+eq(n,19)'",
                    core._vfr_flag(), "vfr", "-c:v", "mpeg4", str(vfr)], check=True)
    clip = reread.read(str(vfr), 0.1, 1.9, tmp_path, fps=10)
    assert [t for _, t in clip.frames] == [0.5, 1.2, 1.8]


def test_old_sdk_audio_fallback(server, movie, monkeypatch):
    monkeypatch.setattr(server, "AudioContent", None)
    result = server.listen_audio(str(movie), 0, 1)
    assert "mono WAV" in result[-1]
    saved = next(server._out_dir_for(str(movie)).glob("clip_*.wav"))
    assert str(saved) in result[-1]
    assert saved.read_bytes().startswith(b"RIFF")


@pytest.mark.parametrize("command", ["read", "listen"])
def test_cli_revisit(command, movie, tmp_path, monkeypatch, capsys):
    from claude_real_video import cli
    out = tmp_path / command
    argv = ["crv", command, str(movie), "--from", "0:01.125", "--to", "2.125", "-o", str(out)]
    if command == "read":
        argv += ["--audio", "--fps", "4", "--width", "120", "--crop", "10", "20", "80", "80"]
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    assert "[1.125, 2.125)" in capsys.readouterr().out
    name = "frames.json" if command == "read" else "audio.json"
    data = json.loads((out / name).read_text(encoding="utf-8"))
    assert data["source_start_sec"] == 1.125
    assert data["source_end_sec"] == 2.125
    assert (out / data["audio"]).is_file()
    if command == "read":
        assert [f["timestamp_sec"] for f in data["frames"]] == [1.2, 1.4, 1.7, 1.9]
        with Image.open(out / "frames" / data["frames"][0]["file"]) as im:
            assert im.size == (120, 120)
    else:
        assert not (out / "frames").exists()
    with pytest.raises(SystemExit, match="2"):
        cli.main()
    assert "not empty" in capsys.readouterr().err
