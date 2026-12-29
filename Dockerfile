FROM python:3.13-alpine

LABEL org.opencontainers.image.source="https://github.com/dineshvg/agent-board" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app

# Take current Alpine fixes, then remove pip: the server is standard library only,
# and pip's bundled copies of other packages are what image scanners report.
RUN apk upgrade --no-cache \
    && python3 -m pip uninstall --yes --root-user-action=ignore pip \
    && rm -rf /usr/local/lib/python3.*/ensurepip

# Create unprivileged user and persistent data dir
RUN addgroup -g 10001 board \
    && adduser -D -u 10001 -G board board \
    && mkdir -p /data \
    && chown -R board:board /data /app

COPY --chown=board:board store.py history.py mcp_core.py mcp_server.py web_server.py board.py remote.py LICENSE ./
RUN chmod 755 board.py mcp_server.py web_server.py

ENV AGENT_BOARD_DIR=/data \
    AGENT_BOARD_HOST=0.0.0.0 \
    AGENT_BOARD_PORT=8787 \
    PYTHONUNBUFFERED=1 \
    AGENT_BOARD_ALLOW_NO_TOKEN=1

USER board
EXPOSE 8787

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/api/health', timeout=2)" || exit 1

CMD ["python3", "web_server.py"]
