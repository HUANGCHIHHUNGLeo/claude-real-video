"""Downloads with block_private=True, end to end through the real yt-dlp.

yt-dlp runs as its own process and talks to a GuardProxy in this one, so the table
that answers instead of DNS covers everything it asks for. What must stay out of
reach is a real listener on this machine that notes every connection, also those
that another program makes: "refused" always means that it saw none.
"""
import asyncio
import importlib.util
import io
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request

import pytest

from claude_real_video import core, netguard
from test_netguard import PUBLIC, PUBLIC2, FakeNet, Listener

VIDEO = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 5000


def _reply(body=b"", kind="text/html", status="200 OK", extra=""):
    body = body.encode() if isinstance(body, str) else body
    return (f"HTTP/1.1 {status}\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\n"
            f"{extra}\r\n").encode() + body


def _redirect(url, status="302 Found"):
    return _reply(status=status, extra=f"Location: {url}\r\n")


def _path(request):
    return bytes(request).split(b" ")[1].decode()


@pytest.fixture
def net(monkeypatch, tmp_path):
    fake = FakeNet()
    monkeypatch.setattr(netguard, "_getaddrinfo", fake.getaddrinfo)
    monkeypatch.setattr(netguard, "_connect", fake.connect)
    fake.names["public.test"] = [PUBLIC]
    # nothing from the machine that runs the tests: neither its proxy settings ...
    monkeypatch.setattr(urllib.request, "getproxies", dict)
    for name in [n for n in os.environ if n.lower().endswith("_proxy")]:
        monkeypatch.delenv(name)
    # ... nor its yt-dlp config (an empty file here ends yt-dlp's search for one)
    config = tmp_path / "config" / "yt-dlp"
    config.mkdir(parents=True)
    (config / "config").write_text("", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return fake


@pytest.fixture
def ytdlp_config(net, tmp_path):
    """Call it with the text of the yt-dlp config, which is empty until then."""
    return lambda text: (tmp_path / "config" / "yt-dlp" / "config").write_text(text, encoding="utf-8")


@pytest.fixture
def internal():
    """A server on this machine that a guarded download must not reach."""
    with Listener() as listener:
        yield listener


@pytest.fixture
def public(net):
    """The server behind public.test. Set `public.pages`, a dict of path -> reply."""
    with Listener(lambda request, sock: listener.pages[_path(request)]) as listener:
        listener.pages = {}
        net.routes[PUBLIC] = listener.port
        yield listener


@pytest.fixture
def upstream(net):
    """The HTTP proxy a network makes its users go through. It answers for every
    address, with what `upstream.pages` says, and notes the addresses in `upstream.targets`."""
    def answer(request, sock):
        method, target, _ = bytes(request).decode().split(" ", 2)
        assert method == "CONNECT"
        listener.targets.append(target)
        sock.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        inside = b""
        while b"\r\n\r\n" not in inside:
            inside += sock.recv(65536)
        return listener.pages[_path(inside)]

    with Listener(answer) as listener:
        listener.pages, listener.targets = {}, []
        yield listener


@pytest.fixture(params=["executable", "module"])
def ytdlp(request, monkeypatch, tmp_path):
    """Both ways to run yt-dlp: from PATH, or as a module when it is not there."""
    if request.param == "module":
        monkeypatch.setenv("PATH", str(tmp_path / "no-programs-here"))
        assert not core._have("yt-dlp")


class Downloaded(Exception):
    """process() got its video. Stops there, so these tests need no ffmpeg."""


@pytest.fixture
def stop_after_download(monkeypatch):
    def stop(video, **kwargs):
        raise Downloaded(video)
    monkeypatch.setattr(core, "_duration", stop)


@pytest.fixture
def proxies(monkeypatch):
    """Every GuardProxy that gets started."""
    started = []
    enter = netguard.GuardProxy.__enter__
    monkeypatch.setattr(netguard.GuardProxy, "__enter__",
                        lambda self: started.append(self) or enter(self))
    return started


def _assert_refused(url, out, internal, **options):
    with pytest.raises((netguard.Refused, RuntimeError)) as refusal:
        core.process(url, str(out), block_private=True, **{"do_transcribe": False, **options})
    assert internal.requests == []   # comes first: a download that fails may have connected before that
    assert isinstance(refusal.value, netguard.Refused), refusal.value
    assert "CRV_MCP_ALLOW_PRIVATE_IPS" in str(refusal.value)
    return refusal.value


def _need_ytdlp():
    if not core._have("yt-dlp"):
        pytest.skip("yt-dlp is not on PATH, and only the executable reads its config")


def _need_ffmpeg():
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg not installed")


@pytest.fixture
def clip(tmp_path):
    """The bytes of a real video, two seconds long."""
    _need_ffmpeg()
    path = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=5",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return path.read_bytes()


# --- off by default ---------------------------------------------------------

def test_without_the_flag_yt_dlp_is_run_exactly_as_before(tmp_path, monkeypatch, proxies):
    """Every command of a download that needs all of its retries, spelled out. The
    stand-in takes the command only, so passing an environment would fail too."""
    url, dest = "https://public.test/v", os.path.join(str(tmp_path / "out"), "source.mp4")
    calls = []

    def run(cmd):
        calls.append(cmd)
        out = json.dumps({"subtitles": {"en": []}}) if "-J" in cmd else ""
        return subprocess.CompletedProcess(cmd, 1, out, "ERROR: Unable to download video subtitles")

    monkeypatch.setattr(core, "_have", lambda tool: True)
    monkeypatch.setattr(core, "_run", run)
    with pytest.raises(RuntimeError, match="Download failed"):
        core.process(url, str(tmp_path / "out"), cookies="ck.txt", cookies_from_browser="firefox",
                     ytdlp_args=["-S", "res:720"])
    plain = ["yt-dlp", url, "-o", dest, "--merge-output-format", "mp4", "--no-warnings", "-q"]
    assert calls == [
        ["yt-dlp", "-J", "--skip-download", "--no-warnings", url],
        [*plain, "--write-subs", "--write-auto-subs", "--sub-langs", "en", "-S", "res:720"],
        [*plain, "-S", "res:720"],
        [*plain, "-S", "res:720", "--cookies-from-browser", "firefox"],
        [*plain, "-S", "res:720", "--cookies", "ck.txt"],
        ["yt-dlp", "--version"],
    ]
    assert proxies == []


def test_a_local_file_needs_no_proxy(tmp_path, stop_after_download, proxies):
    source = tmp_path / "clip.mp4"
    source.write_bytes(VIDEO)
    with pytest.raises(Downloaded):
        core.process(str(source), str(tmp_path / "out"), block_private=True)
    assert proxies == []


# --- refused ----------------------------------------------------------------

@pytest.mark.parametrize("host", ["internal.test", "127.0.0.1"])
def test_private_url_is_refused_before_anything_happens(net, internal, tmp_path, proxies, host):
    net.names["internal.test"] = ["127.0.0.1"]
    earlier = tmp_path / "out" / "MANIFEST.txt"
    earlier.parent.mkdir()
    earlier.write_text("the analysis from last time", encoding="utf-8")
    refusal = _assert_refused(f"http://{host}:{internal.port}/v", earlier.parent, internal, overwrite=True)
    assert (refusal.host, refusal.address) == (host, "127.0.0.1")
    assert proxies == []
    assert earlier.exists()


def test_name_that_turns_private_after_the_first_check(net, internal, tmp_path, ytdlp):
    net.names["flips.test"] = [[PUBLIC], ["127.0.0.1"]]
    refusal = _assert_refused(f"http://flips.test:{internal.port}/v", tmp_path / "out", internal)
    assert refusal.host == "flips.test"
    assert net.dialled == []


@pytest.mark.parametrize("status", ["301 Moved Permanently", "302 Found", "307 Temporary Redirect",
                                    "308 Permanent Redirect"])
def test_redirect_to_a_private_address(net, public, internal, tmp_path, status):
    public.pages = {"/v": _redirect(f"http://127.0.0.1:{internal.port}/x", status)}
    refusal = _assert_refused("http://public.test/v", tmp_path / "out", internal)
    assert refusal.host == "127.0.0.1"
    assert len(public.requests) == 1


def test_two_redirects_to_a_private_address(net, public, internal, tmp_path, ytdlp):
    public.pages = {"/v": _redirect("http://public.test/next"),
                    "/next": _redirect(f"http://127.0.0.1:{internal.port}/x")}
    _assert_refused("http://public.test/v", tmp_path / "out", internal)
    assert [_path(r) for r in public.requests] == ["/v", "/next"]


@pytest.mark.parametrize("page", [
    '<html><head><meta http-equiv="refresh" content="0;url={url}"></head></html>',
    '<html><head><title>t</title></head><body><video src="{url}"></video></body></html>',
], ids=["meta refresh", "video tag"])
def test_page_that_names_a_private_address(net, public, internal, tmp_path, page):
    public.pages = {"/v": _reply(page.format(url=f"http://127.0.0.1:{internal.port}/v.mp4"))}
    _assert_refused("http://public.test/v", tmp_path / "out", internal)
    assert public.requests


HLS = "application/vnd.apple.mpegurl"


def _playlist(*urls, tags=(), end=("#EXT-X-ENDLIST",)):
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2", "#EXT-X-MEDIA-SEQUENCE:0", *tags]
    for url in urls:
        lines += ["#EXTINF:2.0,", url]
    return _reply("\n".join([*lines, *end, ""]), HLS)


# yt-dlp cannot decrypt this kind and leaves the whole playlist to ffmpeg.
FOR_FFMPEG = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="http://public.test/key"'


@pytest.mark.parametrize("downloader", ["native", "ffmpeg"])
def test_playlist_with_private_segments(net, public, internal, tmp_path, downloader):
    """yt-dlp hands some playlists to ffmpeg, which would open connections of its own."""
    if downloader == "ffmpeg":
        _need_ffmpeg()
    public.pages = {"/v.m3u8": _playlist(*(f"http://127.0.0.1:{internal.port}/{n}.ts" for n in range(2)),
                                         tags=[FOR_FFMPEG] if downloader == "ffmpeg" else []),
                    "/key": _reply(b"k" * 16)}
    _assert_refused("http://public.test/v.m3u8", tmp_path / "out", internal)
    assert public.requests


def test_the_subtitle_lookup_before_the_download_is_covered(net, internal, tmp_path, monkeypatch):
    net.names["flips.test"] = [[PUBLIC], ["127.0.0.1"]]
    commands, run = [], core._run
    monkeypatch.setattr(core, "_run", lambda cmd, **kw: commands.append(cmd) or run(cmd, **kw))
    _assert_refused(f"http://flips.test:{internal.port}/v", tmp_path / "out", internal, do_transcribe=True)
    assert "-J" in commands[0] and "--proxy" in commands[0]
    assert len(net.lookups) == 3   # the check of the URL, the lookup, the download


@pytest.mark.parametrize("variable,value", [("NO_PROXY", "*"), ("no_proxy", "127.0.0.1")])
@pytest.mark.parametrize("through", ["yt-dlp", "ffmpeg", "douyin"])
def test_proxy_exceptions_in_the_environment_do_not_apply(net, public, internal, tmp_path, monkeypatch,
                                                          through, variable, value):
    monkeypatch.setenv(variable, value)
    target = f"http://127.0.0.1:{internal.port}/x.ts"   # ffmpeg opens known extensions only
    public.pages = {"/v.m3u8": _playlist(target, tags=[FOR_FFMPEG]), "/key": _reply(b"k" * 16),
                    "/v": _redirect(target), "/v?from=v.douyin.com": _redirect(target)}
    if through == "ffmpeg":
        _need_ffmpeg()
    path = {"yt-dlp": "/v", "ffmpeg": "/v.m3u8", "douyin": "/v?from=v.douyin.com"}[through]
    _assert_refused(f"http://public.test{path}", tmp_path / "out", internal)
    assert public.requests


# --- only yt-dlp itself downloads -------------------------------------------

@pytest.mark.parametrize("where", ["config", "ytdlp_args"])
@pytest.mark.parametrize("options,curlrc", [
    (["--downloader", "curl", "--downloader-args", "curl:--noproxy '*'"], ""),
    (["--downloader", "http:curl", "--downloader-args", "--noproxy '*'"], ""),
    (["--downloader", "curl"], 'noproxy = "*"'),
], ids=["options for curl", "a downloader for http only", "curl's own config"])
def test_a_downloader_of_the_user_cannot_go_around_the_proxy(net, public, internal, ytdlp_config, tmp_path,
                                                             monkeypatch, options, curlrc, where):
    """What it is told there comes after the proxy that yt-dlp tells it to use."""
    if where == "config":
        _need_ytdlp()
    if not shutil.which("curl"):
        pytest.skip("curl not installed")
    monkeypatch.setenv("CURL_HOME", str(tmp_path))
    (tmp_path / ".curlrc").write_text(curlrc, encoding="utf-8")
    ytdlp_config(shlex.join(options) if where == "config" else "")
    public.pages = {"/v": _reply("<html><head><title>t</title></head><body>"
                                 f'<video src="http://127.0.0.1:{internal.port}/v.mp4"></video></body></html>')}
    _assert_refused("http://public.test/v", tmp_path / "out", internal,
                    ytdlp_args=options if where == "ytdlp_args" else None)
    assert public.requests


@pytest.mark.parametrize("key", ["ffmpeg_i", "ffmpeg_i1"])
def test_options_for_ffmpeg_in_the_config_cannot_replace_the_proxy(net, public, internal, ytdlp_config, tmp_path,
                                                                   key):
    _need_ffmpeg()
    _need_ytdlp()
    ytdlp_config(f'--downloader-args "{key}:-http_proxy http://127.0.0.1:{internal.port}"')
    public.pages = {"/v.m3u8": _playlist("http://public.test/0.ts", tags=[FOR_FFMPEG]),
                    "/key": _reply(b"k" * 16), "/0.ts": _reply(VIDEO, "video/mp2t")}
    with pytest.raises((RuntimeError, netguard.Refused)):
        core.process("http://public.test/v.m3u8", str(tmp_path / "out"), do_transcribe=False, block_private=True)
    assert public.requests and internal.requests == []


def _live(best):
    """The pages of a live stream. A playlist without an end is one, and yt-dlp takes the best of the
    playlists that the first one names. ffmpeg gets it, whatever yt-dlp is told about downloaders."""
    return {"/v.m3u8": _reply("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=160x120\nlow.m3u8\n"
                              f"#EXT-X-STREAM-INF:BANDWIDTH=9000,RESOLUTION=1920x1080\n{best}\n", HLS),
            "/low.m3u8": _playlist("http://public.test/0.ts", end=())}


@pytest.mark.parametrize("executable", [True, False])
@pytest.mark.parametrize("best", ["rtmp://127.0.0.1:{}/app/x", "tcp://127.0.0.1:{}", "httpproxy://127.0.0.1:{}/x"])
def test_live_stream_over_another_protocol(net, public, internal, tmp_path, monkeypatch, best, executable):
    """ffmpeg would connect to these directly."""
    _need_ffmpeg()
    have = core._have
    monkeypatch.setattr(core, "_have", lambda tool: have(tool) and (executable or tool != "yt-dlp"))
    public.pages = _live(best.format(internal.port))
    refusal = _assert_refused("http://public.test/v.m3u8", tmp_path / "out", internal)
    assert "yt-dlp leaves this download to ffmpeg" in str(refusal)


def test_live_stream_with_nothing_private_in_it(net, public, internal, tmp_path):
    """Refused all the same: nobody but ffmpeg knows where it connects, and that can change on the way."""
    _need_ffmpeg()
    public.pages = _live("low.m3u8")
    refusal = _assert_refused("http://public.test/v.m3u8", tmp_path / "out", internal)
    assert "live streams" in str(refusal)


@pytest.mark.parametrize("asked_for_by", ["the site", "the config", "ytdlp_args"])
def test_part_of_a_video(net, public, internal, ytdlp_config, site, tmp_path, asked_for_by):
    """yt-dlp lets ffmpeg cut it out on the way down. The extractor for YouTube clips asks for that."""
    _need_ffmpeg()
    section = "'section_start': 0, 'section_end': 1" if asked_for_by == "the site" else ""
    site(f"return {{'id': 'v', 'title': 'v', 'url': 'http://public.test/v.mp4', 'ext': 'mp4', {section}}}")
    if asked_for_by == "the config":
        _need_ytdlp()
        ytdlp_config("--download-sections '*0-1'")
    public.pages = {"/v.mp4": _reply(VIDEO, "video/mp4")}
    refusal = _assert_refused("http://public.test/site", tmp_path / "out", internal,
                              ytdlp_args=["--download-sections", "*0-1"] if asked_for_by == "ytdlp_args" else None)
    assert "YouTube clips and --download-sections in its config" in str(refusal)


def test_live_stream_that_is_a_file_on_this_machine(net, public, internal, clip, tmp_path):
    """ffmpeg would read it, and the frames would show what is in it."""
    public.pages = _live((tmp_path / "clip.mp4").as_uri())
    _assert_refused("http://public.test/v.m3u8", tmp_path / "out", internal)


@pytest.mark.parametrize("config", ["", "--check-formats", "--check-all-formats"])
def test_playlist_for_ffmpeg_with_a_segment_over_another_protocol(net, public, internal, ytdlp_config, tmp_path,
                                                                  config):
    """The playlist itself comes from a public address over http. With --check-formats yt-dlp would try it
    out before it downloads, and forget for that what it was told about downloaders."""
    _need_ffmpeg()
    if config:
        _need_ytdlp()
    ytdlp_config(config)
    public.pages = {"/v.m3u8": _playlist(f"httpproxy://127.0.0.1:{internal.port}/0.ts", tags=[FOR_FFMPEG]),
                    "/key": _reply(b"k" * 16)}
    _assert_refused("http://public.test/v.m3u8", tmp_path / "out", internal)


@pytest.fixture
def site(tmp_path, monkeypatch):
    """Gives yt-dlp an extractor for http://public.test/site. Call it with the lines of that."""
    plugin = tmp_path / "plugins" / "yt_dlp_plugins" / "extractor" / "crvtest.py"
    plugin.parent.mkdir(parents=True)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "plugins"))
    return lambda *body: plugin.write_text("\n        ".join([
        "from yt_dlp.extractor.common import InfoExtractor\n\n\n"
        "class CrvTestIE(InfoExtractor):\n"
        "    _VALID_URL = r'http://public\\.test/site'\n\n"
        "    def _real_extract(self, url):", *body]), encoding="utf-8")


@pytest.mark.parametrize("executable", [True, False])
def test_format_that_the_site_wants_tried_out(net, public, internal, site, tmp_path, monkeypatch, executable):
    """The extractors for YouTube, TikTok and a few others can ask for that. No config is needed for it."""
    _need_ffmpeg()
    have = core._have
    monkeypatch.setattr(core, "_have", lambda tool: have(tool) and (executable or tool != "yt-dlp"))
    site("return {'id': 'v', 'title': 'v', 'formats': [{'url': 'http://public.test/v.m3u8', 'ext': 'mp4', "
         "'protocol': 'm3u8_native', '__needs_testing': True}]}")
    public.pages = {"/v.m3u8": _playlist(f"httpproxy://127.0.0.1:{internal.port}/0.ts", tags=[FOR_FFMPEG]),
                    "/key": _reply(b"k" * 16)}
    _assert_refused("http://public.test/site", tmp_path / "out", internal)


@pytest.fixture
def rtmpdump(tmp_path, monkeypatch):
    """A program of that name on PATH, and the file that is there once it was started."""
    if os.name == "nt":
        pytest.skip("a script cannot be a program there")
    folder = tmp_path / "rtmpdump"
    folder.mkdir()
    program = folder / "rtmpdump"
    program.write_text(f"#!/bin/sh\n: > {shlex.quote(str(folder / 'started'))}\n", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return folder / "started"


@pytest.mark.parametrize("scheme", ["rtmp", "rtmpe", "RTMPE"])   # capitals make it another protocol to yt-dlp
@pytest.mark.parametrize("where", ["page", "page, no ffmpeg", "subtitles", "second choice"])
def test_rtmp_is_not_left_to_rtmpdump(net, public, ytdlp_config, tmp_path, monkeypatch, rtmpdump, where, scheme):
    if where == "page, no ffmpeg":
        monkeypatch.setenv("PATH", str(rtmpdump.parent))   # what yt-dlp cannot give to ffmpeg goes to rtmpdump
    else:
        _need_ffmpeg()
    url = f"{scheme}://127.0.0.1:1/app/x"
    page = "<html><head><title>t</title></head><body><video>{}</video></body></html>"
    if where.startswith("page"):
        public.pages = {"/v": _reply(page.format(f'<source src="{url}.flv">'))}
    elif where == "subtitles":
        public.pages = {"/v": _reply('#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="e",LANGUAGE="en",'
                                     f'URI="{url}.vtt"\n#EXT-X-STREAM-INF:BANDWIDTH=1000,SUBTITLES="s"\nlow.m3u8\n', HLS),
                        "/low.m3u8": _playlist("http://public.test/0.ts"), "/0.ts": _reply(VIDEO, "video/mp2t")}
    else:
        _need_ytdlp()
        ytdlp_config("--check-formats")   # by itself yt-dlp would find the first one gone and take the other
        public.pages = {"/v": _reply(page.format(f'<source src="gone.mp4"><source src="{url}.flv">')),
                        "/gone.mp4": _reply(status="404 Not Found")}
    with pytest.raises((RuntimeError, netguard.Refused)) as failure:
        core.process("http://public.test/v", str(tmp_path / "out"), do_transcribe=where == "subtitles",
                     block_private=True)
    assert public.requests and not rtmpdump.exists()
    if where == "page" and scheme != "RTMPE":
        assert "yt-dlp leaves this download to ffmpeg" in str(failure.value)


@pytest.mark.parametrize("executable", [True, False])
def test_rtmpdump_where_nothing_can_stand_in_for_it(net, public, ytdlp_config, tmp_path, monkeypatch, rtmpdump,
                                                    executable):
    """On Windows only an .exe could, and a program there also finds one in the folder of its own file, which
    does not have to be on PATH. The config still counts when there is a yt-dlp that reads it."""
    _need_ffmpeg()
    if executable:
        _need_ytdlp()
    which, not_on_path = shutil.which, ["rtmpdump"] if executable else ["rtmpdump", "yt-dlp"]
    monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs:
                        None if name in not_on_path else which(name, *args, **kwargs))
    ytdlp_config("--user-agent from-config")
    url = "http://public.test/v"
    public.pages = {"/v": _reply("<html><head><title>t</title></head><body><video>"
                                 '<source src="RTMPE://127.0.0.1:1/app/x.flv"></video></body></html>')}
    with netguard.GuardProxy() as proxy, monkeypatch.context() as windows:
        windows.setattr(core.os, "name", "nt")
        done = core._run_ytdlp([url, "-o", str(tmp_path / "v")], proxy.url, url)
    assert public.requests and not rtmpdump.exists()
    assert "ffmpeg exited with code" in done.stderr   # which fetch_video() has an answer for
    assert all((b"User-Agent: from-config" in request) == executable for request in public.requests)


@pytest.mark.parametrize("player", ["mplayer", "mpv"])
def test_older_versions_do_not_get_to_a_player_either(net, rtmpdump, monkeypatch, player):
    """Up to 2026.06.09, yt-dlp leaves rtsp:// and mms:// to one of these. Here it is only asked what
    would run under that name, because the version that the tests run with may know neither protocol."""
    rtmpdump.with_name("rtmpdump").rename(rtmpdump.with_name(player))
    found = []

    def run(cmd, env):
        found.append(shutil.which(player, path=env["PATH"]))
        subprocess.run([found[0], "rtsp://127.0.0.1:1/x"])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(core, "_run", run)
    core.remote_subtitle_lang("http://public.test/v", proxy="http://127.0.0.1:9")
    assert found[0] and not rtmpdump.exists()


def test_path_with_a_relative_folder(net, rtmpdump, monkeypatch):
    """What stands in for rtmpdump is a link, and the link is in another folder."""
    program = rtmpdump.with_name("false")
    program.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.chdir(rtmpdump.parent)
    monkeypatch.setenv("PATH", os.environ["PATH"].replace(str(rtmpdump.parent), ".", 1))
    found = []

    def run(cmd, env):
        found.append(shutil.which("rtmpdump", path=env["PATH"]))
        subprocess.run(["rtmpdump"], env=env)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(core, "_run", run)
    core.remote_subtitle_lang("http://public.test/v", proxy="http://127.0.0.1:9")
    assert os.path.isabs(found[0]) and not rtmpdump.exists()


# --- a config that does not go with the check -------------------------------

@pytest.fixture
def earlier(tmp_path):
    """The analysis from last time in the folder that the next one goes to."""
    manifest = tmp_path / "out" / "MANIFEST.txt"
    manifest.parent.mkdir()
    manifest.write_text("the analysis from last time", encoding="utf-8")
    yield manifest
    assert manifest.exists()


CONFIG_REFUSED = "Refused: the yt-dlp config on this machine does not go with the check"


@pytest.mark.parametrize("past,config", [
    ("proxy", "--proxy http://{}\n--"),   # which is asked for any address then, and nobody has looked at it
    ("ffmpeg", "--retries 3\n--"),
    ("curl", "--downloader curl\n--downloader-args \"curl:--noproxy '*'\"\n--"),
])
def test_config_that_ends_the_options(net, public, internal, ytdlp_config, tmp_path, monkeypatch, earlier,
                                      past, config):
    """yt-dlp takes everything after a -- for a URL, and what crv tells it comes later."""
    _need_ytdlp()
    if past != "proxy" and not shutil.which(past):
        pytest.skip(f"{past} not installed")
    monkeypatch.chdir(tmp_path)   # that is where it puts the video then
    private = f"127.0.0.1:{internal.port}"
    ytdlp_config(config.format(private))
    public.pages = {"/ffmpeg": _playlist(f"httpproxy://{private}/0.ts", tags=[FOR_FFMPEG]), "/key": _reply(b"k" * 16),
                    "/curl": _reply("<html><head><title>t</title></head><body>"
                                    f'<video src="http://{private}/v.mp4"></video></body></html>')}
    refusal = _assert_refused(f"http://public.test/{past}", earlier.parent, internal, overwrite=True)
    assert str(refusal).startswith(CONFIG_REFUSED)


def test_config_that_opens_files(net, public, internal, ytdlp_config, clip, tmp_path, earlier):
    """A public page can then name one on this machine, and the frames show what is in it."""
    _need_ytdlp()
    ytdlp_config("--enable-file-urls")
    public.pages = {"/v": _reply("<html><head><title>t</title></head><body>"
                                 f'<video src="{(tmp_path / "clip.mp4").as_uri()}"></video></body></html>')}
    refusal = _assert_refused("http://public.test/v", earlier.parent, internal, overwrite=True)
    assert str(refusal).startswith(CONFIG_REFUSED)


def test_config_that_names_a_proxy_in_a_header(net, public, internal, ytdlp_config, tmp_path, earlier):
    """yt-dlp uses this one among its own parts. It counts more than --proxy and does not get sent."""
    _need_ytdlp()
    ytdlp_config(f"--add-headers 'Ytdl-Request-Proxy: http://127.0.0.1:{internal.port}'")
    refusal = _assert_refused("http://public.test/v", earlier.parent, internal, overwrite=True)
    assert str(refusal).startswith(CONFIG_REFUSED)


@pytest.fixture
def installed_apart(net, tmp_path, monkeypatch):
    """Puts a yt-dlp on PATH that has a Python of its own, as from Homebrew or pipx. Call it with the text
    of a yt-dlp.conf in the folder its package is in. It reads that one too, and crv cannot tell where it is."""
    folder = tmp_path / "apart"
    folder.mkdir()
    try:
        (folder / "yt_dlp").symlink_to(os.path.dirname(importlib.util.find_spec("yt_dlp").origin))
    except OSError:
        pytest.skip("no permission to make a link")
    program = tmp_path / "bin" / "yt-dlp"
    program.parent.mkdir()
    program.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(folder)!r})\n"
                       "import yt_dlp\nyt_dlp.main()\n", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    return lambda text: (folder / "yt-dlp.conf").write_text(text, encoding="utf-8")


def test_config_that_only_yt_dlp_finds_is_not_read(net, public, internal, ytdlp_config, installed_apart, clip, tmp_path,
                                                   stop_after_download):
    """The one that crv finds counts as before."""
    if os.name == "nt":
        pytest.skip("a script cannot be a program there")
    installed_apart("--enable-file-urls\n--user-agent apart")
    ytdlp_config("--user-agent usual")
    log = subprocess.run(["yt-dlp", "--verbose", "--list-impersonate-targets"], capture_output=True, text=True).stderr
    assert "'--user-agent', 'apart'" in log   # by itself it does read it
    page = '<html><head><title>t</title></head><body><video src="{}"></video></body></html>'
    public.pages = {"/v": _reply(page.format((tmp_path / "clip.mp4").as_uri())),
                    "/w": _reply(page.format("http://public.test/v.mp4")), "/v.mp4": _reply(VIDEO, "video/mp4")}
    with pytest.raises(RuntimeError, match="file:// URLs are disabled"):
        core.process("http://public.test/v", str(tmp_path / "out"), do_transcribe=False, block_private=True)
    with pytest.raises(Downloaded):
        core.process("http://public.test/w", str(tmp_path / "out-2"), do_transcribe=False, block_private=True)
    assert all(b"User-Agent: usual" in request for request in public.requests)


def test_config_that_gives_another_meaning_to_ignore_config(net, public, internal, ytdlp_config, installed_apart, clip,
                                                            tmp_path, earlier):
    """That option is what keeps yt-dlp from the config that only it finds."""
    if os.name == "nt":
        pytest.skip("a script cannot be a program there")
    installed_apart("--enable-file-urls")
    ytdlp_config("--alias ignore-config --no-playlist")
    public.pages = {"/v": _reply("<html><head><title>t</title></head><body>"
                                 f'<video src="{(tmp_path / "clip.mp4").as_uri()}"></video></body></html>')}
    refusal = _assert_refused("http://public.test/v", earlier.parent, internal, overwrite=True)
    assert str(refusal).startswith(CONFIG_REFUSED)


@pytest.mark.parametrize("config", ["http://public.test/other.mp4", "--batch-file {}", "--load-info-json {}"])
def test_config_that_names_another_video(net, public, internal, ytdlp_config, tmp_path, earlier, config):
    """yt-dlp gives up on two of them at once, or crv gets the wrong one (--load-info-json)."""
    _need_ytdlp()
    named = tmp_path / "named.txt"
    named.write_text(json.dumps({"id": "o", "title": "o", "url": "http://public.test/other.mp4", "ext": "mp4",
                                 "extractor": "generic", "extractor_key": "Generic"})
                     if "json" in config else "http://public.test/other.mp4", encoding="utf-8")
    ytdlp_config(config.format(shlex.quote(str(named))))
    public.pages = {f"/{name}.mp4": _reply(VIDEO, "video/mp4") for name in ("v", "other")}
    refusal = _assert_refused("http://public.test/v.mp4", earlier.parent, internal, overwrite=True)
    assert str(refusal).startswith(CONFIG_REFUSED) and public.requests == []


@pytest.mark.parametrize("config", ["ytdlp_config", "standalone_config"])
def test_the_rest_of_the_config_still_counts(net, public, tmp_path, stop_after_download, request, config):
    """The login that many sites want is usually there. What crv has an option of its own for is
    overridden and no reason to refuse."""
    _need_ytdlp()
    jar = tmp_path / "cookies.txt"
    jar.write_text("# Netscape HTTP Cookie File\npublic.test\tFALSE\t/\tFALSE\t0\tsession\tfrom-config\n",
                   encoding="utf-8")
    request.getfixturevalue(config)(
        f"--cookies {shlex.quote(str(jar))}\n--user-agent from-config  # and a comment\n"
        "--downloader curl\n--downloader http,m3u8:aria2c\n--downloader-args 'aria2c:-x 8'\n--check-formats\n"
        "--source-address ::1\n--geo-verification-proxy http://127.0.0.1:1\n-f 'bv*+ba/b'\n-S res:720\n--no-playlist\n"
        "--js-runtimes node\n--extractor-args 'youtube:player_client=default'\n--retries 3")
    public.pages = {"/v.mp4": _reply(VIDEO, "video/mp4")}
    with pytest.raises(Downloaded):
        core.process("http://public.test/v.mp4", str(tmp_path / "out"), do_transcribe=False, block_private=True)
    assert public.requests
    for request in public.requests:
        assert b"session=from-config" in request and b"User-Agent: from-config" in request


# --- the same from a caller of process() ------------------------------------

@pytest.mark.parametrize("executable", [True, False])
@pytest.mark.parametrize("past,options", [
    ("proxy", ["-o", "%(id)s.%(ext)s", "--proxy", "http://{}", "--"]),   # crv's own -o is for one video only
    ("proxy", ["--add-headers", "Ytdl-Request-Proxy: http://{}"]),
    ("ffmpeg", ["-o", "%(id)s.%(ext)s", "--"]),
    ("file", ["--enable-file-urls"]),
])
def test_ytdlp_args_that_do_not_go_with_the_check(net, public, internal, clip, tmp_path, monkeypatch, earlier,
                                                  stop_after_download, past, options, executable):
    """They can do the same as a config, and count without the executable too."""
    have = core._have
    monkeypatch.setattr(core, "_have", lambda tool: have(tool) and (executable or tool != "yt-dlp"))
    monkeypatch.chdir(tmp_path)   # that is where the videos go then
    private = f"127.0.0.1:{internal.port}"
    public.pages = {"/ffmpeg": _playlist(f"httpproxy://{private}/0.ts", tags=[FOR_FFMPEG]), "/key": _reply(b"k" * 16),
                    "/file": _reply("<html><head><title>t</title></head><body>"
                                    f'<video src="{(tmp_path / "clip.mp4").as_uri()}"></video></body></html>')}
    with pytest.raises((ValueError, RuntimeError, netguard.Refused)) as failure:
        core.process(f"http://public.test/{past}", str(earlier.parent), do_transcribe=False, overwrite=True,
                     block_private=True, ytdlp_args=[option.format(private) for option in options])
    assert internal.requests == []
    assert str(failure.value).startswith("ytdlp_args does not go with block_private=True, ")


def test_the_other_ytdlp_args_still_count(net, public, tmp_path, stop_after_download, ytdlp):
    """What crv has an option of its own for is overridden here as well."""
    public.pages = {"/v.mp4": _reply(VIDEO, "video/mp4")}
    with pytest.raises(Downloaded):
        core.process("http://public.test/v.mp4", str(tmp_path / "out"), do_transcribe=False, block_private=True,
                     ytdlp_args=["--user-agent", "from-the-caller", "--downloader", "curl", "--check-formats",
                                 "--proxy", "http://192.0.2.1:1", "-S", "res:720"])
    assert public.requests and all(b"User-Agent: from-the-caller" in request for request in public.requests)


@pytest.mark.parametrize("option", ["--no-config", "--ignore-conf", "--config-locations={}"])
def test_a_caller_that_does_not_want_the_config(net, public, ytdlp_config, tmp_path, stop_after_download, option):
    """crv names the config files to yt-dlp, and would then read them for this caller too."""
    _need_ytdlp()
    ytdlp_config("--user-agent from-config\n--enable-file-urls")
    (tmp_path / "own.conf").write_text("--ignore-config\n--referer http://from-the-caller.test/", encoding="utf-8")
    public.pages = {"/v.mp4": _reply(VIDEO, "video/mp4")}
    with pytest.raises(Downloaded):
        core.process("http://public.test/v.mp4", str(tmp_path / "out"), do_transcribe=False, block_private=True,
                     ytdlp_args=[option.format(tmp_path / "own.conf")])
    assert public.requests and not any(b"from-config" in request for request in public.requests)
    assert all((b"from-the-caller.test" in request) == ("{}" in option) for request in public.requests)


# --- the share-page fallback, which does not go through yt-dlp --------------

def test_fallback_download_is_covered(net, internal, tmp_path):
    net.names["flips.test"] = [[PUBLIC], ["127.0.0.1"]]
    _assert_refused(f"http://flips.test:{internal.port}/?x=v.douyin.com", tmp_path / "out", internal)
    assert len(net.lookups) == 3   # the check of the URL, yt-dlp, the fallback


@pytest.mark.parametrize("scheme", ["http", "ftp"])
def test_fallback_ignores_the_exceptions_of_the_system(net, public, internal, tmp_path, monkeypatch, scheme):
    """macOS and Windows keep their own list of hosts that go without a proxy."""
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: True)
    public.pages = {"/v.douyin.com": _redirect(f"{scheme}://127.0.0.1:{internal.port}/x")}
    with netguard.GuardProxy() as proxy:
        assert not core._fetch_douyin_fallback("http://public.test/v.douyin.com", str(tmp_path / "v.mp4"),
                                               proxy=proxy.url)
    assert len(public.requests) == 1
    assert internal.requests == []
    if scheme == "http":   # anything else is no request this proxy takes
        assert "CRV_MCP_ALLOW_PRIVATE_IPS" in str(proxy.refused)


def test_fallback_fetches_the_share_page_through_the_proxy(net, public, tmp_path):
    net.names.update({"v.douyin.com": [PUBLIC], "www.iesdouyin.com": [PUBLIC2]})
    net.routes[PUBLIC2] = None   # https from here on; being dialled is all it takes
    public.pages = {"/abc/": _redirect("http://public.test/share/video/123/"),
                    "/share/video/123/": _reply("a page")}
    with netguard.GuardProxy() as proxy:
        core._fetch_douyin_fallback("http://v.douyin.com/abc/", str(tmp_path / "v.mp4"), proxy=proxy.url)
    assert net.dialled == [(PUBLIC, 80), (PUBLIC, 80), (PUBLIC2, 443)]


@pytest.mark.parametrize("scheme", ["file", "FILE"])
def test_fallback_does_not_read_a_file_on_this_machine(tmp_path, monkeypatch, scheme):
    private = tmp_path / "private.mp4"
    private.write_bytes(bytes(200_000))
    address = private.as_uri().replace("file", scheme, 1)
    page = f'<script>_ROUTER_DATA = {{"play_addr": {{"url_list": ["{address}"]}}}}</script>'
    guarded = netguard.opener

    class SharePage:
        def __init__(self, proxy):
            self.rest = guarded(proxy)

        def open(self, req, timeout):
            return io.BytesIO(page.encode()) if req.host == "www.iesdouyin.com" else self.rest.open(req, timeout=timeout)

    monkeypatch.setattr(netguard, "opener", SharePage)
    dest = tmp_path / "v.mp4"
    assert not core._fetch_douyin_fallback("https://www.douyin.com/video/123", str(dest), proxy="http://127.0.0.1:9")
    assert not dest.exists() or not dest.stat().st_size


@pytest.mark.parametrize("in_config,in_environment,expected", [
    (None, True, "environment"),
    ("proxy", False, "direct"),
    ("proxy", True, "environment"),
    ("''", True, "environment"),
])
def test_the_check_does_not_change_the_proxy_of_the_fallback(net, ytdlp_config, tmp_path, monkeypatch,
                                                             in_config, in_environment, expected):
    """It has never read the config of yt-dlp, only the settings of the machine."""
    used = []

    def server(name):
        def answer(request, sock):
            if request.startswith(b"CONNECT "):
                sock.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                request = sock.recv(65536)
            if b"iPhone" in request:   # the fallback introduces itself as one
                used.append(name)
            return _reply(status="404 Not Found")
        return Listener(answer)

    monkeypatch.setattr(urllib.request, "getproxies", urllib.request.getproxies_environment)
    monkeypatch.setenv("no_proxy", "unused.test")   # so that nothing asks for the system settings
    with server("config") as config, server("environment") as environment, server("direct") as direct:
        if in_config:
            ytdlp_config("--proxy " + in_config.replace("proxy", f"http://127.0.0.1:{config.port}"))
        if in_environment:
            for name in ("http_proxy", "https_proxy"):
                monkeypatch.setenv(name, f"http://127.0.0.1:{environment.port}")
        net.routes[PUBLIC] = direct.port
        for check, host in ((False, f"127.0.0.1:{direct.port}"), (True, "public.test")):
            monkeypatch.setattr(urllib.request, "_opener", None)   # it remembers the proxies of its first use
            with pytest.raises(RuntimeError, match="^Download failed"):
                core.process(f"http://{host}/?x=v.douyin.com", str(tmp_path / f"out-{check}"),
                             do_transcribe=False, block_private=check)
    assert used == [expected, expected]


def test_a_refusal_of_the_fallback_is_the_answer(net, internal, tmp_path, proxies):
    """yt-dlp failed for a reason of its own before that."""
    def page(request, sock):
        if b"iPhone" in request:
            return _redirect(f"http://127.0.0.1:{internal.port}/x")
        return _reply(status="404 Not Found")

    with Listener(page) as site:
        net.routes[PUBLIC] = site.port
        _assert_refused("http://public.test/?x=v.douyin.com", tmp_path / "out", internal)
    assert [proxy.refused is None for proxy in proxies] == [True, False]


def test_the_fallback_does_not_leave_out_a_proxy_crv_cannot_check_through(net, public, internal, tmp_path,
                                                                          ytdlp_config, monkeypatch):
    """The config tells yt-dlp to do without the proxy of the machine, but not the fallback."""
    if not core._have("yt-dlp"):
        pytest.skip("without the executable crv does not use the config")
    ytdlp_config("--proxy ''")
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "socks5://127.0.0.1:1"})
    _assert_refused("http://public.test/?x=v.douyin.com", tmp_path / "out", internal)
    assert b"iPhone" not in b"".join(public.requests)


# --- what still works -------------------------------------------------------

def test_public_video_downloads(net, public, tmp_path, stop_after_download, proxies, ytdlp):
    public.pages = {"/start": _redirect("http://public.test/v.mp4"), "/v.mp4": _reply(VIDEO, "video/mp4")}
    with pytest.raises(Downloaded) as done:
        core.process("http://public.test/start", str(tmp_path / "out"), do_transcribe=False,
                     block_private=True)
    with open(done.value.args[0], "rb") as f:
        assert f.read() == VIDEO
    assert len(proxies) == 1 and proxies[0].refused is None


@pytest.mark.parametrize("executable", [True, False])
def test_public_video_is_watched_from_end_to_end(net, public, clip, tmp_path, monkeypatch, executable):
    have = core._have
    monkeypatch.setattr(core, "_have", lambda tool: have(tool) and (executable or tool != "yt-dlp"))
    public.pages = {"/v.mp4": _reply(clip, "video/mp4")}
    result = core.process("http://public.test/v.mp4", str(tmp_path / "out"), do_transcribe=False,
                          block_private=True)
    assert result.duration == 2 and result.frame_count


@pytest.mark.parametrize("executable", [True, False])
@pytest.mark.parametrize("kind", ["hls", "encrypted hls", "dash"])
def test_public_stream_is_watched_from_end_to_end(net, public, tmp_path, monkeypatch, proxies, kind, executable):
    """The ordinary kinds, which yt-dlp downloads and decrypts without ffmpeg."""
    _need_ffmpeg()
    site = tmp_path / "site"
    site.mkdir()
    if kind == "dash":
        output, options = "v.mpd", ["-f", "dash", "-seg_duration", "1"]
    else:
        output, options = "v.m3u8", ["-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod",
                                     "-master_pl_name", "master.m3u8"]
    if kind == "encrypted hls":
        (site / "key").write_bytes(b"k" * 16)
        (tmp_path / "key-info").write_text(f"key\n{site / 'key'}\n", encoding="utf-8")
        options += ["-hls_key_info_file", str(tmp_path / "key-info")]
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=5",
                    "-f", "lavfi", "-i", "sine=duration=2", "-pix_fmt", "yuv420p", "-g", "5", *options, output],
                   check=True, cwd=site)
    kinds = {".m3u8": HLS, ".mpd": "application/dash+xml"}
    public.pages = {f"/{path.name}": _reply(path.read_bytes(), kinds.get(path.suffix, "application/octet-stream"))
                    for path in site.iterdir()}
    have = core._have
    monkeypatch.setattr(core, "_have", lambda tool: have(tool) and (executable or tool != "yt-dlp"))
    result = core.process(f"http://public.test/{'v.mpd' if kind == 'dash' else 'master.m3u8'}", str(tmp_path / "out"),
                          do_transcribe=False, block_private=True)
    assert result.duration == 2 and result.frame_count
    assert proxies[0].refused is None
    segments = [_path(request) for request in public.requests if ".m3u8" not in _path(request)]
    assert len(segments) >= 2 and ("/key" in segments) == (kind == "encrypted hls")


def test_a_refused_extra_does_not_spoil_a_finished_download(net, public, internal, tmp_path,
                                                            stop_after_download, proxies):
    public.pages = {"/v.m3u8": _playlist(f"http://127.0.0.1:{internal.port}/0.ts", "http://public.test/1.ts"),
                    "/1.ts": _reply(VIDEO, "video/mp2t")}
    with pytest.raises(Downloaded):
        core.process("http://public.test/v.m3u8", str(tmp_path / "out"), do_transcribe=False,
                     block_private=True)
    assert proxies[0].refused and internal.requests == []


def test_a_failed_download_keeps_its_own_reason(net, public, tmp_path):
    public.pages = {"/v": _reply("gone", status="404 Not Found")}
    with pytest.raises(RuntimeError, match="(?s)Download failed.*404"):
        core.process("http://public.test/v", str(tmp_path / "out"), do_transcribe=False, block_private=True)


def test_every_attempt_goes_to_the_proxy_whatever_the_options_say(net, tmp_path, monkeypatch, ytdlp):
    """The proxy comes last, behind the caller's own arguments and the cookie retries. And no
    attempt lets yt-dlp try formats out."""
    commands = []

    def run(cmd, env=None):
        if "--version" not in cmd:
            commands.append(cmd)
            assert [v for k, v in env.items() if k.lower().endswith("_proxy")] == ["http://127.0.0.1:9"] * 3
            assert env["CRV_TEST"] == "kept"
        return subprocess.CompletedProcess(cmd, 1, "", "ERROR: Unable to download video subtitles")

    monkeypatch.setattr(core, "_run", run)
    monkeypatch.setenv("CRV_TEST", "kept")
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("HTTPS_PROXY", "http://192.0.2.1:1")
    with pytest.raises(RuntimeError):
        core.fetch_video("http://public.test/v", str(tmp_path), cookies="ck.txt", cookies_from_browser="firefox",
                         ytdlp_args=["--proxy", "http://192.0.2.1:1", "--geo-verification-proxy",
                                     "http://192.0.2.1:1"], sub_lang="en", proxy="http://127.0.0.1:9")
    assert len(commands) == 4
    assert all(cmd[-4:] == ["--proxy", "http://127.0.0.1:9", "--geo-verification-proxy", "http://127.0.0.1:9"]
               for cmd in commands)
    assert all("--no-check-formats" in cmd for cmd in commands)


@pytest.mark.parametrize("option", ["--force-ipv6", "--source-address ::1"])
def test_the_yt_dlp_config_cannot_cut_off_the_proxy(net, public, ytdlp_config, tmp_path, stop_after_download,
                                                    option):
    """127.0.0.1 is out of reach for a program that sticks to IPv6 addresses."""
    ytdlp_config(option)
    public.pages = {"/v.mp4": _reply(VIDEO, "video/mp4")}
    with pytest.raises(Downloaded):
        core.process("http://public.test/v.mp4", str(tmp_path / "out"), do_transcribe=False,
                     block_private=True)


def test_requests_for_geo_verification_are_covered(net, public, internal, ytdlp_config, site, tmp_path,
                                                   stop_after_download):
    """For these yt-dlp has a proxy setting of its own, which beats --proxy."""
    site("self._download_webpage('http://public.test/verify', 'v', headers=self.geo_verification_headers())",
         "return {'id': 'v', 'title': 'v', 'url': 'http://public.test/v.mp4', 'ext': 'mp4'}")
    ytdlp_config(f"--geo-verification-proxy http://127.0.0.1:{internal.port}")
    public.pages = {"/verify": _reply("fine"), "/v.mp4": _reply(VIDEO, "video/mp4")}
    with pytest.raises(Downloaded):
        core.process("http://public.test/site", str(tmp_path / "out"), do_transcribe=False, block_private=True)
    assert "/verify" in [_path(request) for request in public.requests]
    assert internal.requests == []


# --- behind another proxy ---------------------------------------------------

def video(request, sock):
    """The answer of a proxy that opens every tunnel, and of the site behind it."""
    if request.startswith(b"CONNECT "):
        sock.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        sock.recv(65536)
    return _reply(VIDEO, "video/mp4")


@pytest.mark.parametrize("in_config,in_environment,expected,without_config", [
    (None, True, "environment", "environment"),
    ("proxy", False, "config", "direct"),
    ("proxy", True, "config", "environment"),
    ("''", True, "direct", "environment"),
])
def test_the_check_does_not_change_the_proxy(net, ytdlp_config, tmp_path, monkeypatch, stop_after_download,
                                             ytdlp, in_config, in_environment, expected, without_config):
    """A download goes through the same proxy with and without the check. Without it,
    yt-dlp picks the proxy, or the Python API of yt-dlp does, which reads no config."""
    if not core._have("yt-dlp"):
        expected = without_config
    monkeypatch.setattr(urllib.request, "getproxies", urllib.request.getproxies_environment)
    monkeypatch.setenv("no_proxy", "unused.test")   # so that nothing asks for the system settings
    with Listener(video) as config, Listener(video) as environment, Listener(video) as direct:
        if in_config:
            ytdlp_config("--proxy " + in_config.replace("proxy", f"http://127.0.0.1:{config.port}"))
        if in_environment:
            for name in ("http_proxy", "https_proxy"):
                monkeypatch.setenv(name, f"http://127.0.0.1:{environment.port}")
        net.routes[PUBLIC] = direct.port
        used = []
        for check, url in ((False, f"http://127.0.0.1:{direct.port}/v.mp4"), (True, "http://public.test/v.mp4")):
            with pytest.raises(Downloaded):
                core.process(url, str(tmp_path / f"out-{check}"), do_transcribe=False, block_private=check)
            used.append([name for name, listener in (("config", config), ("environment", environment),
                                                     ("direct", direct)) if listener.requests])
            for listener in (config, environment, direct):
                listener.requests.clear()
    assert used == [[expected], [expected]]


def test_a_replaced_getproxies_does_not_stay_in_yt_dlp(net, tmp_path, monkeypatch):
    """What `net` puts there ends with its test. A later download that runs yt-dlp in this process
    has to find the real one again: see the import of yt_dlp in test_netguard."""
    netguard.yt_dlp_config_proxy()   # uses yt-dlp, as a checked download does before anything else
    monkeypatch.setattr(urllib.request, "getproxies", urllib.request.getproxies_environment)
    monkeypatch.setenv("PATH", str(tmp_path / "no-programs-here"))
    with Listener(video) as proxy, Listener(video) as direct:
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.port}")
        core.fetch_video(f"http://127.0.0.1:{direct.port}/v.mp4", str(tmp_path))
    assert proxy.requests and not direct.requests


def test_plain_http_is_refused_behind_a_proxy_that_only_tunnels_https(net, public, tmp_path, monkeypatch, ytdlp):
    with Listener(lambda request, sock: _reply(status="403 Forbidden")) as proxy:
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": f"http://127.0.0.1:{proxy.port}"})
        with pytest.raises(netguard.Refused, match="does not allow checked connections to port 80. To download"):
            core.process("http://public.test/v.mp4", str(tmp_path / "out"), do_transcribe=False, block_private=True)
    assert {bytes(request).partition(b" HTTP/")[0] for request in proxy.requests} == {b"CONNECT 93.184.216.34:80"}
    assert public.requests == []


@pytest.fixture
def standalone_config(net, tmp_path, monkeypatch):
    """Puts a yt-dlp on PATH that takes itself for one of the standalone builds, which read
    a yt-dlp.conf beside them. Call it with the text of that file."""
    if os.name == "nt":
        pytest.skip("a script cannot be a program there")
    folder = tmp_path / "standalone"
    folder.mkdir()
    build = folder / "build.py"
    build.write_text("import yt_dlp.update\n"
                     "yt_dlp.update._get_variant_and_executable_path = lambda: ('exe', __file__)\n"
                     "yt_dlp.main()\n", encoding="utf-8")
    program = folder / "yt-dlp"   # and it has the size of one
    program.write_text(f'#!/bin/sh\nexec {shlex.join([sys.executable, str(build)])} "$@"\n' + "#" * 3_000_000,
                       encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return lambda text: (folder / "yt-dlp.conf").write_text(text, encoding="utf-8")


def test_the_check_does_not_change_the_proxy_of_a_standalone_yt_dlp(net, standalone_config, tmp_path,
                                                                    stop_after_download):
    with Listener(video) as proxy, Listener(video) as direct:
        standalone_config(f"--proxy http://127.0.0.1:{proxy.port}")
        net.routes[PUBLIC] = direct.port
        for check, url in ((False, f"http://127.0.0.1:{direct.port}/v.mp4"), (True, "http://public.test/v.mp4")):
            with pytest.raises(Downloaded):
                core.process(url, str(tmp_path / f"out-{check}"), do_transcribe=False, block_private=check)
            assert proxy.requests and not direct.requests
            proxy.requests.clear()


def test_a_config_that_yt_dlp_cannot_read_either_is_no_reason_to_connect_directly(net, public, internal, tmp_path,
                                                                                  standalone_config):
    standalone_config("--no-such-option\n--proxy http://127.0.0.1:1")
    earlier = tmp_path / "out" / "MANIFEST.txt"
    earlier.parent.mkdir()
    earlier.write_text("the analysis from last time", encoding="utf-8")
    _assert_refused("http://public.test/v.mp4", earlier.parent, internal, overwrite=True)
    assert public.requests == [] and earlier.exists()


@pytest.mark.parametrize("where", ["system", "yt-dlp config"])
def test_http_proxy_of_the_network_is_still_used(net, upstream, ytdlp_config, tmp_path, monkeypatch,
                                                 stop_after_download, where):
    proxy = f"http://127.0.0.1:{upstream.port}"
    if where == "system":
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": proxy})
    else:
        _need_ytdlp()
        ytdlp_config(f"--proxy {proxy}")
    upstream.pages = {"/v.mp4": _reply(VIDEO, "video/mp4")}
    with pytest.raises(Downloaded):
        core.process("http://public.test/v.mp4", str(tmp_path / "out"), do_transcribe=False,
                     block_private=True)
    assert set(upstream.targets) == {f"{PUBLIC}:80"}   # the checked address, not the name
    assert set(net.dialled) == {("127.0.0.1", upstream.port)}


def test_redirect_to_a_private_address_behind_another_proxy(net, upstream, internal, tmp_path, monkeypatch):
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": f"http://127.0.0.1:{upstream.port}"})
    upstream.pages = {"/v": _redirect(f"http://127.0.0.1:{internal.port}/x")}
    refusal = _assert_refused("http://public.test/v", tmp_path / "out", internal)
    assert refusal.host == "127.0.0.1"
    assert upstream.targets == [f"{PUBLIC}:80"]


def test_name_that_only_the_other_proxy_could_look_up(net, upstream, tmp_path, monkeypatch, proxies):
    """Refused up front in the URL itself, and in a redirect as soon as it comes up."""
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": f"http://127.0.0.1:{upstream.port}"})
    refusal = _assert_refused("http://unknown.test/v", tmp_path / "out", upstream)
    assert str(refusal).startswith("Refused: unknown.test cannot be looked up on this machine, ")
    assert proxies == []

    upstream.pages = {"/v": _redirect("http://unknown.test/x")}
    with pytest.raises(netguard.Refused, match="unknown.test cannot be looked up on this machine"):
        core.process("http://public.test/v", str(tmp_path / "out"), do_transcribe=False, block_private=True)
    assert upstream.targets == [f"{PUBLIC}:80"]


@pytest.mark.parametrize("where", ["system", "yt-dlp config"])
@pytest.mark.parametrize("scheme", ["socks5", "https"])
def test_proxy_that_crv_cannot_check_through(net, internal, ytdlp_config, tmp_path, monkeypatch, proxies,
                                             scheme, where):
    """No download then, neither unchecked nor around the proxy. `internal` is that proxy."""
    proxy = f"{scheme}://127.0.0.1:{internal.port}"
    if where == "system":
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"all": proxy})
    else:
        _need_ytdlp()
        ytdlp_config(f"--proxy {proxy}")
    monkeypatch.setattr(core, "_run", lambda *args, **kwargs: pytest.fail("yt-dlp was started"))
    earlier = tmp_path / "out" / "MANIFEST.txt"
    earlier.parent.mkdir()
    earlier.write_text("the analysis from last time", encoding="utf-8")
    refusal = _assert_refused("http://public.test/v.mp4", earlier.parent, internal, overwrite=True)
    assert "SOCKS or https:// proxy" in str(refusal)
    assert proxies == net.lookups == net.dialled == []   # not even the name was looked up
    assert earlier.exists()


# --- life span --------------------------------------------------------------

@pytest.mark.parametrize("works", [True, False])
def test_the_proxy_ends_with_the_download(net, public, tmp_path, stop_after_download, proxies, works):
    public.pages = {"/v.mp4": _reply(VIDEO, "video/mp4") if works else _reply("gone", status="404 Not Found")}
    with pytest.raises(Downloaded if works else RuntimeError):
        core.process("http://public.test/v.mp4", str(tmp_path / "out"), do_transcribe=False,
                     block_private=True)
    port = int(proxies[0].url.rpartition(":")[2])
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2)


def test_yt_dlp_as_a_module_ignores_the_current_directory(net, public, tmp_path, monkeypatch,
                                                          stop_after_download):
    """An MCP server usually starts in the user's project folder. A json.py lying
    there must not be taken for the real one."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "json.py").write_text("raise SystemExit('the wrong json')", encoding="utf-8")
    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", str(tmp_path / "no-programs-here"))
    public.pages = {"/v.mp4": _reply(VIDEO, "video/mp4")}
    with pytest.raises(Downloaded):
        core.process("http://public.test/v.mp4", str(tmp_path / "out"), do_transcribe=False,
                     block_private=True)


@pytest.mark.parametrize("option", ["--simulate", "--no-such-option"])
def test_yt_dlp_as_a_module_ignores_the_config_in_the_current_directory(net, public, tmp_path, monkeypatch,
                                                                        stop_after_download, option):
    """The yt-dlp.conf of a project folder. Without the executable crv never read any."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "yt-dlp.conf").write_text(option, encoding="utf-8")
    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", str(tmp_path / "no-programs-here"))
    public.pages = {"/v.mp4": _reply(VIDEO, "video/mp4")}
    with pytest.raises(Downloaded):
        core.process("http://public.test/v.mp4", str(tmp_path / "out"), do_transcribe=False,
                     block_private=True)


# --- the MCP tool -----------------------------------------------------------

@pytest.fixture
def server(net, tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from claude_real_video import mcp_server
    monkeypatch.setattr(mcp_server, "CACHE_ROOT", tmp_path / "cache")
    monkeypatch.setenv("CRV_NO_MEMORY", "1")
    monkeypatch.delenv(netguard.ALLOW_ENV, raising=False)
    return mcp_server


def _watch(server, source):
    """What an MCP client gets back."""
    result = asyncio.run(server.mcp_app.call_tool("watch_video", {"source": source, "transcribe": False}))
    return getattr(result, "content", result)  # 2.x CallToolResult or 1.x content list


@pytest.mark.parametrize("redirected", [False, True])
def test_watch_video_answers_with_the_refusal(server, public, internal, redirected):
    private = f"http://127.0.0.1:{internal.port}/v"
    public.pages = {"/v": _redirect(private)}
    parts = _watch(server, "http://public.test/v" if redirected else private)
    assert [part.text for part in parts] == [
        "Refused: 127.0.0.1 resolves to 127.0.0.1, which is on this machine or a private network. "
        "To allow local and private addresses, set CRV_MCP_ALLOW_PRIVATE_IPS=1 in the MCP server's "
        "environment."]
    assert internal.requests == []


def test_watch_video_answers_that_the_proxy_does_not_work(server, net, internal, monkeypatch):
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"all": f"socks5://127.0.0.1:{internal.port}"})
    parts = _watch(server, "http://public.test/v")
    assert [part.text for part in parts] == [
        "Refused: this machine is set up to use a SOCKS or https:// proxy, and crv cannot check destinations "
        "through one. Use an http:// proxy instead, or, to turn the check off, set "
        "CRV_MCP_ALLOW_PRIVATE_IPS=1 in the MCP server's environment."]
    assert internal.requests == net.dialled == []


def test_watch_video_answers_that_it_cannot_check_a_live_stream(server, public):
    _need_ffmpeg()
    public.pages = _live("low.m3u8")
    parts = _watch(server, "http://public.test/v.m3u8")
    assert [part.text for part in parts] == [
        "Refused: yt-dlp leaves this download to ffmpeg, as it does with live streams, RTMP, YouTube clips and "
        "--download-sections in its config, and crv cannot check where ffmpeg connects. To turn the check off, "
        "set CRV_MCP_ALLOW_PRIVATE_IPS=1 in the MCP server's environment."]


def test_watch_video_answers_that_the_config_does_not_go_with_the_check(server, public, ytdlp_config):
    _need_ytdlp()
    ytdlp_config("--enable-file-urls")
    parts = _watch(server, "http://public.test/v")
    assert [part.text for part in parts] == [
        "Refused: the yt-dlp config on this machine does not go with the check, most likely because of "
        "--enable-file-urls, --batch-file, --load-info-json, a URL or a -- on its own in it. Take that out, or, "
        "to turn the check off, set CRV_MCP_ALLOW_PRIVATE_IPS=1 in the MCP server's environment."]
    assert public.requests == []


def test_watch_video_with_the_switch_downloads_from_a_private_address(server, monkeypatch, proxies,
                                                                      stop_after_download):
    monkeypatch.setenv("CRV_MCP_ALLOW_PRIVATE_IPS", "1")
    monkeypatch.setenv("NO_PROXY", "*")   # whatever proxy this machine uses for other things
    with Listener(lambda request, sock: _reply(VIDEO, "video/mp4")) as local:
        with pytest.raises(Downloaded):
            server.watch_video(f"http://127.0.0.1:{local.port}/v.mp4", transcribe=False)
    assert local.requests
    assert proxies == []


def test_watch_video_twice_downloads_once(server, net, public, clip, proxies):
    public.pages = {"/v.mp4": _reply(clip, "video/mp4")}
    first = _watch(server, "http://public.test/v.mp4")
    assert "duration 2s" in first[0].text and first[-1].type == "image"
    assert len(proxies) == 1
    public.requests.clear()
    net.lookups.clear()
    again = _watch(server, "http://public.test/v.mp4")
    assert "cached analysis" in again[0].text and again[-1].type == "image"
    assert len(proxies) == 1 and public.requests == [] and net.lookups == []


# --- the MCP tool, when a download fails ------------------------------------

SWITCH_HINT = ("If this host only resolves correctly behind your proxy, set CRV_MCP_ALLOW_PRIVATE_IPS=1 "
               "in the MCP server's environment.")
IN_THE_LOG = "Download failed.\nThe full reason is in the log of the MCP server (stderr)."


def _ask_the_program(source, **env):
    """The answer a client gets from the server program over stdio."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def ask():
        program = StdioServerParameters(command=sys.executable, args=["-m", "claude_real_video.mcp_server"],
                                        env={**os.environ, "no_proxy": "unused.test", **env})
        async with stdio_client(program) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            return await session.call_tool("watch_video", {"source": source, "transcribe": False})

    answer = asyncio.run(asyncio.wait_for(ask(), 120)).model_dump(by_alias=True)
    assert answer["isError"] is True
    (part,) = answer["content"]
    return part["text"]


NOT_FOUND = "Download failed.\nyt-dlp said:\nHTTP Error 404: Not Found"


@pytest.mark.parametrize("checked,url,expected,hint", [
    (True, "https://198.18.0.1/v.mp4", IN_THE_LOG, True),
    (True, "http://198.18.0.1/v.mp4", NOT_FOUND, False),
    (False, "https://198.18.0.1/v.mp4", IN_THE_LOG, False),
    (False, "http://127.0.0.1:PORT/v.mp4", NOT_FOUND, False),
])
def test_a_client_is_told_why_a_download_failed(server, tmp_path, checked, url, expected, hint):
    """With the real program. 198.18.0.1 is an address the check allows and nobody has
    (RFC 2544), so there is nothing to reach but the proxy, which opens no tunnel to 443."""
    def answer(request, sock):
        if request.startswith(b"CONNECT "):
            if b":443 " in request.partition(b"\r\n")[0]:
                return _reply(status="403 Forbidden")
            sock.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            sock.recv(65536)
        return _reply(status="404 Not Found")

    with Listener(answer) as listener:
        proxy = f"http://127.0.0.1:{listener.port}"
        env = {"http_proxy": proxy, "https_proxy": proxy} if "198" in url else {}
        text = _ask_the_program(url.replace("PORT", str(listener.port)), CRV_MCP_CACHE=str(tmp_path / "cache"),
                                CRV_MCP_ALLOW_PRIVATE_IPS="0" if checked else "1", **env)
    told, _, rest = text.partition("\nInstalled yt-dlp: ")
    assert told == "Error executing tool watch_video: " + expected and rest
    assert text.endswith("\n" + SWITCH_HINT) == hint
    assert ("CRV_MCP_ALLOW_PRIVATE_IPS" in text) == hint


@pytest.fixture
def told(server, monkeypatch):
    """What the client is told when yt-dlp ends with these words."""
    def ask(said, source="http://public.test/v.mp4"):
        monkeypatch.setattr(core, "_have", lambda tool: True)
        monkeypatch.setattr(core, "_run", lambda cmd, env=None: subprocess.CompletedProcess(
            cmd, 1, "2026.12.12" if "--version" in cmd else "", said))
        with pytest.raises(server.ToolError) as failure:
            server.watch_video(source, transcribe=False)
        return str(failure.value)
    return ask


ADVICE = "\nInstalled yt-dlp: 2026.12.12. If this is a YouTube 403 "


def _reason(text):
    """What it quotes from yt-dlp. None when it only says where the reason is."""
    told, _, advice = text.partition(ADVICE)
    assert advice
    if told == IN_THE_LOG:
        return None
    head, _, said = told.partition("\nyt-dlp said:\n")
    assert head == "Download failed."
    return said


REPORT = ("; please report this issue on  https://github.com/yt-dlp/yt-dlp/issues?q= , filling out the "
          "appropriate issue template. Confirm you are on the latest version using  yt-dlp -U")
COOKIES = (". Use --cookies-from-browser or --cookies for the authentication. See  https://github.com/yt-dlp/"
           "yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp  for how to manually pass cookies")


@pytest.mark.parametrize("said,reason", [
    # gone, private, not for this region, or not a video
    ("[youtube] 1: Video unavailable. This video is private", "Video unavailable. This video is private"),
    ("[youtube] 1: Private video. Sign in if you've been granted access to this video" + COOKIES, "Private video"),
    ("[youtube] 1: Video unavailable. This video has been removed by the uploader",
     "Video unavailable. This video has been removed"),
    ("[youtube] 1: This video is no longer available because the YouTube account associated with this video has "
     "been terminated.", "This video is no longer available"),
    ("[youtube] 1: The uploader has not made this video available in your country\nThis video is available in "
     "Taiwan.\nYou might want to use a VPN or a proxy server (with --proxy) to workaround.",
     "The uploader has not made this video available in your country"),
    ("[youtube] 1: Video unavailable. This video contains content from X, who has blocked it in your country on "
     "copyright grounds", "Video unavailable. blocked it in your country"),
    ("[x] 1: This video is not available from your location due to geo restriction\nYou might want to use a VPN "
     "or a proxy server (with --proxy) to workaround.",
     "This video is not available from your location due to geo restriction"),
    ("[x] 1: This content is not available in your region.", "This content is not available in your region"),
    ("[TikTok] 1: Video not available, status code 10204" + REPORT, "Video not available"),
    ("[twitter] 1: Requested tweet is unavailable", "Requested tweet is unavailable"),
    ("[ok] 1: Video was deleted", "Video was deleted"),
    ("[twitter] 1: No video could be found in this tweet", "No video could be found in this tweet"),
    ("[Tumblr] 1: No video could be found in this post", "No video could be found in this post"),
    ("[Instagram] 1: There is no video in this post", "There is no video in this post"),
    ("[facebook] 1: No video found" + REPORT, "No video found"),
    ("[Reddit] 1: No media found", "No media found"),
    ("[tiktok:live] x: This livestream has ended", "This livestream has ended"),
    ("[twitch:stream] x: The channel is not currently live", "The channel is not currently live"),
    ("[youtube] 1: This live event will begin in 45 minutes.", "This live event will begin in 45 minutes"),
    ("[youtube] 1: This live event will begin in 3 hours.", "This live event will begin in 3 hours"),
    ("[youtube] 1: This live event will begin in 2 days.", "This live event will begin in 2 days"),
    ("[youtube] 1: This live event will begin in a few moments.", "This live event will begin in a few moments"),
    # only for someone who is logged in
    ("[youtube] 1: Sign in to confirm you’re not a bot" + COOKIES, "Sign in to confirm you’re not a bot"),
    ("[youtube] 1: Sign in to confirm your age. This video may be inappropriate for some users" + COOKIES,
     "Sign in to confirm your age"),
    ("[youtube] 1: Please sign in" + COOKIES, "Please sign in"),
    ("[youtube] 1: Join this channel to get access to members-only content like this video, and other exclusive "
     "perks.", "Join this channel to get access to members-only content"),
    ("[x] 1: This video is only available for registered users" + COOKIES,
     "This video is only available for registered users"),
    ("[BiliBili] 1: This video is for premium members only" + COOKIES, "This video is for premium members"),
    ("[x] 1: This video is only available to premium users", "This video is only available to premium users"),
    ("[x] 1: This video is only available for members", "This video is only available for members"),
    ("[x] 1: This video is only available for subscribers." + COOKIES, "This video is only available for subscribers"),
    ("[x] 1: This post requires a subscription" + COOKIES, "This post requires a subscription"),
    ("[x] 1: This video requires login", "This video requires login"),
    ("[Instagram] 1: The webpage request was redirected to the login page. You have exceeded the rate-limit for "
     "accessing posts anonymously" + COOKIES,
     "The webpage request was redirected to the login page. You have exceeded the rate-limit"),
    ("[Instagram] 1: You need to log in to access this content" + COOKIES,
     "You need to log in to access this content"),
    ("[Instagram] 1: Instagram sent an empty media response. Check if this post is accessible in your browser "
     "without being logged-in.", "Instagram sent an empty media response"),
    ("[twitter] 1: NSFW tweet requires authentication" + COOKIES, "NSFW tweet requires authentication"),
    ("[facebook] 1: This video is age-restricted and requires authentication" + COOKIES,
     "This video is age-restricted and requires authentication"),
    ("[Reddit] 1: Account authentication is required" + COOKIES, "Account authentication is required"),
    ("[twitter] 1: You are not authorized to view this protected tweet" + COOKIES,
     "You are not authorized to view this protected tweet"),
    ("[TikTok] 1: You do not have permission to view this post. Log into an account that has access" + COOKIES,
     "You do not have permission to view this post"),
    ("[Douyin] 1: Fresh cookies (not necessarily logged in) are needed",
     "Fresh cookies (not necessarily logged in) are needed"),
    ("[vimeo] 1: This video is protected by a password, use the --video-password option",
     "This video is protected by a password"),
    # what the site answered. The words after the number are its own, or those of a proxy.
    ("[generic] v: Unable to download webpage: HTTP Error 404: Not Found (caused by <HTTPError 404: Not Found>)",
     "HTTP Error 404: Not Found"),
    ("unable to download video data: HTTP Error 403: Forbidden", "HTTP Error 403: Forbidden"),
    ("unable to download video data: HTTP Error 403: Blocked by gate.corp.test", "HTTP Error 403"),
    ("[vimeo] 1: Got HTTP Error 429. If you are using a data center IP or VPN/proxy, your IP may be blocked",
     "HTTP Error 429"),
    ("[youtube] 1: This content isn't available, try again later. The current session has been rate-limited by "
     "YouTube for up to an hour.", "This content isn't available, try again later"),
    ("[TikTok] 1: Your IP address is blocked from accessing this post",
     "Your IP address is blocked from accessing this post"),
    # nothing yt-dlp can download, or not any more
    ("Unsupported URL: http://10.1.2.3/a", "Unsupported URL"),
    ("[youtube] 1: Requested format is not available. Use --list-formats for a list of available formats",
     "Requested format is not available"),
    ("[x] 1: No video formats found!" + REPORT, "No video formats found"),
    ("[youtube] 1: This video is DRM protected", "This video is DRM protected"),
    ("[DRM] The requested site is known to use DRM protection. It will NOT be supported.\n       Please DO NOT "
     "open an issue, unless you have evidence that the video is not DRM protected",
     "The requested site is known to use DRM protection"),
    ("[youtube] 1: The page needs to be reloaded.", "The page needs to be reloaded"),
    ("[x] 1: Unable to extract title" + REPORT, "Unable to extract"),
    # a run that had several
    ("[x] 1: Video unavailable\nERROR: [x] 1: Video unavailable\nERROR: Postprocessing: Conversion failed!\n"
     "ERROR: \n[download] Got error: HTTP Error 503: Service Unavailable",
     "Video unavailable\nHTTP Error 503: Service Unavailable"),
])
def test_what_is_about_the_video_or_the_site_reaches_the_client(told, said, reason):
    assert _reason(told("ERROR: " + said)) == reason


def test_the_same_with_colors(told):
    """--color always in the config. The mark of an error is not at the start of the line then."""
    assert _reason(told("\x1b[0;31mERROR:\x1b[0m [x] 1: Video unavailable\n\x1b[0;31mERROR:\x1b[0m \n"
                        "[download] Got error: HTTP Error 503: x")) == "Video unavailable\nHTTP Error 503"


@pytest.mark.parametrize("said", [
    # settings of this machine
    "ERROR: Port could not be cast to integer value as 'demoPass'",
    "ERROR: Failed to parse: 'alice:demoPass' is not a valid host or port",
    "ERROR: could not find chrome cookies database in \"./profiles/alice/Default\"",
    "ERROR: 'alice.txt' does not look like a Netscape format cookies file",
    "Usage: yt-dlp [OPTIONS] URL [URL...]\n\nyt-dlp: error: config location alice.conf does not exist",
    "Traceback (most recent call last):\n  File \"/opt/alice/yt-dlp\", line 5, in <module>\n"
    "ModuleNotFoundError: No module named 'yt_dlp'",
    "ERROR: unable to open for writing: [Errno 13] Permission denied: '/x/source.mp4.part'",
    "ERROR: unable to write data: [Errno 28] No space left on device",
    "ERROR: Postprocessing: Conversion failed!",
    # its network
    "ERROR: [generic] v: Unable to download webpage: HTTP Error 407: Proxy Authentication Required",
    "ERROR: [generic] v: Unable to download webpage: HTTP Error 502: [Errno 61] Connection refused",
    "ERROR: [generic] v: Unable to download webpage: HTTP Error 511: Network Authentication Required",
    "ERROR: \n[download] Got error: HTTPSConnectionPool(host='cdn.test', port=443): Read timed out. "
    "(read timeout=20.0). Giving up after 10 retries",
    # only the errors count, and only what is known word for word
    "ERROR: Postprocessing: Conversion failed!\nWARNING: [x] 1: Video unavailable",
    "[debug] The site answered HTTP Error 404: Not Found",
    "ERROR: [x] 1: HTTP Error 4041",
    "ERROR: [x] 1: alice said: come back later",
])
def test_any_other_reason_is_in_the_log_of_the_server(told, capfd, said):
    assert _reason(told(said)) is None
    assert said in capfd.readouterr().err


@pytest.mark.parametrize("setting,quoted", [
    ("--proxy 'socks5://alice:demoPass#@127.0.0.1:1'", "'demoPass'"),
    ("--proxy 'http://alice:demoPass#@127.0.0.1:1'", "'alice:demoPass'"),
    ("--cookies-from-browser chrome:./profiles/alice/Default", '"./profiles/alice/Default"'),
    ("--config-locations alice.conf", "alice.conf does not exist"),
])
def test_a_mistake_in_the_yt_dlp_config_is_not_quoted(server, ytdlp_config, monkeypatch, capfd, setting, quoted):
    """With yt-dlp itself, not a copy of its words."""
    if not core._have("yt-dlp"):
        pytest.skip("without the executable crv does not use the config")
    monkeypatch.setenv("CRV_MCP_ALLOW_PRIVATE_IPS", "1")
    ytdlp_config(setting)
    with Listener(lambda request, sock: _reply(VIDEO, "video/mp4")) as site:
        with pytest.raises(server.ToolError) as failure:
            server.watch_video(f"http://127.0.0.1:{site.port}/v.mp4", transcribe=False)
    text = str(failure.value)
    assert text.startswith(IN_THE_LOG + "\nInstalled yt-dlp: ") and "alice" not in text and "demo" not in text
    assert quoted in capfd.readouterr().err


def test_only_a_version_is_taken_for_one(server, monkeypatch):
    """It is what the program printed, whatever that is."""
    monkeypatch.setattr(core, "_have", lambda tool: True)
    monkeypatch.setattr(core, "_run", lambda cmd, env=None: subprocess.CompletedProcess(
        cmd, 1, "/opt/alice/yt-dlp: not found" if "--version" in cmd else "", "ERROR: [x] 1: Video unavailable"))
    with pytest.raises(server.ToolError) as failure:
        server.watch_video("http://public.test/v.mp4", transcribe=False)
    assert str(failure.value) == "Download failed.\nyt-dlp said:\nVideo unavailable"


# The words above hold nothing to hide. This is the second net under them.

@pytest.mark.parametrize("said,reason", [
    ("unable to open for writing: [Errno 13] Permission denied: '/Users/me/My Movies/a/source.mp4.part'",
     "unable to open for writing: [Errno 13] Permission denied: '[path]'"),
    ("unable to open for writing: [Errno 13] Permission denied: 'C:\\\\Users\\\\me\\\\source.mp4.part'",
     "unable to open for writing: [Errno 13] Permission denied: '[path]'"),
    ("Unable to rename file: [Errno 2] No such file: \"/Users/O'Me/a b\" -> \"/Users/O'Me/c d\"",
     "Unable to rename file: [Errno 2] No such file: \"[path]\" -> \"[path]\""),
    ("Error opening output file '/Users/O'Me/a b/source.mp4'.", "Error opening output file '[path]'."),
    ("could not find firefox cookies database in /Users/me/Library/Application Support/Firefox/Profiles",
     "could not find firefox cookies database in [path]"),
    ("Cannot write video subtitles file /Volumes/Ann's Big Disk/a b/source.en.vtt",
     "Cannot write video subtitles file [path]"),
    ("Cannot write video subtitles file C:\\Users\\Me Too\\cache\\source.en.vtt",
     "Cannot write video subtitles file [path]"),
    ("config location ~/yt/ann's.conf does not exist", "config location [path] does not exist"),
    (r"config location \\nas\me\my.conf does not exist", "config location [path] does not exist"),
    ("Error opening input: file:///Users/me/list.m3u8", "Error opening input: [path]"),
    # not a path
    ("Unsupported URL: https://cdn.test:8080/a/b?u=/c&v=http://d/e", None),
    ("the configured proxy answered: HTTP/1.1 503 Service Unavailable, and/or nothing / N/A", None),
])
def test_local_paths_are_masked(server, said, reason):
    assert server._masked(said, "", []) == (reason or said)


@pytest.mark.parametrize("said,reason", [
    ("[x] 1: The address 93.184.216.34 is blocked, 10.1.2.3:80 as well.",
     "[x] 1: The address [address] is blocked, [address] as well."),
    ("[x] 1: Not from 2606:2800:220:1::1 or http://[fe80::1]:8080/x, ::ffff:10.0.0.1",
     "[x] 1: Not from [address] or http://[address]/x, [address]"),
    ("Connection to fe80::1: refused", "Connection to [address]: refused"),
    ("curl: (7) Failed to connect to 10.1.2.3 port 8080 after 0 ms: Could not connect to server",
     "curl: (7) Failed to connect to [address] after 0 ms: Could not connect to server"),
    ("Unsupported URL: http://10.1.2.3/a", "Unsupported URL: http://[address]/a"),
    # not an address
    ("yt-dlp 2026.12.12 at 10:20:30, part 1.2.3.4.5, HTTP/1.1, ratio 16:9, std::x", None),
])
def test_addresses_are_masked(server, said, reason):
    assert server._masked(said, "", []) == (reason or said)


def test_the_address_the_client_asked_for_is_not(server):
    said = "Unsupported URL: http://10.1.2.3:8000/page, not http://10.1.2.3:3128/page"
    assert server._masked(said, "http://10.1.2.3:8000/page", ["http://10.1.2.3:3128"]) == (
        "Unsupported URL: http://10.1.2.3:8000/page, not http://[address]/page")


@pytest.mark.parametrize("said,reason", [
    ("Failed to resolve 'gate.corp.test' ([Errno 8] not known)", "Failed to resolve '[proxy]' ([Errno 8] not known)"),
    ("curl: (5) Could not resolve proxy: gate.corp.test", "curl: (5) Could not resolve proxy: [proxy]"),
    ("curl: (7) Failed to connect to Gate.corp.test:3128", "curl: (7) Failed to connect to [proxy]"),
    ("proxy URL with no authority: 'http://me:secret@Gate.corp.test:3128/'",
     "proxy URL with no authority: '[proxy]/'"),
    ("Unable to reach investigate.corp.test, gate.corp.test.example", None),
])
def test_the_proxy_is_masked(server, said, reason):
    assert server._masked(said, "", ["", "http://me:secret@Gate.corp.test:3128/"]) == (reason or said)


@pytest.mark.parametrize("where", ["environment", "yt-dlp config"])
def test_the_proxies_of_this_machine_are_masked_in_what_yt_dlp_said(told, ytdlp_config, monkeypatch, where):
    """Shown with one whose name is a word that gets through. "no" lists hosts that need none."""
    monkeypatch.setenv("CRV_MCP_ALLOW_PRIVATE_IPS", "1")
    if where == "environment":
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "http://content:1", "no": "video"})
    else:
        ytdlp_config("--proxy http://content:1")
    said = "ERROR: [x] 1: The video is private. This content is not available"
    assert _reason(told(said)) == "The video is private. This [proxy] is not available"


NOT_REACHED = [
    "[generic] v: Unable to download webpage: [Errno 8] nodename nor servname provided, or not known (caused by "
    "TransportError('[Errno 8] nodename nor servname provided, or not known'))",
    "[generic] v: Unable to download webpage: HTTP Error 502: the configured proxy answered: HTTP/1.1 504 Gateway "
    "Timeout (caused by <HTTPError 502: the configured proxy answered: HTTP/1.1 504 Gateway Timeout>)",
    "[generic] v: Unable to download webpage: HTTP Error 502: [Errno 65] No route to host (caused by <HTTPError "
    "502: [Errno 65] No route to host>)",
    "[generic] v: Unable to download webpage: HTTP Error 502: timed out (caused by <HTTPError 502: timed out>)",
    "unable to download video data: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: Hostname "
    "mismatch, certificate is not valid for 'other.test'. (_ssl.c:1127)",
    "\n[download] Got error: ('Unable to connect to proxy', OSError('Tunnel connection failed: 502 the "
    "configured proxy answered: HTTP/1.1 403 Forbidden')). Giving up after 1 retries",
    "\n[download] Got error: [SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol "
    "(_ssl.c:1127). Giving up after 1 retries",
    "\n[download] Got error: ('Unable to connect to proxy', RemoteDisconnected('Remote end closed connection "
    "without response')). Giving up after 1 retries",
    "\n[download] Got error: ('Connection aborted.', ConnectionResetError(10054, 'An existing connection was "
    "forcibly closed by the remote host', None, 10054, None)). Giving up after 1 retries",
    "\n[download] Got error: [WinError 10054] An existing connection was forcibly closed by the remote host. "
    "Giving up after 1 retries",
    "\n[download] Got error: Failed to perform, curl: (52) Empty reply from server. See https://curl.se/libcurl/"
    "c/libcurl-errors.html first for more details.. Giving up after 1 retries",
]
OTHER_FAILURES = [
    "[generic] v: Unable to download webpage: HTTP Error 404: Not Found (caused by <HTTPError 404: Not Found>)",
    "[generic] v: Unable to download webpage: HTTP Error 502: Bad Gateway (caused by <HTTPError 502: Bad Gateway>)",
    "unable to download video data: HTTP Error 403: Forbidden",
    "Unsupported URL: http://public.test/page",
    "[youtube] 1: Video unavailable. This video is private",
    "[x] 1: This video is not available from your location due to geo restriction\nYou might want to use a VPN "
    "or a proxy server (with --proxy) to workaround.",
    "unable to open for writing: [Errno 13] Permission denied: '/x/source.mp4.part'",
    "unable to write data: [Errno 28] No space left on device",
    "Postprocessing: Conversion failed!",
]


@pytest.mark.parametrize("checked", [True, False])
@pytest.mark.parametrize("proxied", [True, False])
@pytest.mark.parametrize("said", NOT_REACHED + OTHER_FAILURES)
def test_the_switch_is_named_when_the_check_may_be_in_the_way(told, monkeypatch, said, proxied, checked):
    """That is behind a proxy, which may know other addresses than this machine does."""
    if proxied:
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "http://10.1.2.3:3128"})
    if not checked:
        monkeypatch.setenv("CRV_MCP_ALLOW_PRIVATE_IPS", "1")
    text = told("ERROR: " + said)
    assert text.endswith("\n" + SWITCH_HINT) == (checked and proxied and said in NOT_REACHED)
    assert text.count("CRV_MCP_ALLOW_PRIVATE_IPS") <= 1


def test_without_the_check_ffmpeg_fails_for_a_reason_of_its_own(told, monkeypatch):
    """With it, that ffmpeg was asked at all is the reason."""
    monkeypatch.setenv("CRV_MCP_ALLOW_PRIVATE_IPS", "1")
    assert _reason(told("ERROR: ffmpeg exited with code 183")) is None


def test_whoever_runs_the_server_gets_the_complete_message(told, capfd):
    said = "ERROR: unable to open for writing: [Errno 13] Permission denied: '/x/source.mp4.part'"
    told(said)
    out, err = capfd.readouterr()
    assert said in err and out == ""   # stdout is where the server talks to its client


def test_the_reason_is_in_the_log_while_another_call_reads_the_yt_dlp_config(server, monkeypatch, capfd):
    """That one has replaced sys.stderr for all threads, and drops what it gets there."""
    from yt_dlp.options import parseOpts
    reading = threading.Event()

    def parse_opts(*args, **kwargs):
        if threading.current_thread() is other:
            reading.set()
            time.sleep(0.5)   # long enough for the failing call, if it does not wait for its turn
        return parseOpts(*args, **kwargs)

    def run(cmd, env=None):
        if "--version" in cmd:   # the last command before the reason is printed
            other.start()
            assert reading.wait(5)
        return subprocess.CompletedProcess(cmd, 1, "", "ERROR: unable to write data: No space left on device")

    other = threading.Thread(target=netguard.yt_dlp_config_proxy)
    monkeypatch.setattr("yt_dlp.options.parseOpts", parse_opts)
    monkeypatch.setattr(core, "_have", lambda tool: True)
    monkeypatch.setattr(core, "_run", run)
    with pytest.raises(server.ToolError, match="The full reason is in the log"):
        server.watch_video("http://public.test/v.mp4", transcribe=False)
    other.join(5)
    assert "No space left on device" in capfd.readouterr().err


def test_a_download_that_yt_dlp_says_nothing_about(told):
    assert told("").startswith("Download failed. (private video? ")


def test_other_errors_stay_what_they_are(server, monkeypatch):
    monkeypatch.setattr(core, "process", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("no ffmpeg")))
    with pytest.raises(RuntimeError, match="^no ffmpeg$"):
        server.watch_video("http://public.test/v.mp4", transcribe=False)


def test_the_tool_description_names_the_switch(server):
    tools = asyncio.run(server.mcp_app.list_tools())
    description = next(tool.description for tool in tools if tool.name == "watch_video")
    assert ("By default downloads from hosts with a loopback or private network address are refused. "
            "Whoever runs the server can allow them with CRV_MCP_ALLOW_PRIVATE_IPS=1."
            ) in " ".join(description.split())
