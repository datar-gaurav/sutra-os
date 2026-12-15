"""Priority between interactive turns and background model work.

A local model server may have a single slot, so one background request makes the
user wait for all of it. Interactive turns therefore announce themselves here:

  - background jobs (app/core/job_runner.py) start only after a quiet period and
    are cancelled, then rescheduled, when a turn begins;
  - background agent runs (schedules, triggers) wait at each model call until no
    turn is active. They are never cancelled, because their tools may already
    have had effects. With BACKGROUND_INTERRUPT_INFERENCE, a model call in
    progress is dropped and sent again later; tools are unaffected.

The gate is per process, which matches how Sutra runs (one API process).
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager

_background: contextvars.ContextVar[bool] = contextvars.ContextVar("background_work", default=False)


@contextmanager
def background_scope():
    """Mark model calls made in this block as background work."""
    token = _background.set(True)
    try:
        yield
    finally:
        _background.reset(token)


def background_task(func):
    """Decorator form of ``background_scope`` for async functions."""

    @functools.wraps(func)
    async def _run(*args, **kwargs):
        with background_scope():
            return await func(*args, **kwargs)

    return _run


def is_background() -> bool:
    return _background.get()


class PriorityGate:
    def __init__(self):
        self.active = 0
        self.background_runs = 0
        self._last_activity = time.monotonic()
        self._listeners: list[Callable[[], None]] = []
        self.interrupted = 0  # background model calls given up for a user

    def on_foreground(self, callback: Callable[[], None]) -> None:
        self._listeners.append(callback)

    def off_foreground(self, callback: Callable[[], None]) -> None:
        self._listeners.remove(callback)

    def _notify(self) -> None:
        for callback in list(self._listeners):
            callback()

    @contextmanager
    def turn(self):
        """Hold the model for one agent turn, interactive or background."""
        if is_background():
            self.background_runs += 1
            self._notify()  # agent runs outrank housekeeping jobs
            try:
                yield
            finally:
                self.background_runs -= 1
            return
        with self.foreground():
            yield

    @contextmanager
    def foreground(self):
        self.active += 1
        self._notify()
        try:
            yield
        finally:
            self.active -= 1
            self._last_activity = time.monotonic()

    def idle_seconds(self) -> float:
        """Time since the last interactive activity; 0 while a turn is active."""
        return 0.0 if self.active else time.monotonic() - self._last_activity

    async def wait_for_quiet(self, quiet: float, max_wait: float) -> bool:
        """Wait until interactive use has been quiet; False if ``max_wait`` passed."""
        deadline = time.monotonic() + max_wait
        while self.idle_seconds() < quiet:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.1)
        return True


priority_gate = PriorityGate()


NORMAL, WARNING, CRITICAL = 1, 2, 4


def memory_pressure_level() -> int:
    """macOS memory pressure (1 normal, 2 warning, 4 critical); 1 elsewhere."""
    if sys.platform != "darwin":
        return NORMAL
    import ctypes

    value, size = ctypes.c_int(0), ctypes.c_size_t(4)
    try:
        rc = ctypes.CDLL(None).sysctlbyname(
            b"kern.memorystatus_vm_pressure_level", ctypes.byref(value), ctypes.byref(size), None, 0
        )
    except (OSError, AttributeError):
        return NORMAL
    return value.value if rc == 0 and value.value else NORMAL
