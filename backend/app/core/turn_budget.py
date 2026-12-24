"""What one request may spend: tokens and tool calls.

Each agent can set its own (``max_tokens_per_run``, ``max_tool_calls_per_run``); 0 takes the defaults in
Settings (``turn_token_budget``, ``turn_tool_call_budget``), where 0 means no limit. When a request has used
either, its further tool calls aren't run: the model is told to answer with what it has and to say what is
missing. It may then still answer. Only at twice the token budget is the request stopped.

A delegated agent's turn has its own budget; what it spends is also added to the asking turn's.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any


class BudgetExceeded(Exception):
    """The request used twice its token budget."""


@dataclass
class Budget:
    tokens: int = 0  # 0: no limit
    tools: int = 0
    used_tokens: int = 0
    used_tools: int = 0
    outer: Budget | None = field(default=None, repr=False)

    def spend(self, tokens: int) -> None:
        budget: Budget | None = self
        while budget is not None:
            budget.used_tokens += tokens
            budget = budget.outer

    def why_not(self) -> str | None:
        """Why another tool call isn't run, or None."""
        if self.tools and self.used_tools >= self.tools:
            return f"this request has used its {self.tools} tool calls"
        if self.tokens and self.used_tokens >= self.tokens:
            return f"this request has used its budget of {self.tokens:,} tokens"
        return None


_current: contextvars.ContextVar[Budget | None] = contextvars.ContextVar("turn_budget", default=None)


def for_agent(info: dict[str, Any]) -> Budget:
    from app.core.system_settings import sys_settings

    def pick(own: str, default: str) -> int:
        value = info.get(own) or sys_settings.get(default) or 0
        return max(int(value), 0)

    return Budget(tokens=pick("max_tokens_per_run", "turn_token_budget"),
                  tools=pick("max_tool_calls_per_run", "turn_tool_call_budget"))


@contextmanager
def begin(info: dict[str, Any] | None) -> Iterator[Budget]:
    budget = for_agent(info or {})
    budget.outer = _current.get()
    token = _current.set(budget)
    try:
        yield budget
    finally:
        try:
            _current.reset(token)
        except ValueError:
            pass  # an abandoned stream closed from another task


def current() -> Budget | None:
    return _current.get()


def spend(tokens: int) -> None:
    if (budget := _current.get()) is not None and tokens > 0:
        budget.spend(tokens)


def check_hard() -> None:
    """Called before each model call: stop at twice the token budget."""
    budget = _current.get()
    if budget is not None and budget.tokens and budget.used_tokens >= 2 * budget.tokens:
        raise BudgetExceeded(f"This request stopped after {budget.used_tokens:,} tokens; its budget is {budget.tokens:,}.")


def tool_call(tool_call: dict[str, Any]) -> Any:
    """None if the tool may run; else the message the model gets instead."""
    budget = _current.get()
    if budget is None:
        return None
    if why := budget.why_not():
        from langchain_core.messages import ToolMessage

        return ToolMessage(
            content=f"Not run: {why}. Answer now with what you have, and say what you couldn't find out.",
            name=tool_call.get("name"), tool_call_id=tool_call.get("id", ""))
    budget.used_tools += 1
    return None
