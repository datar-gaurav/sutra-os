"""One agent turn that can be retried without repeating its tools.

The graph keeps a checkpoint, in memory and only for this turn. After a failed
model call, a retry (on the same model or a fallback) continues from the saved
messages, so tool results are kept. If a tool itself was interrupted, nobody can
know whether it took effect, so the turn stops instead.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from app.core import evaluation, turn_budget
from app.core import action_policy, gate_stats
from app.core.chat_models import EmptyCompletionError
from app.core.execution_profile import PrivacyViolation, outside_limit
from app.core.outside import turn_messages
from app.core.read_only_tools import is_read_only


class UnsafeToRetry(RuntimeError):
    """Retrying could run a tool a second time."""


class NeedsApproval(UnsafeToRetry):
    """The run stops until a person has answered these questions."""

    def __init__(self, ids: set[str]):
        super().__init__("waiting for approval")
        self.ids = ids


class NotStarted(RuntimeError):
    """A tool gave up before doing anything, so it is certain that nothing happened. Says why."""


def mark_tool_error(error: BaseException, tool: str) -> None:
    """Remember that a tool raised this, whatever library the error comes from."""
    try:
        error.sutra_tool = tool
    except AttributeError:
        pass


def refusal(call: dict) -> ToolMessage:
    return ToolMessage(content=f"'{call['name']}' isn't allowed in this turn. It was not run.", name=call["name"],
                       tool_call_id=call["id"], status="error")


def not_run(call: dict, reason: str) -> ToolMessage:
    return ToolMessage(content=f"'{call['name']}' was NOT run: {reason}. Don't claim that it was done.",
                       name=call["name"], tool_call_id=call["id"], status="error")


def lookup_failed(call: dict, error: Exception) -> ToolMessage:
    """A failed lookup changed nothing, so the turn goes on and the model can say what it couldn't see."""
    from app.core.redact import redact_text

    return ToolMessage(content=f"'{call['name']}' couldn't look this up: {redact_text(str(error) or type(error).__name__)[:300]}. "
                               "Say so if it matters; don't guess what it would have shown.",
                       name=call["name"], tool_call_id=call["id"], status="error")


def count(request: Any, action: action_policy.Action, outcome: str) -> None:
    """For the dashboard. A tool that doesn't exist may be named after something private."""
    if request.tool is not None:
        gate_stats.count(action.tool, action.kind, outcome)


@contextmanager
def inside_tool(request: Any):
    """What a tool sets off (another agent, a workflow) wasn't typed by a person."""
    with action_policy.caller_scope(), action_policy.origin_scope(action_policy.AUTONOMOUS), turn_messages(getattr(request, "state", None)):
        yield


class TurnRun:
    acted = False  # a tool that may have effects was started

    def __init__(self):
        self.saver = InMemorySaver()
        self._config = {"configurable": {"thread_id": uuid.uuid4().hex}}
        self._started = False

    async def tool_call(self, request: Any, execute: Any) -> Any:
        """Wraps each tool call; see app/core/runs/turn.py for durable runs."""
        name = request.tool_call["name"]
        action = action_policy.describe(name, request.tool_call["args"])
        if outside_limit(name):
            count(request, action, "refused")
            return refusal(request.tool_call)
        if evaluation.holds(name):
            return evaluation.recorded(request.tool_call)
        if request.tool is not None and (declined := turn_budget.tool_call(request.tool_call)) is not None:
            return declined
        if not action_policy.needs_approval(action):
            count(request, action, "allowed")
        elif request.tool is not None:
            if action_policy.enforced():
                count(request, action, "refused")
                # Only a durable run can stop and wait for a person.
                return not_run(request.tool_call, "it needs the user's approval, which only a durable task can ask for")
            action_policy.note_audit(action)
        self.acted = self.acted or request.tool is not None and not is_read_only(name)
        try:
            with inside_tool(request):
                return await execute(request)
        except NotStarted as e:
            return not_run(request.tool_call, str(e))
        except PrivacyViolation:
            raise
        except Exception as e:
            if request.tool is not None and is_read_only(name):
                return lookup_failed(request.tool_call, e)
            mark_tool_error(e, name)
            raise

    def config(self, **extra: Any) -> dict[str, Any]:
        return {**self._config, **extra}

    def start_over(self, **extra: Any) -> dict[str, Any]:
        """Config for a run that shares nothing with the earlier attempts."""
        self._config = {"configurable": {"thread_id": uuid.uuid4().hex}}
        return self.config(**extra)

    async def may_start_over(self, executor: Any) -> bool:
        """False while a tool was interrupted: starting over could run it a second time."""
        if not hasattr(executor, "aget_state"):
            return True
        return "tools" not in (await executor.aget_state(self._config)).next

    async def starting_messages(self, messages: list[BaseMessage]) -> list[BaseMessage]:
        """The turn's messages up to the user's question; a continued run returns its saved ones."""
        return messages

    async def next_input(self, executor: Any, messages: list[BaseMessage]) -> dict | None:
        """What to invoke ``executor`` with: the messages, or None to continue."""
        if getattr(executor, "acts_outside_graph", False) and action_policy.enforced():
            raise UnsafeToRetry("this agent's model runs as a command-line agent, whose actions can't be approved one by one")
        if not self._started:
            self._started = True
            return {"messages": messages}
        if not hasattr(executor, "aget_state"):  # a CLI agent or a chain without tools
            if getattr(executor, "acts_outside_graph", False):
                raise UnsafeToRetry("the CLI agent may already have made changes")
            return {"messages": messages}
        state = await executor.aget_state(self._config)
        if not state.values.get("messages"):
            return {"messages": messages}
        if "tools" in state.next:
            raise UnsafeToRetry("a tool was interrupted and may already have taken effect")
        return None

    async def tools_done(self, executor: Any, messages: list[BaseMessage]) -> list[str]:
        """Names of the tools that have returned in this turn."""
        if not hasattr(executor, "aget_state"):
            return []
        state = await executor.aget_state(self._config)
        return tool_names(state.values.get("messages") or [], len(messages))

    async def tool_records_done(self, executor: Any, messages: list[BaseMessage]) -> list[dict]:
        """Like ``tools_done``, with each tool's arguments and whether it worked."""
        if not hasattr(executor, "aget_state"):
            return []
        state = await executor.aget_state(self._config)
        return tool_records(state.values.get("messages") or [], len(messages))


def tool_records(messages: list[BaseMessage], already: int) -> list[dict]:
    """What each tool of this turn was called with and whether it worked: name, args, ok, output."""
    asked: dict[str, dict] = {}
    for m in messages[already:]:
        for call in m.tool_calls if isinstance(m, AIMessage) else []:
            asked[call["id"]] = call.get("args") or {}
    return [{"name": m.name or "a tool", "args": asked.get(m.tool_call_id, {}), "ok": m.status != "error",
             "output": message_text(m)[:2000]}
            for m in messages[already:] if isinstance(m, ToolMessage)]


def tool_names(messages: list[BaseMessage], already: int) -> list[str]:
    return list(dict.fromkeys(m.name or "a tool" for m in messages[already:] if isinstance(m, ToolMessage)))


def message_text(message: BaseMessage) -> str:
    """The text of one message as it was streamed, without separators."""
    if isinstance(message.content, str):
        return message.content
    return "".join(b if isinstance(b, str) else b.get("text", "") if b.get("type") == "text" else ""
                   for b in message.content)


def reply_text(messages: list[BaseMessage], already: int) -> str:
    """The turn's last non-empty reply. Skips the history, which holds older replies."""
    for msg in reversed(messages[already:]):
        if isinstance(msg, AIMessage) and msg.content:
            if isinstance(msg.content, list):
                text = "\n".join(
                    b.get("text", "") for b in msg.content if isinstance(b, dict) and b.get("type") == "text"
                )
            else:
                text = str(msg.content)
            if text.strip():
                return text
    return ""


def no_reply(tools: list[str]) -> tuple[str, bool]:
    """(message, is_error) for a turn in which the model wrote nothing."""
    if tools:
        return f"The model gave no summary, but these tools ran: {', '.join(tools)}. They were not repeated.", False
    return "The model returned an empty answer, and no tools ran. Please try again.", True


def failure_text(error: BaseException, tools: list[str]) -> str:
    """Error text that says what already happened, so it isn't asked for twice."""
    text = str(error) or type(error).__name__
    return f"{text} (already done in this turn: {', '.join(tools)})" if tools else text


__all__ = ["EmptyCompletionError", "NeedsApproval", "TurnRun", "UnsafeToRetry", "failure_text", "mark_tool_error", "message_text", "no_reply", "reply_text", "tool_names", "tool_records"]
