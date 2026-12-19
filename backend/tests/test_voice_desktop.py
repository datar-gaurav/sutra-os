"""A spoken request about the Mac: its own switch, narrow tools, and nothing that speech can approve."""

import pytest
from pydantic import ValidationError

from app.api.routes.runs import RunRequest
from app.core import desktop
from app.core import execution_profile as ep
from app.core.runs.executor import _spoken_desktop

BOTH = ["desktop_dry_run", "desktop_act"]


def allowed(tools, **kw):
    with ep.tool_limit(tools, **kw):
        return ep.allowed_tool_ids(["list_tasks", "send_email", *BOTH], {})


def test_the_general_voice_list_still_only_reads():
    assert allowed(["list_tasks", "send_email", *BOTH]) == ["list_tasks"]  # neither desktop tool reads
    assert allowed([]) == [] and allowed(BOTH) == []


def test_a_request_about_the_mac_adds_exactly_the_two_tools_it_names():
    assert allowed(BOTH, desktop=True) == BOTH
    assert allowed(["list_tasks", "send_email", *BOTH], desktop=True) == ["list_tasks", *BOTH]  # mail still isn't there
    assert allowed(["desktop_dry_run"], desktop=True) == ["desktop_dry_run"]  # only what is named
    assert allowed([], desktop=True) == []
    assert allowed(None, desktop=True) == ["list_tasks", "send_email", *BOTH]  # None is no limit at all, as before


def test_a_limit_inside_it_still_only_tightens():
    with ep.tool_limit(BOTH, desktop=True), ep.tool_limit(["desktop_dry_run"]):
        assert ep.allowed_tool_ids(BOTH, {}) == []  # the inner one is the general kind: it reads or it isn't there
    with ep.tool_limit(BOTH, desktop=True), ep.tool_limit(["desktop_dry_run"], desktop=True):
        assert ep.allowed_tool_ids(BOTH, {}) == ["desktop_dry_run"]


def spoken(**kw):
    return {"agent_id": "a", "message": "open it", "input_mode": "voice", "tool_allowlist": BOTH, "desktop_request": True, **kw}


def test_the_request_is_only_valid_when_spoken_finished_and_from_the_person():
    assert RunRequest(**spoken(desktop_home="/Users/me")).desktop_request
    for bad in ({"tentative": True, "tool_allowlist": None}, {"background": True}, {"untrusted": True}, {"input_mode": "text"},
                {"tool_allowlist": ["desktop_dry_run"]}, {"tool_allowlist": []}, {"tool_allowlist": None},
                {"desktop_home": "/etc"}, {"desktop_home": "/Users/a/../b"}, {"desktop_home": "/Users/me/Documents"}):
        with pytest.raises(ValidationError):
            RunRequest(**spoken(**bad))
    with pytest.raises(ValidationError):
        RunRequest(agent_id="a", message="x", desktop_home="/Users/me")  # a home without a request


def test_a_stored_request_is_checked_again_when_it_runs():
    base = {"desktop_request": True, "input_mode": "voice"}
    assert _spoken_desktop(base)
    for bad in ({"tentative": True}, {"untrusted": True}, {"background": True}, {"input_mode": "text"}, {"desktop_request": False}):
        assert not _spoken_desktop({**base, **bad})
    assert not _spoken_desktop({})


def test_the_model_is_told_to_ask_and_that_speech_approves_nothing():
    said = desktop.voice_guidance("/Users/me")
    for part in ("/Users/me", "do not guess", "Touch ID", "saying yes aloud approves nothing", "desktop_dry_run first"):
        assert part in said or part.lower() in said.lower()
    assert "isn't known" in desktop.voice_guidance(None)


def test_a_tool_can_tell_how_its_turn_began_but_what_it_sets_off_cannot():
    from app.core import action_policy as policy
    from app.core.turn_run import inside_tool

    assert policy.turn_origin() == policy.AUTONOMOUS  # code that doesn't say counts as running on its own
    for began in (policy.TYPED, policy.SPOKEN, policy.AUTONOMOUS):
        with policy.origin_scope(began), inside_tool(object()):
            assert policy.origin() == policy.AUTONOMOUS and policy.turn_origin() == began
            with inside_tool(object()):  # an agent that the tool called, running its own tools
                assert policy.turn_origin() == policy.AUTONOMOUS
            assert policy.turn_origin() == began
        assert policy.turn_origin() == policy.AUTONOMOUS
    with policy.origin_scope(policy.SPOKEN):
        assert policy.turn_origin() == policy.SPOKEN


def test_a_reply_cant_say_it_looked_or_opened_without_the_tool_having_worked():
    from app.core.claim_check import problems

    looked = "The dry run confirms the file exists and can be opened in Preview."
    opened = "I've opened the report in Preview."
    assert problems(looked, []) == [("checked something on the Mac", "none ran")]
    assert problems(looked, ["desktop_dry_run"]) == []
    assert problems(opened, ["desktop_dry_run"]) == [("opened something on the Mac", "none ran")]  # looking isn't opening
    assert problems(opened, [{"name": "desktop_act", "args": {}, "ok": False, "output": ""}]) == [("opened something on the Mac", "failed")]
    assert problems(opened, ["desktop_dry_run", "desktop_act"]) == []
    for said in ("It can be opened in Preview once you approve it with Touch ID.", "Approve it, and then I'll open it in Preview.",
                 "Should I open it in Preview?", "Which file do you mean?", "I can't open that file."):
        assert problems(said, []) == [], said


def test_a_desktop_turn_is_not_told_it_can_do_nothing():
    from app.core.orchestrator import _turn_hint

    assert _turn_hint() == ""  # an unlimited turn has no hint at all
    with ep.tool_limit(BOTH, desktop=True):
        said = _turn_hint()
    assert "Apart from the two Mac tools" in said and "Never say that you did it" not in said and "for real" in said
    with ep.tool_limit(BOTH):  # the general voice list: no desktop tools, so the old words
        assert "can't send, save, create, change or delete anything. If asked to" in _turn_hint()
    with ep.tool_limit([], desktop=True):
        assert "Apart from the two Mac tools" not in _turn_hint()
    assert not ep.desktop_turn()
