# Monitoring stack

This folder contains the Prometheus + Grafana setup for Twiga. Prometheus collects the numbers that the app publishes at `/metrics`, and Grafana draws dashboards from them and sends alerts.

## Components
- `docker-compose.monitoring.yml`: brings up Prometheus (9090) and Grafana (4000) locally.
- `prometheus/entrypoint.sh`: writes the Prometheus scrape config at startup.
- `prometheus/alerts.yml`: rules that are only visible in the Prometheus UI. They do not notify anyone.
- `grafana/entrypoint.sh`: writes the Grafana datasource (`uid: prometheus`) and sets up the alerts at startup.
- `grafana/provisioning/dashboards/dashboards.yaml`: auto-loads JSON dashboards from `grafana/provisioning/dashboards/json` into folder "Twiga".
- `grafana/alerting/`: the alert rules and where they are sent.

## Dashboards (grafana/provisioning/dashboards/json)
- `fastapi-overview.json`: FastAPI request rate, latency, error rates, logged errors by logger.
- `llm-performance.json`: LLM call counts, latency, success/error breakdown.

## Error alerts

Admins get a WhatsApp message when errors spike:

1. The app counts every log at ERROR level or above (`app/monitoring/error_log_handler.py`).
2. Grafana checks the alert rules every 30 seconds.
3. When a rule fires, Grafana calls `POST /internal/alerts` on Twiga.
4. Twiga sends a WhatsApp template message to every number in `ADMIN_ALERT_NUMBERS`.

Admins get at most one message an hour for each rule, so an ongoing problem is repeated every hour. This also holds back a new spike within that hour. No message is sent when a problem ends, because fewer errors do not prove that the cause is fixed. One failure can log several errors, and one incident can trigger more than one rule.

The counts are estimates by Prometheus. They can be too high in the first minutes after it starts collecting.

### Grafana settings

| Variable | Default | Purpose |
|---|---|---|
| `META_APP_SECRET` | | Must match Twiga's. Alerts are off without it. |
| `TWIGA_INTERNAL_HOST` | | Twiga's private address. Alerts are off without it. |
| `TWIGA_INTERNAL_PORT` | `8000` | Twiga's private port |
| `ALERT_ERROR_THRESHOLD` | `10` | Logged errors in 5 minutes |
| `ALERT_FAILED_REQUEST_THRESHOLD` | `5` | Failed (5xx) requests in 5 minutes |
| `ALERT_BAD_SIGNATURE_THRESHOLD` | `20` | Webhook requests with an invalid signature in 2 minutes |

### Twiga settings

| Variable | Default | Purpose |
|---|---|---|
| `ADMIN_ALERT_NUMBERS` | | Comma-separated WhatsApp numbers with country code. No alerts are sent if empty. |
| `ALERT_TEMPLATE_ID` | `twiga_error_alert` | Name of the approved WhatsApp template |


### Limitations

- No alert arrives when Meta or Twiga itself is down. Turn on Render's notifications for failed deploys and unhealthy services.
- Changing `META_APP_SECRET` means updating both Twiga and Grafana.

## Running locally
```bash
cd monitoring
docker compose -f docker-compose.monitoring.yml up --build
```
- Prometheus: http://localhost:9090
- Grafana: http://localhost:4000 

To try the alerts, start the stack with the same secret as Twiga, for example `META_APP_SECRET=placeholder docker compose ...`, and set `ADMIN_ALERT_NUMBERS` to any number in Twiga's `.env`. With `MOCK_WHATSAPP=True`, Twiga logs the alert instead of sending it.

The alert follows within about 2 minutes. Restart Twiga to try again within the hour.
