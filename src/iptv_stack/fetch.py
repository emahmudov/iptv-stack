from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import json
import ssl
import time

from .m3u import parse_m3u
from .models import Source, StreamEntry

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HEADERS = {"User-Agent": "VLC/3.0.21 LibVLC/3.0.21", "Accept": "*/*", "Accept-Encoding": "identity"}


@dataclass
class SourceFetchResult:
    source: Source
    ok: bool
    entries: List[StreamEntry]
    error: str = ""
    elapsed_ms: int = 0
    skipped_non_stream: int = 0
    attempts: int = 0


def fetch_text(url: str, timeout: int = 20, max_bytes: int = 12_000_000,
               attempt_counter: Optional[List[int]] = None) -> str:
    """Fetch one source document, retrying only transient transport/HTTP failures.

    The counter records the highest attempt number for any document in a source.
    """
    parsed = urlparse(url)
    if parsed.scheme in {"", "file"}:
        if attempt_counter is not None:
            attempt_counter[0] = max(attempt_counter[0], 1)
        path = Path(parsed.path if parsed.scheme == "file" else url)
        if not path.is_absolute():
            path = ROOT / path
        return path.read_text(encoding="utf-8")
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("unsupported source scheme")
    for attempt in range(1, 4):
        if attempt_counter is not None:
            attempt_counter[0] = max(attempt_counter[0], attempt)
        req = Request(url, headers=DEFAULT_HEADERS, method="GET")
        try:
            with urlopen(req, timeout=timeout, context=ssl.create_default_context()) as resp:
                return resp.read(max_bytes).decode("utf-8", "replace")
        except HTTPError as exc:
            retry = exc.code == 429 or 500 <= exc.code < 600
            exc.close()
            if not retry or attempt == 3:
                raise
        except (URLError, TimeoutError, ConnectionResetError, ConnectionAbortedError):
            if attempt == 3:
                raise
        time.sleep((2, 5)[attempt - 1])
    raise RuntimeError("source fetch exhausted retries")


def _stream_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:  # e.g. "http://[bad]/x": skip this entry, not the whole source
        return False
    return parsed.scheme.lower() in {"http", "https"} and host not in {"youtube.com", "www.youtube.com", "youtu.be", "www.youtu.be"}


def _missing_local_file(url: str) -> bool:
    """True when ``url`` names a local file (resolved like ``fetch_text``) that does not exist."""
    parsed = urlparse(url)
    if parsed.scheme not in {"", "file"}:
        return False
    path = Path(parsed.path if parsed.scheme == "file" else url)
    return not (path if path.is_absolute() else ROOT / path).exists()


def _api_entries(source: Source, timeout: int, attempt_counter: List[int]) -> List[StreamEntry]:
    base = source.api_base.rstrip("/")
    channels = {row["id"]: row for row in json.loads(fetch_text(base + "/channels.json", timeout, attempt_counter=attempt_counter))}
    streams = json.loads(fetch_text(base + "/streams.json", timeout, attempt_counter=attempt_counter))
    feed_rows = [row for row in json.loads(fetch_text(base + "/feeds.json", timeout, attempt_counter=attempt_counter))
                 if isinstance(row, dict)]
    # feed ids are unique only per channel ("SD" exists for ~30k channels): key by (channel, id)
    feeds = {(row.get("channel"), row.get("id")): row for row in feed_rows}
    main_feeds = {row.get("channel"): row for row in feed_rows if row.get("is_main")}
    blocklist = json.loads(fetch_text(base + "/blocklist.json", timeout, attempt_counter=attempt_counter))
    blocked = {row.get("channel") if isinstance(row, dict) else row for row in blocklist}
    selection = source.select
    countries = set(selection.get("countries", []))
    languages = set(selection.get("languages", []))
    categories = set(selection.get("categories", []))
    # feed broadcast areas like "c/TR": channels registered elsewhere but aimed at the country
    # (e.g. Sat 7 Türk, YOL TV) — the same rule iptv-org's own country playlists use
    areas = {str(a) for a in selection.get("broadcast_areas", [])}
    entries = []
    for stream in streams:
        channel_id = stream.get("channel")
        channel = channels.get(channel_id)
        if channel is None:
            # Orphan stream (channel id unknown to channels.json): keep it only when the id's
            # country suffix is one of the selected countries, e.g. "FTV.az" with countries=["AZ"].
            orphan_id = str(channel_id or "")
            suffix = orphan_id.rsplit(".", 1)[-1].lower() if "." in orphan_id else ""
            if (not selection.get("keep_orphans", False) or suffix not in {c.lower() for c in countries}
                    or orphan_id in blocked):
                continue
        if channel and (channel.get("is_nsfw") or channel.get("closed") or channel_id in blocked):
            continue
        feed_id = stream.get("feed")
        # a stream without a feed belongs to the channel's main feed
        feed = (feeds.get((channel_id, feed_id)) if feed_id else main_feeds.get(channel_id)) or {}
        feed_languages = set(feed.get("languages") or [])
        feed_areas = set(feed.get("broadcast_area") or [])
        if channel and not (channel.get("country") in countries or feed_languages & languages or
                            set(channel.get("categories") or []) & categories or feed_areas & areas):
            continue
        url = stream.get("url", "")
        if not _stream_url(url):
            continue
        attrs = {"tvg-id": (str(channel_id) + ("@" + str(feed_id) if feed_id else "")) if channel_id else str(stream.get("tvg-id") or ""),
                 "x-quality": str(stream.get("quality") or ""),
                 "x-labels": ", ".join(stream.get("labels") or []),
                 "http-referrer": stream.get("referrer") or "",
                 "http-user-agent": stream.get("user_agent") or ""}
        country_code = (channel or {}).get("country", "").lower()
        area_country = next((code for code in ("az", "tr", "ru") if f"c/{code.upper()}" in feed_areas & areas), "")
        country = (country_code if country_code in {"az", "tr", "ru"}
                   else area_country or ("en" if "eng" in feed_languages else "other"))
        group = (channel or {}).get("categories") or []
        entry = StreamEntry(name=(channel or {}).get("name") or stream.get("title") or str(channel_id or url),
                            url=url, source_name=source.name, source_weight=source.weight,
                            source_tags=source.tags, group_title=group[0] if group else "",
                            extinf_attrs=attrs, source_country=country if channel else "",
                            pinned=source.pinned, private=source.private)
        entries.append(entry)
    return entries


def fetch_source(source: Source, timeout: int = 20) -> SourceFetchResult:
    started = time.perf_counter()
    attempt_counter = [0]
    if source.optional and source.type == "m3u" and _missing_local_file(source.url):
        return SourceFetchResult(source, True, [], attempts=0)
    try:
        if source.type == "iptv-org-api":
            entries = _api_entries(source, timeout, attempt_counter)
            skipped = 0
        elif source.type == "m3u":
            entries = parse_m3u(fetch_text(source.url, timeout, attempt_counter=attempt_counter), source.name, source.weight, source.tags)
            if source.include_groups:
                entries = [e for e in entries if e.group_title in source.include_groups]
            before = len(entries)
            entries = [e for e in entries if _stream_url(e.url)]
            skipped = before - len(entries)
            for entry in entries:
                entry.source_country = source.group_country_map.get(entry.group_title, "")
                entry.pinned = source.pinned
                entry.private = source.private or entry.extinf_attrs.get("x-private") == "1"
        else:
            raise ValueError(f"unsupported source type: {source.type}")
        return SourceFetchResult(source, True, entries, elapsed_ms=int((time.perf_counter()-started)*1000),
                                 skipped_non_stream=skipped, attempts=max(1, attempt_counter[0]))
    except Exception as exc:
        return SourceFetchResult(source, False, [], error=str(exc),
                                 elapsed_ms=int((time.perf_counter()-started)*1000),
                                 attempts=max(1, attempt_counter[0]))


def fetch_sources(sources: List[Source], timeout: int, workers: int) -> Tuple[List[StreamEntry], List[Dict[str, object]]]:
    entries: List[StreamEntry] = []
    report: List[Dict[str, object]] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {executor.submit(fetch_source, source, timeout): source for source in sources if source.enabled}
        for future in as_completed(futures):
            result = future.result()
            entries.extend(result.entries)
            report.append({"source": result.source.name, "url": result.source.url, "ok": result.ok,
                           "count": len(result.entries), "skipped_non_stream": result.skipped_non_stream,
                           "attempts": result.attempts,
                           "elapsed_ms": result.elapsed_ms, "error": result.error})
    report.sort(key=lambda item: item["source"])
    return entries, report
