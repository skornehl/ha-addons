# Multi-arch manifest (amd64 + arm64): buildx picks the matching image.
# Pinned by digest (upstream only publishes moving `latest`/`preview` tags):
# the bridge parses the bot's CLI output, so a silent bot update on rebuild
# could break it without any version change here. This digest is the
# multi-arch index of `latest` as of 2026-12-02 (release of 2026-12-01); bump
# it deliberately. Upstream deletes older images, so a digest can disappear:
# the CI workflow checks daily that this one still resolves for both arches.
FROM ghcr.io/second-hand-friends/kleinanzeigen-bot@sha256:36965fba070a100f86231fe0139a7212a0274b8a2f96b924df144a8098490ada

# Supervisor passes the add-on version from config.yaml as BUILD_VERSION.
ARG BUILD_VERSION
ENV BRIDGE_VERSION=${BUILD_VERSION}

# The base image is the official kleinanzeigen-bot image: Debian trixie with
# Chromium, KasmVNC, openbox and the compiled bot at /opt/kleinanzeigen-bot.
# The bridge only needs Python with aiohttp and PyYAML from Debian, and tini
# to reap Chromium's child processes (add-on runs with init: false).
USER root
RUN apt-get update \
 && apt-get install --no-install-recommends -y python3 python3-aiohttp python3-yaml tini \
 && rm -rf /var/lib/apt/lists/*

COPY app/ /opt/bridge/

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/bin/bash", "/opt/bridge/start.sh"]
