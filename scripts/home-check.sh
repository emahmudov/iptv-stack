#!/usr/bin/env bash
# Probe the deployed playlist from this network (the viewer's, in Azerbaijan) and publish
# home-verified.json to the orphan branch `home-results`. The runner reads it when
# profile.json -> home_verification.enabled is true.
#
#   ./scripts/home-check.sh                       # probe + force-push (local git credentials)
#   HOME_CHECK_PUSH=0 ./scripts/home-check.sh     # probe only; result in .home-check/
#   HOME_CHECK_CURATED= ./scripts/home-check.sh   # skip config/az-curated.m3u
#
# Run it on the home network: it probes every published stream (thousands of public hosts).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PAGES_URL="${IPTV_PAGES_URL:-https://emahmudov.github.io/iptv-stack}"
REPO_URL="${IPTV_REPO_URL:-https://github.com/emahmudov/iptv-stack.git}"
WORKERS="${HOME_CHECK_WORKERS:-8}"
PYTHON="${PYTHON:-python3}"
CURATED="${HOME_CHECK_CURATED-config/az-curated.m3u}"
OUT_DIR="$ROOT_DIR/.home-check"

mkdir -p "$OUT_DIR"
cd "$ROOT_DIR"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] home-check against $PAGES_URL"
PYTHONPATH=src "$PYTHON" -m iptv_stack home-check --root "$ROOT_DIR" \
  --input "$PAGES_URL/channels.json" \
  --candidates "$PAGES_URL/candidates.m3u" \
  --candidates "$PAGES_URL/state/home-targets.m3u" \
  --curated "$CURATED" \
  --out "$OUT_DIR/home-verified.json" --workers "$WORKERS"

if [ "${HOME_CHECK_PUSH:-1}" = "0" ]; then
  echo "HOME_CHECK_PUSH=0: result kept in $OUT_DIR/home-verified.json"
  exit 0
fi

PUBLISH_DIR="$(mktemp -d)"
trap 'rm -rf "$PUBLISH_DIR"' EXIT
cp "$OUT_DIR/home-verified.json" "$PUBLISH_DIR/"
cd "$PUBLISH_DIR"
git init -q -b home-results
git add home-verified.json
NAME="$(git config --global user.name || true)"
EMAIL="$(git config --global user.email || true)"
git -c user.name="${NAME:-iptv-home-check}" -c user.email="${EMAIL:-iptv-home-check@localhost}" \
  commit -q -m "home-verified $(date -u +%Y-%m-%dT%H:%MZ)"
git push -q -f "$REPO_URL" home-results:home-results
echo "Pushed home-verified.json to branch home-results of $REPO_URL"
