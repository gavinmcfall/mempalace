# syntax=docker/dockerfile:1.7
# MemPalace LAN bridge: mempalace's NATIVE HTTP MCP transport (one process) behind
# caddy (Host-rewriting reverse proxy). Replaces the old supergateway stdio->http
# bridge, whose STATEFUL transport spawned one serve.py child per MCP session and
# never reaped orphans — ~90 leaked processes (~5.8Gi) OOMKilled the pod daily.
# serve.py now runs `mempalace.mcp_server --transport http` on loopback; caddy on
# :8080 rewrites Host to the loopback literal so the DNS-rebinding Host-pin accepts
# proxied requests (keeps clients unchanged — no bearer token needed).
FROM python:3.12-slim-bookworm

# Pin: MemPalace v3.7.1 (2026-08-14) plus three commits, on this fork's branch
# bridge/mempalace-v3.7.1-patched. v3.7.1 brought #2038 (facet_counts on the
# pgvector backend, so stock tool_status tallies wing/room with a SQL GROUP BY).
# The first extra commit makes background mining usable on a 1.46M-drawer
# palace: keyset metadata scans without the document column, prefetch scoped to
# the files being mined, get(ids=) pushed into SQL, and the transcript mtime
# taken before it is read. The second makes mempalace_list_drawers index the
# palace from four metadata keys and read text only for the page it returns;
# it used to read every drawer's text, taking minutes and holding the HTTP
# server's tool lock so status and search timed out behind it. The third puts a
# search's since/before window into the pgvector vector query, so the top-K are
# the nearest drawers inside the window, not the nearest overall filtered
# afterwards. Upstream v3.12 has most of the first already, but not the keyset
# scan, the second or the third; drop the patch when the pin moves to an
# upstream release that has all of it.
ARG MEMPALACE_REPO=gavinmcfall/mempalace
ARG MEMPALACE_REF=bffa567eaf9d71cdc78ce2e5d04432a2ea0d9f00
ARG CADDY_VERSION=2.8.4

RUN pip install --no-cache-dir \
      "mempalace[pgvector] @ https://github.com/${MEMPALACE_REPO}/archive/${MEMPALACE_REF}.tar.gz"

# caddy — Host-rewriting reverse proxy in front of the loopback-bound native MCP
# HTTP server. One well-behaved proxy process (no per-session spawning), so it
# does not reintroduce the supergateway leak. curl is only needed to fetch it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && curl -fsSL "https://github.com/caddyserver/caddy/releases/download/v${CADDY_VERSION}/caddy_${CADDY_VERSION}_linux_amd64.tar.gz" \
       | tar -xz -C /usr/local/bin caddy \
    && chmod +x /usr/local/bin/caddy \
    && /usr/local/bin/caddy version \
    && apt-get purge -y curl && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

COPY bridge/serve.py /app/serve.py
COPY bridge/Caddyfile /app/Caddyfile
COPY bridge/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh \
    && caddy validate --config /app/Caddyfile --adapter caddyfile

ENV MEMPALACE_BACKEND=pgvector \
    MEMPALACE_PALACE_PATH=/data/palace \
    MEMPALACE_EMBEDDING_MODEL=minilm \
    HOME=/data \
    PYTHONUNBUFFERED=1

# Rootless per home-operations standard; k8s sets fsGroup so /data (PVC) is writable.
USER 65534:65534

EXPOSE 8080
ENTRYPOINT ["/app/entrypoint.sh"]
