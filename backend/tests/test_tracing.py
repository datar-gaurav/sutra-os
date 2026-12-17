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
