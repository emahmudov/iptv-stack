from __future__ import annotations

from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
import argparse
import json
import os

from .pipeline import BuildRefused, build_dataset, load_json
from .portal import build_portal


def build_command(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    output_dir = (root / args.output).resolve()
    summary = build_dataset(
        sources_path=(root / args.sources).resolve(),
        profile_path=(root / args.profile).resolve(),
        overrides_path=(root / args.overrides).resolve(),
        output_dir=output_dir,
    )

    channels_json = output_dir / "channels.json"
    portal_html = output_dir / "portal" / "index.html"
    build_portal(channels_json_path=channels_json, output_html_path=portal_html, title=args.title)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"Portal: {portal_html}")


def serve_command(args: argparse.Namespace) -> None:
    root = Path(args.root).resolve()
    output_dir = (root / args.output).resolve()
    os.chdir(output_dir)
    server = ThreadingHTTPServer(("0.0.0.0", args.port), SimpleHTTPRequestHandler)
    print(f"Serving {output_dir} at http://127.0.0.1:{args.port}")
    server.serve_forever()


def home_check_command(args: argparse.Namespace) -> None:
    from .home import run_home_check

    root = Path(args.root).resolve()
    profile_path = (root / args.profile).resolve()
    check_conf = load_json(profile_path).get("healthcheck", {}) if profile_path.exists() else {}
    document = run_home_check(
        root=root,
        input_location=args.input,
        candidate_locations=args.candidates or [],
        curated=args.curated,
        out_path=(root / args.out).resolve(),
        workers=args.workers,
        timeout=int(args.timeout or check_conf.get("timeout_seconds", 12)),
        retries=int(check_conf.get("retries", 2)),
        retry_sleep=float(check_conf.get("retry_sleep_seconds", 0.5)),
    )
    print(json.dumps({key: document[key] for key in ("generated_at_utc", "checked", "verified")}))
    print(f"Wrote {(root / args.out).resolve()}")


def serve_home_command(args: argparse.Namespace) -> None:
    from .resolver import make_server

    root = Path(args.root).resolve()
    server = make_server(root, bind=args.bind, port=args.port, resolvers_path=(root / args.resolvers).resolve(),
                         public_url=args.public_url, ytdlp=args.yt_dlp, host_names=args.allow_host,
                         insecure_tls=args.insecure_tls)
    host = "127.0.0.1" if args.bind in {"0.0.0.0", "::"} else args.bind
    print(f"Home playlist: http://{host}:{server.app.port}/home.m3u "
          f"({len(server.app.channels)} resolver channels, yt-dlp: {server.app.ytdlp or 'not found'})")
    if args.bind not in {"127.0.0.1", "::1", "localhost"}:
        print("WARNING: listening beyond loopback; anyone on this network can use the playlist and the proxy.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Auto IPTV playlist builder")
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build", help="Fetch, classify and generate playlists + portal")
    build.add_argument("--root", default=".", help="Project root")
    build.add_argument("--sources", default="config/sources.json", help="Path to sources json")
    build.add_argument("--profile", default="config/profile.json", help="Path to profile json")
    build.add_argument("--overrides", default="config/overrides.json", help="Path to overrides json")
    build.add_argument("--output", default="dist", help="Output directory")
    build.add_argument("--title", default="My IPTV Portal", help="Portal title")
    build.set_defaults(func=build_command)

    serve = sub.add_parser("serve", help="Serve dist folder as static site")
    serve.add_argument("--root", default=".", help="Project root")
    serve.add_argument("--output", default="dist", help="Output directory")
    serve.add_argument("--port", type=int, default=8080, help="HTTP port")
    serve.set_defaults(func=serve_command)

    home = sub.add_parser("home-check", help="Probe published/candidate/curated streams from this network")
    home.add_argument("--root", default=".", help="Project root")
    home.add_argument("--input", required=True, help="channels.json URL or path")
    home.add_argument("--candidates", action="append", default=[],
                      help="Extra M3U URL or path to probe (repeatable)")
    home.add_argument("--curated", default="config/az-curated.m3u",
                      help="Curated M3U path ('' to skip); private entries are never probed")
    home.add_argument("--profile", default="config/profile.json", help="Profile for timeout/retries")
    home.add_argument("--out", default="home-verified.json", help="Output JSON (relative to --root)")
    home.add_argument("--workers", type=int, default=8, help="Parallel probes")
    home.add_argument("--timeout", type=int, default=0, help="Probe timeout seconds (default: profile)")
    home.set_defaults(func=home_check_command)

    serve_home = sub.add_parser("serve-home", help="Serve home.m3u and resolve config/resolvers.json channels")
    serve_home.add_argument("--root", default=".", help="Project root")
    serve_home.add_argument("--port", type=int, default=8089, help="HTTP port")
    serve_home.add_argument("--bind", default="127.0.0.1",
                            help="Listen address; 0.0.0.0 exposes the playlist and proxy to the LAN")
    serve_home.add_argument("--resolvers", default="config/resolvers.json", help="Resolver channels JSON")
    serve_home.add_argument("--public-url", default="https://emahmudov.github.io/iptv-stack/all.m3u",
                            help="Public playlist used when dist/all.m3u is missing")
    serve_home.add_argument("--yt-dlp", default=None, help="yt-dlp binary (default: PATH or Homebrew)")
    serve_home.add_argument("--allow-host", action="append", default=[],
                            help="Extra Host name the TV may use (IP addresses and this Mac's name always work)")
    serve_home.add_argument("--insecure-tls", action="store_true",
                            help="Do not verify upstream TLS certificates (networks with TLS inspection)")
    serve_home.set_defaults(func=serve_home_command)

    return parser.parse_args()


def main() -> None:
    args = parse_args()
    try:
        args.func(args)
    except BuildRefused:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
