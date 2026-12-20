"""The read-only personal tools for the spoken assistant: what gates them, and that they only read."""

from app.core.execution_profile import capability_granted, tool_capability
from app.core.read_only_tools import READ_ONLY
from app.tools.personal_tools import PERSONAL_TOOL_IDS, create_personal_tools

PERSONAL_DATA = PERSONAL_TOOL_IDS - {"list_agents", "recent_activity"}
PRIVATE = {"id": "a", "execution_profile": "private_local", "capabilities": {}}


def test_every_personal_tool_only_reads():
    assert PERSONAL_TOOL_IDS <= READ_ONLY


def test_personal_data_needs_its_own_capability():
    assert {tool_capability(t) for t in PERSONAL_DATA} == {"personal_read"}
    assert tool_capability("list_agents") == "local_search"
    assert tool_capability("recent_activity") == "local_search"


def test_a_private_agent_does_not_hold_it_by_default():
    assert not capability_granted(PRIVATE, "personal_read")
    assert capability_granted({**PRIVATE, "capabilities": {"personal_read": True}}, "personal_read")
    # holding it grants nothing else
    assert not capability_granted({**PRIVATE, "capabilities": {"personal_read": True}}, "external_network")


def test_the_tools_that_exist_are_exactly_the_ids_listed():
    assert {t.name for t in create_personal_tools("a")} == PERSONAL_TOOL_IDS


def test_the_first_try_can_ask_for_no_thinking(monkeypatch):
    from app.core.chat_models import SutraChatOpenAI

    llm = SutraChatOpenAI(model="m", api_key="k", base_url="http://localhost:1/v1", thinking_control="chat_template_kwargs")
    default = next(iter(llm._attempts({}, None)))[0]
    llm.thinking_override = "off"
    assert next(iter(llm._attempts({}, None)))[0] == "off"
    assert default in ("on", "off", "default")
