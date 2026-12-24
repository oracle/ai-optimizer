"""Content-free automation tracing and structured operation logs."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from functools import wraps
from time import monotonic
from types import CoroutineType
from typing import Any, ParamSpec, TypeVar

try:
    from opentelemetry import trace
except ImportError:  # Telemetry is optional.
    trace = None

LOGGER = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")


def operation(name: str) -> Callable[[Callable[P, Awaitable[T]]], Callable[P, CoroutineType[Any, Any, T]]]:
    """Measure an operation without capturing arguments, return values, or exception text."""

    def decorate(func: Callable[P, Awaitable[T]]) -> Callable[P, CoroutineType[Any, Any, T]]:
        @wraps(func)
        async def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
            started = monotonic()
            outcome = "success"
            context = (
                trace.get_tracer(__name__).start_as_current_span(
                    f"automation.{name}", record_exception=False, set_status_on_exception=False
                )
                if trace is not None
                else nullcontext()
            )
            with context as span:
                try:
                    return await func(*args, **kwargs)
                except BaseException:
                    outcome = "error"
                    raise
                finally:
                    duration_ms = (monotonic() - started) * 1000
                    if span is not None:
                        span.set_attribute("automation.outcome", outcome)
                        span.set_attribute("automation.duration_ms", duration_ms)
                    LOGGER.info(
                        "Automation operation operation=%s outcome=%s duration_ms=%.1f",
                        name,
                        outcome,
                        duration_ms,
                        extra={
                            "automation_operation": name,
                            "automation_outcome": outcome,
                            "automation_duration_ms": duration_ms,
                        },
                    )

        return wrapped

    return decorate


def queue_delay(seconds: float) -> None:
    """Record time since the step was queued, using the Oracle database clock."""
    if trace is not None:
        trace.get_current_span().set_attribute("automation.queue_delay_seconds", max(0.0, seconds))
    LOGGER.info(
        "Automation queue delay seconds=%.3f",
        max(0.0, seconds),
        extra={"automation_queue_delay_seconds": max(0.0, seconds)},
    )
