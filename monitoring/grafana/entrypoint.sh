#!/bin/sh
set -eu

: "${PROMETHEUS_HOST:?PROMETHEUS_HOST must be set}"
: "${PROMETHEUS_PORT:?PROMETHEUS_PORT must be set}"

PROVISIONING_DIR="/usr/share/grafana/conf/provisioning"
DATASOURCE_DIR="$PROVISIONING_DIR/datasources"
DATASOURCE_FILE="$DATASOURCE_DIR/datasource.yaml"

mkdir -p "$DATASOURCE_DIR"

cat <<EOF > "$DATASOURCE_FILE"
apiVersion: 1

datasources:
  - name: Prometheus
    uid: prometheus
    type: prometheus
    access: proxy
    url: http://${PROMETHEUS_HOST}:${PROMETHEUS_PORT}
    isDefault: true
    editable: false
EOF

cat "$DATASOURCE_FILE"

# Alerts are optional, so that the dashboards keep working without them
if [ -n "${META_APP_SECRET:-}" ] && [ -n "${TWIGA_INTERNAL_HOST:-}" ]; then
  export TWIGA_INTERNAL_PORT="${TWIGA_INTERNAL_PORT:-8000}"
  ALERT_ERROR_THRESHOLD="${ALERT_ERROR_THRESHOLD:-10}"
  ALERT_FAILED_REQUEST_THRESHOLD="${ALERT_FAILED_REQUEST_THRESHOLD:-5}"
  ALERT_BAD_SIGNATURE_THRESHOLD="${ALERT_BAD_SIGNATURE_THRESHOLD:-20}"

  for threshold in "$ALERT_ERROR_THRESHOLD" "$ALERT_FAILED_REQUEST_THRESHOLD" "$ALERT_BAD_SIGNATURE_THRESHOLD"; do
    case "$threshold" in
      *[!0-9]*) echo "Alert thresholds must be whole numbers, got: $threshold" >&2; exit 1 ;;
    esac
  done

  mkdir -p "$PROVISIONING_DIR/alerting"
  cp /alerting/contact_points.yaml "$PROVISIONING_DIR/alerting/contact_points.yaml"
  # Grafana does not expand environment variables inside rule queries
  sed -e "s/__ALERT_ERROR_THRESHOLD__/$ALERT_ERROR_THRESHOLD/" \
      -e "s/__ALERT_FAILED_REQUEST_THRESHOLD__/$ALERT_FAILED_REQUEST_THRESHOLD/" \
      -e "s/__ALERT_BAD_SIGNATURE_THRESHOLD__/$ALERT_BAD_SIGNATURE_THRESHOLD/" \
      /alerting/rules.yaml > "$PROVISIONING_DIR/alerting/rules.yaml"
else
  echo "WARNING: alerts are off, set META_APP_SECRET and TWIGA_INTERNAL_HOST" >&2
fi

exec /run.sh
