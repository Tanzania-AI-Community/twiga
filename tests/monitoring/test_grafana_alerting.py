"""Catches mistakes that would silently stop Grafana from sending alerts."""

import re
from pathlib import Path

import pytest
import yaml
from prometheus_client import REGISTRY

from app.main import app

GRAFANA = Path(__file__).parents[2] / "monitoring" / "grafana"
ENTRYPOINT = (GRAFANA / "entrypoint.sh").read_text()
RULES_TEXT = (GRAFANA / "alerting" / "rules.yaml").read_text()
RULES = yaml.safe_load(RULES_TEXT)["groups"][0]["rules"]
CONTACT_POINT = yaml.safe_load((GRAFANA / "alerting/contact_points.yaml").read_text())[
    "contactPoints"
][0]

every_rule = pytest.mark.parametrize("rule", RULES, ids=lambda rule: rule["uid"])


@every_rule
def test_rule_notifies_the_admins(rule):
    assert rule["notification_settings"]["receiver"] == CONTACT_POINT["name"]
    assert "$values.B" in rule["annotations"]["summary"]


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

    assert len(placeholders) == len(RULES)
    assert all(f"s/{placeholder}/" in ENTRYPOINT for placeholder in placeholders)


def test_admins_are_not_told_when_an_alert_ends():
    assert CONTACT_POINT["receivers"][0]["disableResolveMessage"] is True


def test_contact_point_calls_the_alert_endpoint():
    url = CONTACT_POINT["receivers"][0]["settings"]["url"]

    assert url.endswith("/internal/alerts")
    assert "/internal/alerts" in {route.path for route in app.routes}
