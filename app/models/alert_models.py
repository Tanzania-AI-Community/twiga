"""
The parts of Grafana's webhook notification that error alerts use.
"""

from pydantic import BaseModel, Field


class GrafanaAlert(BaseModel):
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.labels.get("alertname") or "unknown problem"

    @property
    def summary(self) -> str:
        return self.annotations.get("summary") or self.name


class GrafanaNotification(BaseModel):
    alerts: list[GrafanaAlert]
