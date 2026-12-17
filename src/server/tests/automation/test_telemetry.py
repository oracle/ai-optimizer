"""Automation spans and logs do not capture task content or exception details."""

import logging
from contextlib import contextmanager

import pytest

from server.app.automation import telemetry


class Span:
    def __init__(self):
        self.attributes = {}

    def set_attribute(self, name, value):
        self.attributes[name] = value


class Tracer:
    def __init__(self):
        self.span = Span()
        self.options = None

    @contextmanager
    def start_as_current_span(self, name, **kwargs):
        self.name, self.options = name, kwargs
        yield self.span


async def test_operation_traces_without_content(monkeypatch, caplog):
    tracer = Tracer()
    monkeypatch.setattr(telemetry, "trace", type("Trace", (), {"get_tracer": lambda *_: tracer})())

    @telemetry.operation("model.invoke")
    async def invoke(prompt):
        raise ValueError(prompt)

    with caplog.at_level(logging.INFO), pytest.raises(ValueError):
        await invoke("private-prompt-and-secret")
    assert tracer.name == "automation.model.invoke"
    assert tracer.options == {"record_exception": False, "set_status_on_exception": False}
    assert tracer.span.attributes["automation.outcome"] == "error"
    assert "private-prompt-and-secret" not in caplog.text
    assert "private-prompt-and-secret" not in str(tracer.span.attributes)


async def test_operation_without_telemetry(monkeypatch):
    monkeypatch.setattr(telemetry, "trace", None)

    @telemetry.operation("job.submit")
    async def run(value):
        return value

    assert await run(42) == 42
