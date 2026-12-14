#!/bin/sh
# Assemble the static site for Vercel (or any static host) into ./public.
set -eu
rm -rf public
mkdir -p public/examples public/benchmarks
cp -R site/. public/
cp -R examples/. public/examples/
cp trialfleet_sdk.py public/examples/
cp -R docs/benchmarks/. public/benchmarks/
find public -name __pycache__ -type d -prune -exec rm -rf {} +
find public \( -name '*.pyc' -o -name worker.local.json -o -name '*.token' \) -delete
# Link previews (LinkedIn, X, Slack) need an absolute image URL.
# SITE_URL wins; on Vercel the production domain is filled in automatically.
SITE_URL="${SITE_URL:-${VERCEL_PROJECT_PRODUCTION_URL:-}}"
if [ -n "$SITE_URL" ]; then
  case "$SITE_URL" in http*) ;; *) SITE_URL="https://$SITE_URL" ;; esac
  SITE_URL="${SITE_URL%/}"
  sed -i.bak \
    -e "s|content=\"og-image.jpg\"|content=\"$SITE_URL/og-image.jpg\"|g" \
    -e "s|<meta property=\"og:type\" content=\"website\">|<meta property=\"og:type\" content=\"website\">\n  <meta property=\"og:url\" content=\"$SITE_URL/\">|" \
    public/index.html
  rm -f public/index.html.bak
fi
echo "Site ready in public/ ${SITE_URL:+for $SITE_URL}"
