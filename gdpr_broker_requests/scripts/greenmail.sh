#!/usr/bin/env bash
# Test mail server for tests/integration: GreenMail in Docker, ports on 127.0.0.1 only.
#
#   scripts/greenmail.sh start DIR            start GreenMail with a test certificate in DIR
#   scripts/greenmail.sh image-e2e DIR IMAGE  run the app image in send mode against it
#   scripts/greenmail.sh stop
#
# Then: GDPR_IT_MAIL_HOST=localhost SSL_CERT_FILE=DIR/cert.pem pytest tests/integration
# Mail ports (fixed, as in the tests): SMTP 3025, SMTPS 3465, IMAP 3143, IMAPS 3993.
# GREENMAIL_API_PORT (default 8080) moves GreenMail's REST API; the tests read it too.
# Users (login by e-mail, password "secret"): max@example.org, datenschutz@acme.test.
# Only containers this script started (label below) are ever removed.
set -euo pipefail

IMAGE="${GREENMAIL_IMAGE:-greenmail/standalone:2.1.17}"
NAME="${GREENMAIL_NAME:-gdpr-greenmail}"
APP="${NAME}-app"
LABEL="gdpr-requests-test"
API_PORT="${GREENMAIL_API_PORT:-8080}"
API="http://127.0.0.1:${API_PORT}/api"
BROKER="datenschutz@acme.test"
TICK_SECONDS=60 # the app's loop, see broker_requests.__main__

remove() {
  local name
  for name in "$@"; do
    docker container inspect "$name" >/dev/null 2>&1 || continue
    if [ "$(docker container inspect -f "{{index .Config.Labels \"$LABEL\"}}" "$name")" != 1 ]; then
      echo "container $name was not started by this script; not removing it" >&2
      return 1
    fi
    docker rm -f "$name" >/dev/null
  done
}

start() {
  local dir="$1"
  mkdir -p "$dir"
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=localhost" \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" \
    -keyout "$dir/key.pem" -out "$dir/cert.pem" 2>"$dir/openssl.log" ||
    { cat "$dir/openssl.log" >&2; return 1; }
  openssl pkcs12 -export -inkey "$dir/key.pem" -in "$dir/cert.pem" -name greenmail \
    -passout pass:changeit -out "$dir/greenmail.p12"
  chmod 644 "$dir/greenmail.p12" "$dir/cert.pem" # GreenMail does not run as root
  remove "$APP" "$NAME"
  docker run -d --name "$NAME" --label "$LABEL=1" \
    -v "$dir/greenmail.p12:/certs/greenmail.p12:ro" \
    -e GREENMAIL_OPTS="-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 \
-Dgreenmail.users=max:secret@example.org,datenschutz:secret@acme.test \
-Dgreenmail.users.login=email -Dgreenmail.tls.keystore.file=/certs/greenmail.p12 \
-Dgreenmail.tls.keystore.password=changeit" \
    -p 127.0.0.1:3025:3025 -p 127.0.0.1:3465:3465 -p 127.0.0.1:3143:3143 \
    -p 127.0.0.1:3993:3993 -p "127.0.0.1:${API_PORT}:8080" \
    "$IMAGE" >/dev/null
  for _ in $(seq 60); do
    if curl -fsS "$API/service/readiness" >/dev/null 2>&1; then
      echo "GreenMail ready"
      return 0
    fi
    sleep 1
  done
  docker logs "$NAME" 2>&1 | tail -20
  echo "GreenMail did not start" >&2
  return 1
}

at_broker() {
  curl -fsS "$API/user/$BROKER/messages/INBOX" | jq length || echo 0
}

image_e2e() {
  local dir="$1" image="$2" count=0 failed=0
  curl -fsS -X POST "$API/mail/purge" >/dev/null
  cat >"$dir/options.json" <<'EOF'
{"mode": "send", "email": "max@example.org",
 "persons": [{"id": "max", "full_name": "Max Mustermann",
   "address": "Musterstraße 1, 12345 Musterstadt", "representation": "self",
   "address_brokers": false, "credit_agencies": false}],
 "custom_brokers": [{"name": "ACME Adress GmbH", "email": "datenschutz@acme.test"}],
 "smtp_host": "localhost", "smtp_port": 3025, "smtp_security": "starttls",
 "smtp_username": "max@example.org", "smtp_password": "secret",
 "imap_host": "localhost", "imap_port": 3993, "imap_security": "ssl",
 "send_pause_seconds": 1, "log_level": "info"}
EOF
  chmod 644 "$dir/options.json"
  remove "$APP"
  # In GreenMail's network: "localhost" is the mail server, and /data stays in memory.
  docker run -d --name "$APP" --label "$LABEL=1" --network "container:$NAME" --tmpfs /data \
    -v "$dir/options.json:/data/options.json:ro" -v "$dir/cert.pem:/certs/cert.pem:ro" \
    -e SSL_CERT_FILE=/certs/cert.pem "$image" >/dev/null
  for _ in $(seq 60); do
    count="$(at_broker)"
    [ "$count" -ge 2 ] && break
    sleep 1
  done
  echo "waiting for the app's next run: nothing may go out twice"
  sleep $((TICK_SECONDS + 10))
  count="$(at_broker)"
  docker stop -t 10 "$APP" >/dev/null || true
  docker logs "$APP" >"$dir/app.log" 2>&1 || true
  docker rm -f "$APP" >/dev/null 2>&1 || true
  cat "$dir/app.log"

  echo "mails at the broker: $count"
  [ "$count" = 2 ] || { echo "expected 2 mails at the broker" >&2; failed=1; }
  for line in "SMTP login ok" "IMAP login ok" "Sent the erasure request" \
    "Sent the objection request"; do
    grep -qF "$line" "$dir/app.log" || { echo "not in the log: $line" >&2; failed=1; }
  done
  for secret in Mustermann max@example.org Musterstraße Musterstadt; do
    if grep -qiF "$secret" "$dir/app.log"; then
      echo "personal data in the log: $secret" >&2
      failed=1
    fi
  done
  if grep -qE "WARNING|ERROR|Traceback" "$dir/app.log"; then
    echo "warnings or errors in the log" >&2
    failed=1
  fi
  return "$failed"
}

case "${1:-}" in
  start) start "${2:?directory}" ;;
  image-e2e) image_e2e "${2:?directory}" "${3:?image}" ;;
  stop) remove "$APP" "$NAME" ;;
  *)
    echo "usage: $0 start DIR | image-e2e DIR IMAGE | stop" >&2
    exit 2
    ;;
esac
