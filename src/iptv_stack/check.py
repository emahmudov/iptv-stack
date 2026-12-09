from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Tuple, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen
import gzip
import http.client
import threading
from collections import defaultdict
import re
import ssl
import time
import zlib

from .models import StreamEntry

DEFAULT_UA = "VLC/3.0.21 LibVLC/3.0.21"
Probe = Tuple[int, Optional[int], Optional[int], str]
Fetch = Tuple[bool, Optional[int], str, bytes, str, str]


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _is_http_url(url: str) -> bool:
    return urlparse(url).scheme.lower() in {"http", "https"}


def _headers(entry: Optional[StreamEntry]) -> Dict[str, str]:
    attrs = entry.extinf_attrs if entry else {}
    headers = {"User-Agent": attrs.get("http-user-agent") or DEFAULT_UA,
               "Accept": "*/*", "Accept-Encoding": "identity"}
    referrer = attrs.get("http-referrer", "")
    if referrer:
        # Referer only: TV players send Referer/User-Agent but never Origin, so a server that
        # needs Origin must fail the probe as it fails on the TV.
        headers["Referer"] = referrer
    return headers


def _fetch_sample(url: str, timeout: int, max_bytes: int = 8192,
                  use_range: bool = False, entry: Optional[StreamEntry] = None) -> Fetch:
    headers = _headers(entry)
    if use_range:
        headers["Range"] = f"bytes=0-{max_bytes - 1}"
    req = Request(url, headers=headers, method="GET")
    try:
        with urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
            status = resp.getcode()
            encoding = (resp.headers.get("Content-Encoding", "") or "").strip().lower()
            body = resp.read(1_000_000 if encoding in {"gzip", "x-gzip", "deflate"} else max_bytes)
            # decompressobj tolerates a truncated body (we read at most 1 MB); gzip.decompress would raise
            # EOFError. max_length bounds the output: a small bomb must not inflate to hundreds of MB.
            if encoding in {"gzip", "x-gzip"}:
                body = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body, max_bytes)
            elif encoding == "deflate":
                try:
                    body = zlib.decompressobj().decompress(body, max_bytes)
                except zlib.error:
                    body = zlib.decompressobj(-zlib.MAX_WBITS).decompress(body, max_bytes)
            return 200 <= status < 300 and status != 204, status, resp.headers.get("Content-Type", ""), body[:max_bytes], "", resp.geturl()
    except HTTPError as exc:
        try:
            if use_range and 400 <= exc.code < 500 and exc.code not in {404, 410}:
                return _fetch_sample(url, timeout, max_bytes, False, entry)
            return False, exc.code, exc.headers.get("Content-Type", "") if exc.headers else "", b"", str(exc), exc.geturl()
        finally:
            exc.close()
    except (URLError, TimeoutError, ssl.SSLError, ValueError, OSError, zlib.error, EOFError,
            http.client.HTTPException) as exc:
        return False, None, "", b"", f"{type(exc).__name__}: {exc}", url
    except Exception as exc:  # noqa: BLE001 - one broken stream must never crash the whole build
        return False, None, "", b"", f"{type(exc).__name__}: {exc}", url


def _is_playlist_response(content_type: str, body: bytes) -> bool:
    return "mpegurl" in content_type.lower() or body.lstrip().startswith(b"#EXTM3U")


def _bad_body(content_type: str, body: bytes) -> bool:
    head = body[:256].lstrip().lower()
    return not body or "text/html" in content_type.lower() or "json" in content_type.lower() or head.startswith((b"<!doctype html", b"<html", b"{", b"["))


def _media_bytes(body: bytes) -> bool:
    return (bool(body) and (
        (body[0] == 0x47 and (len(body) < 189 or body[188] == 0x47))
        or body.startswith(b"ID3")
        or body[4:8] in {b"ftyp", b"styp", b"moof", b"sidx", b"moov", b"emsg"}
        or (len(body) >= 2 and body[0] == 0xff and body[1] & 0xf0 == 0xf0)
    ))


def _uris(text: str) -> List[str]:
    return [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]


def _key_uri(text: str) -> str:
    key = ""
    for line in text.splitlines():
        if line.startswith("#EXT-X-KEY:"):
            key = ""
            if re.search(r"METHOD=AES-128(?:,|$)", line):
                match = re.search(r'URI="([^"]+)"', line)
                if match:
                    key = match.group(1)
    return key


def _probe_url_tiered(url: str, timeout: int, entry: Optional[StreamEntry] = None) -> Probe:
    started = time.perf_counter()
    def result(level: int, status: Optional[int], error: str = "") -> Probe:
        return level, status, int((time.perf_counter() - started) * 1000), error
    if not _is_http_url(url):
        return result(0, None, "entry:unsupported_scheme")
    ok, status, ctype, body, error, final = _fetch_sample(url, timeout, entry=entry)
    if not ok:
        return result(0, status, f"entry:{error or status}")
    if _bad_body(ctype, body):
        return result(0, status, "entry:empty_or_html_json")
    if not _is_playlist_response(ctype, body):
        return result(3 if _media_bytes(body) else 1, status, "" if _media_bytes(body) else "entry:unrecognized_media")

    text = body.decode("utf-8", "replace")
    uris = _uris(text)
    if not uris:
        return result(1, status, "entry:empty_playlist")
    level = 1
    current_url = final
    current_status = status
    if "#EXT-X-STREAM-INF" in text:
        variant = urljoin(current_url, uris[0])
        if not _is_http_url(variant):
            return result(1, status, "variant:unsupported_scheme")
        ok, current_status, ctype, body, error, current_url = _fetch_sample(variant, timeout, entry=entry)
        if not ok:
            return result(1, current_status, f"variant:{error or current_status}")
        if _bad_body(ctype, body) or not _is_playlist_response(ctype, body):
            return result(1, current_status, "variant:invalid_playlist")
        text = body.decode("utf-8", "replace")
        uris = _uris(text)
        level = 2
    else:
        level = 2
    if not uris:
        return result(level, current_status, "segment:empty_playlist")
    segment = urljoin(current_url, uris[-2] if len(uris) >= 2 else uris[-1])
    if not _is_http_url(segment):
        return result(level, current_status, "segment:unsupported_scheme")
    ok, seg_status, seg_type, seg_body, error, _ = _fetch_sample(segment, timeout, max_bytes=4096, use_range=True, entry=entry)
    if not ok:
        return result(level, seg_status, f"segment:{error or seg_status}")
    if _bad_body(seg_type, seg_body):
        return result(level, seg_status, "segment:empty_or_html_json")
    if _media_bytes(seg_body):
        return result(3, seg_status)
    key = _key_uri(text)
    if key:
        key_url = urljoin(current_url, key)
        if not _is_http_url(key_url):
            return result(level, seg_status, "key:unsupported_scheme")
        key_ok, key_status, _, _, key_error, _ = _fetch_sample(key_url, timeout, entry=entry)
        if key_ok:
            return result(3, seg_status)
        return result(level, key_status, f"key:{key_error or key_status}")
    return result(level, seg_status, "segment:unrecognized_media")


# Per-host concurrency: many entries on one host (e.g. ~500 Pluto channels behind jmp2.uk) probed with
# 50 workers trip the provider's session limits (variant 401/429) although the streams play fine.
PER_HOST_CONCURRENCY = 4
_host_locks: Dict[str, threading.BoundedSemaphore] = defaultdict(lambda: threading.BoundedSemaphore(PER_HOST_CONCURRENCY))
_host_locks_guard = threading.Lock()


def _host_slot(url: str) -> threading.BoundedSemaphore:
    host = (urlparse(url).hostname or "").lower()
    with _host_locks_guard:
        return _host_locks[host]


def _throttled(item: Probe) -> bool:
    error = item[3] or ""
    return item[0] < 3 and not error.startswith("entry:") and (" 401" in error or " 429" in error)


def _probe_with_retries(url: str, timeout: int, retries: int,
                        retry_sleep_seconds: float, entry: Optional[StreamEntry] = None) -> Probe:
    with _host_slot(url):
        return _probe_with_retries_unlocked(url, timeout, retries, retry_sleep_seconds, entry)


def _probe_with_retries_unlocked(url: str, timeout: int, retries: int,
                                 retry_sleep_seconds: float, entry: Optional[StreamEntry] = None) -> Probe:
    best: Optional[Probe] = None
    def rank(item: Probe) -> tuple:
        stage = item[3].split(":", 1)[0]
        return item[0], {"entry": 0, "variant": 1, "segment": 2, "key": 3}.get(stage, 0), item[1] is not None, bool(item[3])
    for idx in range(max(1, retries)):
        current = _probe_url_tiered(url, timeout, entry)
        if best is None or rank(current) > rank(best):
            best = current
        if best[0] == 3:
            break
        if idx < retries - 1:
            # a session/rate limit (401/429 after the entry answered) needs a real pause, not 0.5 s
            pause = max(retry_sleep_seconds, 3.0) if _throttled(current) else retry_sleep_seconds
            if pause > 0:
                time.sleep(pause)
    return best if best is not None else (0, None, None, "unknown")


def _row(probe: Probe) -> Dict[str, object]:
    level, status, elapsed, error = probe
    return {"check_level": level, "alive": level >= 1, "status_code": status,
            "latency_ms": elapsed, "error": error}


def health_check_entries(entries: List[StreamEntry], timeout: int = 12, workers: int = 50,
                         retries: int = 2, retry_sleep_seconds: float = 0.5) -> Dict[str, Dict[str, object]]:
    unique = {entry.url: entry for entry in entries}
    # interleave hosts so the per-host slots do not park all workers behind one big host
    items = sorted(unique.items(), key=lambda kv: zlib.crc32(kv[0].encode()))
    report: Dict[str, Dict[str, object]] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {executor.submit(_probe_with_retries, url, timeout, retries, retry_sleep_seconds, entry): url
                   for url, entry in items}
        for future in as_completed(futures):
            try:
                report[futures[future]] = _row(future.result())
            except Exception as exc:  # noqa: BLE001 - keep the build alive, record the crash as a failure
                report[futures[future]] = _row((0, None, None, f"probe_crash: {type(exc).__name__}: {exc}"))
    return report


def health_check_with_fallback(entries: List[StreamEntry], timeout: int = 12, workers: int = 50,
                               retries: int = 2, retry_sleep_seconds: float = 0.5,
                               max_fallbacks: int = 3) -> Dict[str, Dict[str, object]]:
    """Probe every entry; a non-pinned entry below level 3 switches to its best fallback.

    A pinned entry (hand-verified curated URL) is never switched: its URL and headers stay,
    and only the runner's result for that URL is recorded.
    """
    report = health_check_entries(entries, timeout, workers, retries, retry_sleep_seconds)
    fallback_entries = {fallback.url: fallback for entry in entries
                        if not entry.pinned and report.get(entry.url, {}).get("check_level", 0) < 3
                        for fallback in entry.fallback_entries[:max_fallbacks]}
    if fallback_entries:
        report.update(health_check_entries(list(fallback_entries.values()), timeout, workers, retries, retry_sleep_seconds))
    for entry in entries:
        if entry.pinned:
            continue
        primary = report.get(entry.url, {})
        best = max((fb for fb in entry.fallback_entries[:max_fallbacks] if fb.url in report),
                   key=lambda fb: report[fb.url]["check_level"], default=None)
        if best and report[best.url]["check_level"] > primary.get("check_level", 0):
            entry.url = best.url
            entry.extinf_attrs = dict(best.extinf_attrs)
    return report
