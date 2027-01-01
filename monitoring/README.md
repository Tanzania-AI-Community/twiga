# Monitoring stack

This folder contains the Prometheus + Grafana setup for Twiga. Prometheus collects the numbers that the app publishes at `/metrics`, and Grafana draws dashboards from them and sends alerts.

## Components
- `docker-compose.monitoring.yml`: brings up Prometheus (9090), Grafana (4000) and a fake email inbox (8025) locally.
- `prometheus/entrypoint.sh`: writes the Prometheus scrape config at startup.
- `prometheus/alerts.yml`: rules that are only visible in the Prometheus UI. They do not notify anyone.
- `grafana/entrypoint.sh`: writes the Grafana datasource (`uid: prometheus`) and sets up the alerts at startup.
- `grafana/provisioning/dashboards/dashboards.yaml`: auto-loads JSON dashboards from `grafana/provisioning/dashboards/json` into folder "Twiga".
- `grafana/alerting/`: the alert rules and where they are sent.

## Dashboards (grafana/provisioning/dashboards/json)
- `fastapi-overview.json`: FastAPI request rate, latency, error rates, logged errors by logger.
- `llm-performance.json`: LLM call counts, latency, success/error breakdown.

## Error alerts

Grafana emails the admins when errors spike or Twiga stops responding:

1. The app counts every log at ERROR level or above (`app/monitoring/error_log_handler.py`).
2. Prometheus collects the counts every 30 seconds.
3. Grafana checks the alert rules every 30 seconds and sends the emails itself. Twiga is not involved, so alerts still arrive when it is down.

| Rule | Fires when |
|---|---|
| Error spike | Too many errors are logged in 5 minutes |
| Failed requests | Too many requests fail (5xx) in 5 minutes |
| Rejected webhook signatures | Too many webhook requests have an invalid signature in 2 minutes |
| Twiga unreachable | Prometheus cannot read Twiga's metrics for 3 minutes |

An ongoing problem is repeated every hour. A problem that stops and starts again sends a new email. Only "Twiga unreachable" also sends an email when it ends, because fewer errors do not prove that the cause is fixed. One failure can log several errors, and one incident can trigger more than one rule.

The counts are estimates by Prometheus. They can be too high in the first minutes after it starts collecting.

### Grafana settings

| Variable | Default | Purpose |
|---|---|---|
| `GF_SMTP_ENABLED` | `false` | Must be `true`. Alerts are off without it. |
| `GF_SMTP_HOST` | | Mail server and port, for example `smtp.gmail.com:587` |
| `GF_SMTP_USER` | | Address of the account that sends the emails |
| `GF_SMTP_PASSWORD` | | For Gmail, an app password without spaces. Keep it secret. |
| `GF_SMTP_FROM_ADDRESS` | | Same address as `GF_SMTP_USER` |
| `GF_SMTP_FROM_NAME` | `Grafana` | Sender name that admins see |
| `GF_SERVER_ROOT_URL` | `http://localhost:3000/` | Grafana's address, used for the link in the emails |
| `ALERT_EMAIL_RECIPIENTS` | | Comma-separated email addresses. Alerts are off without it. |
| `ALERT_ERROR_THRESHOLD` | `10` | Logged errors in 5 minutes |
| `ALERT_FAILED_REQUEST_THRESHOLD` | `5` | Failed (5xx) requests in 5 minutes |
| `ALERT_BAD_SIGNATURE_THRESHOLD` | `20` | Webhook requests with an invalid signature in 2 minutes |

### Limitations

- No alert arrives when Grafana or Prometheus is down. Turn on Render's notifications for both services.
- Render blocks port 587 on free web services, so Grafana needs a paid instance.

## Running locally
```bash
cd monitoring
docker compose -f docker-compose.monitoring.yml up --build
```
- Prometheus: http://localhost:9090
- Grafana: http://localhost:4000
- Alert emails: http://localhost:8025 (Mailpit, a fake inbox, so nothing is really sent)

To try the alerts, stop Twiga. An email follows within about 4 minutes, and another one after you start it again.
