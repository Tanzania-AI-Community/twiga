"""Catches mistakes that would silently stop Grafana from sending alerts."""

import re
from pathlib import Path

import pytest
import yaml
from prometheus_client import REGISTRY

import app.monitoring.metrics  # noqa: F401 - registers metrics on import

MONITORING = Path(__file__).parents[2] / "monitoring"
GRAFANA = MONITORING / "grafana"
ENTRYPOINT = (GRAFANA / "entrypoint.sh").read_text()
RULES_TEXT = (GRAFANA / "alerting" / "rules.yaml").read_text()
RULES = {rule["uid"]: rule for rule in yaml.safe_load(RULES_TEXT)["groups"][0]["rules"]}
CONTACT_POINTS = {
    contact_point["name"]: contact_point["receivers"][0]
    for contact_point in yaml.safe_load(
        (GRAFANA / "alerting" / "contact_points.yaml").read_text()
    )["contactPoints"]
}

every_rule = pytest.mark.parametrize("rule", RULES.values(), ids=RULES.keys())


def _receiver(rule: dict) -> dict:
    return CONTACT_POINTS[rule["notification_settings"]["receiver"]]


@every_rule
def test_rule_emails_the_configured_recipients(rule):
    receiver = _receiver(rule)

    assert receiver["type"] == "email"
    assert receiver["settings"]["addresses"] == "${ALERT_EMAIL_RECIPIENTS}"
    assert "${ALERT_EMAIL_RECIPIENTS:-}" in ENTRYPOINT
    assert rule["annotations"]["summary"]


@every_rule
def test_rule_queries_an_existing_datasource_and_metric(rule):
    query, latest, condition = rule["data"]

    assert f"uid: {query['datasourceUid']}\n" in ENTRYPOINT
    for metric in re.findall(r"twiga_\w+_total", query["model"]["expr"]):
        assert REGISTRY.get_sample_value(metric) is not None
    assert latest["model"]["expression"] == query["refId"]
    assert rule["condition"] == condition["refId"]


def test_every_threshold_is_filled_in_at_startup():
    placeholders = re.findall(r"__ALERT_\w+?__", RULES_TEXT)

    assert len(placeholders) == 3
    assert all(f"s/{placeholder}/" in ENTRYPOINT for placeholder in placeholders)


def test_unreachable_rule_watches_the_twiga_scrape_job():
    query = RULES["twiga-unreachable"]["data"][0]["model"]["expr"]
    job = re.search(r'up\{job="([^"]+)"\}', query).group(1)

    prometheus_config = (MONITORING / "prometheus" / "entrypoint.sh").read_text()
    assert f'job_name: "{job}"' in prometheus_config


@every_rule
def test_admins_are_only_told_that_a_problem_ended_when_twiga_is_back(rule):
    reports_the_end = not _receiver(rule)["disableResolveMessage"]

    assert reports_the_end == (rule["uid"] == "twiga-unreachable")
