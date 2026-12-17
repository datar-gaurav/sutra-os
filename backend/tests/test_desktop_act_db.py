"""S8.2: what is done on the Mac was approved with Touch ID, exactly so, once; and Sutra signs it.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_desktop_act_db.py
"""

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import select, text, update

from app.config import settings
from app.core import action_approvals as approvals
from app.core import action_policy as policy
from app.core import desktop
from app.core.execution_profile import profile_scope
from app.models.action_approval import ActionApproval
from app.models.agent_run import AgentRun
from app.models.desktop import DesktopRequest
from tests import runs_support as rs
from tests.test_action_approvals_db import SEND, Mac, done, gate, script  # noqa: F401
from tests.test_approval_paths_db import paths  # noqa: F401
from tests.test_runs_db import env, new, say, until  # noqa: F401

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")
SECRET = "Divorce papers 4711"
OPEN = {"action": "open_document", "app": "Preview", "path": f"/Users/me/{SECRET}.pdf"}
FRONT = {"action": "bring_forward", "app": "Preview"}


@pytest.fixture
async def desk(paths, monkeypatch):  # noqa: F811
    async with paths.db() as db:
        await db.execute(text("TRUNCATE desktop_requests"))
        await db.commit()
    monkeypatch.setattr(settings, "desktop_mode", "on")
    monkeypatch.setattr(settings, "secret_key", "k" * 40)
    yield paths


async def approved(e, steps, how="touch", use=True):
    """As far as the gate brings it: a run whose call was approved and is starting."""
    run_id, key = (await new()).id, hashlib.sha256(json.dumps(steps).encode()).hexdigest()
    action = policy.describe("desktop_act", {"steps": steps})

    async def check():
        async with e.db() as db:
            run = await db.get(AgentRun, run_id, with_for_update=True)
            run.private = True
            out = await approvals.check(db, run, key, action)
            await db.commit()
            return out

    waiting = (await check()).waiting_for
    async with e.db() as db:
        a = await db.get(ActionApproval, waiting)
        await db.execute(update(AgentRun).where(AgentRun.id == run_id).values(status="waiting_approval"))
        await db.commit()
    assert a.touch_id and a.kind == policy.DESKTOP
    mac = await Mac().register()
    if how == "touch":
        await approvals.decide(a.id, rs.USER, True, a.digest, via=approvals.SCREEN, **mac.sign(a))
    if use:
        assert (await check()).go
    return run_id, key, mac


async def act(steps, call, origin=policy.TYPED, private=True):
    with profile_scope(private), policy.origin_scope(origin):
        return await desktop.act(rs.USER, rs.AGENT, steps, call)


def opened(envelope):
    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(desktop.public_key()["public_key"]))
    key.verify(base64.b64decode(envelope["signature"]), b"sutra-desktop-v2\n" + envelope["signed"].encode())
    return json.loads(envelope["signed"])


def says(message, *outcomes, acted=True, reason=None):
    return desktop.Answer.model_validate({"version": 1, "digest": message["digest"], "acted": acted, "steps": [
        {"kind": "harmless", "way": "native", "reason": reason, "outcome": o} for o in outcomes]})


async def test_the_mac_can_check_all_of_it_by_itself(desk):
    run, key, mac = await approved(desk, [OPEN, FRONT])
    rid = await act([OPEN, FRONT], (run, key))
    message = opened(await desktop.take(rs.USER))
    assert message["id"] == rid and message["steps"] == [OPEN, FRONT] and message["profile"] == "private_local"
    a = message["approval"]
    assert hashlib.sha256(a["text"].encode()).hexdigest() == a["digest"]
    said = json.loads(a["text"])
    assert said["tool"] == "desktop_act" and said["arguments"] == {"steps": [OPEN, FRONT]} and said["run"] == run
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    mac.key.public_key().verify(base64.b64decode(a["signature"]), f"sutra-approve-v1\n{a['id']}\n{a['digest']}\n{a['expires_at']}".encode(),
                                ec.ECDSA(hashes.SHA256()))
    assert await desktop.answered(rs.USER, rid, says(message, "done", "done"))
    told = await desktop.done(rid)
    assert "1. open_document in Preview: done" in told and SECRET not in told
    async with desk.db() as db:
        row = await db.get(DesktopRequest, rid)
    assert (row.status, row.content) == ("done", None)


async def test_the_signature_covers_every_word(desk, monkeypatch):
    run, key, _ = await approved(desk, [OPEN])
    await act([OPEN], (run, key))
    envelope = await desktop.take(rs.USER)
    with pytest.raises(InvalidSignature):
        opened(envelope | {"signed": envelope["signed"].replace("Preview", "Finder")})
    before = desktop.public_key()
    assert before == desktop.public_key() and len(before["code"]) == 8
    monkeypatch.setattr(settings, "secret_key", "other" * 10)
    assert desktop.public_key() != before


@pytest.mark.parametrize("case", ["not approved", "not used", "other steps", "other order", "other run", "twice", "automation", "cloud",
                                  "typing", "off", "dry run", "null field", "web page"])
async def test_nothing_is_asked_without_exactly_this_approval(desk, monkeypatch, case):
    steps = {"typing": [{"action": "type_text", "app": "TextEdit", "window": "a", "control": "b", "text": "c"}],
             "null field": [OPEN | {"window": None}]}.get(case, [OPEN, FRONT])
    if case == "not approved":
        run, key = (await new()).id, "0" * 64
    else:
        run, key, _ = await approved(desk, steps, use=case != "not used")
    kw = {"automation": {"origin": policy.AUTONOMOUS}, "cloud": {"private": False}}.get(case, {})
    asked = {"other steps": [OPEN], "other order": [FRONT, OPEN]}.get(case, steps)
    if case == "twice":
        await act(steps, (run, key))
    if case in ("off", "dry run"):
        monkeypatch.setattr(settings, "desktop_mode", case.replace(" ", "_"))
    if case == "web page":  # approved without a finger can't happen; if it did, there would be no signature to send
        async with desk.db() as db:
            await db.execute(update(ActionApproval).values(signature=None, decided_via="session"))
            await db.commit()
    with pytest.raises(desktop.Refused):
        await act(asked, ((await new()).id if case == "other run" else run, key), **kw)
    async with desk.db() as db:
        assert len((await db.execute(select(DesktopRequest))).all()) == (case == "twice")


async def test_a_web_page_or_a_screen_cant_approve_it(desk):
    run, _, _ = await approved(desk, [OPEN], how="none", use=False)
    [a] = await approvals.list_open(rs.USER, run)
    for via in (approvals.SESSION, approvals.SCREEN, approvals.API_KEY, approvals.TELEGRAM):
        with pytest.raises(approvals.Denied, match="Touch ID"):
            await approvals.decide(a.id, rs.USER, True, a.digest, via=via)


async def test_how_it_can_end(desk):
    async def begun():
        run, key, _ = await approved(desk, [OPEN, FRONT])
        rid = await act([OPEN, FRONT], (run, key))
        return rid, opened(await desktop.take(rs.USER))

    async def late():
        async with desk.db() as db:
            await db.execute(text("UPDATE desktop_requests SET expires_at = clock_timestamp() - interval '31 seconds'"))
            await db.commit()

    rid, message = await begun()
    assert not await desktop.answered(rs.USER, rid, says(message, "done", "done", acted=False))
    assert await desktop.answered(rs.USER, rid, says(message, "not_done", "not_done", acted=False, reason="changed"))
    with pytest.raises(desktop.Refused, match="did nothing: the target changed"):
        await desktop.done(rid)
    rid, message = await begun()
    await late()  # it answers after the deadline, but it has acted
    assert await desktop.answered(rs.USER, rid, says(message, "done", "unknown"))
    with pytest.raises(desktop.Unknown):
        await desktop.done(rid)
    rid, message = await begun()
    assert await desktop.stop(rs.USER) == 0  # begun on the Mac: only the Mac can say how it ended
    await late()
    with pytest.raises(desktop.Unknown):
        await desktop.done(rid)
    run, key, _ = await approved(desk, [FRONT])
    rid = await act([FRONT], (run, key))
    await late()
    with pytest.raises(desktop.Refused, match="didn't take"):  # never fetched: certainly nothing happened
        await desktop.done(rid)
    assert await desktop.take(rs.USER) is None


async def test_a_dry_run_cant_claim_to_have_acted(desk):
    with profile_scope(True), policy.origin_scope(policy.TYPED):
        rid = await desktop.ask(rs.USER, rs.AGENT, [OPEN])
    taken = await desktop.take(rs.USER)
    assert taken["mode"] == "dry_run" and not await desktop.answered(rs.USER, rid, says(taken, "done"))


async def test_approval_is_needed_also_while_the_gate_only_logs(gate, monkeypatch):  # noqa: F811
    monkeypatch.setitem(policy._LISTED, "send_note", policy.DESKTOP)
    monkeypatch.setattr(policy, "mode", lambda: "audit")
    script(gate, [SEND, say("sent")])
    await gate.executor()
    run = await new()
    await until(run, "waiting_approval")
    [a] = await approvals.list_open(rs.USER, run.id)
    assert a.touch_id and done(gate) == []


async def test_dry_runs_never_count_as_real_use(desk):
    async def add(n, mode, status, days):
        async with desk.db() as db:
            for _ in range(n):
                db.add(DesktopRequest(user_id=rs.USER, agent_id="a", mode=mode, status=status, app="Notes", actions="bring_forward",
                                      kind="change", steps=1, digest="0" * 64, expires_at=datetime.now(timezone.utc),
                                      created_at=datetime.now(timezone.utc) - timedelta(days=days)))
            await db.commit()

    await add(30, "dry_run", "planned", 20)
    await add(2, "act", "refused", 20)
    await add(1, "act", "unknown", 20)
    found = await desktop.usage(rs.USER)
    assert found["dry_run"]["counted"] == 30 and found["act"]["counted"] == 0 and found["act"]["requests"] == 3
    assert found["real_use_still_needed"] == {"requests": 20, "days": 14}
    await add(3, "act", "done", 5)
    found = await desktop.usage(rs.USER)
    assert found["act"]["counted"] == 3 and found["real_use_still_needed"] == {"requests": 17, "days": 9}
    assert (await desktop.usage("somebody else"))["dry_run"]["requests"] == 0
