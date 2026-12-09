from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional
import re
import unicodedata


def normalize_text(value: str) -> str:
    text = unicodedata.normalize("NFKC", value or "").casefold().strip()
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def clean_channel_name(value: str) -> str:
    value = re.sub(r"\(\d+p\)|\[[^]]*\]|[ⒼⓈⓎ]", " ", value, flags=re.I)
    value = re.sub(r"\b(?:hd az|fhd|uhd|4k|hd|sd)\s*$", "", value, flags=re.I)
    value = value.translate(str.maketrans("əışçğöü", "eiscgou"))
    value = value.replace("+", " plus ")
    return normalize_text(value)


@dataclass
class Source:
    name: str
    url: str
    enabled: bool = True
    weight: int = 50
    tags: List[str] = field(default_factory=list)
    type: str = "m3u"
    api_base: str = "https://iptv-org.github.io/api"
    select: Dict[str, object] = field(default_factory=dict)
    group_country_map: Dict[str, str] = field(default_factory=dict)
    include_groups: List[str] = field(default_factory=list)
    pinned: bool = False
    private: bool = False
    required: bool = False
    optional: bool = False  # a missing local file is skipped silently; an optional source is never required


@dataclass
class StreamEntry:
    name: str
    url: str
    source_name: str
    source_weight: int
    source_tags: List[str] = field(default_factory=list)
    group_title: str = ""
    extinf_attrs: Dict[str, str] = field(default_factory=dict)
    country: str = "other"
    categories: List[str] = field(default_factory=list)
    alive: Optional[bool] = None
    status_code: Optional[int] = None
    latency_ms: Optional[int] = None
    check_error: str = ""
    check_level: int = 0
    score: float = 0.0
    fallback_urls: List[str] = field(default_factory=list)
    fallback_entries: List[StreamEntry] = field(default_factory=list)
    pinned: bool = False
    private: bool = False
    runner_check_level: Optional[int] = None
    runner_error: str = ""
    source_country: str = ""
    graced: bool = False
    home_check_level: Optional[int] = None
    region_gated: bool = False  # runner hit a region gate (e.g. Pluto variant 401) that plays from AZ

    def normalized_name(self) -> str:
        return normalize_text(self.name)

    def normalized_group(self) -> str:
        return normalize_text(self.group_title)

    def dedup_key(self) -> str:
        tvg_id = self.extinf_attrs.get("tvg-id", "").split("@", 1)[0].lower()
        return f"{self.country}::{'id:' + tvg_id if tvg_id else 'name:' + clean_channel_name(self.name)}"

    def stable_key(self) -> str:
        return f"{self.normalized_name()}::{self.url.strip()}"

    def tier(self) -> str:
        if self.pinned or self.graced or self.region_gated or self.check_level >= 3:
            return "verified"
        if self.check_level >= 1:
            return "candidate"
        return "dead"

    def to_dict(self) -> Dict[str, object]:
        return {
            "name": self.name, "url": self.url, "source_name": self.source_name,
            "source_weight": self.source_weight, "source_tags": self.source_tags,
            "group_title": self.group_title, "country": self.country,
            "categories": self.categories, "alive": self.alive,
            "status_code": self.status_code, "latency_ms": self.latency_ms,
            "check_error": self.check_error, "check_level": self.check_level,
            "runner_check_level": self.runner_check_level, "runner_error": self.runner_error,
            "pinned": self.pinned, "private": self.private,
            "graced": self.graced, "home_check_level": self.home_check_level,
            "region_gated": self.region_gated,
            "tier": self.tier(), "score": self.score,
            "tvg_id": self.extinf_attrs.get("tvg-id", ""),
            "tvg_name": self.extinf_attrs.get("tvg-name", ""),
            "tvg_logo": self.extinf_attrs.get("tvg-logo", ""),
            "http_referrer": self.extinf_attrs.get("http-referrer", ""),
            "http_user_agent": self.extinf_attrs.get("http-user-agent", ""),
        }
