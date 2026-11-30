"""Assertion helpers shared by the context tests (test_area.py, test_jurisdiction.py)."""

from __future__ import annotations

from hmcts_otel import conventions as c
from hmcts_otel.testing import TelemetryCapture


def log_attributes(tel: TelemetryCapture, body: str) -> dict[str, object]:
    """The attributes of the one log record with this body."""
    (record,) = [r for r in tel.log_records() if r.body == body]
    return dict(record.attributes or {})


def dropped(tel: TelemetryCapture, reason: str) -> int:
    """How many attributes were dropped for this reason."""
    return sum(
        int(p["value"]) for p in tel.metric_points(c.METRIC_DROPPED_ATTRIBUTES) if p["attributes"]["reason"] == reason
    )
