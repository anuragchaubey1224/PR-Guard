#!/usr/bin/env bash
# Render the social card to frontend/public/og.png.
#
# Headless Chrome rather than a headless-browser dependency: the card is one
# static HTML file that already uses the site's tokens and fonts, and adding a
# node_modules entry to screenshot it would cost more than it saves.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
chrome="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"

if [ ! -x "$chrome" ]; then
  echo "Chrome not found at: $chrome" >&2
  echo "Set CHROME to its path and run again." >&2
  exit 1
fi

if [ ! -d "$here/../node_modules/@fontsource-variable" ]; then
  echo "Fonts are missing -- run 'npm install' in frontend/ first." >&2
  exit 1
fi

out="$here/../public/og.png"
"$chrome" --headless --disable-gpu --hide-scrollbars \
  --allow-file-access-from-files \
  --window-size=1200,630 \
  --virtual-time-budget=6000 \
  --screenshot="$out" \
  "file://$here/card.html" >/dev/null 2>&1

echo "wrote $out"
