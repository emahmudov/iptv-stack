"""Per-channel probe history kept between runner builds.

The previous build publishes ``state/history.json``; the next build reads it, appends
this run's result for every channel (keyed by ``StreamEntry.dedup_key()``) and decides
whether a channel that fails right now was verified recently enough to stay published
("grace").

Document format (compact, written with no whitespace)::

    {"v": 1, "generated_at_utc": "...", "keep_runs": 8,
     "channels": {"<dedup key>": {
         "cf": 2,                                   # consecutive runs not verified
         "ok": {"t": 1796832481, "u": "https://...", "h": {"http-referrer": "..."}},
         "runs": [[1796832481, 3, "https://...", ""],   # [epoch, level, url, error]
                  [1796843281, 0, "", "entry:403"]]}}}  # "" = same url as the run before

"Verified" follows the publish rule: probe level 3 (runner or home), a pinned entry or a
region-gated entry. A stored URL whose host is blocklisted or that is private is dropped
(never graced, never written back).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional
import json

from .models import StreamEntry

FORMAT_VERSION = 1
HEADER_KEYS = ("http-referrer", "http-user-agent")
ERROR_MAX_CHARS = 80
DEFAULT_PRUNE_AFTER_HOURS = 168


@dataclass
class HistoryOutcome:
    channels: Dict[str, dict]
    graced: List[StreamEntry] = field(default_factory=list)
    dropped_after_fails: int = 0
    grace_expired: int = 0
    grace_blocked_by_home: int = 0
    dropped_blocked_or_private: int = 0


def iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _int(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_history(text: str) -> Dict[str, dict]:
    """Parse a history document into ``{key: {"cf", "ok", "runs"}}`` with full URLs.

    Raises ``ValueError`` when the text is not a history document of this version.
    """
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("v") != FORMAT_VERSION or not isinstance(data.get("channels"), dict):
        raise ValueError("not a version-1 history document")
    channels: Dict[str, dict] = {}
    for key, row in data["channels"].items():
        try:
            parsed = _parse_row(row)
        except (TypeError, ValueError, AttributeError):
            parsed = None
        if parsed is not None:  # one malformed row is skipped, not the whole history
            channels[str(key)] = parsed
    return channels


def _parse_row(row: object) -> Optional[dict]:
    if not isinstance(row, dict):
        return None
    raw_runs = row.get("runs") or []
    if not isinstance(raw_runs, list):
        return None
    runs: List[list] = []
    last_url = ""
    for item in raw_runs:
        if not isinstance(item, list) or len(item) != 4:
            continue
        when, level, url = _int(item[0]), _int(item[1]), item[2] if isinstance(item[2], str) else ""
        if when is None or level is None:
            continue
        last_url = url or last_url
        runs.append([when, level, last_url, str(item[3] or "")[:ERROR_MAX_CHARS]])
    ok = row.get("ok")
    if isinstance(ok, dict) and _int(ok.get("t")) is not None and isinstance(ok.get("u"), str) and ok["u"]:
        headers = ok.get("h") if isinstance(ok.get("h"), dict) else {}
        ok = {"t": ok["t"], "u": ok["u"],
              "h": {k: v for k, v in headers.items() if k in HEADER_KEYS and isinstance(v, str) and v}}
    else:
        ok = None
    cf = _int(row.get("cf"))
    return {"cf": cf if cf is not None and cf >= 0 else 0, "ok": ok, "runs": runs}


def serialize_history(channels: Dict[str, dict], keep_runs: int, now: int) -> str:
    out: Dict[str, dict] = {}
    for key in sorted(channels):
        row = channels[key]
        runs = []
        previous_url = None
        for when, level, url, error in row["runs"][-keep_runs:]:
            runs.append([when, level, "" if url == previous_url else url, error])
            previous_url = url
        item: Dict[str, object] = {"cf": row["cf"], "runs": runs}
        ok = row.get("ok")
        if ok:
            item["ok"] = {"t": ok["t"], "u": ok["u"], **({"h": ok["h"]} if ok.get("h") else {})}
        out[key] = item
    document = {"v": FORMAT_VERSION, "generated_at_utc": iso(now), "keep_runs": keep_runs, "channels": out}
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"))


def _headers(entry: StreamEntry) -> Dict[str, str]:
    return {key: entry.extinf_attrs[key] for key in HEADER_KEYS if entry.extinf_attrs.get(key)}


def _is_verified(entry: StreamEntry) -> bool:
    return entry.check_level >= 3 or entry.pinned or entry.region_gated


def apply_grace(entry: StreamEntry, ok: dict) -> None:
    """Publish ``entry`` with the URL and headers it last verified with."""
    attrs = {key: value for key, value in entry.extinf_attrs.items() if key not in HEADER_KEYS}
    attrs.update(ok.get("h") or {})
    attrs["x-grace"] = "1"
    entry.extinf_attrs = attrs
    entry.url = ok["u"]
    entry.graced = True


def update_history(entries: List[StreamEntry], previous: Dict[str, dict], now: int,
                   keep_runs: int = 8, grace_hours: float = 24, max_consecutive_fails: int = 3,
                   prune_after_hours: float = DEFAULT_PRUNE_AFTER_HOURS,
                   grace_blocked: Optional[Callable[[str], bool]] = None,
                   forbidden: Optional[Callable[[str], bool]] = None) -> HistoryOutcome:
    """Record this run and grace channels that failed now but were verified recently.

    Grace: not verified now, last verified within ``grace_hours`` and fewer than
    ``max_consecutive_fails`` consecutive failed runs (this run included). The graced
    entry gets the last verified URL, its headers and ``x-grace="1"``. ``grace_blocked``
    may veto a URL (fresh home results saying it does not open at home). ``forbidden``
    marks URLs that must never be published (blocklisted host, private entry): a stored
    verified URL it matches is dropped, so it is neither graced nor kept in the history,
    and runs with that URL are removed.
    Keys absent from this run are kept until their newest run is older than
    ``prune_after_hours``.
    """
    keep_runs = max(1, int(keep_runs))
    outcome = HistoryOutcome(channels={})
    channels = outcome.channels
    for key, row in previous.items():
        ok, runs = row["ok"], list(row["runs"])
        if forbidden is not None:
            if ok is not None and forbidden(ok["u"]):
                ok = None
                outcome.dropped_blocked_or_private += 1
            runs = [run for run in runs if not (run[2] and forbidden(run[2]))]
        if runs and now - runs[-1][0] <= prune_after_hours * 3600:
            channels[key] = {"cf": row["cf"], "ok": ok, "runs": runs}
    groups: Dict[str, List[StreamEntry]] = {}
    for entry in entries:
        groups.setdefault(entry.dedup_key(), []).append(entry)
    for key, items in groups.items():
        row = channels.get(key) or {"cf": 0, "ok": None, "runs": []}
        observed = max(items, key=lambda e: (e.check_level, e.pinned))
        row["runs"] = (row["runs"] + [[now, observed.check_level, observed.url,
                                       observed.check_error[:ERROR_MAX_CHARS]]])[-keep_runs:]
        verified = [e for e in items if _is_verified(e)]
        if verified:
            best = max(verified, key=lambda e: (e.check_level >= 3, e.score))
            row["cf"] = 0
            row["ok"] = {"t": now, "u": best.url, "h": _headers(best)}
        else:
            row["cf"] += 1
            ok = row["ok"]
            recent = ok is not None and now - ok["t"] <= grace_hours * 3600
            if recent and row["cf"] < max_consecutive_fails:
                if grace_blocked is not None and grace_blocked(ok["u"]):
                    outcome.grace_blocked_by_home += 1
                else:
                    target = max(items, key=lambda e: e.score)
                    apply_grace(target, ok)
                    outcome.graced.append(target)
            elif recent:
                outcome.dropped_after_fails += 1
            elif ok is not None:
                outcome.grace_expired += 1
        channels[key] = row
    return outcome
