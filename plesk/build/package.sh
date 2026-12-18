#!/bin/bash
# The Plesk extension as one ZIP, installed with `plesk bin extension -i <zip>` (or --install-url):
#   plesk/build/package.sh [release]   -> dist/plesk/imap-mail-mcp-<version>-<release>.zip
# It carries the connector's program (plesk/build/runtime.sh; built here if dist/plesk/runtime.tar.gz is missing) and
# the AI clients' outbound addresses for nginx: Anthropic's (as in deploy/nginx/vhost_nginx.conf) and OpenAI's
# current list for ChatGPT connectors, read at build time.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
out=$root/dist/plesk
release=${1:-1}
[[ $release =~ ^[0-9]+$ ]] || { echo "ERROR: the release is a number, e.g. 1" >&2; exit 1; }
version=$(cd "$root" && uv version --short)
mkdir -p "$out"
[ -f "$out/runtime.tar.gz" ] || "$root/plesk/build/runtime.sh" "$out"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
stage="$work/imap-mail-mcp"
mkdir -p "$stage"
cp -R "$root/plesk/htdocs" "$root/plesk/plib" "$root/plesk/sbin" "$root/plesk/_meta" "$stage/"
cp "$root/plesk/DESCRIPTION.md" "$root/plesk/CHANGES.md" "$stage/"
sed -e "s/@VERSION@/$version/" -e "s/@RELEASE@/$release/" "$root/plesk/meta.xml" > "$stage/meta.xml"
mkdir -p "$stage/plib/resources"
cp "$out/runtime.tar.gz" "$stage/plib/resources/runtime.tar.gz"

openai=$(curl -fsS -m 30 --retry 3 -A "imap-mail-mcp-build" https://openai.com/chatgpt-connectors.json)
{
  echo "# The AI clients' outbound addresses, included by the connector's nginx directives (built $(date -u +%Y-%m-%d))."
  echo "# Anthropic (Claude): https://platform.claude.com/docs/en/api/ip-addresses"
  echo "allow 160.79.104.0/21;"
  echo "allow 153.61.208.0/20;"
  echo "# OpenAI (ChatGPT connectors): https://openai.com/chatgpt-connectors.json"
  printf '%s' "$openai" | python3 -I -c '
import ipaddress, json, sys
data = json.load(sys.stdin)
prefixes = sorted({str(ipaddress.ip_network(p.get("ipv4Prefix") or p.get("ipv6Prefix"))) for p in data["prefixes"]})
if len(prefixes) < 10:
    sys.exit("too few OpenAI prefixes")
for prefix in prefixes:
    print(f"allow {prefix};")
'
} > "$stage/plib/resources/ai-clients.conf"

find "$stage" -name '.DS_Store' -delete
chmod 0755 "$stage/sbin/connector"
zip_file="$out/imap-mail-mcp-$version-$release.zip"
rm -f "$zip_file"
(cd "$stage" && COPYFILE_DISABLE=1 zip -qrX "$zip_file" .)
echo "$zip_file ($(du -h "$zip_file" | cut -f1))"
