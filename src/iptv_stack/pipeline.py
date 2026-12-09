from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse
import json

from .check import health_check_with_fallback
from .classify import classify_entries
from .fetch import fetch_sources, fetch_text
from .history import DEFAULT_PRUNE_AFTER_HOURS, parse_history, serialize_history, update_history
from .home import apply_home_results, load_home_results
from .m3u import render_m3u, render_m3u_country_grouped
from .models import Source, StreamEntry, normalize_text


def load_json(path: Path) -> Dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


class BuildRefused(RuntimeError):
    """The generated output failed a publication safety check."""


GUARDED_COUNTRIES = ("az", "tr", "ru", "en")
REGION_GATE_STATUS = {401, 403, 451}


def _count(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _dict(value: object) -> Dict[str, object]:
    return value if isinstance(value, dict) else {}


def _url_host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _previous_report(url: str) -> Tuple[Optional[Dict[str, object]], str]:
    if not url:
        return None, "previous report URL not configured"
    try:
        previous = json.loads(fetch_text(url, timeout=8))
    except Exception as exc:
        return None, f"previous report unavailable: {exc}"
    if not isinstance(previous, dict):
        return None, "previous report unavailable: not a JSON object"
    return previous, "loaded"


def _previous_verified_total(previous: Optional[Dict[str, object]], status: str) -> Tuple[Optional[int], str]:
    if previous is None:
        return None, status
    value = _count(_dict(previous.get("stats")).get("entries_verified"))
    if value is None:
        return None, "previous report has no comparable stats.entries_verified"
    return value, "compared"


def _required_source_drops(source_models: List[Source], source_report: List[Dict[str, object]],
                           previous: Optional[Dict[str, object]], ratio: float) -> Tuple[List[str], str]:
    """A required source that answers but returns (almost) nothing must not pass as ok."""
    rows = {row.get("source"): row for row in source_report}
    required = [s for s in source_models if s.enabled and s.required and _dict(rows.get(s.name)).get("ok") is True]
    reasons = [f"required source returned no entries: {s.name}" for s in required
               if not _count(rows[s.name].get("count"))]
    previous_rows = previous.get("source_report") if previous is not None else None
    if not isinstance(previous_rows, list):
        return reasons, "skipped: previous report has no source_report"
    before = {row.get("source"): _count(row.get("count")) for row in previous_rows if isinstance(row, dict)}
    compared = 0
    for source in required:
        old = before.get(source.name)
        if old is None:
            continue
        compared += 1
        new = _count(rows[source.name].get("count")) or 0
        if new and new < ratio * old:
            reasons.append(f"required source {source.name}: {new} entries below {ratio:g} × previous {old}")
    return reasons, f"compared {compared} required source(s)"


def _country_drops(verified_by_country: Dict[str, int], previous: Optional[Dict[str, object]],
                   countries: List[str], ratio: float, min_previous: int) -> Tuple[List[str], str]:
    """A per-country collapse (e.g. all TR/RU gone) can hide inside the overall ratio guard."""
    previous_counts = _dict(previous.get("stats")).get("verified_by_country") if previous is not None else None
    if not isinstance(previous_counts, dict):
        return [], "skipped: previous report has no stats.verified_by_country"
    reasons, compared = [], 0
    for country in countries:
        old = _count(previous_counts.get(country))
        if old is None or old < min_previous:
            continue
        compared += 1
        new = verified_by_country.get(country, 0)
        if new < ratio * old:
            reasons.append(f"verified {country} {new} below {ratio:g} × previous {old}")
    return reasons, f"compared {compared} countr{'y' if compared == 1 else 'ies'}"


def _region_gated(entry: StreamEntry, gated_hosts: set, blocked_hosts: set) -> bool:
    """Runner reached the provider (level 1-2) but the variant/segment answered 401/403/451.

    Such hosts (Pluto via jmp2.uk) gate by viewer region and play from Azerbaijan. Never for
    pinned/private/blocked entries, nor when a fresh home result says the URL fails at home.
    """
    if entry.pinned or entry.private or not 1 <= entry.check_level < 3:
        return False
    host = _url_host(entry.url)
    if host not in gated_hosts or host in blocked_hosts:
        return False
    if entry.home_check_level is not None and entry.home_check_level < 3:
        return False
    return entry.check_error.split(":", 1)[0] in {"variant", "segment"} and entry.status_code in REGION_GATE_STATUS


def _previous_history(url: str) -> Tuple[Dict[str, dict], str]:
    """Best-effort read of the previous build's state/history.json."""
    if not url:
        return {}, "previous history URL not configured; started empty"
    try:
        channels = parse_history(fetch_text(url, timeout=15, max_bytes=50_000_000))
    except Exception as exc:
        return {}, f"previous history unavailable or invalid ({exc}); started empty"
    return channels, f"loaded {len(channels)} channels"


def _is_published(entry: StreamEntry) -> bool:
    return entry.check_level >= 3 or entry.pinned or entry.graced or entry.region_gated


# ---------------------------------------------------------------------------
# Step 3: Pre-score (before health-check, drives dedup selection)
# ---------------------------------------------------------------------------

def pre_score_entry(entry: StreamEntry, prefer_https: bool = True) -> float:
    score = float(entry.source_weight)
    scheme = urlparse(entry.url).scheme.lower()
    if prefer_https and scheme == "https":
        score += 10.0
    # Bonus for rich metadata
    if entry.extinf_attrs.get("tvg-id"):
        score += 5.0
    if entry.extinf_attrs.get("tvg-logo"):
        score += 3.0
    if entry.extinf_attrs.get("tvg-name"):
        score += 2.0
    return round(score, 2)


# ---------------------------------------------------------------------------
# Step 4: Smart dedup with fallback URLs
# ---------------------------------------------------------------------------

def dedupe_with_fallbacks(
    entries: List[StreamEntry],
    keep_per_channel: int = 1,
    max_fallback_urls: int = 4,
) -> List[StreamEntry]:
    # Remove exact URL duplicates (keep highest scored)
    unique_by_url: Dict[str, StreamEntry] = {}
    for entry in entries:
        previous = unique_by_url.get(entry.url)
        if previous is None or entry.score > previous.score:
            unique_by_url[entry.url] = entry

    # Group by country and stable channel identity.
    grouped: Dict[str, List[StreamEntry]] = defaultdict(list)
    for entry in unique_by_url.values():
        key = entry.dedup_key()
        grouped[key].append(entry)

    selected: List[StreamEntry] = []
    for key_entries in grouped.values():
        key_entries.sort(key=lambda item: (-item.score, item.url))
        winners = key_entries[: max(1, keep_per_channel)]
        alternates = key_entries[max(1, keep_per_channel):]

        # Attach fallback URLs from alternates to winners
        fallback_pool = [alt.url for alt in alternates]
        for winner in winners:
            winner.fallback_urls = fallback_pool[:max_fallback_urls]
            winner.fallback_entries = alternates[:max_fallback_urls]
            selected.append(winner)
        # A pinned alternate remains independently published when another source wins.
        for alternate in alternates:
            if alternate.pinned and not any(winner.pinned for winner in winners):
                alternate.fallback_urls = []
                alternate.fallback_entries = []
                selected.append(alternate)

    selected.sort(key=lambda item: (item.country, item.name.lower(), item.url))
    return selected


# ---------------------------------------------------------------------------
# Step 6: Post-score (after health-check, incorporates health data)
# ---------------------------------------------------------------------------

def post_score_entry(entry: StreamEntry, prefer_https: bool = True) -> float:
    score = float(entry.source_weight)
    scheme = urlparse(entry.url).scheme.lower()
    if prefer_https and scheme == "https":
        score += 10.0
    # Health bonuses
    if entry.alive is True:
        score += 30.0
    if entry.alive is False:
        score -= 25.0
    # Latency bonus (max 20 points for very fast, 0 for 20s+)
    latency = float(entry.latency_ms or 20_000)
    score += max(0.0, 20.0 - latency / 1000.0)
    # Check level bonus
    score += entry.check_level * 5.0
    # Metadata bonuses
    if entry.extinf_attrs.get("tvg-id"):
        score += 5.0
    if entry.extinf_attrs.get("tvg-logo"):
        score += 3.0
    return round(score, 2)


# ---------------------------------------------------------------------------
# Apply health results to entries
# ---------------------------------------------------------------------------

def _apply_health_results(
    entries: List[StreamEntry],
    report: Dict[str, Dict[str, object]],
) -> None:
    for entry in entries:
        url_report = report.get(entry.url)
        if not url_report:
            entry.alive = False
            entry.check_level = 0
            entry.check_error = "not_checked"
            continue
        entry.alive = bool(url_report["alive"])
        entry.status_code = url_report.get("status_code")
        entry.latency_ms = url_report.get("latency_ms")
        entry.check_error = str(url_report.get("error", ""))
        entry.check_level = int(url_report.get("check_level", 0))


# ---------------------------------------------------------------------------
# Group title assignment
# ---------------------------------------------------------------------------

def assign_group_title(
    entries: List[StreamEntry],
    country_titles: Dict[str, str],
    category_titles: Dict[str, str],
) -> None:
    for entry in entries:
        country_label = country_titles.get(entry.country, "Other")
        if entry.categories:
            category_label = category_titles.get(entry.categories[0], entry.categories[0].title())
        else:
            category_label = "General"
        entry.group_title = f"{country_label} | {category_label}"


# ---------------------------------------------------------------------------
# Output writing
# ---------------------------------------------------------------------------

def write_outputs(
    entries: List[StreamEntry],
    output_dir: Path,
    country_titles: Dict[str, str],
    category_titles: Dict[str, str],
    playlist_title: str = "Custom Auto IPTV",
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    by_country_dir = output_dir / "by-country"
    by_category_dir = output_dir / "by-category"
    by_country_dir.mkdir(parents=True, exist_ok=True)
    by_category_dir.mkdir(parents=True, exist_ok=True)

    all_playlist = render_m3u(entries, title=playlist_title)
    (output_dir / "all.m3u").write_text(all_playlist, encoding="utf-8")
    (by_category_dir / "all.m3u").write_text(all_playlist, encoding="utf-8")

    country_map: Dict[str, List[StreamEntry]] = defaultdict(list)
    category_map: Dict[str, List[StreamEntry]] = defaultdict(list)
    for entry in entries:
        country_map[entry.country].append(entry)
        for category in entry.categories or ["general"]:
            category_map[category].append(entry)

    # Per-country files: group-title = just country name (e.g. "Azerbaijan")
    for country, country_entries in country_map.items():
        title = country_titles.get(country, country.title())
        body = render_m3u(country_entries, title=f"{playlist_title} - {title}", group_override=title)
        (by_country_dir / f"{country}.m3u").write_text(body, encoding="utf-8")

    # by-country/all.m3u: all channels grouped by country name only
    country_grouped_lines: List[StreamEntry] = []
    for country in sorted(country_map.keys()):
        country_grouped_lines.extend(country_map[country])
    by_country_all = render_m3u_country_grouped(
        country_grouped_lines, country_titles=country_titles, title=f"{playlist_title} - All Countries",
    )
    (by_country_dir / "all.m3u").write_text(by_country_all, encoding="utf-8")

    for category, category_entries in category_map.items():
        title = category_titles.get(category, category.title())
        body = render_m3u(category_entries, title=f"{playlist_title} - {title}", group_override=title)
        (by_category_dir / f"{category}.m3u").write_text(body, encoding="utf-8")

    rows = [entry.to_dict() for entry in entries]
    (output_dir / "channels.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

def _write_reports(
    output_dir: Path,
    all_checked: List[StreamEntry],
    strict: List[StreamEntry],
    relaxed: List[StreamEntry],
    dead: List[StreamEntry],
) -> None:
    reports_dir = output_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    reason_counter = Counter(
        entry.check_error for entry in all_checked if entry.check_level < 3 and entry.check_error
    )
    verification_report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_checked": len(all_checked),
        "strict_total": len(strict),
        "verified_total": len(strict),
        "relaxed_total": len(relaxed),
        "dead_total": len(dead),
        "candidate_total": len([e for e in all_checked if 1 <= e.check_level < 3 and not _is_published(e)]),
        "failed_reason_counts": dict(reason_counter.most_common()),
    }
    (reports_dir / "verification-report.json").write_text(
        json.dumps(verification_report, ensure_ascii=False, indent=2), encoding="utf-8",
    )

    failed_rows = [entry.to_dict() for entry in dead]
    (reports_dir / "failed-channels.json").write_text(
        json.dumps(failed_rows, ensure_ascii=False, indent=2), encoding="utf-8",
    )

    # Group audit for relaxed tier (main output)
    country_counts = Counter(entry.country for entry in relaxed)
    category_counts = Counter(
        cat for entry in relaxed for cat in (entry.categories or ["general"])
    )
    az_channels = [entry.to_dict() for entry in relaxed if entry.country == "az"]
    other_country = [entry.to_dict() for entry in relaxed if entry.country == "other"]

    audit_report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "relaxed_total": len(relaxed),
        "strict_total": len(strict),
        "country_counts": dict(country_counts),
        "category_counts": dict(category_counts),
        "az_channels_total": len(az_channels),
        "other_country_total": len(other_country),
        "az_channels": az_channels,
        "other_country_examples": other_country[:120],
    }
    (reports_dir / "group-audit.json").write_text(
        json.dumps(audit_report, ensure_ascii=False, indent=2), encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def build_dataset(
    sources_path: Path,
    profile_path: Path,
    overrides_path: Path,
    output_dir: Path,
) -> Dict[str, object]:
    sources_data = load_json(sources_path)
    profile_data = load_json(profile_path)
    overrides_data = load_json(overrides_path) if overrides_path.exists() else {}

    fetch_conf = profile_data.get("fetch", {})
    check_conf = profile_data.get("healthcheck", {})
    safety_conf = profile_data.get("safety", {})
    channel_conf = profile_data.get("channel_selection", {})
    groups_conf = profile_data.get("groups", {})

    countries = groups_conf.get("countries", [])
    categories = groups_conf.get("categories", [])
    prefer_https = bool(channel_conf.get("prefer_https", True))

    source_models = [
        Source(
            name=str(item.get("name")),
            url=str(item.get("url", item.get("api_base", ""))),
            enabled=bool(item.get("enabled", True)),
            weight=int(item.get("weight", 50)),
            tags=[str(tag) for tag in item.get("tags", [])],
            type=str(item.get("type", "m3u")),
            api_base=str(item.get("api_base", "https://iptv-org.github.io/api")),
            select=item.get("select", {}),
            group_country_map=item.get("group_country_map", {}),
            include_groups=item.get("include_groups", []),
            pinned=bool(item.get("pinned", False)),
            private=bool(item.get("private", False)),
            required=bool(item.get("required", False)) and not bool(item.get("optional", False)),
            optional=bool(item.get("optional", False)),
        )
        for item in sources_data.get("sources", [])
        if item.get("name") and (item.get("url") or item.get("type") == "iptv-org-api")
    ]

    # Step 1: Fetch
    raw_entries, source_report = fetch_sources(
        sources=source_models,
        timeout=int(fetch_conf.get("timeout_seconds", 25)),
        workers=int(fetch_conf.get("workers", 8)),
    )
    print(f"[1/7] Fetched {len(raw_entries)} entries from {len(source_models)} sources")

    # Step 2: Classify
    classify_entries(
        entries=raw_entries,
        countries=countries,
        categories=categories,
        overrides=overrides_data,
        tvg_country_map=profile_data.get("tvg_country_map"),
    )
    print(f"[2/7] Classified {len(raw_entries)} entries")

    blocklist_path = sources_path.parent / "blocklist.json"
    blocked_hosts = set(load_json(blocklist_path).get("hosts", [])) if blocklist_path.exists() else set()
    raw_entries = [e for e in raw_entries if _url_host(e.url) not in blocked_hosts]

    # Keep private streams outside every published artifact and report.
    private_entries = [e for e in raw_entries if e.private]
    private_urls = {e.url for e in private_entries}
    raw_entries = [e for e in raw_entries if not e.private]
    private_dir = output_dir.parent / "private"
    private_dir.mkdir(parents=True, exist_ok=True)
    (private_dir / "all.m3u").write_text(render_m3u(private_entries, title="Private IPTV"), encoding="utf-8")

    # Step 2.5: Filter NSFW/adult content
    nsfw_keywords = [
        "xxx", "porn", "erotic", "playboy", "penthouse", "hustler",
        "brazzers", "redlight", "18+", "nude", "naked", "sexo",
        "kamasutra", "spice", "xtime", "babestation",
    ]
    before_nsfw = len(raw_entries)
    raw_entries = [
        e for e in raw_entries
        if not any(kw in e.normalized_name() for kw in nsfw_keywords)
        and not any(kw in normalize_text(e.group_title) for kw in nsfw_keywords)
    ]
    nsfw_removed = before_nsfw - len(raw_entries)
    if nsfw_removed:
        print(f"       Removed {nsfw_removed} NSFW channels")

    # Step 3: Pre-score
    for entry in raw_entries:
        entry.score = pre_score_entry(entry, prefer_https=prefer_https)
    print(f"[3/7] Pre-scored {len(raw_entries)} entries")

    # Step 4: Smart dedup with fallbacks
    selected = dedupe_with_fallbacks(
        entries=raw_entries,
        keep_per_channel=int(channel_conf.get("keep_per_channel", 1)),
        max_fallback_urls=int(channel_conf.get("max_fallback_urls", 4)),
    )
    total_fallbacks = sum(len(e.fallback_urls) for e in selected)
    print(f"[4/7] Deduped to {len(selected)} channels ({total_fallbacks} fallback URLs)")
    # The checker may switch an entry to a fallback; home results can still vouch for the original.
    originals = {id(e): (e.url, dict(e.extinf_attrs)) for e in selected}

    # Step 5: Health-check with fallback
    if bool(check_conf.get("enabled", True)):
        report = health_check_with_fallback(
            entries=selected,
            timeout=int(check_conf.get("timeout_seconds", 12)),
            workers=int(check_conf.get("workers", 50)),
            retries=int(check_conf.get("retries", 2)),
            retry_sleep_seconds=float(check_conf.get("retry_sleep_seconds", 0.5)),
            max_fallbacks=int(check_conf.get("max_fallbacks", 3)),
        )
        _apply_health_results(selected, report)
    else:
        for entry in selected:
            entry.alive = None
            entry.check_level = 0
            entry.check_error = "not_checked"

    for entry in selected:
        if entry.pinned:
            entry.runner_check_level = entry.check_level
            entry.runner_error = entry.check_error

    # Step 5b: Home verification — probe results from the viewer's network (Azerbaijan).
    home_conf = profile_data.get("home_verification", {})
    home_report: Dict[str, object] = {"enabled": bool(home_conf.get("enabled", False)),
                                      "matched": 0, "promoted": 0, "demoted": 0, "switched": 0}
    home_results: Dict[str, Dict[str, object]] = {}
    if home_report["enabled"]:
        home_results, home_status = load_home_results(
            str(home_conf.get("url", "")), float(home_conf.get("max_age_hours", 12)), fetch=fetch_text)
        home_report.update(home_status)
        if home_results:
            home_report.update(apply_home_results(selected, home_results, originals))
    else:
        home_report["status"] = "disabled"

    # Step 5c: Region gate — e.g. Pluto (jmp2.uk) answers the runner's variant request with 401,
    # yet the same streams play from Baku: publish them, marked, instead of parking them in candidates.
    gated_hosts = {str(h).lower() for h in check_conf.get("region_gated_hosts", ["jmp2.uk"])}
    region_gated = [e for e in selected if _region_gated(e, gated_hosts, blocked_hosts)]
    for entry in region_gated:
        entry.region_gated = True
        entry.extinf_attrs["x-region-gated"] = "1"

    # Step 6: Post-score
    for entry in selected:
        entry.score = post_score_entry(entry, prefer_https=prefer_https)

    # Step 6b: Channel history — a recently verified channel survives a few failed runs.
    history_conf = profile_data.get("history", {})
    history_report: Dict[str, object] = {"enabled": bool(history_conf.get("enabled", False)),
                                         "graced": 0, "dropped_after_fails": 0}
    if history_report["enabled"]:
        keep_runs = int(history_conf.get("keep_runs", 8))
        previous_history, history_status = _previous_history(str(history_conf.get("previous_url", "")))
        now_epoch = int(datetime.now(timezone.utc).timestamp())
        outcome = update_history(
            selected, previous_history, now_epoch, keep_runs=keep_runs,
            grace_hours=float(history_conf.get("grace_hours", 24)),
            max_consecutive_fails=int(history_conf.get("max_consecutive_fails", 3)),
            prune_after_hours=float(history_conf.get("prune_after_hours", DEFAULT_PRUNE_AFTER_HOURS)),
            grace_blocked=(lambda url: int(home_results[url]["level"]) < 3 if url in home_results else False),
            forbidden=lambda url: _url_host(url) in blocked_hosts or url in private_urls,
        )
        (output_dir / "state").mkdir(parents=True, exist_ok=True)
        (output_dir / "state" / "history.json").write_text(
            serialize_history(outcome.channels, keep_runs, now_epoch), encoding="utf-8")
        history_report.update({
            "previous_url": str(history_conf.get("previous_url", "")),
            "previous_status": history_status,
            "channels_tracked": len(outcome.channels),
            "graced": len(outcome.graced),
            "dropped_after_fails": outcome.dropped_after_fails,
            "grace_expired": outcome.grace_expired,
            "grace_blocked_by_home": outcome.grace_blocked_by_home,
            "dropped_blocked_or_private": outcome.dropped_blocked_or_private,
        })
    else:
        history_report["status"] = "disabled"

    # Only media-verified (runner or home), pinned, graced or region-gated streams enter public playlists.
    strict = [e for e in selected if _is_published(e)]
    relaxed = strict
    candidates = [e for e in selected if not _is_published(e) and 1 <= e.check_level < 3]
    dead = [e for e in selected if not _is_published(e) and e.check_level == 0]

    strict.sort(key=lambda e: (-e.score, e.country, e.name.lower()))
    relaxed.sort(key=lambda e: (-e.score, e.country, e.name.lower()))

    print(f"[5/7] Health-checked: {len(strict)} strict, {len(relaxed)} relaxed, {len(dead)} dead")

    # Step 7: Generate outputs
    country_titles = {str(item.get("id")): str(item.get("title")) for item in countries}
    category_titles = {str(item.get("id")): str(item.get("title")) for item in categories}

    # Verified tier -> dist/ and dist/strict/
    assign_group_title(relaxed, country_titles=country_titles, category_titles=category_titles)
    write_outputs(
        relaxed, output_dir=output_dir,
        country_titles=country_titles, category_titles=category_titles,
        playlist_title="Custom Auto IPTV",
    )

    # Strict tier -> dist/strict/
    strict_dir = output_dir / "strict"
    assign_group_title(strict, country_titles=country_titles, category_titles=category_titles)
    write_outputs(
        strict, output_dir=strict_dir,
        country_titles=country_titles, category_titles=category_titles,
        playlist_title="Custom Auto IPTV (Strict)",
    )

    (output_dir / "candidates.m3u").write_text(
        render_m3u(candidates, title="Candidate IPTV"), encoding="utf-8")
    # Streams the runner could not open at all, for countries the home check should retry.
    recheck = {str(c).lower() for c in home_conf.get("recheck_dead_countries", ["az"])}
    home_targets: List[StreamEntry] = []
    for entry in dead:
        if entry.country in recheck:
            home_targets.append(entry)
            home_targets.extend(entry.fallback_entries)
    (output_dir / "state").mkdir(parents=True, exist_ok=True)
    (output_dir / "state" / "home-targets.m3u").write_text(
        render_m3u(home_targets, title="Home re-check targets"), encoding="utf-8")
    print(f"[6/7] Wrote outputs: {len(strict)} verified, {len(candidates)} candidates")

    # Reports
    _write_reports(
        output_dir=output_dir,
        all_checked=selected,
        strict=strict,
        relaxed=relaxed,
        dead=dead,
    )
    reports_dir = output_dir / "reports"
    (reports_dir / "pinned-status.json").write_text(
        json.dumps([e.to_dict() for e in selected if e.pinned], ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[7/7] Reports generated")

    # Build summary
    stats = {
        "sources_total": len(source_models),
        "sources_ok": len([row for row in source_report if row["ok"]]),
        "sources_failed": len([row for row in source_report if not row["ok"]]),
        "entries_fetched_raw": len(raw_entries),
        "entries_after_dedupe": len(selected),
        "entries_strict": len(strict),
        "entries_verified": len(strict),
        "entries_relaxed": len(relaxed),
        "entries_dead": len(dead),
        "entries_candidates": len(candidates),
        "entries_private": len(private_entries),
        "entries_graced": int(history_report["graced"]),
        "entries_dropped_after_fails": int(history_report["dropped_after_fails"]),
        "entries_home_promoted": int(home_report["promoted"]),
        "entries_home_demoted": int(home_report["demoted"]),
        "entries_region_gated": len(region_gated),
        "total_fallback_urls": total_fallbacks,
    }
    guarded = [str(c).lower() for c in safety_conf.get("guarded_countries", GUARDED_COUNTRIES)]
    verified_by_country = {country: 0 for country in guarded}
    verified_by_country.update(Counter(entry.country for entry in strict))
    stats["verified_by_country"] = dict(sorted(verified_by_country.items()))
    required_failed = [source.name for source in source_models if source.enabled and source.required
                       and not any(row.get("source") == source.name and row.get("ok") is True
                                   for row in source_report)]
    refusal_reasons = [f"required source failed: {name}" for name in required_failed]
    verified_total = stats["entries_verified"]
    minimum = int(safety_conf.get("min_verified_total", 0))
    if verified_total < minimum:
        refusal_reasons.append(f"verified total {verified_total} below minimum {minimum}")
    previous, previous_status = _previous_report(str(safety_conf.get("previous_report_url", "")))
    previous_total, previous_status = _previous_verified_total(previous, previous_status)
    ratio = float(safety_conf.get("min_ratio_vs_previous", 0))
    if previous_total is not None and verified_total < ratio * previous_total:
        refusal_reasons.append(
            f"verified total {verified_total} below {ratio:g} × previous total {previous_total}")
    source_reasons, source_status = _required_source_drops(
        source_models, source_report, previous, float(safety_conf.get("min_required_source_ratio_vs_previous", 0.5)))
    country_reasons, country_status = _country_drops(
        verified_by_country, previous, guarded, float(safety_conf.get("min_country_ratio_vs_previous", 0.5)),
        int(safety_conf.get("country_guard_min_previous", 20)))
    refusal_reasons += source_reasons + country_reasons
    summary = {
        "built_at_utc": datetime.now(timezone.utc).isoformat(),
        "stats": stats,
        "source_report": source_report,
        "history": history_report,
        "home_verification": home_report,
        "safety": {
            "previous_check": previous_status,
            "previous_verified_total": previous_total,
            "required_source_check": source_status,
            "country_check": country_status,
            "refusal_reasons": refusal_reasons,
        },
    }
    (output_dir / "build-report.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    if refusal_reasons:
        message = "BUILD REFUSED: " + "; ".join(refusal_reasons)
        print(message)
        raise BuildRefused(message)
    return summary
