"""Priority between interactive turns and background model work.

A local model server may have a single slot, so one background request makes the
user wait for all of it. Interactive turns therefore announce themselves here:

  - background jobs (app/core/job_runner.py) start only after a quiet period and
    are cancelled, then rescheduled, when a turn begins;
  - background agent runs (schedules, triggers) wait at each model call until no
    turn is active. They are never cancelled, because their tools may already
    have had effects. With BACKGROUND_INTERRUPT_INFERENCE, a model call in
    progress is dropped and sent again later; tools are unaffected.

Only turns that use a model on this machine count. A turn says which model it has got
(``Turn.uses``); one on a hosted model doesn't hold up local work, however long it is.

The gate is per process, which matches how Sutra runs (one API process).
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import sys
import threading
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


class Turn:
    """One agent turn. It holds local work back from when it has a local model until it ends or moves to a hosted one."""

    def __init__(self, gate: PriorityGate):
        self._gate, self._held, self._over = gate, None, False

    def uses(self, local: bool) -> None:
        if local and self._held is None and not self._over:
            self._held = self._gate.foreground() if not is_background() else self._gate._background_run()
            self._held.__enter__()
        elif not local:
            self._release()

    def _release(self) -> None:
        held, self._held = self._held, None
        if held is not None:
            held.__exit__(None, None, None)

    def end(self) -> None:
        self._over = True
        self._release()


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
    def turn(self, local: bool | None = True):
        """One agent turn, interactive or background. ``None``: which model it uses will be said later."""
        turn = Turn(self)
        if local is not None:
            turn.uses(local)
        try:
            yield turn
        finally:
            turn.end()

    @contextmanager
    def _background_run(self):
        self.background_runs += 1
        self._notify()  # agent runs outrank housekeeping jobs
        try:
            yield
        finally:
            self.background_runs -= 1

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


_ASK_EVERY, _BELIEVE_FOR = 5.0, 60.0  # seconds
_told: dict[str, float] = {"level": NORMAL, "at": float("-inf"), "asked": float("-inf")}


def _ask_keeper(url: str) -> None:
    import json
    import urllib.request

    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{url.rstrip('/')}/status", timeout=3) as answer:
            _told.update(level=int(json.load(answer)["memory_pressure"]), at=time.monotonic())
    except (OSError, ValueError, KeyError, TypeError):
        pass  # what it said last holds for a minute


def _pressure_from_keeper() -> int:
    """What the model keeper said last. Asks again in the background, so nobody waits for it."""
    from app.config import settings
    from app.core.execution_profile import is_local_url

    if not is_local_url(settings.model_keeper_url):
        return NORMAL
    now = time.monotonic()
    if now - _told["asked"] >= _ASK_EVERY:
        _told["asked"] = now
        threading.Thread(target=_ask_keeper, args=(settings.model_keeper_url,), daemon=True).start()
    return int(_told["level"]) if now - _told["at"] < _BELIEVE_FOR else NORMAL


def memory_pressure_level() -> int:
    """macOS memory pressure (1 normal, 2 warning, 4 critical), in Docker as the model keeper reports it; 1 if unknown."""
    if sys.platform != "darwin":
        return _pressure_from_keeper()
    import ctypes

    value, size = ctypes.c_int(0), ctypes.c_size_t(4)
    try:
        rc = ctypes.CDLL(None).sysctlbyname(
            b"kern.memorystatus_vm_pressure_level", ctypes.byref(value), ctypes.byref(size), None, 0
        )
    except (OSError, AttributeError):
        return NORMAL
    return value.value if rc == 0 and value.value else NORMAL
