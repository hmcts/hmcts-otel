"""hmcts.jurisdiction: the jurisdiction the work belongs to, e.g. IAC or ET.

Set from context with ``jurisdiction()`` or, in a request, ``set_request_jurisdiction``;
stamped on events, stage events, log records and spans; never on metrics; never
settable by callers or the browser relay.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator

import pytest
from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from hmcts_otel import (
    TelemetrySchema,
    area,
    current_jurisdiction,
    get_tracer,
    jurisdiction,
    record_event,
    stage,
)
from hmcts_otel import conventions as c
from hmcts_otel.fastapi import create_telemetry_relay_router, instrument_fastapi, set_request_jurisdiction
from hmcts_otel.settings import TelemetrySettings
from hmcts_otel.testing import TelemetryCapture, capture_telemetry

log = logging.getLogger("tests.jurisdiction")


@pytest.fixture
def lenient() -> Iterator[TelemetryCapture]:
    settings = TelemetrySettings(service_name="t", connection_string=None, sentry_dsn=None, strict=False)
    with capture_telemetry(settings) as capture:
        yield capture


def _log_attributes(tel: TelemetryCapture, body: str) -> dict[str, object]:
    (record,) = [r for r in tel.log_records() if r.body == body]
    return dict(record.attributes or {})


def _drops(tel: TelemetryCapture, reason: str) -> int:
    return sum(
        int(p["value"]) for p in tel.metric_points(c.METRIC_DROPPED_ATTRIBUTES) if p["attributes"]["reason"] == reason
    )


def test_everything_emitted_in_the_block_carries_the_jurisdiction(tel: TelemetryCapture) -> None:
    with jurisdiction("ET"):
        assert current_jurisdiction() == "ET"
        record_event("job.submitted")
        with stage("upload"):
            log.warning("inside the stage")
        with get_tracer().start_as_current_span("plain span"):
            pass

    assert current_jurisdiction() is None
    assert {e[c.JURISDICTION] for e in tel.events()} == {"ET"}
    assert _log_attributes(tel, "inside the stage")[c.JURISDICTION] == "ET"
    assert {span.attributes[c.JURISDICTION] for span in tel.finished_spans()} == {"ET"}


def test_nothing_outside_a_block_carries_one(tel: TelemetryCapture) -> None:
    """Unset means work that belongs to no jurisdiction (health checks, global admin)."""
    record_event("health.checked")
    log.warning("shared")
    with get_tracer().start_as_current_span("shared span"):
        pass
    assert c.JURISDICTION not in tel.events("health.checked")[0]
    assert c.JURISDICTION not in _log_attributes(tel, "shared")
    assert c.JURISDICTION not in tel.finished_spans()[0].attributes


def test_the_innermost_block_wins_and_the_outer_one_is_restored(tel: TelemetryCapture) -> None:
    with jurisdiction("IAC"):
        with jurisdiction("ET"):
            record_event("inner.event")
        record_event("outer.event")
    assert tel.events("inner.event")[0][c.JURISDICTION] == "ET"
    assert tel.events("outer.event")[0][c.JURISDICTION] == "IAC"


def test_it_is_carried_across_await_and_into_tasks_started_in_the_block(tel: TelemetryCapture) -> None:
    async def work(name: str) -> None:
        await asyncio.sleep(0)
        record_event(name)

    async def main() -> None:
        with jurisdiction("ET"):
            await work("awaited.event")
            await asyncio.gather(asyncio.create_task(work("task.event")))
        await work("after.event")

    asyncio.run(main())
    assert tel.events("awaited.event")[0][c.JURISDICTION] == "ET"
    assert tel.events("task.event")[0][c.JURISDICTION] == "ET"
    assert c.JURISDICTION not in tel.events("after.event")[0]


def test_area_and_jurisdiction_are_independent(tel: TelemetryCapture) -> None:
    with area("recording"), jurisdiction("IAC"):
        record_event("job.submitted")
        log.warning("both")
    event = tel.events("job.submitted")[0]
    assert (event[c.AREA], event[c.JURISDICTION]) == ("recording", "IAC")
    attrs = _log_attributes(tel, "both")
    assert (attrs[c.AREA], attrs[c.JURISDICTION]) == ("recording", "IAC")


def test_metrics_do_not_carry_it(tel: TelemetryCapture) -> None:
    with jurisdiction("ET"), stage("upload"):
        pass
    (point,) = tel.metric_points(c.METRIC_STAGE_DURATION)
    assert c.JURISDICTION not in point["attributes"]
    for event_point in tel.metric_points(c.METRIC_EVENTS):
        assert c.JURISDICTION not in event_point["attributes"]


def test_a_caller_cannot_set_it_as_an_attribute(tel: TelemetryCapture) -> None:
    record_event("job.submitted", {c.JURISDICTION: "ET"})
    with jurisdiction("IAC"):
        record_event("job.finished", {c.JURISDICTION: "ET"})
    assert c.JURISDICTION not in tel.events("job.submitted")[0]
    assert tel.events("job.finished")[0][c.JURISDICTION] == "IAC"  # metadata wins
    assert _drops(tel, "reserved") == 2


def test_the_browser_relay_cannot_set_it(tel: TelemetryCapture) -> None:
    schema = TelemetrySchema()
    schema.event("ui.clicked", browser=True)
    app = FastAPI()
    app.include_router(create_telemetry_relay_router(schema=schema, journey_types={"dictation.session"}))
    resp = TestClient(app).post(
        "/telemetry",
        content=json.dumps({"events": [{"name": "ui.clicked", "attributes": {c.JURISDICTION: "ET"}}]}),
        headers={"content-type": "application/json"},
    )
    assert resp.json() == {"accepted": 1, "rejected": 0}
    assert c.JURISDICTION not in tel.events("ui.clicked")[0]
    assert _drops(tel, "reserved") == 1


@pytest.mark.parametrize("code", ["", "x" * 33, "E T", "PA/50123/2024", "et@example.com"])
def test_a_malformed_code_is_misuse(tel: TelemetryCapture, code: str) -> None:
    with pytest.raises(ValueError):
        with jurisdiction(code):
            pass


def test_a_malformed_code_without_strict_mode_leaves_the_jurisdiction_unchanged(lenient: TelemetryCapture) -> None:
    with jurisdiction("PA/50123/2024") as current:
        assert current is None
        record_event("job.submitted")
    with jurisdiction("IAC"), jurisdiction("PA/50123/2024") as current:
        assert current == "IAC"  # misuse does not erase the outer jurisdiction
        record_event("job.finished")
    assert c.JURISDICTION not in lenient.events("job.submitted")[0]
    assert lenient.events("job.finished")[0][c.JURISDICTION] == "IAC"
    errors = {p["attributes"]["kind"]: p["value"] for p in lenient.metric_points(c.METRIC_TELEMETRY_ERRORS)}
    assert errors.get("invalid.jurisdiction") == 2
    lenient.assert_no_prohibited_content("PA/50123/2024")


def _app() -> FastAPI:
    """An app whose async dependency sets the jurisdiction from a header, as a service
    would once authentication has checked it."""

    async def request_jurisdiction(request: Request) -> None:
        code = request.headers.get("x-jurisdiction")
        if code:
            set_request_jurisdiction(code)

    router = APIRouter(dependencies=[Depends(request_jurisdiction)])

    @router.get("/jobs")
    async def jobs() -> dict[str, str]:
        record_event("jobs.listed")
        return {"jurisdiction": str(current_jurisdiction())}

    @router.get("/sync-jobs")
    def sync_jobs() -> dict[str, str]:  # a sync endpoint runs in a thread pool
        record_event("sync_jobs.listed")
        return {"jurisdiction": str(current_jurisdiction())}

    @router.get("/failing")
    async def failing() -> None:
        raise LookupError("no such job")

    @router.get("/later")
    async def later(tasks: BackgroundTasks) -> dict[str, bool]:
        tasks.add_task(record_event, "cleanup.done")
        return {"ok": True}

    app = FastAPI()
    app.include_router(router)

    @app.exception_handler(LookupError)
    async def not_found(_request: Request, _exc: LookupError) -> JSONResponse:
        log.warning("job lookup failed")
        return JSONResponse({"detail": "not found"}, status_code=404)

    instrument_fastapi(app)
    return app


def _server_spans(tel: TelemetryCapture) -> dict[object, object]:
    return {
        span.attributes.get("http.route"): span.attributes.get(c.JURISDICTION)
        for span in tel.finished_spans()
        if span.kind.name == "SERVER"
    }


def test_set_request_jurisdiction_covers_the_endpoint_and_the_request_span(tel: TelemetryCapture) -> None:
    client = TestClient(_app())
    assert client.get("/jobs", headers={"x-jurisdiction": "ET"}).json() == {"jurisdiction": "ET"}
    assert client.get("/sync-jobs", headers={"x-jurisdiction": "IAC"}).json() == {"jurisdiction": "IAC"}
    # The next request, with no jurisdiction, does not inherit one.
    assert client.get("/jobs").json() == {"jurisdiction": "None"}

    events = tel.events("jobs.listed")
    assert events[0][c.JURISDICTION] == "ET"
    assert c.JURISDICTION not in events[1]
    assert tel.events("sync_jobs.listed")[0][c.JURISDICTION] == "IAC"
    assert _server_spans(tel)["/sync-jobs"] == "IAC"
    assert [s.attributes.get(c.JURISDICTION) for s in tel.finished_spans() if s.kind.name == "SERVER"] == [
        "ET",
        "IAC",
        None,
    ]


def test_set_request_jurisdiction_lasts_for_the_rest_of_the_request(tel: TelemetryCapture) -> None:
    client = TestClient(_app())
    assert client.get("/failing", headers={"x-jurisdiction": "ET"}).status_code == 404
    assert client.get("/later", headers={"x-jurisdiction": "ET"}).json() == {"ok": True}

    assert _log_attributes(tel, "job lookup failed")[c.JURISDICTION] == "ET"
    assert tel.events("cleanup.done")[0][c.JURISDICTION] == "ET"
    assert _server_spans(tel)["/failing"] == "ET"


def test_set_request_jurisdiction_with_a_malformed_code_without_strict_mode(lenient: TelemetryCapture) -> None:
    client = TestClient(_app())
    assert client.get("/jobs", headers={"x-jurisdiction": "E T"}).json() == {"jurisdiction": "None"}
    assert c.JURISDICTION not in lenient.events("jobs.listed")[0]
    errors = {p["attributes"]["kind"]: p["value"] for p in lenient.metric_points(c.METRIC_TELEMETRY_ERRORS)}
    assert errors.get("invalid.jurisdiction") == 1


def test_a_log_record_cannot_carry_a_caller_supplied_jurisdiction(tel: TelemetryCapture) -> None:
    log.warning("outside", extra={c.JURISDICTION: "ET"})
    with jurisdiction("IAC"):
        log.warning("inside", extra={c.JURISDICTION: "ET"})
        log.warning("plain")
    assert c.JURISDICTION not in _log_attributes(tel, "outside")
    assert _log_attributes(tel, "inside")[c.JURISDICTION] == "IAC"
    assert _log_attributes(tel, "plain")[c.JURISDICTION] == "IAC"
    assert _drops(tel, "reserved") == 2


def test_caller_supplied_area_and_jurisdiction_are_both_dropped(tel: TelemetryCapture) -> None:
    with area("dictation"), jurisdiction("IAC"):
        log.warning("both supplied", extra={c.AREA: "recording", c.JURISDICTION: "ET"})
    attrs = _log_attributes(tel, "both supplied")
    assert (attrs[c.AREA], attrs[c.JURISDICTION]) == ("dictation", "IAC")
    assert _drops(tel, "reserved") == 2


def test_the_context_jurisdiction_survives_every_handler_pass() -> None:
    from hmcts_otel._logging import ContextFilter

    record = logging.LogRecord("app", logging.WARNING, __file__, 1, "two handlers", None, None)
    with jurisdiction("ET"):
        assert ContextFilter().filter(record)
        assert ContextFilter().filter(record)  # a second handler sees the stamped value
    assert record.__dict__[c.JURISDICTION] == "ET"


def test_sentry_events_are_tagged_with_it() -> None:
    from hmcts_otel.sentry import _tag_with_context

    event: dict[str, object] = {}
    with jurisdiction("ET"):
        _tag_with_context(event)
    assert event["tags"] == {c.JURISDICTION: "ET"}
