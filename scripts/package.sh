#!/usr/bin/env bash
# Packs a release: dist/smb2s3-<version>.tar.gz and its .sha256.
#
#   scripts/package.sh 2026-12-12
#
# Inside, under smb2s3-<version>/:
#   version, changelog.md   installed to /etc/smb2s3/
#   app.py, static/         installed to /opt/smb2s3/
#   smb2s3-update           installed to /usr/local/bin/
set -euo pipefail

version="${1:?usage: scripts/package.sh <version>}"
version="${version#v}"
[[ "$version" =~ ^[0-9A-Za-z][0-9A-Za-z._-]*$ ]] || { echo "not a version: $version" >&2; exit 1; }

root="$(cd "$(dirname "$0")/.." && pwd)"
[[ "$(cat "$root/web/version")" == "$version" ]] \
    || { echo "web/version is '$(cat "$root/web/version")', not '$version'" >&2; exit 1; }

name="smb2s3-$version"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
dir="$work/$name"
mkdir -p "$dir/static"

cp "$root/web/app.py" "$root/web/version" "$root/web/changelog.md" "$dir/"
cp "$root/web/static/index.html" "$root/web/static/app.js" "$root/web/static/style.css" \
   "$root/web/static/favicon.svg" "$dir/static/"
cp "$root/scripts/smb2s3-update" "$dir/smb2s3-update"

mkdir -p "$root/dist"
out="$root/dist/$name.tar.gz"
# Same input, same bytes: fixed owner, order and times.
tar --sort=name --owner=0 --group=0 --numeric-owner \
    --mtime="@${SOURCE_DATE_EPOCH:-$(git -C "$root" log -1 --format=%ct 2>/dev/null || echo 0)}" \
    -C "$work" -cf - "$name" | gzip -n -9 > "$out"
(cd "$root/dist" && sha256sum "$name.tar.gz" > "$name.tar.gz.sha256")
echo "$out"
cat "$out.sha256"
