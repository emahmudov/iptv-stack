<p align="center">
  <img src="https://img.shields.io/badge/Python-3.9+-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/Zero_Dependencies-stdlib_only-success?style=for-the-badge" alt="Zero Dependencies">
  <img src="https://img.shields.io/badge/GitHub_Actions-Automated-2088FF?style=for-the-badge&logo=githubactions&logoColor=white" alt="GitHub Actions">
  <img src="https://img.shields.io/badge/GitHub_Pages-Live-222222?style=for-the-badge&logo=githubpages&logoColor=white" alt="GitHub Pages">
</p>

# IPTV Auto Stack

An automated pipeline that collects channels from multiple public IPTV sources, health-checks every stream, deduplicates entries, and generates clean M3U playlists with a web portal — deployed to GitHub Pages every three hours.

## How It Works

```text
Fetch API/M3U → classify → score → dedupe → probe media → publish verified playlists
```

### Pipeline Stages

| Stage | What it does |
|-------|-------------|
| **Fetch** | Reads enabled IPTV-org API, Free-TV M3U, and local curated sources in parallel |
| **Classify** | Assigns each channel a country (AZ, TR, RU, EN, other) and categories (sport, cinema, news, kids) using tvg-id suffixes, keywords, TLDs, and source tags |
| **Pre-Score** | Ranks channels by source weight, HTTPS preference, and metadata quality — before any health checks |
| **Smart Dedupe** | Groups channels by country and tvg-id or cleaned name, picks the best-scored URL as primary, and retains up to 4 alternate URLs as fallbacks |
| **Health Check** | Probes the deduplicated set and tries fallbacks whenever the primary is below level 3 |
| **Home & History** | Applies fresh results probed from Baku, records every channel in `state/history.json`, and keeps a recently verified channel published through short failures |
| **Tier & Output** | Publishes verified playlists, a candidate list, reports, and a web portal |

### Verification tiers and sources

| Output | Entries |
|--------|---------|
| `dist/all.m3u`, `dist/by-country/*`, `dist/by-category/*`, `dist/strict/*` | Level 3 media verified (runner or home check), pinned local entries, graced (`x-grace="1"`), or region-gated (`x-region-gated="1"`) |
| `dist/candidates.m3u` | Level 1–2 probes for debugging; not published in the main playlist |
| `private/all.m3u` | Private entries (a `private` source such as the gitignored `config/private.m3u`, or `x-private="1"`), excluded from `dist/` and GitHub Pages |

A level 3 probe follows redirects through a playlist and checks segment bytes for MPEG-TS, ID3, fMP4, or ADTS AAC. AES-128 segments also require a reachable key. A probe sends a stream's referrer and user agent as `Referer` and `User-Agent` only (no `Origin`, as TV players do); compressed answers are inflated to at most the sample size. The checker tries alternate URLs when a primary probe is below level 3, with that alternate's headers; a pinned entry is never switched — its curated URL stays and only the runner's result is recorded (`reports/pinned-status.json`).

Region gate: hosts in `healthcheck.region_gated_hosts` (default `["jmp2.uk"]`, Pluto) answer the runner's variant or segment request with 401/403 although the streams play from Azerbaijan. An entry on such a host that reached level 1–2 and then failed at the variant or segment stage with HTTP 401, 403 or 451 is published with `x-region-gated="1"` (not for pinned, private or blocklisted entries, nor when a fresh home result says the URL fails at home). `build-report.json` counts them in `stats.entries_region_gated`.

Enabled sources are the filtered IPTV-org API, the Free-TV playlist, the local pinned `config/az-curated.m3u`, and the optional `private-local` source. Legacy IPTV-org M3U feeds, the community AZ playlist, and kanal.top remain configured but disabled. Exact hosts in `config/blocklist.json` are excluded before checking. A stream URL that cannot be parsed skips only its own entry.

Private entries (for example a channel under a DMCA notice) never go into a tracked file: put them in `config/private.m3u` (gitignored; same M3U format). The `private-local` source reads it as `private` and `optional`: a missing file (as on the runner) is skipped silently, and an optional source is never required. Its entries reach `private/all.m3u` and `serve-home`'s `/home.m3u`, never `dist/`.

Source downloads retry transient connection errors, HTTP 429, and server errors up to three times. `build-report.json` records the highest attempt count for each source. The IPTV-org API and curated source are required. The build exits nonzero after writing reports when:

- a required source failed, or answered with no entries;
- a required source returned fewer than 50% of its entries in the previous build's `source_report` (`safety.min_required_source_ratio_vs_previous`);
- fewer than 300 verified entries, or fewer than 60% of the previous build's verified count;
- verified entries for one of `az`, `tr`, `ru`, `en` (`safety.guarded_countries`) fell below 50% of the previous build's `stats.verified_by_country` value for that country (`safety.min_country_ratio_vs_previous`); only countries that had at least 20 (`safety.country_guard_min_previous`) are compared.

Each comparison is skipped when the previous report is unavailable or lacks the field; `build-report.json` → `safety` records why (`previous_check`, `required_source_check`, `country_check`).

## Live URLs

After GitHub Pages deployment, these URLs are always up-to-date:

| Playlist | URL |
|----------|-----|
| All verified channels | `https://emahmudov.github.io/iptv-stack/all.m3u` |
| Verified compatibility URL | `https://emahmudov.github.io/iptv-stack/strict/all.m3u` |
| By country (grouped) | `https://emahmudov.github.io/iptv-stack/by-country/all.m3u` |
| Azerbaijan only | `https://emahmudov.github.io/iptv-stack/by-country/az.m3u` |
| Turkey only | `https://emahmudov.github.io/iptv-stack/by-country/tr.m3u` |
| Russia only | `https://emahmudov.github.io/iptv-stack/by-country/ru.m3u` |
| English only | `https://emahmudov.github.io/iptv-stack/by-country/en.m3u` |
| Sport | `https://emahmudov.github.io/iptv-stack/by-category/sport.m3u` |
| Cinema | `https://emahmudov.github.io/iptv-stack/by-category/cinema.m3u` |
| Web Portal | `https://emahmudov.github.io/iptv-stack/portal/index.html` |

> Add the `all.m3u` URL to any IPTV player (VLC, TiviMate, OTT Navigator, etc.) — it refreshes every three hours automatically.

## Project Structure

```
iptv-stack/
├── .github/
│   └── workflows/
│       └── build-and-deploy.yml   # GitHub Actions: build every 3h + deploy to Pages
├── config/
│   ├── sources.json               # IPTV source URLs, weights, and tags
│   ├── profile.json               # Timeouts, workers, grouping rules, tier config
│   ├── overrides.json             # Manual country/category fixes for specific channels
│   ├── az-curated.m3u             # Pinned AZ channels verified from Baku
│   ├── private.m3u                # Local only (gitignored): private entries, never published
│   └── resolvers.json             # Channels resolved at home by serve-home
├── src/iptv_stack/
│   ├── __main__.py                # CLI entry point (build / serve commands)
│   ├── models.py                  # StreamEntry and Source data models
│   ├── fetch.py                   # Parallel M3U source downloader
│   ├── m3u.py                     # M3U parser and renderer
│   ├── classify.py                # Country and category classification engine
│   ├── check.py                   # Tiered health checker with fallback support
│   ├── pipeline.py                # Main pipeline orchestrator
│   ├── history.py                 # Per-channel history and grace rule
│   ├── home.py                    # home-check probe + runner-side home override
│   ├── resolver.py                # serve-home: home.m3u, /play, /proxy
│   └── portal.py                  # HTML portal generator
├── scripts/
│   ├── build.sh                   # Build wrapper script
│   ├── serve.sh                   # Local HTTP server script
│   ├── home-check.sh              # Home probe + push to the home-results branch
│   └── com.iptvstack.homecheck.plist  # launchd template (every 3 h)
└── dist/                          # Generated output (gitignored)
    ├── all.m3u                    # Main verified playlist
    ├── channels.json              # Full channel data as JSON
    ├── build-report.json          # Build statistics and source report
    ├── strict/                    # Verified compatibility playlists
    │   ├── all.m3u
    │   ├── by-country/
    │   └── by-category/
    ├── by-country/
    │   ├── all.m3u                # All channels grouped by country name
    │   ├── az.m3u
    │   ├── tr.m3u
    │   ├── ru.m3u
    │   └── en.m3u
    ├── by-category/
    │   ├── sport.m3u
    │   ├── cinema.m3u
    │   ├── news.m3u
    │   └── kids.m3u
    ├── portal/
    │   └── index.html             # Web UI with search, filters, and tier info
    └── reports/
        ├── verification-report.json
        ├── failed-channels.json
        └── group-audit.json
    state/
        ├── history.json           # Channel history read by the next build
        └── home-targets.m3u       # AZ streams the runner could not open (home re-check)
```

## Quick Start

### Prerequisites

- Python 3.9+ (no pip packages required — stdlib only)

### Local Build

```bash
git clone https://github.com/emahmudov/iptv-stack.git
cd iptv-stack
./scripts/build.sh
```

### Local Server

```bash
./scripts/serve.sh 8080
```

Then open:
- Playlist: `http://127.0.0.1:8080/all.m3u`
- Portal: `http://127.0.0.1:8080/portal/index.html`

### GitHub Pages Deployment

The repository includes a GitHub Actions workflow that:

1. Runs `./scripts/build.sh` on every push to `main`
2. Runs automatically every three hours via cron schedule
3. Deploys the `dist/` output to GitHub Pages

**First-time setup:**
1. Go to your repo → **Settings** → **Pages**
2. Set Source to **GitHub Actions**
3. Go to **Actions** tab → **Build And Deploy IPTV** → **Run workflow**

After the first successful run, your playlists will be live at the URLs listed above.

## Configuration

### `config/sources.json`

Sources have `type` (`m3u` by default or `iptv-org-api`), `weight`, and `enabled`. M3U sources support local paths, `include_groups`, and `group_country_map`. The API source uses `select.countries`, `select.languages`, `select.categories`, `select.broadcast_areas`, and `select.keep_orphans`; a stream's feed (languages, broadcast area) is looked up by channel and feed id — feed ids such as `SD` repeat across channels — and a stream without a feed uses its channel's main feed. Set `pinned` for a stream verified elsewhere, `private` to keep its entries out of Pages, `required` to refuse a build without the source, and `optional` for a local file that may be missing.

### `config/profile.json`

Controls pipeline behavior:

```json
{
  "healthcheck": {
    "timeout_seconds": 12,
    "workers": 50,
    "retries": 2,
    "max_fallbacks": 3
  },
  "tiers": {
    "verified_min_level": 3,
    "candidate_min_level": 1
  },
  "channel_selection": {
    "prefer_https": true,
    "keep_per_channel": 1,
    "max_fallback_urls": 4
  }
}
```

### `config/overrides.json`

Manual fixes for channels that are misclassified by the automatic engine:

```json
{
  "by_name": {
    "CBC Sport": { "country": "az", "categories": ["sport"] },
    "ITV Deportes": { "country": "other", "categories": ["sport"] }
  },
  "by_url": {}
}
```

## Reports

After each build, detailed reports are generated in `dist/reports/`:

| Report | Description |
|--------|-------------|
| `verification-report.json` | Total channels per tier, failure reason breakdown |
| `failed-channels.json` | Every failed channel with error details |
| `group-audit.json` | Country/category distribution, full AZ channel list |
| `../state/history.json` | Channel history used for grace by the next build |
| `../state/home-targets.m3u` | AZ streams the runner could not open, for the home check |

## Channel History (grace)

Each build reads the previous `state/history.json` from Pages (`history.previous_url`), records this run for every channel (keyed by the dedupe key: country + tvg-id or cleaned name) and publishes the new file in `dist/state/history.json`. A missing or invalid file starts an empty history; `build-report.json` → `history.previous_status` says which.

```json
"history": {"enabled": true, "previous_url": "https://emahmudov.github.io/iptv-stack/state/history.json",
            "keep_runs": 8, "grace_hours": 24, "max_consecutive_fails": 3}
```

- Verified now (level 3, runner or home, or pinned) → published.
- Not verified now, but verified within `grace_hours` and fewer than `max_consecutive_fails` failed runs in a row (this one included) → published with its last verified URL and headers, marked `x-grace="1"`.
- Otherwise dropped (level 1–2 go to `candidates.m3u`).

Per channel the file keeps the last `keep_runs` results (time, level, URL, error), `consecutive_fails` and the last verified URL; channels missing from the sources for 7 days are pruned, and one malformed channel row is skipped without discarding the rest. A stored URL whose host is now in `config/blocklist.json`, or that belongs to a private entry, is never graced and is removed from the file (`history.dropped_blocked_or_private`). `build-report.json` reports `entries_graced` and `entries_dropped_after_fails`, and the fail-safe ratio guard counts graced entries as verified.

## Home Verification from Azerbaijan

The runner probes from the US/EU: AZ-only streams fail there, and some US-only streams pass there but do not open in Baku. `home-check` probes from the viewer's network with the same checker:

```bash
PYTHONPATH=src python3 -m iptv_stack home-check --root . \
  --input https://emahmudov.github.io/iptv-stack/channels.json \
  --candidates https://emahmudov.github.io/iptv-stack/candidates.m3u \
  --out home-verified.json --workers 8
```

It probes published channels, every `--candidates` list (repeatable) and `config/az-curated.m3u` (`--curated ''` skips it). Private entries are never probed or written. Output: `{generated_at_utc, results: {url: {level, error, checked_at_utc}}}`.

`scripts/home-check.sh` runs it against the deployed files (including `state/home-targets.m3u`, the AZ streams the runner could not open) and force-pushes `home-verified.json` to the orphan branch `home-results` with this machine's git credentials (HTTPS). `HOME_CHECK_PUSH=0` keeps the result in `.home-check/` without pushing. Run it on the home network: it probes every published stream.

Every 3 hours with launchd (`scripts/com.iptvstack.homecheck.plist`):

```bash
sed -e "s#__REPO_DIR__#$PWD#g" -e "s#__HOME__#$HOME#g" scripts/com.iptvstack.homecheck.plist \
  > ~/Library/LaunchAgents/com.iptvstack.homecheck.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.iptvstack.homecheck.plist
# uninstall
launchctl bootout gui/$(id -u)/com.iptvstack.homecheck && rm ~/Library/LaunchAgents/com.iptvstack.homecheck.plist
```

Log: `~/Library/Logs/iptv-homecheck.log`. macOS may block a LaunchAgent from reading `~/Desktop` or `~/Documents`; keep the clone elsewhere (for example `~/iptv-stack`) or grant `/bin/bash` Full Disk Access.

Runner side (off by default):

```json
"home_verification": {"enabled": false, "max_age_hours": 12, "recheck_dead_countries": ["az"],
                      "url": "https://raw.githubusercontent.com/emahmudov/iptv-stack/home-results/home-verified.json"}
```

With a fresh file (newer than `max_age_hours`): home level 3 → verified even when the runner failed (the entry URL, its original primary or a fallback; marked `x-home="1"`); home below 3 while the runner said level 3 → moved to candidates, and history grace does not bring that URL back. A stale or missing file changes nothing. `build-report.json` → `home_verification` reports the status and `promoted` / `demoted` / `switched` counts.

## Home Resolver (`serve-home`)

Some AZ channels cannot live in a static playlist: their official web player issues a token bound to the viewer's IP and User-Agent. `serve-home` runs on a Mac at home and resolves them on demand:

```bash
PYTHONPATH=src python3 -m iptv_stack serve-home --root . --port 8089 --bind 127.0.0.1
```

| Endpoint | Answer |
|----------|--------|
| `GET /home.m3u` | Resolver channels, `config/private.m3u`, `private/all.m3u` (an entry already listed is not repeated), then the verified public playlist (`dist/all.m3u`, else the Pages copy) |
| `GET /play/<id>` | The channel from `config/resolvers.json`: proxied HLS, or a 302 |
| `GET /proxy/<id>?u=<url>` | One playlist or segment of a proxied channel, only from that channel's `allow_hosts` |

`config/resolvers.json` types:

- `yodaplayer` — `page_url` is the official player (`data-token`, `exp` ≈ 30 min). The stream URL follows the player's own rule: `bundle.js` `{stream:"…/index.m3u8"}` + `?token=`, or `channelSource` from `channel_config_url` (live.ntv.az) + `?token=`. Every upstream request uses the same User-Agent, every URI in returned playlists is rewritten to `/proxy/<id>?u=…`, the token is refreshed a minute before `exp`, and a 401/403 forces one refresh. Seeded: Naxçıvan TV, Kanal 35, Qafqaz TV (verified end to end from Baku on 2026-12-09).
- `youtube` — `{"url": "https://www.youtube.com/@handle/live"}`, resolved with `yt-dlp -g --no-warnings --match-filter is_live` (PATH or Homebrew), cached up to 1 h, 302 to the HLS manifest; 503 with the reason when the channel is not live.
- `static` — `{"url", "referrer"?, "user_agent"?}`; proxied when a header is needed, else 302.

Safety: `/proxy` refuses any host outside the channel's allowlist (checked again after the token is put in and on every redirect) and URLs with userinfo or control characters; the token page and `bundle.js` must come from the player's own hosts; upstream TLS certificates are verified (`--insecure-tls` turns that off for networks with TLS inspection); decoded bodies are capped (playlists 2 MB, media 64 MB) and every upstream call has a timeout; at most 32 requests run at once. A request whose `Host` is a DNS name other than `localhost` or this Mac's name gets 421, which blocks DNS rebinding from web pages; add a name the TV uses with `--allow-host NAME`. Logs and error texts show paths only, never the proxied URL or token.

**TV setup:** run with `--bind 0.0.0.0`, allow incoming connections for Python in the macOS firewall, then add `http://<mac-ip>:8089/home.m3u` to the TV player (TiviMate, OTT Navigator, VLC). Channel URLs in `home.m3u` follow the `Host` the TV used. `0.0.0.0` exposes the private entries and the proxy to everyone on that network; the tokens are bound to the Mac's public IP, so the TV must use the same internet connection.

## Deploy and Preview Builds

`.github/workflows/build-and-deploy.yml` runs the unit tests before the build; a failing test stops the job, so `main` never deploys untested code.

`.github/workflows/preview.yml` runs on every push to a branch other than `main`: unit tests, then the real build (no Pages deploy), then `dist/` is force-pushed to the `preview-dist` branch whatever the build exit code. Compare `preview-dist` with the live Pages files before merging; the job summary shows `stats` and `safety` from `build-report.json`.

## Automation (Cron)

For local automatic builds every three hours:

```bash
crontab -e
```

Add:

```cron
23 */3 * * * cd /path/to/iptv-stack && ./scripts/build.sh >> dist/cron.log 2>&1
```

## Tech Stack

- **Language:** Python 3.9+ (zero external dependencies)
- **CI/CD:** GitHub Actions
- **Hosting:** GitHub Pages
- **Health Check:** Tiered HTTP probing with retry and fallback
- **Concurrency:** `ThreadPoolExecutor` for parallel fetch and health checks

## Important Notes

- This tool is intended for use with streams you have the right to access.
- Health checks use standard HTTP requests — no stream decoding is performed.
- Build time depends on the number of sources and network conditions; tune `workers` and `timeout_seconds` in `profile.json` if needed.
- The `dist/` and `private/` directories are gitignored — it is generated fresh by each build and deployed via GitHub Actions.

## License

This project is for personal use. Use responsibly and only with content you are authorized to access.
