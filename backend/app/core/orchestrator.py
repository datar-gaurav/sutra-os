"""Orchestration engine — coordinates routing and agent-to-agent delegation."""

import asyncio
import json
import logging
import re
import time
from collections.abc import Collection
from datetime import datetime, timezone
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redact import redact_text
from app.core.execution_profile import (
    agent_is_private,
    capability_granted,
    desktop_turn,
    is_private,
    model_is_local,
    profile_scope,
    require_local_model,
    tools_limited,
    tracing_refusal,
)
from app.core.priority import Turn, priority_gate
from app.core.agent_manager import agent_manager
from app.core.callbacks import UsageCallbackHandler, spent
from app.core.circuit_breaker import CircuitOpenError, get_breaker
from app.core.prompt_cache import prompt_cache
from app.core.local_models import STARTING, must_start
from app.core import evaluation, turn_budget
from app.core.model_choice import alternatives, describe, first_choice, may_switch, switch_note, why
from app.core.model_errors import is_retriable, is_too_large
from app.core.retry import RetryConfig, retry_with_backoff
from app.core import claim_check, reasoning_leak
from app.core.turn_run import (
    EmptyCompletionError,
    TurnRun,
    NeedsApproval,
    UnsafeToRetry,
    failure_text,
    no_reply,
    reply_text,
    tool_names,
    tool_records,
)
from app.core.token_guard import (
    emergency_trim,
    estimate_messages_tokens,
    get_context_limit,
    trim_messages_to_fit,
)
from app.core.tracing import log_text, set_attrs, span
from app.core.watchdog import watchdog
from app.middleware.correlation import get_request_id

logger = logging.getLogger(__name__)


def _extract_text(content) -> str:
    """Normalize LangChain chunk content to a plain string.

    Some providers (e.g. Anthropic) emit content as a list of typed blocks
    rather than a bare string.  Concatenating a list to a str raises a
    TypeError, so we extract the text portions here.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            b.get("text", "") if isinstance(b, dict) else str(b) for b in content
        )
    return str(content) if content else ""


def _get_llm_retry() -> RetryConfig:
    """Build retry config from runtime settings."""
    from app.core.system_settings import sys_settings
    return RetryConfig(
        max_retries=sys_settings.get("llm_retry_max_retries"),
        base_delay=sys_settings.get("llm_retry_base_delay"),
        max_delay=sys_settings.get("llm_retry_max_delay"),
    )


def _turn_hint() -> str:
    """What the model has to know about how this turn was asked."""
    from app.core.thinking import VOICE, current_kind

    hints = []
    if current_kind(False) == VOICE:
        hints.append("The user is speaking and your answer is read aloud: use a few short plain sentences, "
                     "no lists, headings or markup.")
    if desktop_turn():
        hints.append("Apart from the two Mac tools you were given, you can't send, save, create, change or delete anything "
                     "in this conversation; say so if asked. Call a Mac tool for real, don't describe a call in words. "
                     "Say that something was checked or opened only if the tool answered that it was.")
    elif tools_limited():
        hints.append("In this conversation you can't send, save, create, change or delete anything. If asked to, "
                     "say that you can't do it here and that it needs a new typed conversation. "
                     "Never say that you did it.")
    return "\n".join(hints)


async def _fetch_memory_context(agent_id: str, query: str, db: AsyncSession) -> str:
    """Return a formatted string of critical, core, recalled and project memories."""
    from app.core.memory_service import MEMORY_NOTE, memory_service, origin

    # Fetched first and on its own: a failure below must not lose these, and a
    # failure here must not go unnoticed by the model.
    critical_ids: set[str] = set()
    critical_section = ""
    try:
        from app.core.project_memory_service import get_active_project

        async with db.begin_nested():  # an error here must not undo the saved message
            project_id = await get_active_project(db, agent_id)
            critical = await memory_service.get_critical(db, agent_id, project_id)
        critical_ids = {m.id for m in critical}
        if critical:
            critical_section = "Critical facts, always take these into account:\n" + "\n".join(
                f"- {m.content}" for m in critical
            )
    except Exception:
        logger.exception("Critical memories could not be loaded for agent %s", agent_id)
        critical_section = "The user's critical facts (such as allergies) could not be loaded. Say so if one could matter."

    try:

        # Run core memory fetch + recall search sequentially (same db session — no concurrent ops)
        core_memories = await memory_service.get_core_memories(db, agent_id)
        memories = await memory_service.search(db, query=query, agent_id=agent_id, limit=5, include_shared=True)

        core_memories = [m for m in core_memories if m.id not in critical_ids]
        memories = [m for m in memories if m.id not in critical_ids]
        sections: list[str] = [critical_section] if critical_section else []

        # Check for active project and fetch project context
        try:
            from app.core.project_memory_service import get_active_project, get_project_context
            active_project_id = await get_active_project(db, agent_id)
            if active_project_id:
                project_ctx = await get_project_context(db, active_project_id, query)
                if project_ctx:
                    sections.append(project_ctx)
        except Exception as e:
            logger.debug(f"Project context fetch failed: {e}")

        if core_memories:
            core_lines = [f"- {m.content}" for m in core_memories]
            sections.append("Core identity & knowledge:\n" + "\n".join(core_lines))
        if memories:
            recall_lines = [f"- {m.content} ({origin(m)})" for m in memories]
            sections.append(f"Memories from past interactions. {MEMORY_NOTE}\n" + "\n".join(recall_lines))

        return "\n\n".join(sections)
    except Exception as e:
        logger.warning("Memory fetch failed: %s", e)
        return critical_section


async def _release_connection(db: AsyncSession | None) -> None:
    """Commit, so the request's pooled DB connection is returned before inference.

    A session keeps its connection until its transaction ends. Holding one for
    a whole generation while usage tracking and reply saving each need a second
    one deadlocks the pool once as many turns run as it has connections. The
    session stays usable and takes a new connection on its next query.
    """
    if db is None:
        return
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def _fetch_attached_skills(agent_id: str, db: AsyncSession) -> list:
    """Fetch the agent's attached skills, hydrated with routing metadata.

    Returns a list of AttachedSkill, suitable for skill_router.route().
    """
    from app.models.skill import AgentSkill, Skill
    from app.skills.router import AttachedSkill, parse_trigger_embedding
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    try:
        result = await db.execute(
            select(AgentSkill)
            .options(selectinload(AgentSkill.skill))
            .where(
                AgentSkill.agent_id == agent_id,
                AgentSkill.is_active == True,  # noqa: E712
            )
            .order_by(AgentSkill.priority)
        )
        rows = result.scalars().all()
        attached: list[AttachedSkill] = []
        for row in rows:
            sk: Skill | None = row.skill
            if sk is None or not sk.is_active:
                continue
            attached.append(
                AttachedSkill(
                    slug=sk.slug,
                    name=sk.name,
                    description=sk.description or "",
                    always_load=bool(getattr(row, "always_load", False)),
                    config_overrides=row.config_overrides or {},
                    trigger_embedding=parse_trigger_embedding(sk.trigger_embedding),
                    routing_threshold=sk.routing_threshold,
                )
            )
        return attached
    except Exception as e:
        logger.debug(f"attached-skill fetch failed: {e}")
        return []


def can_switch(purpose_id: str | None, info: dict, failed: dict[tuple[str, str], str]) -> bool:
    """Whether the turn may go on with another model after this one failed."""
    if not may_switch():
        return False
    return bool(purpose_id) or bool(alternatives(info, failed))


async def others_can_answer(purpose_id: str, chosen: tuple[str, str], failed: Collection[tuple[str, str]], db: AsyncSession) -> bool:
    """Whether a later choice of this purpose is left, so that nobody needs to wait for this one."""
    from app.models.llm_purpose import LLMPurpose

    purpose = await db.get(LLMPurpose, purpose_id)
    slots = [(s["provider"], s["model"]) for s in purpose.get_slots()] if purpose else []
    left = slots[slots.index(chosen) + 1:] if chosen in slots else []
    return may_switch() and any(s not in failed and (not is_private() or model_is_local(*s)) for s in left)


class Orchestrator:
    """Main orchestration engine that routes messages to agents and manages delegation."""

    def _guard_token_limit(self, messages: list, agent_id: str) -> tuple[list, int]:
        """Estimate token count and trim messages if they exceed the model's context window.

        Returns (trimmed_messages, estimated_input_tokens).
        """
        info = agent_manager.get_info(agent_id)
        provider = info.get("llm_provider", "") if info else ""
        model = info.get("llm_model", "") if info else ""
        max_input_tokens = get_context_limit(provider, model)

        est = estimate_messages_tokens(messages)
        if est > max_input_tokens:
            logger.warning(
                f"Request ~{est} tokens exceeds limit {max_input_tokens} "
                f"for {provider}/{model}, trimming"
            )
            messages = trim_messages_to_fit(messages, max_input_tokens)
            est = estimate_messages_tokens(messages)
        from app.agents.factory import AgentShell, standing_tokens

        shell = agent_manager.get_shell(agent_id)
        return messages, est + (standing_tokens(shell) if isinstance(shell, AgentShell) else 0)

    async def _resolve_executor_for_request(
        self,
        agent_id: str,
        estimated_tokens: int,
        db: AsyncSession | None,
        exclude: set[tuple[str, str]] | None = None,
        purpose_override_id: str | None = None,
        loaded_skills: list | None = None,
        checkpointer: Any | None = None,
        tool_hook: Any | None = None,
    ) -> tuple[Any, str | None, str | None, int]:
        """Resolve executor for this turn — wraps the agent's shell with the
        skill overlay routed for this message.

        Returns: (executor, provider, model, refresh_interval_hours). The last is
        None for an agent without a purpose: nothing was reserved for its model.
        """
        from app.agents.factory import build_executor_for_turn

        info = agent_manager.get_info(agent_id)
        shell = agent_manager.get_shell(agent_id)
        if shell is None:
            return None, None, None, None

        purpose_id = purpose_override_id or (info.get("purpose_id") if info else None)

        if purpose_id and db is None:
            # Without this the agent's static model would answer, unnoticed.
            from app.db.session import async_session_factory

            async with async_session_factory() as own:
                return await self._resolve_executor_for_request(
                    agent_id, estimated_tokens, own, exclude, purpose_id, loaded_skills, checkpointer, tool_hook)

        if purpose_id:
            from app.core.llm_queue import acquire_model
            from app.core.llm_registry import llm_registry

            try:
                provider, model, refresh_hours = await acquire_model(
                    purpose_id, estimated_tokens, db, exclude=exclude
                )
            except Exception as e:
                raise RuntimeError(f"Smart routing failed: {e}") from e

            from app.core.cli_agent_executor import CLI_PROVIDERS, build_cli_executor, chat_only

            if provider in CLI_PROVIDERS and tools_limited() and not chat_only():
                raise RuntimeError("This turn may only use listed tools, which a command-line agent can't promise.")
            if provider in CLI_PROVIDERS:
                # Subscription-backed agent: the whole turn runs in the Claude
                # Code / Codex CLI on the host, not in a LangGraph ReAct graph.
                skill_blocks = "\n\n".join(s.body for s in (loaded_skills or []) if s.body)
                system_prompt = shell.base_prompt + ("\n\n" + skill_blocks if skill_blocks else "")
                executor = build_cli_executor(provider, agent_id, model, system_prompt)
                return executor, provider, model, refresh_hours

            llm = llm_registry.get_chat_model(
                provider=provider,
                model=model,
                temperature=info.get("temperature", 0.7),
                max_tokens=info.get("max_tokens", 4096),
                streaming=True,
                patient=not await others_can_answer(purpose_id, (provider, model), exclude or (), db),
            )
            executor = build_executor_for_turn(
                shell,
                loaded_skills=loaded_skills,
                llm_override=llm,
                provider_override=provider,
                model_override=model,
                checkpointer=checkpointer,
                tool_hook=tool_hook,
            )
            return executor, provider, model, refresh_hours

        # Legacy path: assemble per-turn executor from the cached shell
        # Covers an agent whose endpoint was moved off this machine, or whose
        # profile was tightened, after its model client was built.
        provider, model = info.get("llm_provider", ""), info.get("llm_model", "")
        require_local_model(provider, model)
        llm = None
        if (provider, model) in (exclude or ()):
            others = alternatives(info, exclude)
            if not others:
                raise RuntimeError("No other model is set for this agent")
            from app.core.llm_registry import llm_registry

            provider, model = others[0]
            llm = llm_registry.get_chat_model(
                provider=provider, model=model, temperature=info.get("temperature", 0.7),
                max_tokens=info.get("max_tokens", 4096), streaming=True,
            )
        executor = build_executor_for_turn(
            shell, loaded_skills=loaded_skills, llm_override=llm, provider_override=provider if llm else None,
            model_override=model if llm else None,
            checkpointer=checkpointer, tool_hook=tool_hook,
        )
        return executor, provider, model, None

    async def _route_skills(
        self,
        agent_id: str,
        message: str,
        db: AsyncSession | None,
    ) -> list:
        """Run the per-turn skill router for the given agent.

        Returns a list of LoadedSkill ready for build_executor_for_turn.
        Honors the global SKILL_ROUTING_ENABLED toggle and the per-agent
        skill_routing_enabled override.
        """
        from app.config import settings
        from app.skills.loader import load_skill_for_turn
        from app.skills.router import skill_router

        if db is None:
            return []
        attached = await _fetch_attached_skills(agent_id, db)
        if not attached:
            return []

        info = agent_manager.get_info(agent_id) or {}
        per_agent = info.get("skill_routing_enabled")
        routing_on = per_agent if per_agent is not None else bool(getattr(settings, "skill_routing_enabled", True))

        if not routing_on:
            # Load every attached skill (legacy "always load all" behavior)
            chosen_slugs = [a.slug for a in attached]
        else:
            decision = await skill_router.route(message, attached)
            chosen_slugs = decision.load_slugs
            logger.debug(
                f"skill route agent={agent_id} strategy={decision.strategy} "
                f"loaded={chosen_slugs} fallback={decision.fallback_used} "
                f"latency_ms={decision.latency_ms}"
            )

        # Hydrate to LoadedSkill, preserving each attachment's config_overrides
        by_slug = {a.slug: a for a in attached}
        loaded: list = []
        for slug in chosen_slugs:
            att = by_slug.get(slug)
            overrides = att.config_overrides if att else None
            ls = load_skill_for_turn(slug, overrides)
            if ls is not None:
                loaded.append(ls)
        return loaded

    async def route_message(
        self,
        agent_id: str,
        message: str,
        chat_history: list[dict] | None = None,
        db: AsyncSession | None = None,
        purpose_override_id: str | None = None,
        reply_channel: str | None = None,
        turn: TurnRun | None = None,
    ) -> dict[str, Any]:
        """Route a message to a specific agent and return the response.

        ``reply_channel`` names the outside service the caller will post the
        reply to, if any; agents on the private_local profile refuse those.
        """
        info = agent_manager.get_info(agent_id) or {}
        private = agent_is_private(info)
        if reply_channel and private:
            return {
                "output": f"This agent is private to its machine and can't reply through {reply_channel}.",
                "error": True,
            }
        with profile_scope(private, info), evaluation.scope(info), turn_budget.begin(info):
            refusal = tracing_refusal()
            if refusal:
                return {"output": refusal, "error": True}
            with priority_gate.turn(local=None) as place, watchdog.turn(agent_id):
                return await self._route_message_impl(
                    agent_id, message, chat_history, db, purpose_override_id=purpose_override_id, turn=turn, place=place,
                )

    async def _route_message_impl(
        self,
        agent_id: str,
        message: str,
        chat_history: list[dict] | None = None,
        db: AsyncSession | None = None,
        purpose_override_id: str | None = None,
        turn: TurnRun | None = None,
        place: Turn | None = None,
    ) -> dict[str, Any]:
        info = agent_manager.get_info(agent_id)
        if not info:
            return {
                "output": f"Agent {agent_id} is not running. Please start it first.",
                "error": True,
            }

        # Run budget check + memory fetch sequentially (same db session — no concurrent ops)
        memory_context = ""
        if db:
            budget_error = await self._check_daily_token_budget(agent_id, db)
            if budget_error:
                return {"output": budget_error, "error": True}
            if capability_granted(info, "memory_read"):
                memory_context = await _fetch_memory_context(agent_id, message, db)

        # Per-turn skill routing (honors SKILL_ROUTING_ENABLED + per-agent override)
        loaded_skills = await self._route_skills(agent_id, message, db)

        messages = self._build_messages(message, chat_history, memory_context)

        # Pre-request token guard
        messages, estimated_input_tokens = self._guard_token_limit(messages, agent_id)

        # Resolve executor (smart routing or legacy) with automatic fallback
        routed_provider = None
        routed_model = None
        refresh_hours = None
        purpose_id = purpose_override_id or info.get("purpose_id")
        wanted = await first_choice(info, purpose_id, db)
        excluded_models: dict[tuple[str, str], str] = {}  # and why each gave up
        counted: list[UsageCallbackHandler] = []  # one for each attempt
        last_runtime_error: Exception | None = None
        max_fallback_attempts = 5
        run = turn or TurnRun()  # lets retries and fallbacks continue after tools, not repeat them

        for attempt in range(max_fallback_attempts):
            try:
                executor, routed_provider, routed_model, refresh_hours = (
                    await self._resolve_executor_for_request(
                        agent_id, estimated_input_tokens, db,
                        exclude=set(excluded_models) or None,
                        purpose_override_id=purpose_override_id,
                        loaded_skills=loaded_skills,
                        checkpointer=run.saver,
                        tool_hook=run.tool_call,
                    )
                )
            except RuntimeError as e:
                # If a downstream call failed earlier, surface the real cause
                # instead of the router's generic "skipped (failed at runtime)".
                if last_runtime_error is not None:
                    return {
                        "output": f"{e} — underlying error: {last_runtime_error}",
                        "error": True,
                    }
                return {"output": str(e), "error": True}

            if not executor:
                return {
                    "output": f"Agent {agent_id} is not running. Please start it first.",
                    "error": True,
                }

            used = describe((routed_provider, routed_model), wanted, excluded_models)
            if place:
                place.uses(used["local"])
            if note := switch_note(used):
                logger.warning("Agent %s: %s", agent_id, note)

            cb = UsageCallbackHandler()
            counted.append(cb)
            config = run.config(callbacks=[cb], recursion_limit=self._get_recursion_limit(agent_id))

            # Check prompt cache for non-streaming requests
            msg_dicts = [{"role": "user" if isinstance(m, HumanMessage) else
                           "assistant" if isinstance(m, AIMessage) else "system",
                           "content": m.content} for m in messages]
            model_name = (
                f"{routed_provider}/{routed_model}" if routed_provider
                else self._get_model_name(agent_id)
            )
            # CLI agent turns act on files, so a cached reply would skip real work.
            cacheable = (
                attempt == 0
                and routed_provider not in ("claude_code", "codex")
                and prompt_cache.should_cache(msg_dicts)
            )
            if cacheable:
                cached = await prompt_cache.get(model_name, msg_dicts)
                if cached:
                    if db:
                        await self._save_trace(
                            db, agent_id=agent_id, input_message=message,
                            output_message=cached, latency_ms=0,
                            input_tokens=estimated_input_tokens,
                        )
                    watchdog.heartbeat(agent_id)
                    return {"output": cached, "intermediate_steps": [], "model": used}

            await _release_connection(db)

            # Get the circuit breaker for this agent's LLM provider
            from app.core.system_settings import sys_settings
            breaker = get_breaker(
                f"llm:{model_name}",
                failure_threshold=sys_settings.get("circuit_breaker_failure_threshold"),
                window_seconds=sys_settings.get("circuit_breaker_window_seconds"),
                cooldown_seconds=sys_settings.get("circuit_breaker_cooldown_seconds"),
            )

            start_ms = time.monotonic()
            try:
                async def _invoke():
                    return await executor.ainvoke(await run.next_input(executor, messages), config=config)

                result = await breaker.call(retry_with_backoff, _invoke, _get_llm_retry())

                output_messages = result.get("messages", [])
                ai_content = reasoning_leak.strip(reply_text(output_messages, len(messages)))
                no_text = not ai_content
                if no_text:
                    ai_content, failed = no_reply(tool_names(output_messages, len(messages)))
                    if failed:
                        raise EmptyCompletionError(ai_content)
                elif claim_check.enabled() and hasattr(executor, "aget_state"):  # a CLI agent acts outside the graph
                    ai_content += claim_check.check(ai_content, tool_records(output_messages, len(messages)), message)

                latency_ms = int((time.monotonic() - start_ms) * 1000)

                # Finalize usage tracking
                if refresh_hours is not None:
                    from app.core.llm_queue import finalize_usage
                    await finalize_usage(
                        routed_provider, routed_model,
                        estimated_input_tokens, cb.tokens_used or estimated_input_tokens,
                        refresh_hours,
                    )
                elif info:
                    # Legacy agent: record usage directly (no pre-reserve was done)
                    legacy_provider = info.get("llm_provider")
                    legacy_model = info.get("llm_model")
                    if legacy_provider and legacy_model:
                        from app.core.usage_tracker import record_usage
                        await record_usage(
                            legacy_provider, legacy_model,
                            cb.tokens_used or 0,
                        )

                if db:
                    await self._save_trace(
                        db, agent_id=agent_id, input_message=message,
                        output_message=ai_content, latency_ms=latency_ms,
                        **spent(counted, estimated_input_tokens),
                    )

                # Cache the response (if appropriate)
                if cacheable and not no_text and redact_text(ai_content) == ai_content:
                    await prompt_cache.set(model_name, msg_dicts, ai_content)

                # Record heartbeat for watchdog
                watchdog.heartbeat(agent_id)

                return {"output": ai_content, "intermediate_steps": [], "model": used}

            except CircuitOpenError as e:
                # Circuit open — try fallback if purpose-based
                if can_switch(purpose_id, info, excluded_models):
                    logger.warning(
                        f"Circuit open for {routed_provider}/{routed_model}, "
                        f"falling back to next model (attempt {attempt + 1})"
                    )
                    excluded_models[(routed_provider, routed_model)] = why(e)
                    last_runtime_error = e
                    continue

                latency_ms = int((time.monotonic() - start_ms) * 1000)
                logger.warning(f"Circuit breaker open for agent {agent_id}: {e}")
                if db:
                    await self._save_trace(
                        db, agent_id=agent_id, input_message=message,
                        latency_ms=latency_ms, had_error=True,
                        error_message=f"Service temporarily unavailable: {e}",
                        **spent(counted, estimated_input_tokens),
                    )
                return {
                    "output": "I'm temporarily unable to respond — the AI service is experiencing issues. "
                              "Please try again in a moment.",
                    "error": True,
                }
            except Exception as e:
                # Recursion limit hit — agent kept calling tools without stopping.
                from langgraph.errors import GraphRecursionError
                if isinstance(e, GraphRecursionError):
                    latency_ms = int((time.monotonic() - start_ms) * 1000)
                    logger.warning(f"Agent {agent_id} hit recursion limit after {latency_ms}ms")
                    watchdog.heartbeat(agent_id)
                    return {
                        "output": (
                            "I reached my tool-use limit before completing this task. "
                            "I may have been looping. Please try rephrasing the request or "
                            "check whether the required tools are functioning correctly."
                        ),
                        "error": False,
                    }

                error_str = str(e).lower()
                tools_done = await run.tools_done(executor, messages)

                if isinstance(e, EmptyCompletionError) and tools_done:
                    # The work is done; only the summary is missing. Reporting an
                    # error would invite the caller to run the tools again.
                    output, _ = no_reply(tools_done)
                    if db:
                        await self._save_trace(
                            db, agent_id=agent_id, input_message=message, output_message=output,
                            latency_ms=int((time.monotonic() - start_ms) * 1000),
                            **spent(counted, estimated_input_tokens),
                        )
                    watchdog.heartbeat(agent_id)
                    return {"output": output, "intermediate_steps": [], "model": used}

                # Auto-fallback for retriable LLM errors (rate limit, model not found, etc.)
                if is_retriable(e) and can_switch(purpose_id, info, excluded_models):
                    logger.warning(
                        f"Retriable error on {routed_provider}/{routed_model}: {e} — "
                        f"falling back to next model (attempt {attempt + 1})"
                    )
                    excluded_models[(routed_provider, routed_model)] = why(e)
                    last_runtime_error = e
                    continue

                # Catch 413 / context-too-large and retry with aggressively trimmed context
                if not tools_done and is_too_large(e) and await run.may_start_over(executor):
                    logger.warning(f"Payload too large for agent {agent_id}, retrying with emergency trim")
                    try:
                        trimmed = emergency_trim(messages)
                        cb2 = UsageCallbackHandler()
                        counted.append(cb2)
                        result = await executor.ainvoke(
                            {"messages": trimmed}, config=run.start_over(callbacks=[cb2])
                        )
                        output_messages = result.get("messages", [])
                        ai_content = reply_text(output_messages, len(trimmed))
                        if not ai_content:
                            ai_content, _ = no_reply(tool_names(output_messages, len(trimmed)))
                        latency_ms = int((time.monotonic() - start_ms) * 1000)
                        if db:
                            await self._save_trace(
                                db, agent_id=agent_id, input_message=message,
                                output_message=ai_content, latency_ms=latency_ms,
                                **spent(counted, estimated_input_tokens),
                            )
                        watchdog.heartbeat(agent_id)
                        return {"output": ai_content, "intermediate_steps": [], "model": used}
                    except Exception as retry_err:
                        logger.error(f"Emergency retry also failed for agent {agent_id}: {retry_err}")
                        latency_ms = int((time.monotonic() - start_ms) * 1000)
                        if db:
                            await self._save_trace(
                                db, agent_id=agent_id, input_message=message,
                                latency_ms=latency_ms, had_error=True,
                                error_message=f"Payload too large even after trimming: {retry_err}",
                                **spent(counted, estimated_input_tokens),
                            )
                        return {"output": f"Error: message too large for model context window", "error": True}

                latency_ms = int((time.monotonic() - start_ms) * 1000)
                if not isinstance(e, NeedsApproval):  # that isn't a failure
                    logger.error(f"Error routing message to agent {agent_id}: {e}")
                    if db:
                        await self._save_trace(
                            db, agent_id=agent_id, input_message=message,
                            latency_ms=latency_ms, had_error=True, error_message=str(e),
                            **spent(counted, estimated_input_tokens),
                        )
                return {"output": f"Error: {failure_text(e, tools_done)}", "error": True}

        # Exhausted all fallback attempts
        return {
            "output": "All available models have been exhausted after runtime errors. Please try again later.",
            "error": True,
        }

    async def stream_message(
        self,
        agent_id: str,
        message: str,
        chat_history: list[dict] | None = None,
        db: AsyncSession | None = None,
        purpose_override_id: str | None = None,
        turn: TurnRun | None = None,
    ):
        """Stream a response from an agent, yielding chunks.

        ``turn`` carries the state of a durable run (app/core/runs).
        """
        info = agent_manager.get_info(agent_id) or {}
        with profile_scope(agent_is_private(info), info), evaluation.scope(info), turn_budget.begin(info):
            refusal = tracing_refusal()
            if refusal:
                yield {"type": "error", "content": refusal}
                return
            with priority_gate.turn(local=None) as place, watchdog.turn(agent_id) as alive:
                async for chunk in self._traced_stream(
                    agent_id, message, chat_history, db, purpose_override_id, turn, place,
                ):
                    alive()
                    yield chunk

    async def _traced_stream(
        self,
        agent_id: str,
        message: str,
        chat_history: list[dict] | None,
        db: AsyncSession | None,
        purpose_override_id: str | None,
        turn: TurnRun | None = None,
        place: Turn | None = None,
    ):
        with span(
            "orchestrator.chat_turn",
            agent_id=str(agent_id),
            request_id=get_request_id(),
            user_message_len=len(message),
        ) as root_span:
            log_text("user_message.txt", message)
            async for chunk in self._stream_message_impl(
                agent_id, message, chat_history, db, root_span,
                purpose_override_id=purpose_override_id, turn=turn, place=place,
            ):
                yield chunk

    async def _stream_message_impl(
        self,
        agent_id: str,
        message: str,
        chat_history: list[dict] | None = None,
        db: AsyncSession | None = None,
        root_span: Any = None,
        purpose_override_id: str | None = None,
        turn: TurnRun | None = None,
        place: Turn | None = None,
    ):
        """Inner streaming logic. Wrapped by ``stream_message`` for tracing."""
        info = agent_manager.get_info(agent_id)
        if not info:
            yield {"type": "error", "content": f"Agent {agent_id} is not running."}
            return

        # Run budget check + memory fetch sequentially (same db session — no concurrent ops)
        memory_context = ""
        if db:
            budget_error = await self._check_daily_token_budget(agent_id, db)
            if budget_error:
                yield {"type": "error", "content": budget_error}
                return
            if capability_granted(info, "memory_read"):
                memory_context = await _fetch_memory_context(agent_id, message, db)

        # Per-turn skill routing
        loaded_skills = await self._route_skills(agent_id, message, db)

        messages = self._build_messages(message, chat_history, memory_context)

        # Pre-request token guard
        messages, estimated_input_tokens = self._guard_token_limit(messages, agent_id)
        run = turn or TurnRun()  # lets retries and fallbacks continue after tools, not repeat them
        messages = await run.starting_messages(messages)

        # Resolve executor (smart routing or legacy) with automatic fallback
        routed_provider = None
        routed_model = None
        refresh_hours = None
        purpose_id = purpose_override_id or info.get("purpose_id")
        wanted = await first_choice(info, purpose_id, db)
        excluded_models: dict[tuple[str, str], str] = {}  # and why each gave up
        counted: list[UsageCallbackHandler] = []  # one for each attempt
        last_runtime_error: Exception | None = None
        max_fallback_attempts = 5
        tool_calls: list[dict] = []

        for attempt in range(max_fallback_attempts):
            try:
                executor, routed_provider, routed_model, refresh_hours = (
                    await self._resolve_executor_for_request(
                        agent_id, estimated_input_tokens, db,
                        exclude=set(excluded_models) or None,
                        purpose_override_id=purpose_override_id,
                        loaded_skills=loaded_skills,
                        checkpointer=run.saver,
                        tool_hook=run.tool_call,
                    )
                )
            except RuntimeError as e:
                if last_runtime_error is not None:
                    yield {
                        "type": "error",
                        "content": f"{e} — underlying error: {last_runtime_error}",
                    }
                else:
                    yield {"type": "error", "content": str(e)}
                return

            if not executor:
                yield {"type": "error", "content": f"Agent {agent_id} is not running."}
                return

            used = describe((routed_provider, routed_model), wanted, excluded_models)
            if place:
                place.uses(used["local"])
            if note := switch_note(used):
                logger.warning("Agent %s: %s", agent_id, note)
            yield used
            if used["local"] and await must_start(routed_provider):
                yield {"type": "status", "content": STARTING}

            cb = UsageCallbackHandler()
            counted.append(cb)
            config = run.config(callbacks=[cb], recursion_limit=self._get_recursion_limit(agent_id))

            start_ms = time.monotonic()
            full_output = ""
            leak = reasoning_leak.LeakFilter()  # a reply that opens with the model's reasoning is cleaned
            # Track last complete AI message per LLM call as a fallback
            _last_ai_text: str = ""
            await _release_connection(db)
            _event_gen = None
            try:
                _event_gen = executor.astream_events(
                    await run.next_input(executor, messages), config=config, version="v2",
                )
                async for event in _event_gen:
                    kind = event["event"]
                    if kind == "on_chat_model_stream":
                        content = _extract_text(event["data"]["chunk"].content)
                        if content:
                            full_output += content
                            if shown := leak.feed(content):
                                yield {"type": "token", "content": shown}
                    elif kind == "on_chat_model_end":
                        if shown := leak.settle():
                            yield {"type": "token", "content": shown}
                        # Capture the complete assembled message as a fallback in case
                        # streaming chunks produced empty text (e.g. thinking-model blocks)
                        output_msg = event.get("data", {}).get("output")
                        if output_msg is not None:
                            _last_ai_text = _extract_text(getattr(output_msg, "content", "") or "")
                    elif kind == "on_tool_start":
                        if shown := leak.settle():
                            yield {"type": "token", "content": shown}
                        tool_calls.append({
                            "name": event["name"],
                            "input": str(event.get("data", {}).get("input", "")),
                        })
                        # Reset fallback text when a new tool call starts
                        _last_ai_text = ""
                        yield {
                            "type": "tool_start",
                            "content": event["name"],
                            "input": str(event.get("data", {}).get("input", "")),
                        }
                    elif kind == "on_tool_end":
                        # Attach output to the last matching tool call entry
                        for tc in reversed(tool_calls):
                            if tc["name"] == event["name"] and "output" not in tc:
                                tc["output"] = str(event.get("data", {}).get("output", ""))
                                break
                        yield {
                            "type": "tool_end",
                            "content": event["name"],
                            "output": str(event.get("data", {}).get("output", "")),
                        }

                if tail := leak.finish():
                    yield {"type": "token", "content": tail}
                if leak.removed:
                    full_output = tail
                # If streaming produced nothing but the final LLM call had text, emit it now
                if not full_output and _last_ai_text:
                    full_output = _last_ai_text
                    yield {"type": "token", "content": full_output}
                if not full_output.strip():
                    full_output, failed = no_reply(await run.tools_done(executor, messages))
                    if failed:
                        raise EmptyCompletionError(full_output)
                    yield {"type": "token", "content": full_output}
                elif claim_check.enabled() and hasattr(executor, "aget_state"):
                    # Tokens are already sent, so a claim with nothing behind it gets a note after it.
                    done = await run.tool_records_done(executor, messages)
                    if note := claim_check.check(full_output, done, message):
                        full_output += note
                        yield {"type": "token", "content": note}

                latency_ms = int((time.monotonic() - start_ms) * 1000)

                # Finalize usage tracking
                if refresh_hours is not None:
                    from app.core.llm_queue import finalize_usage
                    await finalize_usage(
                        routed_provider, routed_model,
                        estimated_input_tokens, cb.tokens_used or estimated_input_tokens,
                        refresh_hours,
                    )
                elif info:
                    # Legacy agent: record usage directly (no pre-reserve was done)
                    legacy_provider = info.get("llm_provider")
                    legacy_model = info.get("llm_model")
                    if legacy_provider and legacy_model:
                        from app.core.usage_tracker import record_usage
                        await record_usage(
                            legacy_provider, legacy_model,
                            cb.tokens_used or 0,
                        )

                if db:
                    await self._save_trace(
                        db, agent_id=agent_id, input_message=message,
                        output_message=full_output, tool_calls=tool_calls,
                        latency_ms=latency_ms,
                        **spent(counted, estimated_input_tokens),
                    )
                # MLflow trace: final response payload + summary attrs
                log_text("agent_response.txt", full_output)
                set_attrs(
                    root_span,
                    provider=routed_provider,
                    model=routed_model,
                    latency_ms=latency_ms,
                    input_tokens=estimated_input_tokens,
                    total_tokens=cb.tokens_used or None,
                    tool_calls=len(tool_calls),
                    response_len=len(full_output),
                )
                # Record heartbeat for watchdog
                watchdog.heartbeat(agent_id)
                yield {"type": "done", "content": ""}
                return  # Success — exit the fallback loop

            except CircuitOpenError as e:
                try:
                    await _event_gen.aclose()
                except Exception:
                    pass
                # Circuit open — try fallback if purpose-based
                if can_switch(purpose_id, info, excluded_models):
                    logger.warning(
                        f"Circuit open for {routed_provider}/{routed_model}, "
                        f"falling back to next model (attempt {attempt + 1})"
                    )
                    excluded_models[(routed_provider, routed_model)] = why(e)
                    last_runtime_error = e
                    continue

                latency_ms = int((time.monotonic() - start_ms) * 1000)
                logger.warning(f"Circuit breaker open for agent {agent_id}: {e}")
                if db:
                    await self._save_trace(
                        db, agent_id=agent_id, input_message=message,
                        latency_ms=latency_ms, had_error=True,
                        error_message=f"Service temporarily unavailable: {e}",
                        **spent(counted, estimated_input_tokens),
                    )
                yield {
                    "type": "error",
                    "content": "AI service temporarily unavailable. Please try again in a moment.",
                }
                return

            except Exception as e:
                try:
                    await _event_gen.aclose()
                except Exception:
                    pass
                error_str = str(e).lower()
                tools_done = await run.tools_done(executor, messages)

                if isinstance(e, EmptyCompletionError) and tools_done:
                    note, _ = no_reply(tools_done)
                    note = f"\n\n{note}" if full_output else note
                    yield {"type": "token", "content": note}
                    if db:
                        await self._save_trace(
                            db, agent_id=agent_id, input_message=message,
                            output_message=full_output + note, tool_calls=tool_calls,
                            latency_ms=int((time.monotonic() - start_ms) * 1000),
                            **spent(counted, estimated_input_tokens),
                        )
                    watchdog.heartbeat(agent_id)
                    yield {"type": "done", "content": ""}
                    return

                # Auto-fallback for retriable LLM errors (rate limit, model not found, etc.)
                if is_retriable(e) and can_switch(purpose_id, info, excluded_models):
                    logger.warning(
                        f"Retriable error on {routed_provider}/{routed_model}: {e} — "
                        f"falling back to next model (attempt {attempt + 1})"
                    )
                    excluded_models[(routed_provider, routed_model)] = why(e)
                    last_runtime_error = e
                    # Reset any partial output already streamed
                    if full_output:
                        yield {"type": "fallback", "content": f"Switching to backup model..."}
                    continue

                # Catch 413 / context-too-large and retry with aggressively trimmed context
                if not tools_done and is_too_large(e) and await run.may_start_over(executor):
                    logger.warning(f"Payload too large for agent {agent_id} (stream), retrying with emergency trim")
                    try:
                        trimmed = emergency_trim(messages)
                        cb2 = UsageCallbackHandler()
                        counted.append(cb2)
                        _retry_last_ai_text = ""
                        _retry_gen = executor.astream_events(
                            {"messages": trimmed}, config=run.start_over(callbacks=[cb2]), version="v2",
                        )
                        try:
                            async for event in _retry_gen:
                                kind = event["event"]
                                if kind == "on_chat_model_stream":
                                    content = _extract_text(event["data"]["chunk"].content)
                                    if content:
                                        full_output += content
                                        yield {"type": "token", "content": content}
                                elif kind == "on_chat_model_end":
                                    output_msg = event.get("data", {}).get("output")
                                    if output_msg is not None:
                                        _retry_last_ai_text = _extract_text(getattr(output_msg, "content", "") or "")
                        except Exception:
                            try:
                                await _retry_gen.aclose()
                            except Exception:
                                pass
                            raise
                        if not full_output and _retry_last_ai_text:
                            full_output = _retry_last_ai_text
                            yield {"type": "token", "content": full_output}
                        if not full_output.strip():
                            full_output, _ = no_reply(await run.tools_done(executor, trimmed))
                            yield {"type": "token", "content": full_output}
                        latency_ms = int((time.monotonic() - start_ms) * 1000)
                        if db:
                            await self._save_trace(
                                db, agent_id=agent_id, input_message=message,
                                output_message=full_output, latency_ms=latency_ms,
                                **spent(counted, estimated_input_tokens),
                            )
                        watchdog.heartbeat(agent_id)
                        yield {"type": "done", "content": ""}
                        return
                    except Exception as retry_err:
                        logger.error(f"Emergency retry also failed for agent {agent_id}: {retry_err}")
                        if db:
                            latency_ms = int((time.monotonic() - start_ms) * 1000)
                            await self._save_trace(
                                db, agent_id=agent_id, input_message=message,
                                latency_ms=latency_ms, had_error=True,
                                error_message=f"Payload too large even after trimming: {retry_err}",
                                **spent(counted, estimated_input_tokens),
                            )
                        yield {"type": "error", "content": "Message too large for model context window"}
                        return

                latency_ms = int((time.monotonic() - start_ms) * 1000)
                if not isinstance(e, NeedsApproval):  # that isn't a failure
                    logger.error(f"Error streaming from agent {agent_id}: {e}")
                    if db:
                        await self._save_trace(
                            db, agent_id=agent_id, input_message=message,
                            latency_ms=latency_ms, had_error=True, error_message=str(e),
                            **spent(counted, estimated_input_tokens),
                        )
                yield {"type": "error", "content": failure_text(e, tools_done)}
                return

        # Exhausted all fallback attempts
        yield {
            "type": "error",
            "content": "All available models have been exhausted after runtime errors. Please try again later.",
        }

    def _get_model_name(self, agent_id: str) -> str:
        """Get the LLM model name for cache/breaker keys."""
        info = agent_manager.get_info(agent_id)
        if info:
            return f"{info.get('llm_provider', 'unknown')}/{info.get('llm_model', 'unknown')}"
        return "unknown"

    def _build_messages(
        self,
        message: str,
        chat_history: list[dict] | None = None,
        memory_context: str = "",
    ):
        """Convert chat history + current message to LangChain messages.

        Layout "stable" (default, S1.4) keeps everything before the history
        byte-identical across turns so local servers (llama.cpp) can reuse the
        cached prompt: only a date line sits up front; the time, memory recall
        and @mention hint ride on the final user message. Layout "legacy"
        restores the previous order (per-second time system message first).
        """
        import re

        import pytz

        from app.config import settings

        pacific = pytz.timezone("America/Los_Angeles")
        now = datetime.now(timezone.utc)
        now_pacific = datetime.now(pacific)
        time_hint = (
            f"Current UTC Time: {now.strftime('%Y-%m-%d %H:%M:%S')} UTC.\n"
            f"User's Local Time (Pacific): {now_pacific.strftime('%Y-%m-%d %H:%M:%S')} (America/Los_Angeles).\n"
            f"Today is {now_pacific.strftime('%A, %B %d, %Y')}."
        )

        mention_hint = ""
        mentions = re.findall(r"@(\w+)", message)
        if mentions:
            agent_list = ", ".join(f'"{m}"' for m in mentions)
            mention_hint = (
                f"IMPORTANT — The user has explicitly tagged the following agent(s) by name: {agent_list}. "
                "You MUST use the 'ask_agent' tool to delegate the relevant sub-task(s) to each tagged agent. "
                "Do NOT attempt to handle a tagged agent's portion of the task yourself. "
                "Extract the specific task intended for each tagged agent from the user's message, "
                "call ask_agent for each one, and incorporate their responses into your final answer."
            )

        history: list = []
        summary = ""
        for msg in chat_history or []:
            if msg["role"] == "system":  # summary of messages outside the window
                summary = msg["content"]
            if msg["role"] == "user":
                history.append(HumanMessage(content=msg["content"]))
            elif msg["role"] == "assistant":
                history.append(AIMessage(content=msg["content"]))

        if turn_hint := _turn_hint():
            mention_hint = "\n\n".join(filter(None, (mention_hint, turn_hint)))

        layout = getattr(settings, "prompt_cache_layout", "stable")
        if layout == "legacy":
            messages = []
            if memory_context:
                messages.append(SystemMessage(content=memory_context))
            messages.append(SystemMessage(content=time_hint))
            if mention_hint:
                messages.append(SystemMessage(content=mention_hint))
            messages.extend(history)
            messages.append(HumanMessage(content=message))
            return messages

        # Stable layout: date changes once a day, so the prefix stays cacheable.
        messages = [SystemMessage(content=(
            f"Today is {now_pacific.strftime('%A, %B %d, %Y')} (America/Los_Angeles). "
            "The exact current time and any relevant memories are given in a "
            "[Context] block at the start of the latest user message."
            + (f"\n\n{summary}" if summary else "")
        ))]
        messages.extend(history)
        context_parts = [time_hint]
        if memory_context:
            context_parts.append(memory_context)
        if mention_hint:
            context_parts.append(mention_hint)
        context_block = "[Context]\n" + "\n\n".join(context_parts) + "\n[/Context]"
        # "said" keeps the user's own words apart from what Sutra adds.
        messages.append(HumanMessage(content=f"{context_block}\n\n{message}", additional_kwargs={"said": message}))
        return messages

    async def _check_daily_token_budget(self, agent_id: str, db: AsyncSession) -> str | None:
        """Return an error message if the agent has exceeded its daily token budget, else None."""
        try:
            from app.models.agent import Agent
            agent = await db.get(Agent, agent_id)
            if not agent or not agent.max_tokens_per_day:
                return None

            from sqlalchemy import func, select
            from app.models.trace import ExecutionTrace

            today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            result = await db.execute(
                select(func.coalesce(func.sum(ExecutionTrace.total_tokens), 0)).where(
                    ExecutionTrace.agent_id == agent_id,
                    ExecutionTrace.created_at >= today_start,
                )
            )
            used_today = result.scalar() or 0

            if used_today >= agent.max_tokens_per_day:
                return (
                    f"Daily token budget exhausted ({used_today:,}/{agent.max_tokens_per_day:,} tokens). "
                    f"This agent will resume tomorrow or when the budget is increased."
                )
            return None
        except Exception as e:
            logger.warning(f"Token budget check failed for agent {agent_id}: {e}")
            return None

    def _get_recursion_limit(self, agent_id: str) -> int:
        """Return recursion limit for the agent's LangGraph run.

        LangGraph counts all node visits (LLM call + tool execution = 2 steps per cycle).
        Default cap: 15 tool-call cycles + 1 final response = 31 steps.
        """
        try:
            info = agent_manager.get_info(agent_id)
            if info and info.get("max_tool_calls_per_run"):
                # The budget declines further tools first (app/core/turn_budget.py); this is the backstop.
                return info["max_tool_calls_per_run"] * 2 + 9
        except Exception:
            pass
        return 31  # hard default: up to ~15 tool cycles

    async def _save_trace(
        self,
        db: AsyncSession,
        *,
        agent_id: str,
        input_message: str,
        output_message: str | None = None,
        tool_calls: list[dict] | None = None,
        latency_ms: int | None = None,
        had_error: bool = False,
        error_message: str | None = None,
        total_tokens: int | None = None,
        input_tokens: int | None = None,
    ) -> None:
        """Persist an ExecutionTrace record. Silently swallows errors."""
        try:
            from app.core.redact import redact, redact_text
            from app.models.trace import ExecutionTrace

            input_message, output_message, error_message = (
                redact_text(str(t)) if t else t for t in (input_message, output_message, error_message))
            tool_calls = redact(tool_calls) if tool_calls else tool_calls
            if (inside := evaluation.current()) == agent_id and evaluation.held():
                tool_calls = [*(tool_calls or []), *redact(evaluation.held())]
            if inside and inside != agent_id:
                # An agent a test asked: its trace belongs to the test, not to that agent's own record.
                asked = (agent_manager.get_info(agent_id) or {}).get("name") or agent_id
                agent_id, input_message = inside, f"[asked {asked}] {input_message or ''}"
            trace = ExecutionTrace(
                agent_id=agent_id,
                request_id=get_request_id() or None,
                input_message=input_message,
                output_message=output_message,
                tool_calls=json.dumps(tool_calls) if tool_calls else None,
                total_tokens=total_tokens,
                input_tokens=input_tokens,
                latency_ms=latency_ms,
                had_error=had_error,
                error_message=error_message,
                created_at=datetime.now(timezone.utc),
            )
            db.add(trace)
            # Commit rather than flush: the caller may keep the session open
            # for the rest of a long response.
            await db.commit()

            # Immediate alert check for errors (fire-and-forget)
            if had_error:
                from app.core.alert_evaluator import check_trace_for_immediate_alert
                asyncio.create_task(check_trace_for_immediate_alert(agent_id, had_error))
        except Exception as exc:
            logger.warning(f"Failed to save execution trace: {exc}")
            try:
                await db.rollback()
            except Exception:
                logger.debug("Rollback after trace failure also failed", exc_info=True)


# Global singleton
orchestrator = Orchestrator()
