"""Refuse loopback and private destinations while a video is being downloaded.

The MCP server fetches whatever URL its client hands it, and one download makes
many requests: redirects, embedded players, playlist entries. They go through a
small proxy that only exists while the download runs. It checks each of them at the
point where the connection is opened, on the address it is about to go to. It speaks
http(s) only, and what cannot pass through it, such as RTMP, is not downloaded
(_checked_command in core.py).

Standard library only, except that yt-dlp says what is in its config.
The CLI, crv-web and library calls run without any of this.
"""
from __future__ import annotations

import base64
import contextlib
import io
import ipaddress
import os
import re
import selectors
import shutil
import socket
import socketserver
import threading
import time
import urllib.error
import urllib.request
import zipfile
from urllib.parse import unquote, urlsplit

ALLOW_ENV = "CRV_MCP_ALLOW_PRIVATE_IPS"

_getaddrinfo = socket.getaddrinfo   # module-level so the tests can stand in for the network
_connect = socket.create_connection

# Spelled out instead of ipaddress.is_private / is_global, which draw the line
# elsewhere: 198.18.0.0/15 must stay allowed because proxy tools in "fake-ip" mode
# answer every DNS query from it, and 100.64.0.0/10 does not count as private there.
_BLOCKED_V4 = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.168.0.0/16",
    "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4")]
# Mapped, translated and NAT64 addresses: the last 32 bits are the IPv4 address
# the traffic ends up at, so that is the one to judge.
_CARRIES_V4 = [ipaddress.ip_network(n) for n in
               ("::ffff:0:0/96", "::ffff:0:0:0/96", "64:ff9b::/96")]
_PUBLIC_V6 = ipaddress.ip_network("2000::/3")
# What lies in there without being a public host: protocol assignments (Teredo and
# ORCHID among them), documentation, and 6to4, which wraps another IPv4 address.
_BLOCKED_V6 = [ipaddress.ip_network(n) for n in
               ("2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20")]

# host or host:port, an IPv6 address in brackets. Nothing looser: two programs may
# read a sloppy one as two different hosts. A name has 254 characters at most.
_AUTHORITY = re.compile(r"(\[[^\[\]@\s]{1,254}\]|[^\[\]:@\s]{1,254})(?::([0-9]*))?")

_HEADER_LIMIT = 64 * 1024
_TIMEOUT = 20         # seconds for the client to ask, and again for the server to be reached
_FAIR_TRY = 5         # seconds of these that one of many addresses gets at least
_IDLE_TIMEOUT = 300   # seconds without a byte in either direction
_PROXY_HEADERS = ("connection", "keep-alive", "proxy-connection", "proxy-authorization")


class Refused(Exception):
    """A download crv does not go through with. str() is for the user."""

    def __init__(self, reason: str, host: str = "", address: str = ""):
        self.reason = reason    # up to the words that lead to the switch
        self.host = host        # as the caller wrote it
        self.address = address  # the private address it resolved to, if that is the reason
        super().__init__(f"Refused: {reason} set {ALLOW_ENV}=1 in the MCP server's environment.")


def is_blocked(address: str) -> bool:
    """True when the address is on this machine or a private network."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])   # drop a scope id (fe80::1%en0)
    except ValueError:
        return True
    if ip.version == 6 and any(ip in net for net in _CARRIES_V4):
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip.version == 6:
        return ip not in _PUBLIC_V6 or any(ip in net for net in _BLOCKED_V6)
    return any(ip in net for net in _BLOCKED_V4)


def resolve_checked(host: str, port: int, behind_proxy: bool = False) -> list[str]:
    """Every address of host, all of them checked. One private address refuses the
    whole name, so it never matters which one gets picked. Connect to what this
    returns, never to the name: a second lookup may answer differently.
    Raises OSError when the name does not resolve. Behind a proxy that is a refusal:
    the proxy may know the name, and then nobody has checked where it leads."""
    name = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        found = _getaddrinfo(name, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:   # UnicodeError: not a valid host name
        if behind_proxy:
            raise Refused(f"{host} cannot be looked up on this machine, so crv cannot check "
                          "where it leads. To allow it anyway,", host) from e
        raise OSError(f"cannot look up this host name: {e}") from e
    addresses = list(dict.fromkeys(info[4][0] for info in found))
    for address in addresses:
        if is_blocked(address):
            raise Refused(f"{host} resolves to {address}, which is on this machine or a private "
                          "network. To allow local and private addresses,", host, address)
    return addresses


def _host_port(authority: str, default: int = 0) -> tuple[str, int]:
    """Split host[:port]. ValueError when the host or the port is unusable."""
    found = _AUTHORITY.fullmatch(authority)
    port = int(found[2] or default) if found else 0
    if not 0 < port < 65536:
        raise ValueError("no usable host and port")
    return found[1], port


def _netloc(address: str, port: int) -> str:
    return f"[{address}]:{port}" if ":" in address else f"{address}:{port}"


def check_url(url: str, upstream: str | None = None) -> None:
    """Refuse an http(s) URL that names a private destination. This only gives a
    clear answer early; GuardProxy decides about every connection that follows.
    upstream is the proxy it will use, from upstream_proxy()."""
    malformed = "this URL is not in a form crv can check. To allow it anyway,"
    if re.search(r"[\\\s\x00-\x1f\x7f-\x9f]", url):
        raise Refused(malformed)
    try:
        authority = urlsplit(url).netloc.rpartition("@")[2]
        host, port = _host_port(authority, 443 if url.startswith("https:") else 80)
    except ValueError:
        raise Refused(malformed) from None
    try:
        resolve_checked(host, port, behind_proxy=bool(upstream))
    except OSError:
        pass   # an unknown name: yt-dlp reports it


def allow_private_from_env() -> bool:
    """True when whoever runs the server switched the check off."""
    return os.environ.get(ALLOW_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def upstream_proxy(reads_config: bool) -> str | None:
    """The http:// proxy a download uses to get out, None when it connects directly.

    Found in the order yt-dlp follows, so that a download keeps its proxy when it is
    checked: --proxy in yt-dlp's config files, unless crv runs yt-dlp in a way that never
    reads_config, then the *_proxy variables and the system settings. GuardProxy only
    speaks plain HTTP to a proxy. A SOCKS or https:// one is Refused, because leaving it
    out would mean connecting directly from a machine whose owner decided against that,
    and so is a config that cannot be read. A SOCKS proxy that only the system settings
    of a Mac name does not count ("socks" here): yt-dlp never uses that one."""
    configured = yt_dlp_config_proxy() if reads_config else None
    found = urllib.request.getproxies() if configured is None else {"all": configured}
    proxy = found.get("https") or found.get("http") or found.get("all")
    if not proxy or proxy == "__noproxy__":   # --proxy "" and yt-dlp's own word for the same
        return None
    if "://" not in proxy:   # "host:port" and "//host:port" mean http, as yt-dlp reads them
        proxy = "http://" + proxy.removeprefix("//")
    if not proxy.lower().startswith("http://"):
        raise Refused("this machine is set up to use a SOCKS or https:// proxy, and crv cannot "
                      "check destinations through one. Use an http:// proxy instead, or, to turn "
                      "the check off,")
    return proxy


# sys.stdout and sys.stderr are the same for all threads, and the MCP SDK runs each call of a
# tool in one of its own. Two that replace them at once would not put the right ones back.
_STREAMS = threading.Lock()


def _parse(args: list[str], search: bool = False):
    """The options and the URLs in args, and the log, as yt-dlp itself reads them. With search
    it looks for its config files as well. Refused when it cannot read them. Not with its
    parse_options(), which takes the options of this process for its own, or skips the config
    files, and may ask for a password."""
    log = io.StringIO()
    try:
        from yt_dlp.options import parseOpts
        # Some options make it print: --version to stdout, which belongs to the MCP client,
        # and --verbose to stderr, with the login of the proxy.
        with _STREAMS, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(log):
            _, options, urls = parseOpts(args, ignore_config_files=not search)
    except (Exception, SystemExit):   # refused, whatever it is. The message may quote a login
        raise Refused("crv cannot read the yt-dlp config on this machine. There may be a mistake in it, or an "
                      "option that is newer than the yt-dlp package crv was installed with. Fix that, or, to turn "
                      "the check off,") from None
    return options, urls, log.getvalue()


def _beside_yt_dlp() -> list[str]:
    """Options that name the config file beside a standalone yt-dlp. The package imported here finds
    the others by itself."""
    program = shutil.which("yt-dlp")
    # What pip, uv and Homebrew install is a launcher of less than 200 KB, and yt-dlp does not look
    # beside that. The smallest standalone build, the zip, has 3 MB.
    if not program or os.path.getsize(program) < 1_000_000:
        return []
    # The zip goes by the path it was started with, the others by the one that links lead to
    file = os.path.join(os.path.dirname(program if zipfile.is_zipfile(program) else os.path.realpath(program)),
                        "yt-dlp.conf")
    return [f"--config-locations={file}"] if os.path.exists(file) else []


def yt_dlp_config_proxy() -> str | None:
    """--proxy from yt-dlp's config files."""
    return _parse(_beside_yt_dlp(), search=True)[0].proxy


def _outcome(args: list[str]) -> tuple:
    """What a command line for yt-dlp comes to, as far as the check goes."""
    options, urls, _ = _parse(args)
    return (urls, options.ignoreconfig, options.batchfile, options.load_info_filename, options.enable_file_urls,
            options.proxy, options.geo_verification_proxy, options.source_address, options.check_formats,
            options.external_downloader, options.external_downloader_args.get("ffmpeg_i1"),
            # yt-dlp does not send this header. It is another way to name a proxy, and beats --proxy.
            "ytdl-request-proxy" in map(str.lower, options.headers))


def with_config(args: list[str]) -> list[str]:
    """args, a command line for yt-dlp, with the config files of the executable named in it, so that it
    reads those that were looked at here and no others: with a Python of its own it would look in one
    more place. Refused when they change what comes out of args. They can, although args count last:
    a -- in a config file turns all of them into URLs, an --alias can give --ignore-config another
    meaning, and nothing undoes --enable-file-urls."""
    files = _beside_yt_dlp()
    found, _, log = _parse([*files, "--verbose"], search=True)
    files += [f"--config-locations={file}" for file in re.findall(r'(?m)^\[debug\] \w+ config "(.+?)": \[', log)]
    # A log is no interface, so make sure that yt-dlp gets the same from the files that it names
    named = vars(_parse([*files, "--verbose"])[0])
    lost = {name for name, value in vars(found).items() if value != named.get(name)}
    lost -= {"config_locations", "_triggered_aliases"}   # how it got to the files, and a counter
    command = ["--ignore-config", *files, *args]
    if lost or _outcome(command) != _outcome(["--ignore-config", *args]):
        raise Refused("the yt-dlp config on this machine does not go with the check, most likely because of "
                      "--enable-file-urls, --batch-file, --load-info-json, a URL or a -- on its own in it. "
                      "Take that out, or, to turn the check off,")
    return command


def check_ytdlp_args(args: list[str], without: list[str]) -> None:
    """ValueError when the ytdlp_args that a caller of process() put in args change what comes out of
    the command line without them. They can do the same as a config, and with_config() does not notice,
    because it looks for what the config changes in args."""
    expected = _outcome(["--ignore-config", *without])
    with contextlib.suppress(Refused):   # its words are about the config
        if _outcome(["--ignore-config", *args]) == expected:
            return
    raise ValueError("ytdlp_args does not go with block_private=True, most likely because of --enable-file-urls, "
                     "--batch-file, --load-info-json, a URL or a -- on its own in it, or an option that the yt-dlp "
                     "package crv was installed with does not know")


def child_env(proxy: str) -> dict[str, str]:
    """Environment for a program that has to send every request to proxy, without
    exceptions: NO_PROXY is dropped, and with the *_proxy variables set Python's
    urllib does not consult the system's own list of them (macOS, Windows) either."""
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    return {**env, "http_proxy": proxy, "https_proxy": proxy, "all_proxy": proxy}


class _EveryRequest(urllib.request.ProxyHandler):
    """ProxyHandler without the exceptions child_env() is about."""

    def proxy_open(self, req, proxy, type):
        req.set_proxy(urlsplit(proxy).netloc, "http")
        if type == "ftp":   # an http request from here on, so hand it to those handlers
            return self.parent.open(req, timeout=req.timeout)
        return None

    def file_open(self, req):   # comes before the handler of urllib that would read it
        raise urllib.error.URLError("a file on this machine is not downloaded")


def opener(proxy: str) -> urllib.request.OpenerDirector:
    """urllib for this process, with every request going to proxy."""
    return urllib.request.build_opener(_EveryRequest(dict.fromkeys(("http", "https", "ftp"), proxy)))


class GuardProxy:
    """An HTTP proxy on 127.0.0.1, alive for one with block, that only connects to
    public addresses. It looks every destination up itself and connects to the
    address it checked, so each redirect, embedded URL or playlist entry gets the
    same check as the first URL.

    upstream is the http:// proxy this machine needs to get out, if it has one.
    """

    def __init__(self, upstream: str | None = None):
        self.url = ""
        self.refused: Refused | None = None   # the first one; filled by the handler threads
        self.refusals = 0
        self._lock = threading.Lock()
        self._upstream = _Upstream(upstream) if upstream else None

    def __enter__(self) -> GuardProxy:
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.guard = self
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1},
                         daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _note(self, refusal: Refused) -> None:
        """Keep the first refusal and count the others. What is kept is a copy: with its
        traceback the original would hold on to the connection."""
        with self._lock:
            self.refusals += 1
            if not self.refused:
                self.refused = Refused(refusal.reason, refusal.host, refusal.address)


class _TunnelDenied(OSError):
    """The proxy does not open tunnels, or not to this port."""


class _Upstream:
    """The http:// proxy this machine needs to get out. It is only ever asked for a tunnel
    to an address that was checked here. A name it would look up again for itself, and
    nobody would know what it found."""

    def __init__(self, url: str):
        login, _, authority = urlsplit(url).netloc.rpartition("@")
        host, port = _host_port(authority, 80)
        self._address = host.strip("[]"), port
        self._login = ""
        if login:
            token = base64.b64encode(unquote(login).encode()).decode()
            self._login = f"Proxy-Authorization: Basic {token}\r\n"

    def tunnel(self, target: str, seconds: float) -> tuple[socket.socket, bytes]:
        """A connection to target, and what already arrived on it."""
        deadline = time.monotonic() + seconds
        with _closed_on_error(_connect(self._address, timeout=seconds)) as sock:
            sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{self._login}\r\n".encode("latin-1"))
            try:
                status, _, early = _read_header(sock, deadline)
            except ValueError as e:
                raise OSError("the configured proxy gave no usable answer") from e
            if not re.match(r"HTTP/1\.\d 2\d\d\b", status):
                # about this port, or tunnels at all. Not the login (407), the rate (429), the server (502)
                denied = re.match(r"HTTP/1\.\d (?:400|403|405|501)\b", status)
                raise (_TunnelDenied if denied else OSError)(f"the configured proxy answered: {status}")
        return sock, early


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 128   # the default of 5 turns some away when many arrive together


class _Handler(socketserver.BaseRequestHandler):
    """One connection, one request: a second one could be for another host."""

    def handle(self) -> None:
        guard: GuardProxy = self.server.guard
        with contextlib.suppress(OSError):   # a side that hung up needs no answer
            try:
                remote, tunnel, complete = self._open(guard)
            except Refused as e:
                guard._note(e)
                self._answer("403 Forbidden", str(e))
            except ValueError:
                self._answer("400 Bad Request", "Only CONNECT and http:// URLs are served here.")
            except OSError as e:
                # in the status line, because that is the part yt-dlp shows
                self._answer(f"502 {' '.join(str(e).split())}", "Cannot reach this host.")
            else:
                with remote:
                    _relay(self.request, remote, tunnel, complete)

    def _open(self, guard: GuardProxy) -> tuple[socket.socket, bool, bool]:
        """Read the request, check where it goes, connect there and pass it on. Returns the
        connection, whether it is a tunnel, and whether the request was complete."""
        line, headers, rest = _read_header(self.request, time.monotonic() + _TIMEOUT)
        self.request.settimeout(_TIMEOUT)
        if re.search(r"[\r\n\0]", line + "".join(headers)):
            raise ValueError("a line break that only some programs take for one")
        method, _, line = line.partition(" ")
        target, _, version = line.rpartition(" ")
        tunnel = method == "CONNECT"
        url = re.fullmatch(r"http://([^/?#]*)(.*)", target, re.I)
        if not version.startswith("HTTP/1.") or not (tunnel or url):
            raise ValueError("neither CONNECT nor a complete http:// URL")
        host, port = _host_port(target if tunnel else url[1].rpartition("@")[2], 0 if tunnel else 80)
        upstream = guard._upstream
        addresses = resolve_checked(host, port, behind_proxy=upstream is not None)
        if upstream:
            # IPv4 first: the order of a lookup reflects the routes of this machine, and a
            # proxy without IPv6 may accept the tunnel before it notices
            addresses.sort(key=lambda address: ":" in address)
        deadline = time.monotonic() + _TIMEOUT

        def connect(address: str, seconds: float) -> tuple[socket.socket, bytes]:
            if upstream:
                return upstream.tunnel(_netloc(address, port), seconds)
            return _connect((address, port), timeout=seconds), b""

        try:
            remote, answer = _first_that_works(addresses, deadline, connect)
        except _TunnelDenied as e:
            if tunnel:
                raise   # this one needs a tunnel with or without the check
            # Many proxies only allow port 443. They would take the request itself, but it has to
            # name the address then. A proxy tells the server the host from the URL (RFC 9112,
            # 3.2.2), and one that gets to see no name may answer with another site.
            raise Refused("the proxy this machine is set up to use does not allow checked connections "
                          f"to port {port}. To download without the check,", host) from e
        complete = False
        if tunnel:
            answer, request = b"HTTP/1.1 200 Connection established\r\n\r\n" + answer, rest
        else:
            path = url[2] if url[2].startswith("/") else "/" + url[2]
            named = [(h.partition(":")[0].strip().lower(), h) for h in headers]
            kept = [h for name, h in named if name not in _PROXY_HEADERS]
            # One of these announces a body (RFC 9112, 6). Without it, what follows is another
            # request, and nobody has checked where that one goes.
            complete = not any(name in ("content-length", "transfer-encoding") for name, h in named)
            header = "\r\n".join([f"{method} {path} {version}", *kept, "Connection: close", "", ""])
            request = header.encode("latin-1") + (b"" if complete else rest)
        with _closed_on_error(remote):
            remote.settimeout(_TIMEOUT)
            self.request.sendall(answer)
            remote.sendall(request)
        return remote, tunnel, complete

    def _answer(self, status: str, text: str) -> None:
        body = (text + "\n").encode()
        self.request.sendall(
            f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: "
            f"{len(body)}\r\nConnection: close\r\n\r\n".encode("latin-1", "replace") + body)


@contextlib.contextmanager
def _closed_on_error(sock: socket.socket):
    try:
        yield sock
    except BaseException:
        sock.close()
        raise


def _time_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("timed out")
    return left


def _read_header(sock: socket.socket, deadline: float) -> tuple[str, list[str], bytes]:
    """The first line, the header lines, and what already arrived behind them."""
    data = b""
    while True:
        header, end, rest = data.partition(b"\r\n\r\n")
        if len(header) > _HEADER_LIMIT:
            raise ValueError("the header is too large")
        if end:
            first, *lines = header.decode("latin-1").split("\r\n")
            return first, lines, rest
        sock.settimeout(_time_left(deadline))   # for all of it, not for each piece
        chunk = sock.recv(65536)
        if not chunk:
            raise ValueError("the connection closed inside the header")
        data += chunk


def _first_that_works(addresses: list[str], deadline: float, attempt):
    """attempt(address, seconds) for one checked address after the other, the way any
    client treats a name with several: one may be down, or be an IPv6 address that is
    not routed here. They share the time until the deadline, because the client waits
    no longer than that either."""
    failure = OSError("no address to connect to")
    for tried, address in enumerate(addresses):
        try:
            left = _time_left(deadline)
            return attempt(address, min(left, max(_FAIR_TRY, left / (len(addresses) - tried))))
        except OSError as e:
            failure = e
    raise failure


def _relay(client: socket.socket, remote: socket.socket, tunnel: bool, complete: bool) -> None:
    """Copy bytes both ways until one side closes or nothing arrives for a while. When
    the request is complete, only the answer is left to copy."""
    client.settimeout(_IDLE_TIMEOUT)
    remote.settimeout(_IDLE_TIMEOUT)
    mark_end = not tunnel
    with selectors.DefaultSelector() as ready:
        ready.register(client, selectors.EVENT_READ, remote)
        ready.register(remote, selectors.EVENT_READ, client)
        while events := ready.select(_IDLE_TIMEOUT):
            for key, _ in events:
                data = key.fileobj.recv(65536)
                if not data:
                    return
                if complete and key.fileobj is client:
                    continue
                if mark_end and key.fileobj is remote:
                    # Not every server repeats our "Connection: close", and a client
                    # that misses it sends its next request into a closing connection.
                    status, newline, more = data.partition(b"\n")
                    if newline and status.startswith(b"HTTP/1."):
                        data = status + newline + b"Connection: close\r\n" + more
                    mark_end = False
                key.data.sendall(data)
