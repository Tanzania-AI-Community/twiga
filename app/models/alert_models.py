"""
The parts of Grafana's webhook notification that error alerts use.
"""

from typing import Literal

from pydantic import BaseModel, Field

AlertStatus = Literal["firing", "resolved"]


class GrafanaAlert(BaseModel):
    status: AlertStatus
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)

    @property
    def summary(self) -> str:
        return (
            self.annotations.get("summary")
            or self.labels.get("alertname")
            or "unknown problem"
        )


class GrafanaNotification(BaseModel):
    status: AlertStatus
    alerts: list[GrafanaAlert]
