#!/bin/bash
# The connector as a self-contained program for x86_64 Linux, without Docker: Python from python-build-standalone
# (pinned by release and SHA-256) with the connector's wheel and its locked dependencies (uv.lock, hashes checked).
#   plesk/build/runtime.sh [out-dir]      -> out-dir/runtime.tar.gz (default: dist/plesk)
# Wheels are manylinux_2_28 (glibc 2.28: AlmaLinux 8, Ubuntu 20.04, Debian 11 and newer), so the result runs on every
# Linux that Plesk supports. Builds on any host with uv and curl, also on a Mac: nothing here runs the x86_64 Python.
set -euo pipefail

PBS_RELEASE=20261210
PBS_PYTHON=3.12.16
PBS_SHA256=05c0406598a6c779949accd76e08e45a324791d461a3770c6966c07030b5718d
PLATFORM=x86_64-manylinux_2_28

root=$(cd "$(dirname "$0")/../.." && pwd)
out=${1:-$root/dist/plesk}
mkdir -p "$out"
out=$(cd "$out" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

sha256() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }

archive="cpython-$PBS_PYTHON+$PBS_RELEASE-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
cache="${XDG_CACHE_HOME:-$HOME/.cache}/imap-mail-mcp"
mkdir -p "$cache"
if [ ! -f "$cache/$archive" ] || [ "$(sha256 "$cache/$archive")" != "$PBS_SHA256" ]; then
  curl -fsSL --retry 3 -o "$work/python.tar.gz" \
    "https://github.com/astral-sh/python-build-standalone/releases/download/$PBS_RELEASE/${archive//+/%2B}"
  [ "$(sha256 "$work/python.tar.gz")" = "$PBS_SHA256" ] || { echo "ERROR: $archive has the wrong SHA-256" >&2; exit 1; }
  mv "$work/python.tar.gz" "$cache/$archive"
fi

stage="$work/imap-mail-mcp"
mkdir -p "$stage"
tar -xzf "$cache/$archive" -C "$stage"
site="$stage/python/lib/python3.12/site-packages"
version=$(cd "$root" && uv version --short)

(cd "$root" && uv build --wheel --quiet --out-dir "$work/wheel")
(cd "$root" && uv export --frozen --no-dev --no-emit-project --format requirements-txt --quiet) > "$work/requirements.txt"
uv pip install --quiet --python-platform "$PLATFORM" --python-version 3.12 --target "$site" \
  --require-hashes --no-deps -r "$work/requirements.txt"
uv pip install --quiet --python-platform "$PLATFORM" --python-version 3.12 --target "$site" --no-deps \
  "$work/wheel/"imap_mail_mcp-*.whl

# Parts of the standard library the connector never loads.
rm -rf "$stage/python/lib/python3.12/"{test,idlelib,tkinter,turtledemo,ensurepip,lib2to3} \
  "$stage/python/lib/"{tcl*,tk*,itcl*,thread*} "$stage/python/share" "${site:?}/bin"
find "$stage" -name __pycache__ -type d -prune -exec rm -rf {} +

mkdir -p "$stage/bin"
cat > "$stage/bin/imap-mail-mcp" <<'LAUNCHER'
#!/bin/sh
# IMAP Mail MCP: the connector and its admin commands, on its own Python.
here=$(dirname "$(readlink -f "$0")")
exec "$here/../python/bin/python3" -I -m imap_mail_mcp "$@"
LAUNCHER
chmod 0755 "$stage/bin/imap-mail-mcp"
printf '%s\n' "$version" > "$stage/VERSION"

if tar --version | grep -q GNU; then
  tar -C "$work" -czf "$out/runtime.tar.gz" --owner=0 --group=0 imap-mail-mcp
else
  # bsdtar (macOS): no extended attributes, which GNU tar on the server would warn about.
  COPYFILE_DISABLE=1 tar -C "$work" -czf "$out/runtime.tar.gz" --uid 0 --gid 0 --no-xattrs --no-mac-metadata imap-mail-mcp
fi
echo "$out/runtime.tar.gz: IMAP Mail MCP $version, Python $PBS_PYTHON ($PLATFORM), $(du -h "$out/runtime.tar.gz" | cut -f1)"
