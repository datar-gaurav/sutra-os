"""S1.5: a chat turn must not hold a pooled DB connection during inference."""

from types import SimpleNamespace

import pytest

from app.core import orchestrator as orch_mod
from app.core.orchestrator import Orchestrator


class FakeSession:
    """Tracks whether a connection would be checked out."""

    def __init__(self, fail_commit=False):
        self.holding = False
        self.fail_commit = fail_commit
        self.rolled_back = False

    async def execute(self, *_a, **_k):
        self.holding = True

    def add(self, _obj):
        self.holding = True

    async def commit(self):
        if self.fail_commit:
            raise RuntimeError("commit failed")
        self.holding = False

    async def rollback(self):
        self.rolled_back = True
        self.holding = False


class FakeExecutor:
    def __init__(self, db, error=None):
        self.db, self.error, self.held = db, error, []

    async def astream_events(self, *_a, **_k):
        self.held.append(self.db.holding)
        if self.error:
            raise self.error
        yield {"event": "on_chat_model_stream", "data": {"chunk": SimpleNamespace(content="hello")}}
        self.held.append(self.db.holding)


@pytest.fixture
def turn(monkeypatch):
    def _make(error=None):
        db = FakeSession()
        ex = FakeExecutor(db, error)
        o = Orchestrator()

        async def budget(_agent_id, db):
            await db.execute()

        async def memory(_agent_id, _q, db):
            await db.execute()
            return ""

        async def resolve(*_a, **_k):
            await db.execute()
            return ex, None, None, 24

        async def no_skills(*_a, **_k):
            return []

        monkeypatch.setattr(orch_mod.agent_manager, "get_info", lambda _id: {"id": "a"})
        monkeypatch.setattr(o, "_check_daily_token_budget", budget)
        monkeypatch.setattr(orch_mod, "_fetch_memory_context", memory)
        monkeypatch.setattr(o, "_route_skills", no_skills)
        monkeypatch.setattr(o, "_resolve_executor_for_request", resolve)
        return o, db, ex

    return _make


async def test_connection_released_during_and_after_stream(turn):
    o, db, ex = turn()
    chunks = [c async for c in o.stream_message("a", "hi", db=db)]
    assert chunks[-1]["type"] == "done"
    assert ex.held == [False, False]
    assert db.holding is False  # the trace write released it again


async def test_connection_released_after_model_error(turn):
    o, db, ex = turn(error=ValueError("boom"))
    chunks = [c async for c in o.stream_message("a", "hi", db=db)]
    assert chunks[-1]["type"] == "error"
    assert db.holding is False


async def test_connection_released_when_client_disconnects(turn):
    o, db, ex = turn()
    gen = o.stream_message("a", "hi", db=db)
    assert (await gen.__anext__())["type"] == "model"
    assert (await gen.__anext__())["type"] == "token"
    await gen.aclose()
    assert db.holding is False


async def test_failed_trace_rolls_back(turn):
    db = FakeSession(fail_commit=True)
    await Orchestrator()._save_trace(db, agent_id="a", input_message="x")
    assert db.rolled_back
