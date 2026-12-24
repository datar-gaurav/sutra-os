"""Chat models for servers Sutra can tune: Ollama and OpenAI-compatible ones.

Each model call is guarded here rather than in the agent graph, because
repeating a call at this level can never repeat a tool:

  - thinking is switched per request (app/core/thinking.py);
  - a completion with neither text nor a tool call is retried once without
    thinking, then raises EmptyCompletionError;
  - optionally, a background call gives the model up when the user needs it and
    is sent again afterwards.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from langchain_ollama import ChatOllama
from langchain_openai import ChatOpenAI

from app.core import thinking
from app.core.priority import is_background, priority_gate

logger = logging.getLogger(__name__)

_REASONED = "_sutra_reasoned"
_MAX_INTERRUPTIONS = 3  # then finish, so a busy user can't starve background work
_QUIET_SECONDS, _MAX_WAIT_SECONDS = 3.0, 300.0


class EmptyCompletionError(RuntimeError):
    """The model returned neither text nor a tool call, twice."""


def _has_output(message: Any) -> bool:
    if getattr(message, "tool_call_chunks", None) or getattr(message, "tool_calls", None) \
            or getattr(message, "invalid_tool_calls", None):
        return True
    content = message.content
    if isinstance(content, str):
        return bool(content.strip())
    return any(isinstance(b, str) and b.strip() or isinstance(b, dict) and (b.get("text") or "").strip()
               for b in content)


def _pop_reasoned(message: Any) -> bool:
    """True if this message shows the model reasoned. Removes our own marker."""
    marked = bool(message.additional_kwargs.pop(_REASONED, None))
    content = message.content
    return marked or bool(message.additional_kwargs.get("reasoning_content")) \
        or isinstance(content, str) and "<think>" in content


async def _yielding(make_call):
    """Await ``make_call()``, interrupting it whenever an interactive turn starts."""
    from app.core.system_settings import sys_settings

    if not is_background() or not sys_settings.get("background_interrupt_inference"):
        return await make_call()
    for _ in range(_MAX_INTERRUPTIONS):
        started = asyncio.Event()
        priority_gate.on_foreground(started.set)
        call = asyncio.ensure_future(make_call())
        try:
            while not call.done():
                waiter = asyncio.ensure_future(started.wait())
                await asyncio.wait({call, waiter}, return_when=asyncio.FIRST_COMPLETED)
                waiter.cancel()
                if not call.done() and priority_gate.active:
                    break
                started.clear()  # another background run announced itself
        finally:
            priority_gate.off_foreground(started.set)
            if not call.done():
                call.cancel()  # closes the request, which frees the slot
                await asyncio.gather(call, return_exceptions=True)
        if not call.cancelled():
            return call.result()
        priority_gate.interrupted += 1
        await priority_gate.wait_for_quiet(_QUIET_SECONDS, _MAX_WAIT_SECONDS)
    return await make_call()


class _GuardedChat:
    """Mixed in before a LangChain chat model class."""

    def _model_name(self) -> str:
        return getattr(self, "model_name", None) or self.model

    def _with_thinking(self, kwargs: dict[str, Any], mode: str) -> dict[str, Any]:
        raise NotImplementedError

    def _with_more_tokens(self, kwargs: dict[str, Any], stop: list[str] | None) -> dict[str, Any]:
        raise NotImplementedError

    def _attempts(self, kwargs: dict[str, Any], stop: list[str] | None):
        """(mode, kwargs) for the first try, then for the retry after an empty answer."""
        # A short, structured answer (a router's one-word pick) can ask for no thinking from the first try.
        mode = self.thinking_override or thinking.mode_for(self._model_name(), bool(kwargs.get("tools")))
        yield mode, self._with_thinking(kwargs, mode)
        # Either thinking used up the tokens or the server won't stop it: do both.
        thinking.count(self._model_name(), "empty_retried")
        logger.warning("%s returned an empty completion; retrying once without thinking", self._model_name())
        yield "off", self._with_more_tokens(self._with_thinking(kwargs, "off"), stop)

    def _give_up(self):
        thinking.count(self._model_name(), "empty_failed")
        raise EmptyCompletionError(f"{self._model_name()} returned an empty answer twice")

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        hold_all = is_background()  # an interrupted call must leave no partial output
        for mode, call_kwargs in self._attempts(kwargs, stop):
            held, reasoned, answered = [], False, False
            if hold_all:
                async def _collect(call_kwargs=call_kwargs):
                    return [c async for c in super(_GuardedChat, self)._astream(messages, stop=stop, **call_kwargs)]

                chunks = await _yielding(_collect)
                for chunk in chunks:
                    reasoned |= _pop_reasoned(chunk.message)
                    answered |= _has_output(chunk.message)
                thinking.observe(self._model_name(), mode, reasoned)
                if answered:
                    for chunk in chunks:
                        if run_manager:
                            await run_manager.on_llm_new_token(chunk.text, chunk=chunk)
                        yield chunk
                    return
                continue
            async for chunk in super()._astream(messages, stop=stop, run_manager=None, **call_kwargs):
                reasoned |= _pop_reasoned(chunk.message)
                held.append(chunk)
                answered = answered or _has_output(chunk.message)
                if answered:  # nothing is passed on until there is something to show
                    ready, held = held, []
                    for c in ready:
                        if run_manager:
                            await run_manager.on_llm_new_token(c.text, chunk=c)
                        yield c
            thinking.observe(self._model_name(), mode, reasoned)
            if answered:
                return
        self._give_up()

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        for mode, call_kwargs in self._attempts(kwargs, stop):
            async def _call(call_kwargs=call_kwargs):
                return await super(_GuardedChat, self)._agenerate(messages, stop=stop, **call_kwargs)

            result = await _yielding(_call)
            message = result.generations[0].message
            thinking.observe(self._model_name(), mode, _pop_reasoned(message))
            if _has_output(message):
                return result
        self._give_up()

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        mode = thinking.mode_for(self._model_name(), bool(kwargs.get("tools")))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **self._with_thinking(kwargs, mode))


class SutraChatOpenAI(_GuardedChat, ChatOpenAI):
    """ChatOpenAI for an OpenAI-compatible server."""

    thinking_control: str = "none"
    thinking_override: str | None = None

    def _with_thinking(self, kwargs, mode):
        if mode == "default" or self.thinking_control != "chat_template_kwargs":
            return kwargs
        body = dict(kwargs.get("extra_body") or self.extra_body or {})
        body["chat_template_kwargs"] = {**body.get("chat_template_kwargs", {}), "enable_thinking": mode == "on"}
        return {**kwargs, "extra_body": body}

    def _with_more_tokens(self, kwargs, stop):
        return {**kwargs, "max_tokens": max(2 * (self.max_tokens or 0), 512)} if self.max_tokens else kwargs

    def _convert_chunk_to_generation_chunk(self, chunk, default_chunk_class, base_generation_info):
        out = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        delta = (((chunk.get("choices") or [{}])[0]) or {}).get("delta") or {}
        if out is not None and (delta.get("reasoning_content") or delta.get("reasoning")):
            out.message.additional_kwargs[_REASONED] = "1"
        return out

    def _create_chat_result(self, response, generation_info=None):
        result = super()._create_chat_result(response, generation_info)
        data = response if isinstance(response, dict) else response.model_dump()
        for choice, generation in zip(data.get("choices") or [], result.generations, strict=False):
            message = choice.get("message") or {}
            if message.get("reasoning_content") or message.get("reasoning"):
                generation.message.additional_kwargs[_REASONED] = "1"
        return result


class SutraChatOllama(_GuardedChat, ChatOllama):
    """ChatOllama with the same guards."""

    thinking_control: str = "ollama"
    thinking_override: str | None = None

    def _with_thinking(self, kwargs, mode):
        if mode == "default" or self.thinking_control == "none":
            return kwargs
        return {**kwargs, "reasoning": mode == "on"}

    def _with_more_tokens(self, kwargs, stop):
        if not self.num_predict or self.num_predict < 0:
            return kwargs
        # ChatOllama takes "options" as the complete set, so start from its own.
        options = kwargs.get("options") or self._chat_params([], stop)["options"]
        return {**kwargs, "options": {**options, "num_predict": max(2 * self.num_predict, 512)}}
