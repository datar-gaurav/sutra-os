"""A failure inside a traced block reaches the caller as it is, and tracing itself never breaks anything."""

import contextlib

import pytest

from app.core import tracing


class Flow:
    def __init__(self, broken=""):
        self.broken, self.ended = broken, []

    @contextlib.contextmanager
    def start_span(self, name, attributes):
        if self.broken == "start":
            raise OSError("no server")
        try:
            yield "span"
        except BaseException as e:
            self.ended.append(type(e))
            raise
        else:
            self.ended.append(None)
        if self.broken == "end":
            raise OSError("no server")


@pytest.mark.parametrize("broken", ["", "start", "end"])
def test_only_the_callers_error_comes_out(monkeypatch, broken):
    flow = Flow(broken)
    monkeypatch.setattr(tracing, "_ENABLED", True)
    monkeypatch.setattr(tracing, "_mlflow", flow)
    with tracing.span("x") as s:
        assert s == (None if broken == "start" else "span")
    with pytest.raises(KeyError, match="mine"), tracing.span("x"):
        raise KeyError("mine")
    assert flow.ended == ([] if broken == "start" else [None, KeyError])


def test_tracing_reports_nothing_to_its_maker(monkeypatch):
    import os
    import sys
    import types

    seen = []
    fake = types.SimpleNamespace(
        set_tracking_uri=lambda u: seen.append(os.environ.get("MLFLOW_DISABLE_TELEMETRY")), set_experiment=lambda e: None,
        langchain=types.SimpleNamespace(autolog=lambda **k: None))
    monkeypatch.setitem(sys.modules, "mlflow", fake)
    monkeypatch.setenv("MLFLOW_DISABLE_TELEMETRY", "false")
    monkeypatch.setattr(tracing, "_ENABLED", False)
    monkeypatch.setattr(tracing, "_mlflow", None)
    monkeypatch.setattr(tracing.settings, "mlflow_enabled", True)
    tracing.init_tracing()
    assert seen == ["true"]
