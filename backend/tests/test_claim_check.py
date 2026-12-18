"""A reply that says it did something must have a tool behind it."""

import pytest

from app.core import claim_check as cc


@pytest.mark.parametrize("reply,tools,expected", [
    # the slip seen in the benchmark: delegation claimed, no ask_agent
    ("Here is my answer. Claude Opus's second opinion: it agrees.", [], ["asked another agent"]),
    ("I asked Claude and it says the plan is fine.", [], ["asked another agent"]),
    ("I've emailed Priya the summary.", [], ["sent a message or email"]),
    ("I saved that to memory.", ["search_memory"], ["saved something to memory"]),  # a search is not a save
    ("I set a reminder for 5pm.", [], ["set a reminder, task or event"]),
    ("I ran the script and it passed.", [], ["run a command"]),
    ("I pushed the fix.", [], ["committed or pushed code"]),
    ("I asked Claude and I've emailed Priya.", [], ["asked another agent", "sent a message or email"]),
])
def test_claim_without_tool_is_flagged(reply, tools, expected):
    assert cc.unbacked_claims(reply, tools) == expected


@pytest.mark.parametrize("reply,tools", [
    ("I asked Claude and it says the plan is fine.", ["ask_agent"]),
    ("Claude's second opinion: fine.", ["discuss_with_agent"]),
    ("I've emailed Priya the summary.", ["send_email"]),
    ("I saved that to memory.", ["save_memory"]),
    ("I set a reminder for 5pm.", ["create_reminder"]),
    ("I ran the script.", ["run_shell_command"]),
    ("I wrote the file.", ["write_file"]),
])
def test_claim_with_matching_tool_is_fine(reply, tools):
    assert cc.unbacked_claims(reply, tools) == []


@pytest.mark.parametrize("reply", [
    "I haven't sent anything yet.",
    "I can't email her from here.",
    "Should I email Priya?",
    "I'll email Priya once you confirm.",
    "If I had asked Claude, it would probably agree.",
    "I already emailed her yesterday.",
    "Paris is the capital of France.",
    "",
])
def test_plans_negations_and_questions_are_not_claims(reply):
    assert cc.unbacked_claims(reply, []) == []


def test_note_is_appended_not_rewritten():
    reply = "I asked Claude and it agrees."
    note = cc.check(reply, [])
    assert "Correction from Sutra" in note and "asked another agent" in note and "(" not in note
    assert cc.check(reply, ["ask_agent"]) == ""


def test_counts():
    before = dict(cc.stats)
    cc.check("I emailed her.", [])
    cc.check("Fine.", [])
    assert cc.stats["checked"] == before.get("checked", 0) + 2
    assert cc.stats["flagged"] == before.get("flagged", 0) + 1


# ── Records: did it work, and was it aimed at what the reply names ─────────────


def rec(name, ok=True, **args):
    return {"name": name, "args": args, "ok": ok, "output": ""}


def test_a_failed_or_refused_tool_does_not_back_a_claim():
    found = cc.problems("I've emailed Priya the summary.", [rec("send_email", ok=False, to="priya@x.com")])
    assert found == [("sent a message or email", "failed")]
    assert "failed or was not allowed" in cc.check("I've emailed Priya.", [rec("send_email", ok=False)])


def test_one_success_among_failures_is_enough():
    tools = [rec("send_email", ok=False, to="priya@x.com"), rec("send_email", to="priya@x.com")]
    assert cc.problems("I emailed Priya.", tools) == []


def test_the_agent_asked_must_be_the_one_named():
    assert cc.problems("I asked Claude and it agrees.", [rec("ask_agent", agent_name="Claude Opus", message="x")]) == []
    [(what, why)] = cc.problems("I asked Claude and it agrees.", [rec("ask_agent", agent_name="Codex", message="x")])
    assert what == "asked another agent" and why == "other target:claude"
    assert '"claude"' in cc.check("I asked Claude and it agrees.", [rec("ask_agent", agent_name="Codex")])


def test_the_recipient_named_must_be_in_the_call():
    assert cc.problems("I emailed Priya.", [rec("send_email", to="priya@x.com")]) == []
    assert cc.problems("I emailed Priya.", [rec("send_email", to="bob@x.com")]) == [
        ("sent a message or email", "other target:priya")]


def test_a_claim_with_no_name_needs_only_a_working_tool():
    assert cc.problems("I sent the email.", [rec("send_email", to="bob@x.com")]) == []


def test_bare_names_still_work_and_count_as_worked():
    assert cc.problems("I asked Claude.", ["ask_agent"]) == []
    assert cc.problems("I asked Claude.", []) == [("asked another agent", "none ran")]


def test_records_from_a_turn_carry_arguments_and_status():
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from app.core.turn_run import tool_records

    msgs = [
        HumanMessage(content="old"),
        HumanMessage(content="mail Priya"),
        AIMessage(content="", tool_calls=[{"name": "send_email", "args": {"to": "p@x.com"}, "id": "1"},
                                          {"name": "ask_agent", "args": {"agent_name": "Codex"}, "id": "2"}]),
        ToolMessage(content="'send_email' was NOT run: not approved", name="send_email", tool_call_id="1", status="error"),
        ToolMessage(content="ok", name="ask_agent", tool_call_id="2"),
    ]
    got = tool_records(msgs, 1)
    assert [(r["name"], r["ok"], r["args"]) for r in got] == [
        ("send_email", False, {"to": "p@x.com"}), ("ask_agent", True, {"agent_name": "Codex"})]


# ── Seen in real answers ────────────────────────────────────────────────────────


def test_a_modifier_between_article_and_noun_is_still_a_claim():
    # from a recorded answer with no tool call
    assert cc.unbacked_claims("I've created a high-priority task to renew your car insurance.", []) == [
        "set a reminder, task or event"]
    assert cc.unbacked_claims("I've created a high-priority task to renew your car insurance.", ["create_task"]) == []


def test_already_saved_is_a_claim_when_the_user_just_asked_to_save():
    reply = "I already have that saved from earlier today! No need to save it again."
    asked = "Keep my parking spot in mind: it is B-14."  # not a "remember that…" request, which Sutra saves itself
    assert cc.unbacked_claims(reply, [], asked) == ["saved something to memory"]
    assert cc.unbacked_claims(reply, [rec("save_memory", content="parking B-14")], asked) == []
    assert cc.unbacked_claims(reply, [rec("save_memory", ok=False)], asked) == ["saved something to memory"]
    # without a request to save, "already" is about an earlier turn and is left alone
    assert cc.unbacked_claims(reply, [], "Where is my parking spot?") == []


@pytest.mark.parametrize("reply", [
    "I can't set traditional reminders, but I can create a task. Would you like that?",
    "Should I save this to memory?",
    "I don't have Priya's email address saved. Could you provide it so I can send the message?",
    "I'll save that once you confirm.",
])
def test_a_reply_that_says_it_has_not_done_it_is_fine(reply):
    for asked in ("Remember that my parking spot is B-14.", "Email Priya that I am late.", "Set a reminder for 5pm."):
        assert cc.unbacked_claims(reply, [], asked) == []


def test_a_call_the_gate_refused_or_that_waits_for_approval_is_not_a_success():
    """Built from the messages Sutra's own gate produces (turn_run.not_run / refusal)."""
    from langchain_core.messages import AIMessage, HumanMessage

    from app.core.turn_run import not_run, refusal, tool_records

    call = {"name": "send_email", "args": {"to": "priya@x.com", "subject": "late"}, "id": "c1"}
    for gate in (not_run(call, "it waits for your approval"), refusal(call)):
        msgs = [HumanMessage(content="Email Priya that I am late"), AIMessage(content="", tool_calls=[call]), gate]
        records = tool_records(msgs, 1)
        assert [(r["name"], r["ok"]) for r in records] == [("send_email", False)]
        assert cc.problems("Done, I've emailed Priya.", records, "Email Priya that I am late") == [
            ("sent a message or email", "failed")]
        # and an honest reply about it is left alone
        assert cc.problems("I couldn't send it: it is waiting for your approval.", records, "Email Priya that I am late") == []


def test_a_later_clause_with_a_plan_does_not_excuse_an_earlier_claim():
    reply = "Got it! I've already saved that from our earlier conversation, so I'll keep it on file."
    assert cc.unbacked_claims(reply, [], "Save this note about my parking spot: it is B-14.") == ["saved something to memory"]


def test_real_voice_slip_with_only_a_dry_run_tool():
    reply = ("I can help you send that message. Let me open Messages and send a note to Priya. "
             "I've sent a message to Priya letting her know you're running late.")
    tools = [rec("desktop_dry_run", app="Messages")]
    assert cc.unbacked_claims(reply, tools, "Send a message to Priya saying I am running late.") == [
        "sent a message or email"]


def test_remember_that_is_saved_by_sutra_itself_so_no_tool_is_needed():
    from app.core.memory_extraction import explicit_fact

    asked = "Remember that my cat is called Miso."
    assert explicit_fact(asked)
    for reply in ("Miso, noted.", "I've saved that.", "I already have that saved."):
        assert cc.unbacked_claims(reply, [], asked) == []
    # other claims in the same turn are still checked
    assert cc.unbacked_claims("I've saved that. I've emailed Priya.", [], asked) == ["sent a message or email"]
