from __future__ import annotations

from typing import Dict, List, Optional
from urllib.parse import urlparse

from .models import StreamEntry, normalize_text


def _find_country(entry: StreamEntry, countries: List[Dict[str, object]], tvg_country_map: Optional[Dict[str, str]] = None) -> str:
    if entry.source_country:
        return entry.source_country
    country_map = tvg_country_map or {
        "az": "az", "tr": "tr", "ru": "ru",
        "us": "en", "uk": "en", "gb": "en", "ca": "en",
        "au": "en", "ie": "en", "nz": "en",
    }
    tvg_id = entry.extinf_attrs.get("tvg-id", "").split("@", 1)[0].lower()
    suffix = tvg_id.rsplit(".", 1)[-1] if "." in tvg_id else ""
    tag_set = {normalize_text(tag) for tag in entry.source_tags}
    if len(suffix) == 2 and suffix.isalpha():
        mapped = country_map.get(suffix, "other")
        # "English" is a language group: an English-language source (tag en/eng) keeps e.g. Indian,
        # Swedish or Nigerian English channels in it instead of dropping them into "other".
        if mapped == "other" and tag_set & {"en", "eng"}:
            return "en"
        return mapped
    joined = " " + normalize_text(entry.name + " " + entry.group_title) + " "
    for item in countries:
        cid = str(item.get("id", "other"))
        if any(" " + normalize_text(str(keyword)) + " " in joined
               for keyword in item.get("keywords", []) if keyword):
            return cid
    host = (urlparse(entry.url).hostname or "").lower()
    for item in countries:
        cid = str(item.get("id", "other"))
        if any(host.endswith(str(tld).lower()) for tld in item.get("tlds", []) if tld):
            return cid
    for item in countries:
        cid = str(item.get("id", "other"))
        if any(normalize_text(str(tag)) in tag_set for tag in item.get("source_tags", [])):
            return cid
    return "other"


def _find_categories(entry: StreamEntry, categories: List[Dict[str, object]]) -> List[str]:
    joined = " ".join(
        [
            normalize_text(entry.name),
            normalize_text(entry.group_title),
            normalize_text(entry.extinf_attrs.get("tvg-name", "")),
        ]
    )
    found: List[str] = []
    for item in categories:
        cat_id = str(item.get("id", "general"))
        source_tags = [normalize_text(x) for x in item.get("source_tags", []) if x]
        if source_tags and any(tag in source_tags for tag in [normalize_text(t) for t in entry.source_tags]):
            found.append(cat_id)
            continue
        keywords = [normalize_text(x) for x in item.get("keywords", []) if x]
        if any(kw and kw in joined for kw in keywords):
            found.append(cat_id)
    if not found:
        found.append("general")
    return sorted(set(found))


def apply_overrides(entry: StreamEntry, overrides: Dict[str, object]) -> None:
    by_name = overrides.get("by_name", {}) if isinstance(overrides, dict) else {}
    by_url = overrides.get("by_url", {}) if isinstance(overrides, dict) else {}

    normalized_name = normalize_text(entry.name)
    for key, meta in by_name.items():
        if normalize_text(str(key)) != normalized_name:
            continue
        if isinstance(meta, dict):
            if meta.get("country"):
                entry.country = str(meta["country"])
            if meta.get("categories"):
                entry.categories = [str(cat) for cat in meta["categories"]]
            if meta.get("name"):
                entry.name = str(meta["name"])
        return

    meta = by_url.get(entry.url)
    if isinstance(meta, dict):
        if meta.get("country"):
            entry.country = str(meta["country"])
        if meta.get("categories"):
            entry.categories = [str(cat) for cat in meta["categories"]]
        if meta.get("name"):
            entry.name = str(meta["name"])


def classify_entries(
    entries: List[StreamEntry],
    countries: List[Dict[str, object]],
    categories: List[Dict[str, object]],
    overrides: Dict[str, object],
    tvg_country_map: Optional[Dict[str, str]] = None,
) -> None:
    for entry in entries:
        entry.country = _find_country(entry, countries, tvg_country_map)
        entry.categories = _find_categories(entry, categories)
        apply_overrides(entry, overrides)
