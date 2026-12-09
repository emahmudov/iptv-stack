from __future__ import annotations

from typing import Dict, Iterable, List
import re

from .models import StreamEntry

ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="((?:\\.|[^"\\])*)"')


def parse_extinf(line: str) -> Dict[str, str]:
    if not line.startswith("#EXTINF:"):
        return {}
    quoted = False
    escaped = False
    comma = -1
    for pos, char in enumerate(line):
        if escaped:
            escaped = False
        elif char == "\\" and quoted:
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == "," and not quoted:
            comma = pos
            break
    if comma < 0:
        return {}
    attrs_blob = line[line.find(":") + 1:comma]
    attrs = {key: value.replace('\\"', '"').replace('\\\\', '\\')
             for key, value in ATTR_RE.findall(attrs_blob)}
    attrs["__name__"] = line[comma + 1:].strip()
    return attrs


def parse_m3u(text: str, source_name: str, source_weight: int, source_tags: List[str]) -> List[StreamEntry]:
    entries: List[StreamEntry] = []
    pending: Dict[str, str] = {}
    pending_group = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF:"):
            pending = parse_extinf(line)
        elif line.startswith("#EXTGRP:"):
            pending_group = line[8:].strip()
        elif line.startswith("#EXTVLCOPT:") and pending:
            opt = line[11:]
            key, _, value = opt.partition("=")
            if key in {"http-referrer", "http-user-agent"}:
                pending[key] = value
        elif line and not line.startswith("#") and pending:
            attrs = {k: v for k, v in pending.items() if k != "__name__"}
            entries.append(StreamEntry(name=pending["__name__"], url=line, source_name=source_name,
                                       source_weight=source_weight, source_tags=source_tags,
                                       group_title=attrs.get("group-title", pending_group), extinf_attrs=attrs))
            pending, pending_group = {}, ""
    return entries


def _render_entry(entry: StreamEntry, group_override: str) -> List[str]:
    attrs = dict(entry.extinf_attrs)
    attrs["group-title"] = group_override or entry.group_title
    attrs.setdefault("tvg-name", entry.name)
    def escape(value: str) -> str:
        return str(value).replace("\\", "\\\\").replace('"', '\\"')
    blob = " ".join(f'{k}="{escape(v)}"' for k, v in sorted(attrs.items()) if v is not None)
    lines = [f"#EXTINF:-1 {blob},{entry.name}"]
    for key in ("http-referrer", "http-user-agent"):
        if attrs.get(key):
            lines.append(f"#EXTVLCOPT:{key}={attrs[key]}")
    return lines + [entry.url]


def render_m3u(entries: Iterable[StreamEntry], title: str = "My IPTV List", group_override: str = "") -> str:
    lines = [f'#EXTM3U x-tvg-url="" x-playlist-name="{title}"']
    for entry in entries:
        lines.extend(_render_entry(entry, group_override))
    return "\n".join(lines) + "\n"


def render_m3u_country_grouped(entries: Iterable[StreamEntry], country_titles: Dict[str, str],
                               title: str = "My IPTV List") -> str:
    lines = [f'#EXTM3U x-tvg-url="" x-playlist-name="{title}"']
    for entry in entries:
        lines.extend(_render_entry(entry, country_titles.get(entry.country, entry.country.title())))
    return "\n".join(lines) + "\n"
