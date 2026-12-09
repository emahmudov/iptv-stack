"""Home resolver: a small HTTP server for the TV at home.

``GET /home.m3u``      resolver channels + private entries (config/private.m3u, private/all.m3u)
                       + verified public playlist
``GET /play/<id>``     resolve one ``config/resolvers.json`` channel (302 or proxied HLS)
``GET /proxy/<id>?u=`` fetch one playlist/segment of a proxied channel; the target host
                       must be on that channel's allowlist (no open proxy)

Channel types:
* ``yodaplayer`` — official web player (yodaplayer.yodacdn.net, live.ntv.az). The page
  carries a short-lived token bound to the client IP and User-Agent, so every upstream
  request reuses the page's User-Agent and the HLS is proxied with rewritten URIs.
* ``youtube``    — ``yt-dlp -g`` result, cached, 302 to the live manifest.
* ``static``     — fixed URL; proxied when it needs a Referer/User-Agent, else 302.

Safety: upstream hosts are checked against the channel allowlist before every fetch,
after the token is put in and on every redirect; URLs with userinfo or control
characters are refused; bodies (decoded) and rewritten playlists are size-capped; every
upstream call has a timeout; a request whose Host is a DNS name that is not ours gets
421 (DNS rebinding); logs and error texts never carry the proxied URL or token.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, fields
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener
import base64
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import zlib

from .check import _ssl_context
from .m3u import parse_m3u, render_m3u
from .models import StreamEntry

DEFAULT_PUBLIC_URL = "https://emahmudov.github.io/iptv-stack/all.m3u"
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TYPES = ("yodaplayer", "youtube", "static")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
UPSTREAM_TIMEOUT = 15
YTDLP_TIMEOUT = 60
YTDLP_FAILURE_CACHE_SECONDS = 60
MAX_PAGE_BYTES = 4_000_000
MAX_PLAYLIST_BYTES = 2_000_000
MAX_PLAYLIST_LINES = 100_000
MAX_REWRITTEN_BYTES = 16_000_000
MAX_MEDIA_BYTES = 64_000_000
MAX_PUBLIC_BYTES = 20_000_000
MAX_TARGET_CHARS = 4096
MAX_CONCURRENT_REQUESTS = 32
FORCED_REFRESH_INTERVAL = 30
CLIENT_TIMEOUT = 30
CHUNK = 64 * 1024
PUBLIC_CACHE_SECONDS = 600

TOKEN_ATTR_RE = re.compile(r"""\btoken\s*=\s*["']([A-Za-z0-9_\-.~+/=%]+)["']""")
TOKEN_EXP_RE = re.compile(r"""\bdata-token-exp\s*=\s*["'](\d+)["']""")
SCRIPT_SRC_RE = re.compile(r"""<script[^>]+src\s*=\s*["']([^"']*bundle[^"']*\.js[^"']*)["']""", re.I)
PLAYER_STREAM_RE = re.compile(r"""\(\{\s*stream\s*:\s*["'](https?://[^"']+)["']""")
TOKEN_QUERY_RE = re.compile(r"((?:^|&)token=)[^&]*")
URI_ATTR_RE = re.compile(r'((?<![A-Za-z0-9-])URI=")([^"]*)(")')
HOST_HEADER_RE = re.compile(r"^(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?$")
RANGE_RE = re.compile(r"^bytes=\d*-\d*$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
SAFE_MEDIA_TYPES = {"application/octet-stream", "binary/octet-stream", "application/mp4",
                    "application/vnd.apple.mpegurl", "application/x-mpegurl", "audio/mpegurl", "audio/x-mpegurl"}


class ResolveError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class ResolverChannel:
    id: str
    name: str
    type: str
    url: str = ""                   # youtube / static
    page_url: str = ""              # yodaplayer: official player page that carries the token
    referrer: str = ""              # yodaplayer: Referer for the page; static: Referer for the stream
    user_agent: str = ""            # every upstream request of the channel (yodaplayer token is bound to it)
    stream_url: str = ""            # yodaplayer: fixed stream base instead of bundle.js discovery
    channel_config_url: str = ""    # yodaplayer: channel list JS (live.ntv.az channel.config.js)
    channel_key: str = ""           # yodaplayer: channelID inside channel_config_url
    allow_hosts: List[str] = field(default_factory=list)
    tvg_id: str = ""
    logo: str = ""
    group_title: str = "Azerbaijan"
    format: str = "b[protocol^=m3u8]/b"   # youtube: yt-dlp -f
    cache_seconds: int = 3600       # youtube: manifest cache
    refresh_before_seconds: int = 60   # yodaplayer: refresh the token this long before exp
    verify_tls: bool = True         # false only for an upstream with a broken certificate

    @property
    def agent(self) -> str:
        return self.user_agent or BROWSER_UA

    def proxied(self) -> bool:
        return self.type == "yodaplayer" or (self.type == "static" and bool(self.referrer or self.user_agent))

    def page_hosts(self) -> List[str]:
        """Hosts the token page, channel config and bundle.js may come from (plus allow_hosts)."""
        hosts = [urlsplit(url).hostname for url in (self.page_url, self.channel_config_url) if url]
        return [host.lower() for host in hosts if host] + self.allow_hosts


def _http_url(value: str) -> bool:
    parts = urlsplit(value)
    return parts.scheme.lower() in {"http", "https"} and bool(parts.hostname)


def _normalize_host(value: str) -> str:
    return value.strip().lower().lstrip("*").lstrip(".").rstrip(".")


def load_resolvers(path: Path) -> List[ResolverChannel]:
    """Load enabled channels from ``{"channels": [...]}``; keys starting with ``_`` are comments."""
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("channels") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError(f"{path}: expected an object with a \"channels\" list")
    known = {item.name for item in fields(ResolverChannel)}
    channels: List[ResolverChannel] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{path}: every channel must be an object")
        if row.get("enabled", True) is False:
            continue
        unknown = sorted(key for key in row if key not in known and key != "enabled" and not key.startswith("_"))
        if unknown:
            raise ValueError(f"{path}: channel {row.get('id')!r} has unknown keys {unknown}")
        try:
            channel = ResolverChannel(**{key: row[key] for key in row if key in known})
        except TypeError as exc:
            raise ValueError(f"{path}: channel {row.get('id')!r} needs id, name and type ({exc})")
        where = f"{path}: channel {channel.id!r}"
        if not isinstance(channel.id, str) or not ID_RE.match(channel.id):
            raise ValueError(f"{where}: id must match {ID_RE.pattern}")
        if any(item.id == channel.id for item in channels):
            raise ValueError(f"{where}: duplicate id")
        if channel.type not in TYPES:
            raise ValueError(f"{where}: type must be one of {', '.join(TYPES)}")
        if not channel.name:
            raise ValueError(f"{where}: name is required")
        if channel.type == "yodaplayer":
            if not _http_url(channel.page_url):
                raise ValueError(f"{where}: yodaplayer needs an http(s) page_url")
            if bool(channel.channel_config_url) != bool(channel.channel_key):
                raise ValueError(f"{where}: channel_config_url and channel_key go together")
            if channel.channel_config_url and not _http_url(channel.channel_config_url):
                raise ValueError(f"{where}: channel_config_url must be http(s)")
        elif not _http_url(channel.url):
            raise ValueError(f"{where}: {channel.type} needs an http(s) url")
        if not isinstance(channel.allow_hosts, list) or not all(isinstance(h, str) for h in channel.allow_hosts):
            raise ValueError(f"{where}: allow_hosts must be a list of host names")
        channel.allow_hosts = [_normalize_host(h) for h in channel.allow_hosts if _normalize_host(h)]
        if channel.type == "static" and not channel.allow_hosts:
            channel.allow_hosts = [_normalize_host(urlsplit(channel.url).hostname or "")]
        if channel.type == "yodaplayer" and not channel.allow_hosts:
            raise ValueError(f"{where}: yodaplayer needs allow_hosts (stream/CDN hosts)")
        channels.append(channel)
    return channels


def host_allowed(url: str, allow_hosts: Iterable[str]) -> bool:
    """http(s) URL without userinfo, control characters or spaces, on an allowed host or its subdomain."""
    if CONTROL_RE.search(url) or " " in url:
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        parts.port  # noqa: B018 - raises ValueError for an invalid port
    except ValueError:
        return False
    if parts.scheme.lower() not in {"http", "https"} or not host or "@" in parts.netloc:
        return False
    return any(host == allowed or host.endswith("." + allowed) for allowed in allow_hosts)


def normalize_target(url: str) -> str:
    """Refuse control characters; percent-encode spaces (a playlist URI may contain them)."""
    if CONTROL_RE.search(url):
        raise ResolveError(400, "target contains control characters")
    return url.replace(" ", "%20")


# ---------------------------------------------------------------------------
# yodaplayer: token + stream URL rule (bundle.js, Oct 2026)
# ---------------------------------------------------------------------------

def token_payload(token: str) -> Dict[str, object]:
    head = token.split(".", 1)[0]
    try:
        payload = json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4)))
    except (ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def parse_player_token(html: str) -> Tuple[str, Optional[int]]:
    """Token from ``data-token="…"`` (or ``token="…"``); exp from ``data-token-exp`` or the payload."""
    match = TOKEN_ATTR_RE.search(html)
    if not match:
        raise ResolveError(502, "player page has no token attribute")
    token = match.group(1)
    exp_match = TOKEN_EXP_RE.search(html)
    if exp_match:
        return token, int(exp_match.group(1))
    exp = token_payload(token).get("exp")
    return token, exp if isinstance(exp, int) and not isinstance(exp, bool) else None


def stream_from_bundle(js: str) -> str:
    """yodaplayer bundle.js ends with ``…}({stream:"https://…/index.m3u8",accent:…})``."""
    match = PLAYER_STREAM_RE.search(js)
    if not match:
        raise ResolveError(502, "player bundle.js has no {stream:\"…\"} config")
    return match.group(1)


def stream_from_channel_config(js: str, key: str) -> str:
    """live.ntv.az channel.config.js: ``{channelID: "kanal35", …, channelSource: "https://…"}``."""
    id_re = re.compile(r"""\bchannelID\s*:\s*["']%s["']""" % re.escape(key))
    for block in re.findall(r"\{[^{}]*\}", js):
        if id_re.search(block):
            match = re.search(r"""\bchannelSource\s*:\s*["'](https?://[^"']+)["']""", block)
            if match:
                return match.group(1)
    raise ResolveError(502, f"channel config has no channelSource for {key!r}")


def has_token(url: str) -> bool:
    return bool(TOKEN_QUERY_RE.search(urlsplit(url).query))


def set_token(url: str, token: str) -> str:
    """The player's rule (``?token=`` + encodeURIComponent), applied to the query component only."""
    parts = urlsplit(url)
    encoded = quote(token, safe="")
    if TOKEN_QUERY_RE.search(parts.query):
        query = TOKEN_QUERY_RE.sub(lambda m: m.group(1) + encoded, parts.query, count=1)
    else:
        query = (parts.query + "&" if parts.query else "") + "token=" + encoded
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

class _AllowlistRedirect(HTTPRedirectHandler):
    def __init__(self, allowed: Callable[[str], bool]):
        super().__init__()
        self.allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        target = urljoin(req.full_url, newurl)
        if not self.allowed(target):
            fp.close()
            raise ResolveError(403, f"upstream redirected to a host outside the allowlist: {urlsplit(target).hostname}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url: str, headers: Dict[str, str], allowed: Callable[[str], bool], verify: bool = True,
             timeout: int = UPSTREAM_TIMEOUT):
    """GET ``url`` only when ``allowed(url)``; every redirect target must pass ``allowed`` too."""
    if not allowed(url):
        raise ResolveError(403, f"host {urlsplit(url).hostname!r} is not allowed")
    context = ssl.create_default_context() if verify else _ssl_context()
    opener = build_opener(HTTPSHandler(context=context), _AllowlistRedirect(allowed))
    return opener.open(Request(url, headers=headers, method="GET"), timeout=timeout)


def _safe_reason(exc: BaseException) -> str:
    """Short error text without the URL (it may carry a token)."""
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    reason = getattr(exc, "reason", None)
    text = str(reason) if isinstance(exc, URLError) and reason is not None else ""
    return text[:120] if text and "token" not in text and "://" not in text else type(exc).__name__


def _decode_body(body: bytes, encoding: str, limit: int) -> bytes:
    """Undo Content-Encoding with a bounded inflater (a 2 MB gzip must not become 2 GB)."""
    encoding = (encoding or "").strip().lower()
    if encoding in {"", "identity"}:
        return body
    if encoding not in {"gzip", "x-gzip", "deflate"}:
        raise ResolveError(502, f"unsupported Content-Encoding {encoding!r}")
    attempts = [16 + zlib.MAX_WBITS] if encoding != "deflate" else [zlib.MAX_WBITS, -zlib.MAX_WBITS]
    for wbits in attempts:
        inflater = zlib.decompressobj(wbits)
        try:
            out = inflater.decompress(body, limit + 1)
        except zlib.error:
            continue
        if len(out) > limit or inflater.unconsumed_tail:
            raise ResolveError(502, f"decoded response larger than {limit} bytes")
        return out
    raise ResolveError(502, "corrupt compressed response")


def _read_capped(resp, limit: int, first: bytes = b"") -> bytes:
    body = first + resp.read(limit + 1 - len(first))
    if len(body) > limit:
        raise ResolveError(502, f"upstream response larger than {limit} bytes")
    return _decode_body(body, resp.headers.get("Content-Encoding", ""), limit)


def get_text(url: str, user_agent: str, referer: str, allowed_hosts: List[str], verify: bool = True,
             limit: int = MAX_PAGE_BYTES) -> str:
    headers = {"User-Agent": user_agent, "Accept": "*/*", "Accept-Encoding": "identity"}
    if referer:
        headers["Referer"] = referer
    host = urlsplit(url).hostname
    try:
        with open_url(url, headers, lambda u: host_allowed(u, allowed_hosts), verify) as resp:
            return _read_capped(resp, limit).decode("utf-8", "replace")
    except HTTPError as exc:
        exc.close()
        raise ResolveError(502, f"{host} answered HTTP {exc.code}")
    except (URLError, OSError, ValueError, http.client.HTTPException) as exc:
        raise ResolveError(502, f"{host} unreachable: {_safe_reason(exc)}")


def rewrite_playlist(text: str, playlist_url: str, make_url: Callable[[str], str]) -> str:
    """Point every URI of an HLS playlist (lines and ``URI="…"`` attributes) at the proxy."""
    def rewrite(ref: str) -> str:
        absolute = urljoin(playlist_url, ref.strip())
        return make_url(absolute) if urlsplit(absolute).scheme.lower() in {"http", "https"} else ref
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            lines.append("")
        elif line.startswith("#"):
            lines.append(URI_ATTR_RE.sub(lambda m: m.group(1) + rewrite(m.group(2)) + m.group(3), line))
        else:
            lines.append(rewrite(line))
    return "\n".join(lines) + "\n"


def _media_type(ctype: str) -> str:
    base = ctype.split(";", 1)[0].strip().lower()
    if base.startswith(("video/", "audio/")) or base in SAFE_MEDIA_TYPES:
        return ctype
    return "application/octet-stream"  # never let an upstream page render on the resolver's origin


# ---------------------------------------------------------------------------
# Channel state
# ---------------------------------------------------------------------------

class YodaSession:
    """Current token + stream base for one yodaplayer channel; refreshed before ``exp``."""

    def __init__(self, channel: ResolverChannel, clock: Callable[[], float] = time.time, verify: bool = True):
        self.channel, self.clock, self.verify = channel, clock, verify
        self.lock = threading.Lock()
        self.token, self.exp, self.refresh_at, self.forced_at = "", 0, 0.0, float("-inf")
        self.base, self.bundle_url = "", ""

    def current(self, force: bool = False) -> Tuple[str, str]:
        with self.lock:
            now = self.clock()
            if force and now - self.forced_at >= FORCED_REFRESH_INTERVAL:
                self.forced_at = now
                self._refresh()
            elif not self.token or now >= self.refresh_at:
                self._refresh()
            return self.token, set_token(self.base, self.token)

    def _get(self, url: str, referer: str) -> str:
        return get_text(url, self.channel.agent, referer, self.channel.page_hosts(), self.verify)

    def _refresh(self) -> None:
        channel = self.channel
        page = self._get(channel.page_url, channel.referrer)
        token, exp = parse_player_token(page)
        now = self.clock()
        exp = exp if exp is not None else int(now) + 600
        if channel.stream_url:
            base = channel.stream_url
        elif channel.channel_config_url:
            base = stream_from_channel_config(self._get(channel.channel_config_url, channel.page_url),
                                              channel.channel_key)
        else:
            src = SCRIPT_SRC_RE.search(page)
            if not src:
                raise ResolveError(502, "player page has no bundle.js script")
            bundle_url = urljoin(channel.page_url, src.group(1))
            if not host_allowed(bundle_url, channel.page_hosts()):
                raise ResolveError(502, "player bundle.js is not on the player's host")
            base = self.base if bundle_url == self.bundle_url and self.base else \
                stream_from_bundle(self._get(bundle_url, channel.page_url))
            self.bundle_url = bundle_url
        if not host_allowed(base, channel.allow_hosts):
            raise ResolveError(502, f"stream host {urlsplit(base).hostname} is not in allow_hosts")
        self.token, self.exp, self.base = token, exp, base
        self.refresh_at = max(now + 30, exp - channel.refresh_before_seconds)


@dataclass
class Relay:
    """What ``/play`` or ``/proxy`` answers: a playlist, a redirect or an upstream body."""
    status: int
    playlist: str = ""
    location: str = ""
    upstream: object = None
    first_chunk: bytes = b""
    headers: Dict[str, str] = field(default_factory=dict)


class HomeApp:
    def __init__(self, root: Path, port: int, bind: str = "127.0.0.1",
                 resolvers_path: Optional[Path] = None, public_url: str = DEFAULT_PUBLIC_URL,
                 ytdlp: Optional[str] = None, clock: Callable[[], float] = time.time,
                 host_names: Iterable[str] = (), insecure_tls: bool = False):
        self.root, self.port, self.bind, self.public_url, self.clock = root, port, bind, public_url, clock
        self.insecure_tls = insecure_tls
        channels = load_resolvers(resolvers_path or root / "config" / "resolvers.json")
        self.channels: Dict[str, ResolverChannel] = {channel.id: channel for channel in channels}
        self.sessions = {cid: YodaSession(ch, clock, self.verify(ch))
                         for cid, ch in self.channels.items() if ch.type == "yodaplayer"}
        self.ytdlp = ytdlp if ytdlp is not None else find_ytdlp()
        self.yt_cache: Dict[str, Tuple[str, str, float]] = {}
        self.yt_locks: Dict[str, threading.Lock] = defaultdict(threading.Lock)
        self.public_cache: Tuple[List[StreamEntry], float, str] = ([], 0.0, "")
        self.public_lock = threading.Lock()
        local_name = socket.gethostname().lower().rstrip(".")
        self.host_names = {"localhost", local_name, local_name.split(".")[0] + ".local"} | \
            {name.strip().lower().rstrip(".") for name in host_names if name.strip()}

    def verify(self, channel: ResolverChannel) -> bool:
        return channel.verify_tls and not self.insecure_tls

    # -- Host header / URLs ------------------------------------------------------
    def host_ok(self, host_header: Optional[str]) -> bool:
        """IP literals and our own names only: a foreign DNS name means DNS rebinding."""
        if host_header is None:
            return True
        host = host_header.strip()
        if not HOST_HEADER_RE.match(host):
            return False
        name = host[1:host.index("]")] if host.startswith("[") else host.rsplit(":", 1)[0] if ":" in host else host
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return name.lower().rstrip(".") in self.host_names

    def base_url(self, host_header: Optional[str]) -> str:
        host = (host_header or "").strip()
        if not HOST_HEADER_RE.match(host):
            bind = self.bind if self.bind not in {"", "0.0.0.0", "::"} else "127.0.0.1"
            host = f"[{bind}]" if ":" in bind else bind
        if not re.search(r":\d+$", host.rsplit("]", 1)[-1]):
            host = f"{host}:{self.port}"
        return f"http://{host}"

    def proxy_url(self, base: str, channel: ResolverChannel, target: str) -> str:
        return f"{base}/proxy/{channel.id}?u={quote(target, safe='')}"

    # -- /home.m3u ------------------------------------------------------------
    def public_entries(self) -> Tuple[List[StreamEntry], str]:
        local = self.root / "dist" / "all.m3u"
        if local.exists():
            return parse_m3u(local.read_text(encoding="utf-8"), "public", 0, []), ""
        with self.public_lock:
            entries, fetched_at, note = self.public_cache
            if self.clock() - fetched_at < PUBLIC_CACHE_SECONDS:
                return entries, note
            try:
                entries, note = parse_m3u(fetch_public(self.public_url), "public", 0, []), ""
            except Exception as exc:
                reason = _safe_reason(exc) if not isinstance(exc, ResolveError) else str(exc)
                note = f"public playlist unavailable ({reason})" + ("; showing the last copy" if entries else "")
            self.public_cache = (entries, self.clock(), note)
            return entries, note

    def home_playlist(self, base: str) -> str:
        resolver_entries = [
            StreamEntry(name=ch.name, url=f"{base}/play/{ch.id}", source_name="resolver", source_weight=0,
                        group_title=ch.group_title,
                        extinf_attrs={k: v for k, v in {"tvg-id": ch.tvg_id, "tvg-name": ch.name,
                                                         "tvg-logo": ch.logo, "group-title": ch.group_title}.items() if v})
            for ch in self.channels.values()]
        # config/private.m3u: hand-kept private entries (gitignored); private/all.m3u: the last local build's
        private = []
        for private_path in (self.root / "config" / "private.m3u", self.root / "private" / "all.m3u"):
            if private_path.exists():
                private += parse_m3u(private_path.read_text(encoding="utf-8"), "private", 0, [])
        public, note = self.public_entries()
        seen, entries = set(), []
        for entry in resolver_entries + private + public:
            if entry.url not in seen:  # the same private entry can be in both private files
                seen.add(entry.url)
                entries.append(entry)
        text = render_m3u(entries, title="Home IPTV")
        if note:
            head, _, rest = text.partition("\n")
            text = f"{head}\n# {note}\n{rest}"
        return text

    # -- /play and /proxy ----------------------------------------------------------
    def channel(self, channel_id: str) -> ResolverChannel:
        channel = self.channels.get(unquote(channel_id))
        if channel is None:
            raise ResolveError(404, "unknown channel")
        return channel

    def play(self, channel_id: str, base: str, range_header: str = "") -> Relay:
        channel = self.channel(channel_id)
        if channel.type == "youtube":
            return Relay(302, location=self.youtube_manifest(channel))
        if channel.type == "static" and not channel.proxied():
            return Relay(302, location=channel.url)
        target = self.sessions[channel.id].current()[1] if channel.type == "yodaplayer" else channel.url
        return self.relay(channel, target, base, range_header)

    def proxy(self, channel_id: str, query: str, base: str, range_header: str = "") -> Relay:
        channel = self.channel(channel_id)
        if not channel.proxied():
            raise ResolveError(403, f"channel {channel.id!r} is not proxied")
        targets = parse_qs(query).get("u", [])
        target = targets[0] if len(targets) == 1 else ""
        if not target or len(target) > MAX_TARGET_CHARS:
            raise ResolveError(400, "expected exactly one u=<absolute url>")
        return self.relay(channel, target, base, range_header)

    def upstream_headers(self, channel: ResolverChannel, range_header: str) -> Dict[str, str]:
        headers = {"User-Agent": channel.agent, "Accept": "*/*", "Accept-Encoding": "identity"}
        referer = channel.page_url if channel.type == "yodaplayer" else channel.referrer
        if referer:
            parts = urlsplit(referer)
            origin = f"{parts.scheme}://{parts.netloc}"
            # A browser sends only the origin of the player page cross-origin.
            headers["Referer"] = origin + "/" if channel.type == "yodaplayer" else referer
            headers["Origin"] = origin
        if range_header and RANGE_RE.match(range_header):
            headers["Range"] = range_header
        return headers

    def relay(self, channel: ResolverChannel, target: str, base: str, range_header: str = "",
              retried: bool = False) -> Relay:
        target = normalize_target(target)
        allowed = lambda u: host_allowed(u, channel.allow_hosts)  # noqa: E731
        if not allowed(target):
            raise ResolveError(403, f"host {urlsplit(target).hostname!r} is not allowed for channel {channel.id!r}")
        session = self.sessions.get(channel.id)
        tokened = session is not None and has_token(target)
        url = set_token(target, session.current()[0]) if tokened else target
        try:
            resp = open_url(url, self.upstream_headers(channel, range_header), allowed, self.verify(channel))
        except HTTPError as exc:
            exc.close()
            if tokened and exc.code in {401, 403, 410} and not retried:
                session.current(force=True)
                return self.relay(channel, target, base, range_header, retried=True)
            raise ResolveError(502, f"upstream answered HTTP {exc.code}")
        except (URLError, OSError, ValueError, http.client.HTTPException) as exc:
            raise ResolveError(502, f"upstream unreachable: {_safe_reason(exc)}")
        try:
            length = resp.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > MAX_MEDIA_BYTES:
                raise ResolveError(502, f"upstream response larger than {MAX_MEDIA_BYTES} bytes")
            ctype = resp.headers.get("Content-Type", "")
            first = resp.read(CHUNK)
            if "mpegurl" in ctype.lower() or first.lstrip().startswith(b"#EXTM3U"):
                text = _read_capped(resp, MAX_PLAYLIST_BYTES, first).decode("utf-8", "replace")
                resp.close()
                if text.count("\n") > MAX_PLAYLIST_LINES:
                    raise ResolveError(502, f"playlist longer than {MAX_PLAYLIST_LINES} lines")
                playlist = rewrite_playlist(text, resp.geturl(), lambda u: self.proxy_url(base, channel, u))
                if len(playlist) > MAX_REWRITTEN_BYTES:
                    raise ResolveError(502, "rewritten playlist too large")
                return Relay(200, playlist=playlist)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            resp.close()
            raise ResolveError(502, f"upstream read failed: {_safe_reason(exc)}")
        except BaseException:
            resp.close()
            raise
        headers = {"Content-Type": _media_type(ctype or "application/octet-stream")}
        for name in ("Content-Length", "Content-Range", "Accept-Ranges", "Content-Encoding"):
            if resp.headers.get(name):
                headers[name] = resp.headers[name]
        return Relay(resp.getcode() or 200, upstream=resp, first_chunk=first, headers=headers)

    # -- youtube -------------------------------------------------------------------
    def youtube_manifest(self, channel: ResolverChannel) -> str:
        with self.yt_locks[channel.id]:
            cached = self.yt_cache.get(channel.id)
            if cached and cached[2] > self.clock():
                if cached[1]:
                    raise ResolveError(503, cached[1])
                return cached[0]
            try:
                manifest = self._run_ytdlp(channel)
            except ResolveError as exc:
                self.yt_cache[channel.id] = ("", str(exc), self.clock() + YTDLP_FAILURE_CACHE_SECONDS)
                raise
            expires = self.clock() + channel.cache_seconds
            expire_match = re.search(r"[/?&]expire[/=](\d+)", manifest)
            if expire_match:
                expires = min(expires, int(expire_match.group(1)) - 300)
            self.yt_cache[channel.id] = (manifest, "", expires)
            return manifest

    def _run_ytdlp(self, channel: ResolverChannel) -> str:
        if not self.ytdlp:
            raise ResolveError(503, "yt-dlp is not installed; YouTube channels cannot be resolved")
        command = [self.ytdlp, "-g", "--no-warnings", "--match-filter", "is_live", "-f", channel.format, channel.url]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=YTDLP_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ResolveError(503, f"yt-dlp failed: {type(exc).__name__}")
        urls = [line.strip() for line in done.stdout.splitlines() if line.strip().startswith("http")]
        if done.returncode != 0 or not urls:
            reason = next((line.strip() for line in reversed(done.stderr.splitlines()) if line.strip()), "")
            raise ResolveError(503, f"{channel.name} is not live on YouTube right now"
                                    + (f" ({CONTROL_RE.sub(' ', reason)[:200]})" if reason else ""))
        manifest = urls[0]
        if CONTROL_RE.search(manifest) or (".m3u8" not in manifest and "/manifest/" not in manifest):
            raise ResolveError(503, f"{channel.name} is not live on YouTube right now (no HLS manifest)")
        return manifest


def fetch_public(url: str, timeout: int = 15) -> str:
    """One attempt, verified TLS: the public playlist is cached and a failure must not stall the TV."""
    request = Request(url, headers={"User-Agent": "iptv-home/1", "Accept-Encoding": "identity"})
    with build_opener(HTTPSHandler(context=ssl.create_default_context())).open(request, timeout=timeout) as resp:
        return _read_capped(resp, MAX_PUBLIC_BYTES).decode("utf-8", "replace")


def find_ytdlp() -> str:
    found = shutil.which("yt-dlp")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/yt-dlp", "/usr/local/bin/yt-dlp"):
        if os.access(candidate, os.X_OK):
            return candidate
    return ""


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class HomeHandler(BaseHTTPRequestHandler):
    server_version = "iptv-home/1"
    timeout = CLIENT_TIMEOUT  # client socket timeout per operation

    @property
    def app(self) -> HomeApp:
        return self.server.app  # type: ignore[attr-defined]

    def handle(self) -> None:
        slots = self.server.slots  # type: ignore[attr-defined]
        if not slots.acquire(blocking=False):
            try:
                self.connection.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            return
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client hung up (e.g. while the stdlib wrote a 400/414 page)
        finally:
            slots.release()

    def do_GET(self) -> None:
        self._dispatch(head=False)

    def do_HEAD(self) -> None:
        self._dispatch(head=True)

    def log_request(self, code="-", size="-") -> None:  # path only: proxy queries carry tokens
        if isinstance(code, HTTPStatus):
            code = code.value
        path = getattr(self, "path", "") or ""
        self.log_message("%s %s %s", getattr(self, "command", "") or "-", path.split("?", 1)[0][:200], code)

    def _dispatch(self, head: bool) -> None:
        self.started = False
        try:
            parts = urlsplit(self.path)
            host = self.headers.get("Host")
            if not self.app.host_ok(host):
                raise ResolveError(421, "unknown Host; use the IP address or start serve-home with --allow-host NAME")
            base = self.app.base_url(host)
            range_header = self.headers.get("Range", "")
            if parts.path in {"/", "/home.m3u"}:
                return self._send_text(200, self.app.home_playlist(base), "audio/x-mpegurl; charset=utf-8", head)
            if parts.path.startswith("/play/"):
                return self._send_relay(self.app.play(parts.path[len("/play/"):], base, range_header), head)
            if parts.path.startswith("/proxy/"):
                return self._send_relay(
                    self.app.proxy(parts.path[len("/proxy/"):], parts.query, base, range_header), head)
            raise ResolveError(404, "not found")
        except ResolveError as exc:
            if not self.started:
                self._send_text(exc.status, str(exc) + "\n", "text/plain; charset=utf-8", head)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # a bug must not kill the thread; never echo the exception (URLs, tokens)
            self.log_error("internal error: %s", type(exc).__name__)
            if not self.started:
                try:
                    self._send_text(500, "internal error\n", "text/plain; charset=utf-8", head)
                except OSError:
                    pass

    def _start(self, status: int, headers: Dict[str, str]) -> None:
        self.started = True
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, CONTROL_RE.sub(" ", value))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

    def _send_text(self, status: int, text: str, ctype: str, head: bool) -> None:
        body = text.encode("utf-8")
        self._start(status, {"Content-Type": ctype, "Content-Length": str(len(body))})
        if not head:
            self.wfile.write(body)

    def _send_relay(self, relay: Relay, head: bool) -> None:
        if relay.location:
            return self._start(302, {"Location": relay.location, "Content-Length": "0"})
        if relay.upstream is None:
            return self._send_text(relay.status, relay.playlist, "application/vnd.apple.mpegurl", head)
        resp = relay.upstream
        try:
            self._start(relay.status, relay.headers)
            if head:
                return
            sent, chunk = 0, relay.first_chunk
            while chunk and sent < MAX_MEDIA_BYTES:
                self.wfile.write(chunk)
                sent += len(chunk)
                chunk = resp.read(CHUNK)
        except (OSError, ValueError, http.client.HTTPException):
            pass  # client went away or upstream broke off; the connection closes below
        finally:
            resp.close()


class HomeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: Tuple[str, int], app: HomeApp):
        super().__init__(address, HomeHandler)
        self.app = app
        self.slots = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)


def make_server(root: Path, bind: str = "127.0.0.1", port: int = 8089, resolvers_path: Optional[Path] = None,
                public_url: str = DEFAULT_PUBLIC_URL, ytdlp: Optional[str] = None,
                host_names: Iterable[str] = (), insecure_tls: bool = False) -> HomeServer:
    """Create the server; ``port=0`` picks a free port (``server.app.port`` is updated)."""
    app = HomeApp(root, port, bind, resolvers_path, public_url, ytdlp, host_names=host_names,
                  insecure_tls=insecure_tls)
    server = HomeServer((bind, port), app)
    app.port = server.server_address[1]
    return server
