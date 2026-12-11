"""Bounded, content-free diagnostics for Agent Memory operations."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sized
from time import monotonic
from typing import TypeVar

LOGGER = logging.getLogger(__name__)

MAX_CONCURRENT_MEMORY_OPERATIONS = 16
DEFAULT_MEMORY_TIMEOUT_SECONDS = 30.0
INITIALIZATION_TIMEOUT_SECONDS = 300.0
EXTRACTION_WAIT_TIMEOUT_SECONDS = 30.0

_CONCURRENCY = asyncio.Semaphore(MAX_CONCURRENT_MEMORY_OPERATIONS)
_T = TypeVar("_T")


def _result_count(result: object) -> int | None:
    if isinstance(result, Sized) and not isinstance(result, (str, bytes, bytearray, dict)):
        return len(result)
    return None


async def run_memory_operation(
    phase: str,
    operation: Callable[[], Awaitable[_T]],
    *,
    timeout: float = DEFAULT_MEMORY_TIMEOUT_SECONDS,
) -> _T:
    """Run one bounded SDK phase and emit only content-free measurements."""
    started = monotonic()
    try:
        async with asyncio.timeout(timeout), _CONCURRENCY:
            result = await operation()
    except BaseException as exc:
        latency_ms = round((monotonic() - started) * 1000)
        LOGGER.warning(
            "Agent Memory operation phase=%s outcome=failed category=%s latency_ms=%d",
            phase,
            type(exc).__name__,
            latency_ms,
            extra={
                "memory_phase": phase,
                "memory_outcome": "failed",
                "memory_error_category": type(exc).__name__,
                "memory_latency_ms": latency_ms,
            },
        )
        raise

    count = _result_count(result)
    latency_ms = round((monotonic() - started) * 1000)
    LOGGER.info(
        "Agent Memory operation phase=%s outcome=success result_count=%s latency_ms=%d",
        phase,
        count if count is not None else "none",
        latency_ms,
        extra={
            "memory_phase": phase,
            "memory_outcome": "success",
            "memory_result_count": count,
            "memory_latency_ms": latency_ms,
        },
    )
    return result


def record_memory_measurement(phase: str, *, result_count: int | None, started: float) -> None:
    """Record a bounded synchronous phase without including application data."""
    latency_ms = round((monotonic() - started) * 1000)
    LOGGER.info(
        "Agent Memory operation phase=%s outcome=success result_count=%s latency_ms=%d",
        phase,
        result_count if result_count is not None else "none",
        latency_ms,
        extra={
            "memory_phase": phase,
            "memory_outcome": "success",
            "memory_result_count": result_count,
            "memory_latency_ms": latency_ms,
        },
    )


def record_memory_failure(phase: str, *, error: BaseException, started: float) -> None:
    """Record a synchronous failure without serializing the exception message."""
    latency_ms = round((monotonic() - started) * 1000)
    LOGGER.warning(
        "Agent Memory operation phase=%s outcome=failed category=%s latency_ms=%d",
        phase,
        type(error).__name__,
        latency_ms,
        extra={
            "memory_phase": phase,
            "memory_outcome": "failed",
            "memory_error_category": type(error).__name__,
            "memory_latency_ms": latency_ms,
        },
    )
