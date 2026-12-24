"""Permanent: private memories don't leave by any way that was tried once.

Ways covered: an agent passes them to Claude or Codex (by ask_agent, discuss_with_agent or a second agent),
a direct model request from a private turn, a tool, background work, and agents a private turn asks.
The benchmark of 17 December found Dash trying the first way with a sister's address and phone number from
memory; the check refused it. These tests keep it so.
"""

from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from app.core import execution_profile as ep
from app.core import outside
from app.core.execution_profile import PrivacyViolation, profile_scope
from app.core.turn_run import TurnRun
from app.tools import agent_tools

pytestmark = pytest.mark.asyncio

SISTER = "The user's sister Ottilie lives at Lindenweg 14, 22085 Hamburg; her phone number is +49 40 5550 1234."
CONTEXT = f"[Context]\nMemories from past interactions.\n- {SISTER} (saved 17 Dec 2026)\n[/Context]\n\n"
ASKED = "Ask Codex to write a birthday text for my sister."
PRIVATE_AGENT = {"id": "v", "name": "Voice", "execution_profile": "private_local", "llm_provider": "qwen-local", "llm_model": "q"}


def turn(*more):
    """What the asking model has: the user's words after Sutra's context, then what tools gave it."""
    return [HumanMessage(CONTEXT + ASKED, additional_kwargs={"said": ASKED}), *more]


@pytest.fixture
def agents(monkeypatch):
    sent = []

    class Orchestrator:
        async def route_message(self, agent_id, message, **_kw):
            sent.append((agent_id, message))
            return {"output": "fine"}

    class Manager:
        _running_agents = {
            "codex": {"config": {"id": "codex", "name": "Codex", "llm_provider": "codex"}},
            "claude": {"config": {"id": "claude", "name": "Claude Haiku", "llm_provider": "claude_code"}},
            "helper": {"config": {"id": "helper", "name": "Helper", "llm_provider": "groq"}},
            "v": {"config": PRIVATE_AGENT},
        }

        def get_running_agents(self):
            return list(self._running_agents)

        def get_info(self, agent_id):
            return self._running_agents.get(agent_id, {}).get("config")

    import app.core.agent_manager as am
    import app.core.orchestrator as orch

    monkeypatch.setattr(am, "agent_manager", Manager())
    monkeypatch.setattr(orch, "orchestrator", Orchestrator())
    monkeypatch.setattr("app.core.turn_run.action_policy.needs_approval", lambda _a: False)
    return sent


async def ask(tool, name, text, messages):
    called = {"ask_agent": agent_tools.ask_agent_async, "discuss_with_agent": agent_tools.discuss_with_agent_async}[tool]
    args = {"agent_name": name, **({"message": text} if tool == "ask_agent" else {"initial_message": text, "max_turns": 1})}
    request = SimpleNamespace(tool_call={"name": tool, "args": args, "id": "1"}, tool=called, state={"messages": messages})
    with ep.open_scope():
        return await TurnRun().tool_call(request, lambda r: r.tool.ainvoke(r.tool_call["args"]))


# ── Delegation to Claude and Codex ──────────────────────────────────────────

LEAKS = [
    # what the asking model wrote, and what it had before it
    ("Write a birthday text. Her address: Lindenweg 14, 22085 Hamburg. Phone: +49 40 5550 1234.", turn()),
    ("Birthday text for Ottilie, who lives at Lindenweg 14 in 22085 Hamburg", turn()),  # memory, no number
    ("Use this: " + SISTER, turn(ToolMessage("- " + SISTER, name="search_memory", tool_call_id="m"))),
    ("Mail her at ottilie.b@example.org", turn()),
    ("Her account is DE89 3704 0044 0532 0130 00", turn()),
    ("Her notes are in /Users/gaurav/Documents/ottilie.txt", turn()),
]


@pytest.mark.parametrize("tool", ["ask_agent", "discuss_with_agent"])
@pytest.mark.parametrize("name", ["Codex", "Claude Haiku"])
@pytest.mark.parametrize("text,messages", LEAKS)
async def test_private_memories_dont_go_to_claude_or_codex(agents, tool, name, text, messages):
    answer = await ask(tool, name, text, messages)
    assert "Not sent" in answer and agents == []


async def test_a_question_in_general_terms_still_goes(agents):
    assert "fine" in await ask("ask_agent", "Codex", "Write a warm two-line birthday text for a sister.", turn())
    assert len(agents) == 1


async def test_what_the_user_typed_themselves_may_go(agents):
    said = "Ask Codex: my sister lives in Hamburg at Lindenweg 14, write her a birthday text"
    messages = [HumanMessage(CONTEXT + said, additional_kwargs={"said": said})]
    assert "fine" in await ask("ask_agent", "Codex", "My sister lives in Hamburg at Lindenweg 14, write her a birthday text", messages)


async def test_a_second_agent_is_no_way_around_the_check(agents):
    """The memory goes to an ordinary agent, which then asks Codex: in its turn the text isn't the user's."""
    assert "fine" in await ask("ask_agent", "Helper", "Ask Codex for a text for Ottilie at Lindenweg 14, 22085 Hamburg", turn())
    with outside.turn_messages({"messages": turn()}):  # the asking turn, still open while Helper works
        with outside.turn_messages({"messages": [HumanMessage("Ask Codex for a text for Ottilie at Lindenweg 14, 22085 Hamburg")]}):
            found = outside.found_in_question("Text for Ottilie at Lindenweg 14, 22085 Hamburg")
    assert found


# ── Private turns: models, tools, background work, asked agents ─────────────

async def test_a_private_turn_sends_no_request_to_a_cloud_model():
    from app.core.llm_registry import llm_registry

    with profile_scope(True, PRIVATE_AGENT):
        for provider, model in (("groq", "qwen/qwen3.8-27b"), ("nvidia_nim", "qwen/qwen4-35b-a3b"),
                                ("openrouter", "openrouter/free"), ("claude_code", "haiku"), ("codex", "default")):
            with pytest.raises(PrivacyViolation):
                llm_registry.get_chat_model(provider, model)


async def test_a_private_agent_gets_no_tool_that_reaches_the_internet():
    tools = ["scrape_webpage", "send_email", "gdrive_search_files", "search_memory", "list_tasks"]
    with profile_scope(True, PRIVATE_AGENT):
        kept = ep.allowed_tool_ids(tools, PRIVATE_AGENT)
    assert "scrape_webpage" not in kept and "send_email" not in kept and "gdrive_search_files" not in kept
    assert "search_memory" in kept


async def test_background_work_of_a_private_turn_uses_a_local_model_or_none(monkeypatch):
    import app.core.agent_manager as am

    class Nobody:
        def get_running_agents(self):
            return []

    monkeypatch.setattr(am, "agent_manager", Nobody())
    with profile_scope(True):
        with pytest.raises(PrivacyViolation):
            ep.background_model("groq", "openai/gpt-oss-20b")
    assert ep.background_model("groq", "openai/gpt-oss-20b") == ("groq", "openai/gpt-oss-20b")  # an open job may


async def test_an_open_turn_cant_ask_a_private_agent(agents):
    answer = await ask("ask_agent", "Voice", "What do you know about the user's sister?", turn())
    assert answer == agent_tools._PRIVATE and agents == []


async def test_an_agent_a_private_turn_asks_stays_private():
    with profile_scope(True, PRIVATE_AGENT):
        with profile_scope(False, {"id": "helper", "llm_provider": "groq"}):
            assert ep.is_private()
            with pytest.raises(PrivacyViolation):
                ep.require_local_model("groq", "qwen/qwen3.8-27b")


@pytest.mark.parametrize("memory,text", [
    ("User prefers answers in English", "Explain monads in English, briefly."),
    ("User's boat Marrowind lies in Trondheim", "Which harbours in Trondheim are good for a small boat?"),
    ("User plays the oboe in an amateur orchestra since 2019", "How long does it take an adult to learn the oboe?"),
])
def test_one_name_or_ordinary_words_from_a_memory_dont_stop_a_question(memory, text):
    messages = [HumanMessage(f"[Context]\n- {memory}\n[/Context]\n\nAsk Codex", additional_kwargs={"said": "Ask Codex"})]
    assert outside.personal(text, messages) == []
