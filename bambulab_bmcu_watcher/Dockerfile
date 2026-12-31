# https://developers.home-assistant.io/docs/apps/configuration
# Home Assistant base-python 3.14-alpine3.23-2026.11.1 (amd64 + arm64), pinned
# by digest; the Validate workflow checks daily that it still resolves.
FROM ghcr.io/home-assistant/base-python@sha256:599028fc12918d81efefb8685e5c41356b3651272ab18646236c134649b97231

# S6_SERVICES_GRACETIME: time to switch the nozzle heater off when the app is stopped
# during a cold pull (the default of 3 s is too short).
ENV \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/usr/src \
    PYTHONUNBUFFERED=1 \
    S6_SERVICES_GRACETIME=10000

COPY requirements.txt /tmp/requirements.txt
RUN pip3 install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY rootfs /

LABEL \
    io.hass.type="app" \
    io.hass.arch="aarch64|amd64" \
    org.opencontainers.image.title="Home Assistant App: Bambu Lab BMCU Helper" \
    org.opencontainers.image.description="Watches a Bambu Lab printer with BMCU for the 050X_409D start error and can resend the job." \
    org.opencontainers.image.source="https://github.com/skornehl/ha-addons" \
    org.opencontainers.image.licenses="AGPL-3.0-or-later"
