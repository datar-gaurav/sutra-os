"""Describes to the model only the tools that a turn seems to need.

An agent with 45 tools sends 7,300 tokens of descriptions with every question, more than some
providers accept in a minute. Such an agent gets the tools that fit the question, and the names
of the others with ``open_tools``, which adds the ones it names to the next request.

This only decides what is described. What the agent may do is decided where the tools are built
and when one is called, in both cases for all of them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.tools import BaseTool, StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_tool

OPEN_TOOLS = "open_tools"
MANY = 3000  # tokens of descriptions from which on it's worth it
ROOM = 1200  # tokens for the tools that fit the question
_ALWAYS = ("ask_agent", "search_memory", "save_memory")
# Verbs that half of the tools share say nothing about which one is meant.
_COMMON = frozenset("get list read create make run start update send set find show open write file text data with from and the "
                    "for this that what when where please could would".split())


def size(tool: BaseTool) -> int:
    return _size(tool.name, json.dumps(convert_to_openai_tool(tool)))


@lru_cache(maxsize=1024)
def _size(name: str, described: str) -> int:
    return len(described) // 4 + 1


def _words(text: str) -> set[str]:
    found = {w.rstrip("s") for w in re.findall(r"[a-z]{3,}", text.lower().replace("_", " "))}
    return found - {c.rstrip("s") for c in _COMMON}


def _fit(tool: BaseTool, wanted: set[str]) -> int:
    name = _words(tool.name)
    inside = sum(1 for w in wanted if len(w) > 4 and any(w in n and w != n for n in name))  # "drive" in "gdrive"
    return 3 * (len(name & wanted) + inside) + min(len(_words(tool.description[:300]) & wanted), 2)


def _asked_for(messages: Sequence[BaseMessage]) -> list[str]:
    """Tools that were opened or used since the last question or shortly before it."""
    names: list[str] = []
    for m in messages[-30:]:
        for call in m.tool_calls if isinstance(m, AIMessage) else []:
            given = call["args"].get("names") if call["name"] == OPEN_TOOLS else [call["name"]]
            names.extend(n for n in (given if isinstance(given, list) else [given]) if isinstance(n, str))
    return list(dict.fromkeys(names))


def choose(tools: Sequence[BaseTool], messages: Sequence[BaseMessage]) -> list[BaseTool]:
    """The tools to describe in the next request, in their usual order."""
    asked = set(_asked_for(messages))
    questions = [str(m.content) for m in messages if isinstance(m, HumanMessage)][-2:]
    wanted = _words(" ".join(questions)[-4000:])
    chosen = {t.name for t in tools if t.name in asked or t.name in _ALWAYS or t.name == OPEN_TOOLS}
    room = ROOM
    for fit, tool in sorted(((_fit(t, wanted), t) for t in tools if t.name not in chosen), key=lambda x: -x[0]):
        if fit < 2 or size(tool) > room:
            continue
        room -= size(tool)
        chosen.add(tool.name)
    return [t for t in tools if t.name in chosen]


def _opener(names: list[str]) -> BaseTool:
    async def _open(names: list[str]) -> str:
        known = [n for n in names if n in everything]
        unknown = [n for n in names if n not in everything]
        return " ".join(filter(None, (
            f"Ready to call now: {', '.join(known)}." if known else "",
            f"There is no tool named {', '.join(unknown)}." if unknown else "")))

    everything = set(names)
    return StructuredTool.from_function(
        coroutine=_open, name=OPEN_TOOLS,
        description="You have more tools than the ones described here. Call this with the names of those you need, "
                    "and you can use them in your next step. Never say you can't do something that one of them does. "
                    f"Names: {', '.join(sorted(names))}")


def offered(llm: Any, tools: list[BaseTool]) -> tuple[Any, list[BaseTool]]:
    """What to build the graph with: the model, and every tool it may call."""
    if sum(size(t) for t in tools) < MANY:
        return llm, tools
    tools = [*tools, _opener([t.name for t in tools])]

    def _model(state: Any, _runtime: Any) -> Any:
        messages = state["messages"] if isinstance(state, dict) else state.messages
        return llm.bind_tools(choose(tools, messages))

    return _model, tools


def estimate(tools: list[BaseTool]) -> int:
    """Roughly how many tokens the tools add to a request."""
    whole = sum(size(t) for t in tools)
    always = sum(size(t) for t in tools if t.name in _ALWAYS)
    return whole if whole < MANY else always + ROOM // 2 + 350
