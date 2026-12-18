# The connector as one image: GitHub Actions builds it from main and publishes it to GHCR; a mail server runs it
# with Podman (deploy/install.sh). The sandbox builds the same file.
# Base images pinned by digest (the tag alone can be moved); Dependabot proposes updates.
FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY --from=build /app/.venv /app/.venv
# Files the server takes from the image at installation: Dovecot's master user, nginx's directives for the site and
# the first access.toml.
COPY deploy/dovecot/60-imap-mail-mcp.conf /app/deploy/dovecot/
COPY deploy/nginx/vhost_nginx.conf deploy/nginx/imap-mail-mcp.conf /app/deploy/nginx/
COPY deploy/access.toml /app/deploy/
# Owned by nobody, so named volumes mounted there start writable; on a server they may be mounted from the host.
# The image runs with a read-only root file system: state and logs (MAILMCP_LOG_DIR) live on these volumes.
RUN mkdir -p /var/lib/imap-mail-mcp /var/log/imap-mail-mcp \
 && chown 65534:65534 /var/lib/imap-mail-mcp /var/log/imap-mail-mcp
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOST=127.0.0.1 PORT=8765
USER 65534:65534
EXPOSE 8765
CMD ["imap-mail-mcp", "serve"]
