#!/bin/bash
# A local CA and a certificate for localhost / mcp.example.test (test values, kept in sandbox/.state).
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p .state/certs && cd .state/certs
[ -f ca.pem ] && [ -f server.pem ] && exit 0
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=IMAP Mail MCP sandbox CA" -keyout ca.key -out ca.pem 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=mcp.example.test" -keyout server.key -out server.csr 2>/dev/null
printf 'subjectAltName=DNS:localhost,DNS:mcp.example.test,IP:127.0.0.1\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n' > ext.cnf
openssl x509 -req -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 3650 -extfile ext.cnf -out server.pem 2>/dev/null
chmod 644 server.key
