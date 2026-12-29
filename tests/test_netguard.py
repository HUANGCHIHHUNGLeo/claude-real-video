"""Which destinations a guarded download may reach, and the proxy that enforces it.

Nothing here leaves the machine: a table answers instead of DNS, and every
"public" server is a listener on loopback that a made-up public address leads to.
"""
import contextlib
import ipaddress
import shlex
import shutil
import socket
import socketserver
import sys
import threading
import time
import urllib.request
import zipfile

import pytest
# Not used here, but imported before the first test: up to 2026.10.21, the last version for Python 3.10,
# yt-dlp copies urllib.request.getproxies at that moment, and would keep for good what a test puts there.
import yt_dlp  # noqa: F401

from claude_real_video import netguard

PUBLIC, PUBLIC2 = "93.184.216.34", "93.184.216.35"
PUBLIC_V6 = "2606:4700:4700::1111"


class FakeNet:
    """Stands in for DNS and for the route to a public address."""

    def __init__(self):
        self.names = {}    # name -> addresses, or a list of such answers to give in turn
        self.routes = {}   # made-up public address -> loopback port, None when it is down
        self.lookups = []
        self.dialled = []
        self.timeouts = []

    def getaddrinfo(self, host, port, *args, **kwargs):
        self.lookups.append(host)
        answer = self.names.get(host.lower())
        if answer is None:
            try:
                answer = [str(ipaddress.ip_address(host))]   # a literal needs no DNS
            except ValueError:
                raise socket.gaierror(socket.EAI_NONAME, "not in the test's table") from None
        elif isinstance(answer[0], list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
                for a in answer]

    def connect(self, address, timeout=None, **kwargs):
        self.dialled.append(address)
        self.timeouts.append(timeout)
        host, port = address
        if host in self.routes:
            host, port = "127.0.0.1", self.routes[host]
            if port is None:
                raise ConnectionRefusedError("nothing answers at this address")
        assert ipaddress.ip_address(host).is_loopback, f"a test tried to reach {address}"
        return socket.create_connection((host, port), timeout=timeout)


class Listener:
    """A server on loopback. It notes each connection as soon as it is accepted, so an
    empty `requests` means nobody even connected, then sends what `answer` returns."""

    def __init__(self, answer=lambda request, sock: b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"):
        self.requests = requests = []

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                seen = bytearray()
                requests.append(seen)
                with contextlib.suppress(OSError):
                    self.request.settimeout(5)   # a client that speaks something else may wait for ever
                    while b"\r\n\r\n" not in seen:
                        data = self.request.recv(65536)
                        if not data:
                            return
                        seen += data
                    self.request.sendall(answer(seen, self.request))

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]

    def __enter__(self):
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def net(monkeypatch):
    fake = FakeNet()
    monkeypatch.setattr(netguard, "_getaddrinfo", fake.getaddrinfo)
    monkeypatch.setattr(netguard, "_connect", fake.connect)
    return fake


# --- which addresses are off limits -----------------------------------------

@pytest.mark.parametrize("address", [
    "127.0.0.1", "127.1.2.3", "0.0.0.0",
    "10.0.0.1", "172.16.0.1", "172.31.255.255", "192.168.1.1",
    "169.254.1.1", "169.254.169.254", "100.100.100.200",
    "192.0.0.1", "224.0.0.1", "255.255.255.255",
    "::", "::1", "fc00::1", "fd00:ec2::254", "fe80::1", "fe80::1%en0", "ff02::1",
    # an IPv4 address inside an IPv6 one is judged as the IPv4 address
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:0:127.0.0.1", "64:ff9b::7f00:1",
    "::127.0.0.1",
    # not public hosts, though they lie inside 2000::/3: protocol assignments with Teredo
    # and ORCHID, documentation, and 6to4 with another IPv4 address in it
    "2001::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2", "2001:20::1", "2001:1ff:ffff::1",
    "2001:db8::1", "3fff::1", "3fff:fff:ffff::1", "2002:7f00:1::1", "2002:808:808::1",
])
def test_local_and_private_addresses_are_blocked(address):
    assert netguard.is_blocked(address)


@pytest.mark.parametrize("address", [
    "8.8.8.8", "1.1.1.1", "172.32.0.1",
    "198.18.0.5",   # what every name resolves to behind a proxy tool in fake-ip mode
    "::ffff:8.8.8.8", "::ffff:0:8.8.8.8", "64:ff9b::808:808", "2606:4700:4700::1111",
    "2001:200::1", "2001:4860:4860::8888", "2003::1", "2a00:1450:4001::1", "3fff:1000::1",
])
def test_public_addresses_are_allowed(address):
    assert not netguard.is_blocked(address)


def test_an_unreadable_address_is_blocked():
    assert netguard.is_blocked("not an address")


# --- resolving a host -------------------------------------------------------

def test_resolve_returns_every_checked_address_once_and_in_order(net):
    net.names["public.test"] = [PUBLIC2, PUBLIC, PUBLIC2]
    assert netguard.resolve_checked("public.test", 443) == [PUBLIC2, PUBLIC]


def test_one_private_address_refuses_the_whole_name(net):
    net.names["mixed.test"] = [PUBLIC, "10.0.0.7"]
    with pytest.raises(netguard.Refused) as refusal:
        netguard.resolve_checked("mixed.test", 443)
    assert (refusal.value.host, refusal.value.address) == ("mixed.test", "10.0.0.7")


def test_a_failed_lookup_is_not_a_refusal(net):
    with pytest.raises(OSError):
        netguard.resolve_checked("unknown.test", 443)


def test_a_name_the_idna_codec_rejects_is_a_failed_lookup(monkeypatch):
    def reject(*args, **kwargs):
        raise UnicodeError("label empty or too long")
    monkeypatch.setattr(netguard, "_getaddrinfo", reject)
    with pytest.raises(OSError):
        netguard.resolve_checked("a" * 64 + ".test", 443)


def test_ipv6_literal_loses_its_brackets_before_the_lookup(net):
    with pytest.raises(netguard.Refused) as refusal:
        netguard.resolve_checked("[::1]", 80)
    assert net.lookups == ["::1"]
    assert refusal.value.address == "::1"


# --- the early check of the URL itself --------------------------------------

@pytest.mark.parametrize("url,host", [
    ("http://127.0.0.1/", "127.0.0.1"),
    ("http://localhost/", "localhost"),
    ("http://LOCALHOST./", "LOCALHOST."),
    ("http://user@127.0.0.1/", "127.0.0.1"),
    ("http://[::1]:8080/x", "[::1]"),
    ("http://2130706433/", "2130706433"),
    ("http://0x7f000001/", "0x7f000001"),
    ("http://127.1/", "127.1"),
    ("http://0/", "0"),
    ("https://localhost:8443/x?y=1#z", "localhost"),
])
def test_url_is_judged_by_what_its_host_resolves_to(net, url, host):
    """However the host is spelled, the resolver's answer decides."""
    for name in ("localhost", "localhost.", "2130706433", "0x7f000001", "127.1", "0"):
        net.names[name] = ["127.0.0.1"]
    with pytest.raises(netguard.Refused) as refusal:
        netguard.check_url(url)
    address = "::1" if "::1" in url else "127.0.0.1"
    assert (refusal.value.host, refusal.value.address) == (host, address)
    assert str(refusal.value) == (
        f"Refused: {host} resolves to {address}, which is on this machine or a private network. "
        "To allow local and private addresses, set CRV_MCP_ALLOW_PRIVATE_IPS=1 in the MCP "
        "server's environment.")
    assert net.dialled == []


@pytest.mark.parametrize("url", [
    "http://public.test\\@127.0.0.1/", "http://public.test/a b", "http://public.test/\n",
    "http://public.test/\x00", "http://public.test/\x7f", "http:///no-host", "http://",
    "http://[::1/", "http://public.test:port/", "http://public.test:99999/",
    f"http://{'a' * 255}/", f"http://[{'a' * 255}]/",   # it is quoted in a refusal, so not at any length
], ids=lambda url: ascii(url[:40]))
def test_url_whose_host_is_ambiguous_is_refused_for_its_form(net, url):
    net.names["public.test"] = [PUBLIC]
    with pytest.raises(netguard.Refused) as refusal:
        netguard.check_url(url)
    assert refusal.value.address == ""
    assert str(refusal.value) == (
        "Refused: this URL is not in a form crv can check. To allow it anyway, set "
        "CRV_MCP_ALLOW_PRIVATE_IPS=1 in the MCP server's environment.")
    assert net.dialled == []


def test_url_passes_when_public_or_unknown_here(net):
    net.names["public.test"] = [PUBLIC]
    netguard.check_url("https://public.test/watch?v=1&t=2#x")
    netguard.check_url("https://public.test:8443/")
    netguard.check_url("https://unknown.test/")   # yt-dlp reports it
    netguard.check_url("https://public.test/", "http://127.0.0.1:3128")


def test_url_that_only_the_configured_proxy_could_look_up_is_refused(net):
    with pytest.raises(netguard.Refused) as refusal:
        netguard.check_url("https://unknown.test/v", "http://127.0.0.1:3128")
    assert refusal.value.host == "unknown.test"
    assert str(refusal.value) == (
        "Refused: unknown.test cannot be looked up on this machine, so crv cannot check where it "
        "leads. To allow it anyway, set CRV_MCP_ALLOW_PRIVATE_IPS=1 in the MCP server's environment.")
    assert net.dialled == []


# --- settings from the environment ------------------------------------------

@pytest.mark.parametrize("value,allowed", [
    (None, False), ("", False), ("0", False), ("false", False), ("no", False), ("2", False),
    ("1", True), ("true", True), (" TRUE ", True), ("yes", True), ("on", True),
])
def test_opt_out_variable(monkeypatch, value, allowed):
    monkeypatch.delenv("CRV_MCP_ALLOW_PRIVATE_IPS", raising=False)
    if value is not None:
        monkeypatch.setenv("CRV_MCP_ALLOW_PRIVATE_IPS", value)
    assert netguard.allow_private_from_env() is allowed


@pytest.fixture
def ytdlp_config(monkeypatch, tmp_path):
    """Replaces this machine's yt-dlp config with the text it is called with."""
    folder = tmp_path / "config" / "yt-dlp"
    folder.mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.chdir(tmp_path)   # yt-dlp also looks for a yt-dlp.conf here

    def write(content):
        (folder / "config").write_text(content, encoding="utf-8")
    write("")   # an empty file still ends yt-dlp's search for one
    return write


@pytest.mark.parametrize("found,expected", [
    ({}, None),
    ({"no": "localhost"}, None),
    ({"https": "http://127.0.0.1:7890"}, "http://127.0.0.1:7890"),
    ({"http": "http://p:8080"}, "http://p:8080"),
    ({"https": "http://a:1", "http": "http://b:2"}, "http://a:1"),
    ({"https": "p:8080"}, "http://p:8080"),   # no scheme means http, as in curl
    ({"https": "//p:8080"}, "http://p:8080"),
    ({"socks": "http://127.0.0.1:7891"}, None),   # macOS system settings; not used by yt-dlp either
    ({"https": "__noproxy__"}, None),   # yt-dlp's own word for none
])
def test_proxy_already_configured_on_this_machine(monkeypatch, ytdlp_config, found, expected):
    monkeypatch.setattr(urllib.request, "getproxies", lambda: found)
    assert netguard.upstream_proxy(True) == netguard.upstream_proxy(False) == expected


@pytest.mark.parametrize("content,expected", [
    ("", None),
    ("--proxy http://user:pw@p:8080", "http://user:pw@p:8080"),
    ("--proxy p:8080", "http://p:8080"),
    ("--proxy //user:pw@p:8080", "http://user:pw@p:8080"),
    ("--proxy ''", None),
    ("--username someone\n--proxy http://p:8080", "http://p:8080"),   # must not ask for the password
    ("--proxy http://p:8080\n--", "http://p:8080"),
])
def test_proxy_in_the_yt_dlp_config(monkeypatch, ytdlp_config, capfd, content, expected):
    monkeypatch.setattr(urllib.request, "getproxies", dict)
    ytdlp_config(content)
    assert netguard.upstream_proxy(True) == expected
    assert capfd.readouterr() == ("", "")   # stdout is where the MCP server talks to its client


@pytest.mark.parametrize("content,expected", [
    ("--proxy http://config:2", "http://config:2"),
    ("--proxy ''", None),   # that is how to tell yt-dlp to connect directly
    ("--retries 3", "http://environment:1"),
])
def test_the_yt_dlp_config_comes_first(monkeypatch, ytdlp_config, content, expected):
    """As it does for yt-dlp itself. Where crv runs it without its config, that does not count."""
    ytdlp_config(content)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "http://environment:1"})
    assert netguard.upstream_proxy(True) == expected
    assert netguard.upstream_proxy(False) == "http://environment:1"


def test_reading_the_yt_dlp_config_repeats_no_login(monkeypatch, ytdlp_config, capfd):
    """With --verbose yt-dlp prints the options it found, login included."""
    monkeypatch.setattr(urllib.request, "getproxies", dict)
    ytdlp_config("--verbose\n--proxy http://user:secret@p:8080")
    assert netguard.upstream_proxy(True) == "http://user:secret@p:8080"
    assert capfd.readouterr() == ("", "")


def test_threads_that_read_the_yt_dlp_config_at_once_leave_the_streams_alone(monkeypatch, ytdlp_config):
    """The MCP SDK runs each call of a tool in a thread of its own, but sys.stdout and sys.stderr are for all
    of them. The second thread comes in while the first one is reading, and leaves after it. Without a lock it
    would put back what the first one had put there, and the log of the server would go nowhere from then on."""
    from yt_dlp.options import parseOpts
    ytdlp_config("--proxy http://p:8080")
    stdout, stderr, answers = sys.stdout, sys.stderr, []
    monkeypatch.setattr(sys, "stdout", stdout)   # puts them back for the next test if this one fails
    monkeypatch.setattr(sys, "stderr", stderr)
    second_is_in = threading.Event()

    def parse_opts(*args, **kwargs):
        if threading.current_thread() is first:
            second.start()
            second_is_in.wait(0.5)   # in vain when it has to wait for its turn
        else:
            second_is_in.set()
            first.join(5)
        return parseOpts(*args, **kwargs)

    monkeypatch.setattr("yt_dlp.options.parseOpts", parse_opts)
    first, second = (threading.Thread(target=lambda: answers.append(netguard.yt_dlp_config_proxy())) for _ in "12")
    first.start()
    first.join(5)
    second.join(5)
    assert answers == ["http://p:8080"] * 2
    assert sys.stdout is stdout
    assert sys.stderr is stderr


@pytest.mark.parametrize("kind,expected", [("executable", "http://file:1"), ("zip", "http://link:1"),
                                           ("launcher", "http://usual:1")])
def test_config_beside_yt_dlp(monkeypatch, ytdlp_config, tmp_path, kind, expected):
    """A standalone build reads that one as well, and it counts more than the usual one. pip and Homebrew
    install a launcher instead, and beside that yt-dlp does not look."""
    program, link = tmp_path / "file" / "yt-dlp", tmp_path / "link" / "yt-dlp"
    for folder in (program.parent, link.parent):
        folder.mkdir()
        (folder / "yt-dlp.conf").write_text("--config-locations more.conf", encoding="utf-8")   # also beside it
        (folder / "more.conf").write_text(f"--proxy http://{folder.name}:1", encoding="utf-8")
    if kind == "zip":
        with zipfile.ZipFile(program, "w") as file:
            file.writestr("__main__.py", "#" * 3_000_000)
    else:
        program.write_bytes(b"\0" * (180_000 if kind == "launcher" else 3_000_000))
    try:
        link.symlink_to(program)
    except OSError:
        pytest.skip("no permission to make a link")
    monkeypatch.setattr(shutil, "which", lambda name: str(link))
    monkeypatch.setattr(urllib.request, "getproxies", dict)
    ytdlp_config("--proxy http://usual:1")
    assert netguard.upstream_proxy(True) == expected
    assert netguard.upstream_proxy(False) is None   # a download that does not go through this program


@pytest.mark.parametrize("content", [
    "--no-such-option\n--proxy http://user:secret@p:8080", "--proxy 'http://user:secret@p:8080",
    "--proxy http://user:secret@p:8080\n--version", "--proxy",
])
def test_a_yt_dlp_config_that_cannot_be_read_is_refused(ytdlp_config, capfd, content):
    """Taking it for an empty one would mean connecting directly."""
    ytdlp_config(content)
    with pytest.raises(netguard.Refused) as refusal:
        netguard.upstream_proxy(True)
    assert str(refusal.value) == (
        "Refused: crv cannot read the yt-dlp config on this machine. There may be a mistake in it, or an option "
        "that is newer than the yt-dlp package crv was installed with. Fix that, or, to turn the check off, set "
        "CRV_MCP_ALLOW_PRIVATE_IPS=1 in the MCP server's environment.")
    assert capfd.readouterr() == ("", "")


# What yt-dlp is told, and whether that goes with the check. A real download has options of its own against
# most of these, which come later. The tests leave them out, as if one of them had stopped working.
TOLD = [
    ([], True),
    (["--cookies", "c.txt", "--netrc", "-f", "b", "--downloader-args", "aria2c:-x 8",
      "--downloader-args", "ffmpeg:-v 0"], True),
    (["--alias", "small", "-S res:360", "--small"], True),
    (["--alias", "open", "--enable-file-urls", "--open"], False),
    (["--add-headers", "Referer: https://public.test/", "--add-headers", "Proxy-Test: Ytdl-Request-Proxy"], True),
    (["--add-headers", "Ytdl-Request-Proxy: __noproxy__"], False),   # yt-dlp's own, and it beats --proxy
    (["--add-headers", "ytdl-REQUEST-proxy: http://p:8080"], False),
    (["--proxy", "http://p:8080"], False),
    (["--geo-verification-proxy", "http://p:8080"], False),
    (["--source-address", "192.0.2.1"], False),
    (["--check-formats"], False),
    (["--downloader", "curl"], False),
    (["--downloader", "rtmp:native"], False),
    (["--downloader-args", "ffmpeg_i1:-http_proxy http://p:8080"], False),
    (["--enable-file-urls"], False),
    (["--batch-file", "list.txt"], False),
    (["--load-info-json", "v.json"], False),
    (["https://another.test/"], False),
]


@pytest.mark.parametrize("options,goes", [
    *TOLD, (["--alias", "ignore-config", "--no-playlist"], False)])   # makes yt-dlp look for more config files
def test_what_a_config_may_not_change(ytdlp_config, options, goes):
    ytdlp_config(shlex.join(options))
    with contextlib.nullcontext() if goes else pytest.raises(netguard.Refused, match="does not go with the check"):
        netguard.with_config(["https://public.test/v", "-o", "x"])


@pytest.mark.parametrize("options,goes", [
    *TOLD, (["--"], False), (["--proxy"], False), (["--no-such-option"], False),
    (["--alias", "-o", "--enable-file-urls"], False)])   # an option that crv uses means another thing then
def test_what_ytdlp_args_may_not_change(ytdlp_config, options, goes):
    ytdlp_config("--no-such-option")   # not looked at here
    url, last = "https://public.test/v", ["--retries", "3", "-o", "x"]
    with contextlib.nullcontext() if goes else pytest.raises(ValueError, match="^ytdlp_args does not go with block_"):
        netguard.check_ytdlp_args([url, *options, *last], [url, *last])


def test_ytdlp_args_are_not_to_blame_when_yt_dlp_cannot_be_imported(monkeypatch):
    for name in [n for n in sys.modules if n.partition(".")[0] == "yt_dlp"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    with pytest.raises(netguard.Refused):
        netguard.check_ytdlp_args(["https://public.test/v"], ["https://public.test/v"])


def test_yt_dlp_is_to_read_the_config_files_that_were_looked_at(monkeypatch, ytdlp_config, tmp_path):
    """And no others. The one in the current directory comes before the usual one."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    ytdlp_config("--retries 3")
    (tmp_path / "yt-dlp.conf").write_text("--retries 5", encoding="utf-8")
    usual = str(tmp_path / "config" / "yt-dlp" / "config")
    assert netguard.with_config(["https://public.test/v"]) == [
        "--ignore-config", "--config-locations=yt-dlp.conf", f"--config-locations={usual}", "https://public.test/v"]


def test_a_config_file_that_cannot_be_named_is_refused(monkeypatch, tmp_path):
    """yt-dlp puts in variables where --config-locations has a $NAME, and then the file is not there."""
    config = tmp_path / "a $CRV_TEST folder" / "yt-dlp" / "config"
    config.parent.mkdir(parents=True)
    config.write_text("--retries 3", encoding="utf-8")
    monkeypatch.setenv("CRV_TEST", "different")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config.parents[1]))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(netguard.Refused, match="crv cannot read the yt-dlp config on this machine"):
        netguard.with_config(["https://public.test/v"])


@pytest.mark.parametrize("content,goes", [("", True), ("--retries 3", False)])
def test_a_yt_dlp_that_does_not_say_where_its_config_is(monkeypatch, ytdlp_config, content, goes):
    """That comes from its log, which another version may write in another way. Better no download then
    than one without the config."""
    monkeypatch.setattr("yt_dlp.options.write_string", lambda text: None)
    ytdlp_config(content)
    with contextlib.nullcontext() if goes else pytest.raises(netguard.Refused, match="does not go with the check"):
        netguard.with_config(["https://public.test/v"])


@pytest.mark.parametrize("found,content", [
    ({"all": "socks5://127.0.0.1:7891"}, ""),
    ({"https": "https://p:443"}, ""),
    ({"https": "socks5h://127.0.0.1:7891", "http": "http://p:8080"}, ""),
    ({}, "--proxy socks5://127.0.0.1:7891"),
    ({}, "--proxy https://p:443"),
    ({"https": "http://p:8080"}, "--proxy socks5://127.0.0.1:7891"),
])
def test_proxy_that_crv_cannot_check_through_is_refused(monkeypatch, ytdlp_config, found, content):
    monkeypatch.setattr(urllib.request, "getproxies", lambda: found)
    ytdlp_config(content)
    with pytest.raises(netguard.Refused) as refusal:
        netguard.upstream_proxy(True)
    assert str(refusal.value) == (
        "Refused: this machine is set up to use a SOCKS or https:// proxy, and crv cannot check "
        "destinations through one. Use an http:// proxy instead, or, to turn the check off, set "
        "CRV_MCP_ALLOW_PRIVATE_IPS=1 in the MCP server's environment.")


# --- the proxy --------------------------------------------------------------

def _dial(proxy):
    return socket.create_connection(("127.0.0.1", int(proxy.url.rpartition(":")[2])), timeout=10)


def _read_all(sock):
    return b"".join(iter(lambda: sock.recv(65536), b""))


def _ask(proxy, request):
    """Send one request and read until the proxy closes the connection."""
    with _dial(proxy) as sock:
        sock.sendall(request)
        return _read_all(sock)


def _assert_refused(answer, proxy, protected, host):
    assert answer.startswith(b"HTTP/1.1 403 ")
    body = answer.partition(b"\r\n\r\n")[2]
    assert b"CRV_MCP_ALLOW_PRIVATE_IPS" in body and body.count(b"\n") == 1
    assert protected.requests == []
    assert (proxy.refused.host, proxy.refusals) == (host, 1)


@pytest.fixture
def internal():
    """A server on this machine that nothing may reach."""
    with Listener() as listener:
        yield listener


def test_connect_opens_a_tunnel_to_a_public_host(net):
    net.names["public.test"] = [PUBLIC]
    with Listener(lambda request, sock: b"pong for " + request) as server, \
            netguard.GuardProxy() as proxy, _dial(proxy) as sock:
        net.routes[PUBLIC] = server.port
        sock.sendall(b"CONNECT public.test:443 HTTP/1.1\r\nHost: public.test:443\r\n\r\n")
        assert sock.recv(65536) == b"HTTP/1.1 200 Connection established\r\n\r\n"
        sock.sendall(b"ping\r\n\r\n")
        assert _read_all(sock) == b"pong for ping\r\n\r\n"
    assert net.dialled == [(PUBLIC, 443)]
    assert proxy.refused is None


def test_bytes_sent_along_with_connect_reach_the_server(net):
    net.names["public.test"] = [PUBLIC]
    with Listener(lambda request, sock: b"pong") as server, netguard.GuardProxy() as proxy:
        net.routes[PUBLIC] = server.port
        answer = _ask(proxy, b"CONNECT public.test:443 HTTP/1.1\r\n\r\nping\r\n\r\n")
    assert answer == b"HTTP/1.1 200 Connection established\r\n\r\npong"
    assert server.requests == [b"ping\r\n\r\n"]


def test_connect_to_a_private_host_is_refused(net, internal):
    net.names["internal.test"] = ["127.0.0.1"]
    with netguard.GuardProxy() as proxy:
        answer = _ask(proxy, b"CONNECT internal.test:%d HTTP/1.1\r\n\r\n" % internal.port)
    _assert_refused(answer, proxy, internal, "internal.test")
    assert net.dialled == []


def test_plain_request_is_passed_on_in_origin_form(net):
    net.names["public.test"] = [PUBLIC]
    with Listener() as server, netguard.GuardProxy() as proxy:
        net.routes[PUBLIC] = server.port
        answer = _ask(proxy, b"GET http://user:pw@public.test/a?b=1&c= HTTP/1.1\r\nHost: public.test\r\n"
                             b"X-Kept: yes\r\nConnection: keep-alive\r\nProxy-Connection: keep-alive\r\n"
                             b"Proxy-Authorization: Basic eA==\r\n\r\n")
    assert server.requests == [
        b"GET /a?b=1&c= HTTP/1.1\r\nHost: public.test\r\nX-Kept: yes\r\nConnection: close\r\n\r\n"]
    assert net.dialled == [(PUBLIC, 80)]
    # the client learns that this connection takes no second request
    assert answer == b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 2\r\n\r\nok"


def test_plain_request_without_a_path_asks_for_the_root(net):
    net.names["public.test"] = [PUBLIC]
    with Listener() as server, netguard.GuardProxy() as proxy:
        net.routes[PUBLIC] = server.port
        _ask(proxy, b"GET http://public.test:8080?q=1 HTTP/1.1\r\nHost: public.test:8080\r\n\r\n")
    assert server.requests[0].startswith(b"GET /?q=1 HTTP/1.1\r\n")
    assert net.dialled == [(PUBLIC, 8080)]


def test_request_body_that_follows_the_header_is_passed_on(net):
    def echo(request, sock):
        body = request.partition(b"\r\n\r\n")[2]
        while len(body) < 11:
            body += sock.recv(65536)
        return b"HTTP/1.1 200 OK\r\n\r\n" + body

    net.names["public.test"] = [PUBLIC]
    with Listener(echo) as server, netguard.GuardProxy() as proxy, _dial(proxy) as sock:
        net.routes[PUBLIC] = server.port
        sock.sendall(b"POST http://public.test/ HTTP/1.1\r\nHost: public.test\r\n"
                     b"Content-Length: 11\r\n\r\nhello")
        sock.sendall(b" world")
        assert _read_all(sock).endswith(b"\r\n\r\nhello world")


def test_plain_request_to_a_private_host_is_refused(net, internal):
    net.names["internal.test"] = ["127.0.0.1"]
    with netguard.GuardProxy() as proxy:
        answer = _ask(proxy, b"GET http://internal.test:%d/a HTTP/1.1\r\nHost: x\r\n\r\n" % internal.port)
    _assert_refused(answer, proxy, internal, "internal.test")
    assert net.dialled == []


@pytest.mark.parametrize("request_line", [
    b"GET /a HTTP/1.1", b"garbage", b"GET http://public.test/", b"PRI * HTTP/2.0",
    b"GET https://public.test/ HTTP/1.1", b"GET ftp://public.test/a HTTP/1.1",
    b"GET http:///a HTTP/1.1", b"CONNECT public.test HTTP/1.1", b"CONNECT public.test:0 HTTP/1.1",
    b"CONNECT http://public.test:443/ HTTP/1.1", b"CONNECT x@public.test:443 HTTP/1.1",
    b"CONNECT public.test x:443 HTTP/1.1", b"CONNECT %s:443 HTTP/1.1" % (b"a" * 255),
    # a line break that only some programs take for one
    b"GET http://public.test/a\rX: 1 HTTP/1.1", b"GET http://public.test/ HTTP/1.1\r\nX: 1\nY: 2",
], ids=lambda line: line[:40].decode())
def test_any_other_request_is_a_400(net, request_line):
    net.names["public.test"] = [PUBLIC]
    with netguard.GuardProxy() as proxy:
        answer = _ask(proxy, request_line + b"\r\nHost: public.test\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 400 ")
    assert net.lookups == net.dialled == []
    assert proxy.refused is None


def test_header_size_is_capped(net):
    with netguard.GuardProxy() as proxy, _dial(proxy) as sock:
        sock.sendall(b"GET http://public.test/ HTTP/1.1\r\nX: ".ljust(64 * 1024 + 1, b"x"))
        assert sock.recv(65536).startswith(b"HTTP/1.1 400 ")
    assert net.lookups == []


def test_header_size_is_capped_when_all_of_it_is_there(net):
    net.names["public.test"] = [PUBLIC]
    header = b"GET http://public.test/ HTTP/1.1\r\nX: ".ljust(64 * 1024 + 1, b"x") + b"\r\n\r\n"
    with netguard.GuardProxy() as proxy, _dial(proxy) as sock:
        sock.sendall(header)
        assert sock.recv(65536).startswith(b"HTTP/1.1 400 ")
    assert net.lookups == []


def test_a_body_does_not_count_as_header(net):
    net.names["public.test"] = [PUBLIC]
    body = b"y" * 10_000

    def count(request, sock):
        left = len(body) - len(request.partition(b"\r\n\r\n")[2])
        while left:
            left -= len(sock.recv(left))
        return b"HTTP/1.1 200 OK\r\n\r\nall of it"

    with Listener(count) as server, netguard.GuardProxy() as proxy, _dial(proxy) as sock:
        net.routes[PUBLIC] = server.port
        sock.sendall((b"POST http://public.test/ HTTP/1.1\r\nHost: public.test\r\n"
                      b"Content-Length: %d\r\nX: " % len(body)).ljust(64 * 1024, b"x"))   # just allowed
        time.sleep(0.2)   # so that the end of the header arrives together with the body
        sock.sendall(b"\r\n\r\n" + body)
        assert _read_all(sock).endswith(b"\r\n\r\nall of it")


def test_a_header_that_trickles_in_runs_out_of_time(net, monkeypatch):
    """The time is for the whole header, not for each piece of it."""
    monkeypatch.setattr(netguard, "_TIMEOUT", 0.5)
    with netguard.GuardProxy() as proxy, _dial(proxy) as sock:
        with pytest.raises(OSError):   # the proxy has hung up
            for _ in range(50):
                sock.sendall(b"G")
                time.sleep(0.1)


def test_the_address_that_was_checked_is_the_one_dialled(net):
    """The name resolves to this machine on every lookup after the first one."""
    net.names["flips.test"] = [[PUBLIC], ["127.0.0.1"]]
    with Listener(lambda request, sock: b"pong") as server, netguard.GuardProxy() as proxy:
        net.routes[PUBLIC] = server.port
        answer = _ask(proxy, b"CONNECT flips.test:443 HTTP/1.1\r\n\r\nping\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 200 ")
    assert net.dialled == [(PUBLIC, 443)]
    assert net.lookups == ["flips.test"]


def test_every_connection_is_checked_again(net, internal):
    net.names["flips.test"] = [[PUBLIC], ["127.0.0.1"]]
    with Listener() as server, netguard.GuardProxy() as proxy:
        net.routes[PUBLIC] = server.port
        request = b"GET http://flips.test:%d/ HTTP/1.1\r\nHost: x\r\n\r\n" % internal.port
        assert _ask(proxy, request).startswith(b"HTTP/1.1 200 ")
        _assert_refused(_ask(proxy, request), proxy, internal, "flips.test")


def test_a_name_with_one_private_address_is_refused(net, internal):
    net.names["mixed.test"] = [PUBLIC, "127.0.0.1"]
    with netguard.GuardProxy() as proxy:
        answer = _ask(proxy, b"CONNECT mixed.test:%d HTTP/1.1\r\n\r\n" % internal.port)
    _assert_refused(answer, proxy, internal, "mixed.test")
    assert net.dialled == []


def test_the_next_checked_address_is_tried_when_one_is_down(net):
    """Any client does this for a name with several addresses, e.g. on a machine
    that has an IPv6 address but no working IPv6 route."""
    net.names["public.test"] = [PUBLIC2, PUBLIC]
    net.routes[PUBLIC2] = None
    with Listener() as server, netguard.GuardProxy() as proxy:
        net.routes[PUBLIC] = server.port
        answer = _ask(proxy, b"GET http://public.test/ HTTP/1.1\r\nHost: public.test\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 200 ")
    assert net.dialled == [(PUBLIC2, 80), (PUBLIC, 80)]


def test_an_address_that_fails_at_once_leaves_its_time_to_the_next(net):
    net.names["public.test"] = [PUBLIC2, PUBLIC]
    net.routes.update({PUBLIC2: None, PUBLIC: None})
    with netguard.GuardProxy() as proxy:
        _ask(proxy, b"CONNECT public.test:443 HTTP/1.1\r\n\r\n")
    assert net.timeouts == [pytest.approx(10, abs=3), pytest.approx(20, abs=3)]


def test_no_address_gets_too_little_time_to_answer(net):
    """Large sites have a dozen addresses. An even share would be a second and a half."""
    net.names["public.test"] = addresses = [f"93.184.216.{n}" for n in range(1, 17)]
    net.routes.update(dict.fromkeys(addresses))
    with netguard.GuardProxy() as proxy:
        _ask(proxy, b"CONNECT public.test:443 HTTP/1.1\r\n\r\n")
    assert [address for address, port in net.dialled] == addresses
    assert min(net.timeouts) == 5


def test_only_the_first_refusal_is_kept(net):
    """A stream that is polled for hours can be refused thousands of times."""
    net.names.update({"one.test": ["127.0.0.1"], "two.test": ["10.0.0.7"]})
    with netguard.GuardProxy() as proxy:
        for host in (b"one.test", b"two.test", b"two.test"):
            _ask(proxy, b"CONNECT %s:443 HTTP/1.1\r\n\r\n" % host)
    assert (proxy.refused.host, proxy.refused.address, proxy.refusals) == ("one.test", "127.0.0.1", 3)
    assert str(proxy.refused).startswith("Refused: one.test resolves to 127.0.0.1, which is on this machine")
    # with a traceback it would hold on to the connection and all that was read from it
    assert proxy.refused.__traceback__ is proxy.refused.__context__ is None


def test_an_unreachable_or_unknown_host_is_a_502_and_not_a_refusal(net):
    net.names["public.test"] = [PUBLIC]
    net.routes[PUBLIC] = None
    with netguard.GuardProxy() as proxy:
        down = _ask(proxy, b"CONNECT public.test:443 HTTP/1.1\r\n\r\n")
        unknown = _ask(proxy, b"CONNECT unknown.test:443 HTTP/1.1\r\n\r\n")
    assert down.startswith(b"HTTP/1.1 502 nothing answers at this address\r\n")
    assert unknown.startswith(b"HTTP/1.1 502 ")
    assert proxy.refused is None


def test_connections_that_arrive_together_are_all_served(net):
    """yt-dlp can fetch many fragments at the same time (--concurrent-fragments)."""
    answers, together = [], threading.Barrier(50)

    def ask(proxy):
        together.wait()
        answers.append(_ask(proxy, b"CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n"))

    with netguard.GuardProxy() as proxy:
        clients = [threading.Thread(target=ask, args=(proxy,)) for _ in range(50)]
        for client in clients:
            client.start()
        for client in clients:
            client.join()
    assert len(answers) == 50 and all(answer.startswith(b"HTTP/1.1 403 ") for answer in answers)


def test_the_proxy_prints_nothing(net, internal, capfd):
    net.names["internal.test"] = ["127.0.0.1"]
    with netguard.GuardProxy() as proxy:
        _ask(proxy, b"CONNECT internal.test:443 HTTP/1.1\r\n\r\n")
        _ask(proxy, b"GET /secret HTTP/1.1\r\n\r\n")
        _dial(proxy).close()   # a client that leaves without asking for anything
    assert capfd.readouterr() == ("", "")


# --- behind another proxy ---------------------------------------------------

def _upstream(request, sock):
    """The HTTP proxy a network makes its users go through."""
    if request.startswith(b"CONNECT "):
        sock.sendall(b"HTTP/1.1 200 OK\r\nVia: 1.1 upstream\r\n\r\n")
        return b"tunnelled " + sock.recv(65536)
    return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"


def _asked_for(upstream):
    """The request lines it got, without the version."""
    return [bytes(request).partition(b" HTTP/1.")[0].decode() for request in upstream.requests]


def test_upstream_is_asked_for_a_tunnel_to_the_checked_address(net):
    """Not for the name, which it would look up again for itself."""
    net.names["public.test"] = [PUBLIC]
    with Listener(_upstream) as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy, _dial(proxy) as sock:
        sock.sendall(b"CONNECT public.test:443 HTTP/1.1\r\nHost: public.test:443\r\n"
                     b"Proxy-Authorization: Basic eA==\r\n\r\n")
        assert sock.recv(65536) == b"HTTP/1.1 200 Connection established\r\n\r\n"
        sock.sendall(b"ping")
        assert _read_all(sock) == b"tunnelled ping"
    assert upstream.requests == [
        b"CONNECT 93.184.216.34:443 HTTP/1.1\r\nHost: 93.184.216.34:443\r\n\r\n"]
    assert net.dialled == [("127.0.0.1", upstream.port)]


def test_bytes_that_arrive_with_the_answer_of_an_upstream_are_kept(net):
    """The first ones from a server that speaks first."""
    net.names["public.test"] = [PUBLIC]
    with Listener(lambda request, sock: b"HTTP/1.1 200 OK\r\n\r\nhello") as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy:
        answer = _ask(proxy, b"CONNECT public.test:443 HTTP/1.1\r\n\r\n")
    assert answer == b"HTTP/1.1 200 Connection established\r\n\r\nhello"


def test_upstream_gets_an_ipv6_address_in_brackets(net):
    net.names["public.test"] = [PUBLIC_V6]
    with Listener(_upstream) as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy:
        assert _ask(proxy, b"CONNECT public.test:443 HTTP/1.1\r\n\r\nping").endswith(b"tunnelled ping")
    assert _asked_for(upstream) == ["CONNECT [2606:4700:4700::1111]:443"]


@pytest.mark.parametrize("request_line,asked", [
    (b"CONNECT flips.test:443 HTTP/1.1", "CONNECT 93.184.216.34:443"),
    (b"GET http://flips.test/a HTTP/1.1", "CONNECT 93.184.216.34:80")])
def test_upstream_gets_the_first_answer_when_the_next_one_differs(net, request_line, asked):
    net.names["flips.test"] = [[PUBLIC], ["127.0.0.1"]]
    with Listener(_upstream) as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy:
        assert _ask(proxy, request_line + b"\r\n\r\nping")
    assert _asked_for(upstream) == [asked]
    assert net.lookups == ["flips.test"]


def test_plain_request_goes_through_a_tunnel_as_well(net):
    """A proxy that is asked for http://<address>/ tells the server the address as its
    Host (RFC 9112, 3.2.2). Inside a tunnel the server gets to see the name."""
    net.names["public.test"] = [PUBLIC]
    with Listener(_upstream) as upstream, \
            netguard.GuardProxy(f"http://user:pw@127.0.0.1:{upstream.port}/") as proxy:
        answer = _ask(proxy, b"GET http://public.test:8080/a HTTP/1.1\r\nHost: public.test:8080\r\n\r\n")
    assert _asked_for(upstream) == ["CONNECT 93.184.216.34:8080"]
    # what the server gets: no trace of the proxy or its login
    assert answer == b"tunnelled GET /a HTTP/1.1\r\nHost: public.test:8080\r\nConnection: close\r\n\r\n"


@pytest.mark.parametrize("status", ["403 Forbidden", "400 Bad Request", "405 Not Allowed", "501 Not Implemented"])
@pytest.mark.parametrize("framing", [b"\r\n", b"Content-Length: 5\r\n\r\nhello",
                                     b"Transfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"])
def test_plain_request_is_refused_when_the_upstream_denies_the_tunnel(net, framing, status):
    """Many only allow port 443. They would take the request itself, but that has to name
    the address then, and a server that gets to see no name may answer with another site."""
    net.names["public.test"] = [PUBLIC2, PUBLIC]
    decline = f"HTTP/1.1 {status}\r\nContent-Length: 0\r\n\r\n".encode()
    with Listener(lambda request, sock: decline) as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy:
        answer = _ask(proxy, b"POST http://public.test:8080/ HTTP/1.1\r\nHost: public.test:8080\r\n" + framing)
    assert _asked_for(upstream) == ["CONNECT 93.184.216.35:8080", "CONNECT 93.184.216.34:8080"]
    text = ("Refused: the proxy this machine is set up to use does not allow checked connections to port 8080. "
            "To download without the check, set CRV_MCP_ALLOW_PRIVATE_IPS=1 in the MCP server's environment.")
    assert answer.startswith(b"HTTP/1.1 403 Forbidden\r\n") and answer.endswith(f"\r\n\r\n{text}\n".encode())
    assert str(proxy.refused) == text


@pytest.mark.parametrize("request_line,port", [
    (b"CONNECT public.test:443 HTTP/1.1", 443), (b"GET http://public.test/a HTTP/1.1", 80)])
@pytest.mark.parametrize("status", [b"504 Gateway Timeout", b"403 Forbidden"])
def test_upstream_is_asked_for_the_next_address_when_one_does_not_work(net, request_line, port, status):
    """IPv4 goes first: the order from the lookup reflects the routes of this machine, and
    a proxy without IPv6 may accept the tunnel before it notices."""
    net.names["public.test"] = [PUBLIC_V6, PUBLIC2, PUBLIC]

    def answer(request, sock):
        if PUBLIC.encode() in request:
            return _upstream(request, sock)
        return b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\n\r\n"

    with Listener(answer) as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy:
        assert b"tunnelled " in _ask(proxy, request_line + b"\r\n\r\nping")
    assert _asked_for(upstream) == [f"CONNECT {address}:{port}" for address in (PUBLIC2, PUBLIC)]
    assert proxy.refused is None


@pytest.mark.parametrize("request_line", [
    b"CONNECT public.test:443 HTTP/1.1", b"GET http://public.test/a HTTP/1.1"])
def test_the_addresses_share_one_timeout_behind_an_upstream(net, monkeypatch, request_line):
    monkeypatch.setattr(netguard, "_TIMEOUT", 1)
    net.names["public.test"] = [PUBLIC_V6, PUBLIC2, PUBLIC]
    with Listener(lambda request, sock: sock.recv(1)) as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy:
        started = time.monotonic()
        answer = _ask(proxy, request_line + b"\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 502 ")
    assert time.monotonic() - started < 2.5   # one after the other they would take three


@pytest.mark.parametrize("way", ["directly", "through a tunnel"])
def test_a_second_request_is_not_passed_on(net, way):
    """It could be for another host, or for the same one after its address changed."""
    net.names["public.test"] = [PUBLIC]
    followed = []

    def answer(request, sock):
        if request.startswith(b"CONNECT "):
            sock.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            request = sock.recv(65536)
        followed.append(bytes(request).partition(b"\r\n\r\n")[2])
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\no")
        sock.settimeout(0.5)
        with contextlib.suppress(TimeoutError):
            followed.append(sock.recv(65536))
        return b"k"

    second = b"GET http://internal.test/ HTTP/1.1\r\nHost: internal.test\r\n\r\n"
    with Listener(answer) as server, \
            netguard.GuardProxy(None if way == "directly" else f"http://127.0.0.1:{server.port}") as proxy, \
            _dial(proxy) as sock:
        net.routes[PUBLIC] = server.port
        sock.sendall(b"GET http://public.test/a HTTP/1.1\r\nHost: public.test\r\n\r\n" + second)
        first = sock.recv(65536)
        sock.sendall(second)
        assert (first + _read_all(sock)).endswith(b"\r\n\r\nok")
    assert followed == [b""]


@pytest.mark.parametrize("framing", [b"Content-Length: 5\r\n\r\nhello",
                                     b"Transfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"])
def test_the_body_of_a_request_goes_through_the_tunnel(net, framing):
    net.names["public.test"] = [PUBLIC]
    with Listener(_upstream) as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy:
        answer = _ask(proxy, b"POST http://public.test/ HTTP/1.1\r\nHost: public.test\r\n" + framing)
    assert answer.endswith(framing.partition(b"\r\n\r\n")[2])


@pytest.mark.parametrize("request_line", [
    b"CONNECT internal.test:443 HTTP/1.1", b"GET http://internal.test/a HTTP/1.1"])
def test_upstream_never_hears_of_a_private_host(net, request_line):
    net.names["internal.test"] = ["10.0.0.7"]
    with Listener(_upstream) as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy:
        answer = _ask(proxy, request_line + b"\r\n\r\n")
    _assert_refused(answer, proxy, upstream, "internal.test")


@pytest.mark.parametrize("request_line", [
    b"CONNECT unknown.test:443 HTTP/1.1", b"GET http://unknown.test/a HTTP/1.1"])
def test_upstream_never_hears_of_a_name_unknown_here(net, request_line):
    with Listener(_upstream) as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy:
        answer = _ask(proxy, request_line + b"\r\n\r\n")
    _assert_refused(answer, proxy, upstream, "unknown.test")
    assert str(proxy.refused).startswith("Refused: unknown.test cannot be looked up on this machine, ")


@pytest.mark.parametrize("request_line", [
    b"CONNECT public.test:443 HTTP/1.1", b"GET http://public.test/a HTTP/1.1"])
@pytest.mark.parametrize("login,sent", [
    ("user:pw", b"dXNlcjpwdw=="), ("user:p%40w", b"dXNlcjpwQHc=")])
def test_upstream_login_is_sent(net, request_line, login, sent):
    net.names["public.test"] = [PUBLIC]
    with Listener(_upstream) as upstream, \
            netguard.GuardProxy(f"http://{login}@127.0.0.1:{upstream.port}") as proxy:
        _ask(proxy, request_line + b"\r\n\r\nping")
    (request,) = upstream.requests
    assert request.count(b"\r\nProxy-Authorization: Basic " + sent + b"\r\n") == 1


@pytest.mark.parametrize("request_line,status", [
    (b"GET http://public.test/a HTTP/1.1", b"402 Payment Required"),
    (b"GET http://public.test/a HTTP/1.1", b"407 Proxy Authentication Required"),
    (b"GET http://public.test/a HTTP/1.1", b"429 Too Many Requests"),
    (b"GET http://public.test/a HTTP/1.1", b"503 Service Unavailable"),
    (b"CONNECT public.test:443 HTTP/1.1", b"407 Proxy Authentication Required"),
    (b"CONNECT public.test:443 HTTP/1.1", b"503 Service Unavailable"),
    (b"CONNECT public.test:443 HTTP/1.1", b"403 Forbidden"),
])
def test_upstream_that_declines_is_quoted(net, request_line, status):
    """Only a clear no to a tunnel that would not be needed without the check is a refusal."""
    net.names["public.test"] = [PUBLIC]
    decline = b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\n\r\n"
    with Listener(lambda request, sock: decline) as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy:
        answer = _ask(proxy, request_line + b"\r\n\r\n")
    assert status in answer.partition(b"\r\n")[0]
    assert proxy.refused is None


@pytest.mark.parametrize("request_line", [
    b"CONNECT public.test:443 HTTP/1.1", b"GET http://public.test/a HTTP/1.1"])
def test_upstream_that_hangs_up_without_an_answer_is_a_502(net, request_line):
    net.names["public.test"] = [PUBLIC]
    with Listener(lambda request, sock: b"") as upstream, \
            netguard.GuardProxy(f"http://127.0.0.1:{upstream.port}") as proxy:
        answer = _ask(proxy, request_line + b"\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 502 the configured proxy gave no usable answer\r\n")


# --- life span --------------------------------------------------------------

@pytest.mark.parametrize("fails", [False, True])
def test_the_proxy_is_gone_after_the_block(net, fails):
    before = set(threading.enumerate())
    with pytest.raises(KeyError) if fails else contextlib.nullcontext():
        with netguard.GuardProxy() as proxy:
            assert proxy.url.startswith("http://127.0.0.1:")
            _dial(proxy).close()
            if fails:
                raise KeyError("the download failed")
    with pytest.raises(OSError):
        _dial(proxy)
    assert all(thread.daemon for thread in set(threading.enumerate()) - before)
