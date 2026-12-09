"""Home verification: probe streams from the viewer's network and feed the result back.

``run_home_check`` runs on a machine in Azerbaijan (``home-check`` CLI) and writes
``home-verified.json``; the runner build reads that file (``home_verification`` profile)
and lets it override its own probe result in both directions.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse
import json
import sys
import zlib

from . import check
from .fetch import fetch_text
from .history import HEADER_KEYS
from .m3u import parse_m3u
from .models import StreamEntry

Option = Tuple[str, Dict[str, str]]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(value: object) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def read_location(location: str, root: Path, timeout: int = 30,
                  fetch: Callable[..., str] = fetch_text) -> str:
    """Read an http(s) URL, or a local path (relative paths are relative to ``root``)."""
    if urlparse(location).scheme.lower() in {"http", "https"}:
        return fetch(location, timeout=timeout, max_bytes=50_000_000)
    path = Path(location)
    return (path if path.is_absolute() else root / path).read_text(encoding="utf-8")


def entries_from_channels_json(text: str) -> List[StreamEntry]:
    rows = json.loads(text)
    if not isinstance(rows, list):
        raise ValueError("channels.json must be a list")
    entries = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("url") or row.get("private"):
            continue
        attrs = {"tvg-id": str(row.get("tvg_id") or ""),
                 "http-referrer": str(row.get("http_referrer") or ""),
                 "http-user-agent": str(row.get("http_user_agent") or "")}
        entries.append(StreamEntry(name=str(row.get("name") or row["url"]), url=str(row["url"]),
                                   source_name="published", source_weight=0,
                                   extinf_attrs={k: v for k, v in attrs.items() if v}))
    return entries


def _probe(entry: StreamEntry, timeout: int, retries: int, retry_sleep: float) -> Tuple[str, Dict[str, object]]:
    try:
        level, _status, _elapsed, error = check._probe_with_retries(entry.url, timeout, retries, retry_sleep, entry)
    except Exception as exc:  # noqa: BLE001 - one broken stream must not stop the home check
        level, error = 0, f"probe_crash: {type(exc).__name__}"
    return entry.url, {"level": level, "error": error, "checked_at_utc": _now().isoformat()}


def probe_entries(entries: Iterable[StreamEntry], workers: int = 8, timeout: int = 12,
                  retries: int = 2, retry_sleep: float = 0.5) -> Dict[str, Dict[str, object]]:
    """Probe each unique public http(s) URL with the runner's checker."""
    unique: Dict[str, StreamEntry] = {}
    for entry in entries:
        private = entry.private or entry.extinf_attrs.get("x-private") == "1"
        if not private and urlparse(entry.url).scheme.lower() in {"http", "https"}:
            unique.setdefault(entry.url, entry)
    results: Dict[str, Dict[str, object]] = {}
    # interleave hosts like the runner so the per-host probe slots do not park every worker on one host
    ordered = sorted(unique.values(), key=lambda entry: zlib.crc32(entry.url.encode()))
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = [executor.submit(_probe, entry, timeout, retries, retry_sleep) for entry in ordered]
        for future in as_completed(futures):
            url, row = future.result()
            results[url] = row
    return results


def run_home_check(root: Path, input_location: str, candidate_locations: List[str], curated: str,
                   out_path: Path, workers: int = 8, timeout: int = 12, retries: int = 2,
                   retry_sleep: float = 0.5) -> Dict[str, object]:
    entries = entries_from_channels_json(read_location(input_location, root))
    skipped = 0
    for location in candidate_locations + ([curated] if curated else []):
        try:
            entries.extend(parse_m3u(read_location(location, root), "extra", 0, []))
        except Exception as exc:  # an optional list that is not deployed yet must not stop the check
            skipped += 1
            print(f"warning: skipped {location}: {exc}", file=sys.stderr)
    results = probe_entries(entries, workers=workers, timeout=timeout, retries=retries, retry_sleep=retry_sleep)
    document = {
        "generated_at_utc": _now().isoformat(),
        "checked": len(results),
        "verified": sum(1 for row in results.values() if row["level"] >= 3),
        "inputs_skipped": skipped,
        "results": dict(sorted(results.items())),
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(document, ensure_ascii=False, indent=1), encoding="utf-8")
    return document


# ---------------------------------------------------------------------------
# Runner side
# ---------------------------------------------------------------------------

def load_home_results(url: str, max_age_hours: float, now: Optional[datetime] = None,
                      fetch: Callable[..., str] = fetch_text) -> Tuple[Dict[str, Dict[str, object]], Dict[str, object]]:
    """Return (fresh results by URL, status). Stale or unreadable files yield no results."""
    now = now or _now()
    status: Dict[str, object] = {"status": "", "generated_at_utc": None, "age_hours": None, "results": 0}
    if not url:
        status["status"] = "url not configured"
        return {}, status
    try:
        data = json.loads(fetch(url, timeout=15))
        generated = _parse_time(data.get("generated_at_utc"))
        rows = data.get("results")
        if generated is None or not isinstance(rows, dict):
            raise ValueError("missing generated_at_utc or results")
    except Exception as exc:
        status["status"] = f"unavailable: {exc}"
        return {}, status
    age_hours = (now - generated).total_seconds() / 3600
    status.update(generated_at_utc=generated.isoformat(), age_hours=round(age_hours, 2))
    if age_hours > max_age_hours:
        status["status"] = f"stale: older than {max_age_hours:g} h"
        return {}, status
    fresh: Dict[str, Dict[str, object]] = {}
    for stream_url, row in rows.items():
        if not isinstance(row, dict) or not isinstance(row.get("level"), int) or isinstance(row.get("level"), bool):
            continue
        checked = _parse_time(row.get("checked_at_utc")) or generated
        if (now - checked).total_seconds() / 3600 <= max_age_hours:
            fresh[str(stream_url)] = {"level": row["level"], "error": str(row.get("error") or "")}
    status.update(status="fresh", results=len(fresh))
    return fresh, status


def _use_option(entry: StreamEntry, option: Option) -> None:
    url, attrs = option
    merged = {key: value for key, value in entry.extinf_attrs.items() if key not in HEADER_KEYS}
    merged.update({key: attrs[key] for key in HEADER_KEYS if attrs.get(key)})
    merged["x-home"] = "1"
    entry.url, entry.extinf_attrs = url, merged
    entry.check_level, entry.check_error, entry.alive, entry.home_check_level = 3, "", True, 3


def apply_home_results(entries: List[StreamEntry], results: Dict[str, Dict[str, object]],
                       originals: Optional[Dict[int, Option]] = None) -> Dict[str, int]:
    """Let fresh home results override the runner's verdict.

    * runner < 3, home level 3 for the entry URL, its original primary or a fallback
      -> verified with that URL (``x-home="1"``)            -> ``promoted``
    * runner level 3, home < 3 for that URL and no home-verified alternative
      -> moved to candidates (level 1-2, error ``home:...``)  -> ``demoted``
    * runner level 3, home < 3, but an alternative is home level 3 -> ``switched``
    Pinned entries are never changed; only their home level is recorded.
    """
    counts = {"matched": 0, "promoted": 0, "demoted": 0, "switched": 0}
    for entry in entries:
        current = results.get(entry.url)
        if current is not None:
            entry.home_check_level = int(current["level"])
            counts["matched"] += 1
        if entry.pinned:
            continue
        options: List[Option] = [(entry.url, dict(entry.extinf_attrs))]
        if originals and id(entry) in originals:
            options.append(originals[id(entry)])
        options.extend((fallback.url, dict(fallback.extinf_attrs)) for fallback in entry.fallback_entries)
        home_ok = next((option for option in options if int(results.get(option[0], {}).get("level", -1)) >= 3), None)
        if entry.check_level >= 3:
            if current is None or int(current["level"]) >= 3:
                continue
            if home_ok is not None:
                _use_option(entry, home_ok)
                counts["switched"] += 1
                continue
            entry.runner_check_level, entry.runner_error = entry.check_level, entry.check_error
            entry.check_level = min(2, max(1, int(current["level"])))
            entry.check_error = "home:" + (str(current.get("error")) or f"level {current['level']}")
            counts["demoted"] += 1
        elif home_ok is not None:
            entry.runner_check_level, entry.runner_error = entry.check_level, entry.check_error
            _use_option(entry, home_ok)
            counts["promoted"] += 1
    return counts
