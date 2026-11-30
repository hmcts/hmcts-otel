"""Journey, area, jurisdiction and request context carried on every span, log record
and event."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, TypeGuard

from opentelemetry.context import Context
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor

from hmcts_otel import conventions as c
from hmcts_otel.schema import default_schema


@dataclass(frozen=True)
class Journey:
    """A user or system journey, identified pseudonymously.

    ``type`` is a slug such as ``dictation.session`` or ``recording.job``.
    ``id`` and ``parent_id`` are system-generated identifiers (UUIDs), never
    case references, file names or anything a person typed.
    """

    type: str
    id: str
    parent_id: str | None = None

    def __post_init__(self) -> None:
        default_schema.check_identifier(c.JOURNEY_TYPE, self.type)
        default_schema.check_identifier(c.JOURNEY_ID, self.id)
        if self.parent_id is not None:
            default_schema.check_identifier(c.JOURNEY_PARENT_ID, self.parent_id)

    def attributes(self) -> dict[str, str]:
        attrs = {c.JOURNEY_TYPE: self.type, c.JOURNEY_ID: self.id}
        if self.parent_id is not None:
            attrs[c.JOURNEY_PARENT_ID] = self.parent_id
        return attrs


_journey: ContextVar[Journey | None] = ContextVar("hmcts_otel_journey", default=None)
_request_id: ContextVar[str | None] = ContextVar("hmcts_otel_request_id", default=None)
# Name of the innermost ``stage()`` block, set by ``stages.stage``.
_stage: ContextVar[str | None] = ContextVar("hmcts_otel_stage", default=None)
_area: ContextVar[str | None] = ContextVar("hmcts_otel_area", default=None)
_jurisdiction: ContextVar[str | None] = ContextVar("hmcts_otel_jurisdiction", default=None)


@contextmanager
def journey(journey_type: str, journey_id: str, *, parent_id: str | None = None) -> Iterator[Journey | None]:
    """Attach a journey to everything emitted inside the block.

    Works across ``await`` boundaries. A malformed ID (e.g. a case reference) is
    rejected: in strict mode ``ValueError`` is raised; otherwise the block runs
    without a journey and the misuse is counted.
    """
    from hmcts_otel import _guard

    try:
        current: Journey | None = Journey(
            journey_type, str(journey_id), str(parent_id) if parent_id is not None else None
        )
    except ValueError as exc:
        _guard.invalid("journey", f"invalid journey: {exc}")
        current = None
    previous = _journey.get()
    token = _journey.set(current)
    try:
        yield current
    finally:
        if token is not None:
            _restore(_journey, token, previous)


@contextmanager
def area(name: str) -> Iterator[str | None]:
    """Mark everything emitted inside the block as belonging to a product area.

    For a service that serves more than one area (e.g. ``dictation`` and
    ``recording``): events, stage events, log records and spans started in the block
    carry ``hmcts.area``. Metrics do not: their dimensions are explicit. It is
    metadata, so callers and the browser relay cannot set it as an attribute.

    Works across ``await`` boundaries, like ``journey()``. Set it where a request or
    a worker loop enters the area (in FastAPI, an **async** router dependency or a
    middleware: a value set in a sync dependency runs in a thread pool and does not
    reach the endpoint; ``hmcts_otel.fastapi.area_dependency`` does this). Work
    started with ``run_in_executor`` or a new thread does not inherit it. The
    innermost block wins. A malformed name is rejected: in strict mode ``ValueError``
    is raised; otherwise the misuse is counted and the area in force is unchanged.
    Yields the area in force inside the block.
    """
    checked = _checked_area(name)
    if checked is None:
        yield _area.get()
        return
    previous = _area.get()
    token = _area.set(checked)
    try:
        yield checked
    finally:
        _restore(_area, token, previous)


def _checked_area(name: object) -> str | None:
    """``name`` if it is a valid area, else None after reporting the misuse."""
    from hmcts_otel import _guard

    try:
        if not isinstance(name, str):
            raise ValueError("an area name is a string")
        return default_schema.check_identifier(c.AREA, name)
    except ValueError as exc:
        _guard.invalid("area", f"invalid area: {exc}")
        return None


def _set_area_for_context(name: str) -> str | None:
    """Set the area for the rest of the current context, with no way back.

    For work that owns its context, such as one request: exception handlers,
    background tasks and streamed bodies run after the code that set it has
    returned. Misuse is handled as in ``area()``. Returns the area in force.
    """
    checked = _checked_area(name)
    if checked is not None:
        _area.set(checked)
    return _area.get()


def current_area() -> str | None:
    """The ``area()`` of the current context, or None (shared code)."""
    return _area.get()


@contextmanager
def jurisdiction(code: str) -> Iterator[str | None]:
    """Mark everything emitted inside the block as belonging to a jurisdiction.

    For a service used by more than one jurisdiction (e.g. ``IAC`` and ``ET``), so
    every signal can be filtered and alerted on by jurisdiction: events, stage events,
    log records and spans started in the block carry ``hmcts.jurisdiction``. Metrics
    do not: their dimensions are explicit. It is metadata, so callers and the browser
    relay cannot set it as an attribute. Pass the jurisdiction's code, never its name.

    Behaves as ``area()``: works across ``await`` boundaries, the innermost block
    wins, and work started with ``run_in_executor`` or a new thread does not inherit
    it. For a request, whose jurisdiction is known once the user is authenticated,
    use ``hmcts_otel.fastapi.set_request_jurisdiction`` instead. A malformed code is
    rejected: in strict mode ``ValueError`` is raised; otherwise the misuse is counted
    and the jurisdiction in force is unchanged. Yields the jurisdiction in force
    inside the block.
    """
    checked = _checked_jurisdiction(code)
    if checked is None:
        yield _jurisdiction.get()
        return
    previous = _jurisdiction.get()
    token = _jurisdiction.set(checked)
    try:
        yield checked
    finally:
        _restore(_jurisdiction, token, previous)


def _checked_jurisdiction(code: object) -> str | None:
    """``code`` if it is a valid jurisdiction code, else None after reporting the misuse."""
    from hmcts_otel import _guard

    try:
        if not isinstance(code, str):
            raise ValueError("a jurisdiction code is a string")
        return default_schema.check_identifier(c.JURISDICTION, code)
    except ValueError as exc:
        _guard.invalid("jurisdiction", f"invalid jurisdiction: {exc}")
        return None


def _set_jurisdiction_for_context(code: str) -> str | None:
    """Set the jurisdiction for the rest of the current context, with no way back.

    As ``_set_area_for_context``: for work that owns its context, such as one
    request. Misuse is handled as in ``jurisdiction()``. Returns the jurisdiction in
    force.
    """
    checked = _checked_jurisdiction(code)
    if checked is not None:
        _jurisdiction.set(checked)
    return _jurisdiction.get()


def current_jurisdiction() -> str | None:
    """The ``jurisdiction()`` of the current context, or None (not jurisdiction work)."""
    return _jurisdiction.get()


def _restore(var: ContextVar[Any], token: Token[Any], previous: Any) -> None:
    """Undo a ``set`` without ever raising.

    ``ContextVar.reset`` raises ``ValueError`` if the block is resumed in a different
    context than it started in, e.g. a sync generator driving a Starlette
    ``StreamingResponse`` (each ``next()`` runs in a copied context). Fall back to
    restoring the previous value in the current context, as OpenTelemetry's own
    ``detach`` tolerates the same situation.
    """
    try:
        var.reset(token)
    except ValueError:
        var.set(previous)


def current_journey() -> Journey | None:
    return _journey.get()


def current_stage() -> str | None:
    """Name of the innermost ``stage()`` block in the current context, or None."""
    return _stage.get()


def get_request_id() -> str | None:
    return _request_id.get()


# Canonical UUID or 32 hex characters only. A looser rule ("hex-ish, 8+ chars")
# admits phone numbers, numeric case or NI-style IDs and hex-shaped references, which
# would then be copied onto every log line, span and event of the request.
_REQUEST_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{32}")


def is_valid_request_id(value: object) -> TypeGuard[str]:
    """True for a canonical UUID or 32-character hex string. The single rule used by
    the middleware, ``request_id_context`` and applications."""
    return isinstance(value, str) and _REQUEST_ID.fullmatch(value) is not None


@contextmanager
def request_id_context(request_id: str) -> Iterator[str]:
    """Set the request ID for the block. Only UUID/hex values are accepted; anything
    else is replaced by a generated ID (misuse raises in strict mode)."""
    if not is_valid_request_id(request_id):
        from hmcts_otel import _guard

        _guard.invalid("request_id", "request IDs must be UUID or hex")
        request_id = uuid.uuid4().hex
    previous = _request_id.get()
    token = _request_id.set(request_id)
    try:
        yield request_id
    finally:
        _restore(_request_id, token, previous)


def context_attributes() -> dict[str, str]:
    """Journey, area, jurisdiction and request attributes for the current context."""
    attrs: dict[str, str] = {}
    current = _journey.get()
    if current is not None:
        attrs.update(current.attributes())
    current_area_name = _area.get()
    if current_area_name is not None:
        attrs[c.AREA] = current_area_name
    current_jurisdiction_code = _jurisdiction.get()
    if current_jurisdiction_code is not None:
        attrs[c.JURISDICTION] = current_jurisdiction_code
    rid = _request_id.get()
    if rid is not None:
        attrs[c.REQUEST_ID] = rid
    return attrs


class JourneySpanProcessor(SpanProcessor):
    """Adds journey, area, jurisdiction and request attributes to every span when it starts."""

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        attrs = context_attributes()
        if attrs:
            span.set_attributes(attrs)

    def on_end(self, span: ReadableSpan) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True
