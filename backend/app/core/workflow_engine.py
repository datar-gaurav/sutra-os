"""Enhanced workflow execution engine supporting conditional, parallel, approval gate, and loop nodes."""

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from app.core import automations

logger = logging.getLogger(__name__)

DEFAULT_MAX_RETRIES = 0  # Per-node default; override via node data "max_retries"
RETRY_BACKOFF_BASE = 2  # Exponential backoff base in seconds
DEFAULT_NODE_TIMEOUT = 300  # 5 minutes default; override via node data "timeout_seconds"


def _build_graph(nodes: list, edges: list) -> tuple[dict, dict, dict]:
    """
    Returns:
      node_map: {node_id -> node}
      successors: {node_id -> [(target_id, source_handle)]}   # source_handle is "true"/"false"/None
      predecessors: {node_id -> [source_id]}
    """
    node_map = {n["id"]: n for n in nodes}
    successors: dict[str, list] = {n["id"]: [] for n in nodes}
    predecessors: dict[str, list] = {n["id"]: [] for n in nodes}

    for edge in edges:
        src = edge.get("source")
        tgt = edge.get("target")
        handle = edge.get("sourceHandle")  # "true", "false", or None
        if src and tgt and src in successors and tgt in predecessors:
            successors[src].append((tgt, handle))
            predecessors[tgt].append(src)

    return node_map, successors, predecessors


def _topo_sort(node_map: dict, predecessors: dict) -> list[str]:
    """Kahn's algorithm — returns nodes in execution order.

    Raises ValueError if the graph contains a cycle.
    """
    in_degree = {nid: len(preds) for nid, preds in predecessors.items()}
    queue = [nid for nid, deg in in_degree.items() if deg == 0]
    order = []
    while queue:
        nid = queue.pop(0)
        order.append(nid)
        # We don't need edges here, just decrement any successors
        for other in node_map:
            if other != nid and nid in predecessors.get(other, []):
                in_degree[other] -= 1
                if in_degree[other] == 0:
                    queue.append(other)

    if len(order) != len(node_map):
        remaining = set(node_map.keys()) - set(order)
        raise ValueError(
            f"Workflow graph contains a cycle involving nodes: {remaining}. "
            "Remove the cycle to execute this workflow."
        )

    return order


def validate_workflow_dag(definition: dict) -> list[str]:
    """Validate a workflow definition and return a list of error messages (empty = valid)."""
    errors: list[str] = []
    nodes = definition.get("nodes", [])
    edges = definition.get("edges", [])

    if not nodes:
        return errors  # Empty workflow is valid (blank canvas)

    node_map, successors, predecessors = _build_graph(nodes, edges)

    # Cycle detection
    try:
        _topo_sort(node_map, predecessors)
    except ValueError as e:
        errors.append(str(e))

    # Check for disconnected nodes (no edges at all)
    if len(nodes) > 1:
        connected = set()
        for edge in edges:
            connected.add(edge.get("source"))
            connected.add(edge.get("target"))
        for n in nodes:
            if n["id"] not in connected:
                errors.append(f"Node '{n.get('data', {}).get('label', n['id'])}' is disconnected.")

    return errors


def _condition_prompt(condition: str, text: str) -> str:
    return (
        f"Evaluate whether the following text satisfies this condition:\n"
        f"Condition: {condition}\n\n"
        f"Text:\n{text}\n\n"
        f"Answer with ONLY 'YES' or 'NO'."
    )


async def _evaluate_condition(condition: str, text: str, agent_id: str | None, path: str = "") -> bool:
    """Ask an agent whether `text` satisfies `condition`.

    In a durable execution the workflow ends if it can't be told. Otherwise True is assumed, as ever.
    """
    if not agent_id:
        return True
    if flow := automations.current.get():
        answer = await flow.agent(path, agent_id, _condition_prompt(condition, text), memory=True)
        if not answer.ok:
            raise automations.Stop(f"A condition couldn't be checked: {answer.text}")
        return answer.text.strip().upper().startswith("YES")
    try:
        from app.core.orchestrator import orchestrator
        from app.core.agent_manager import agent_manager
        from app.db.session import async_session_factory
        if not agent_manager.is_running(agent_id):
            return True
        prompt = _condition_prompt(condition, text)
        async with async_session_factory() as db:
            result = await orchestrator.route_message(
                agent_id=agent_id, message=prompt, db=db
            )
        answer = result.get("output", "").strip().upper()
        return answer.startswith("YES")
    except Exception as e:
        logger.warning(f"Condition evaluation failed: {e}")
        return True


async def _invoke_agent(
    agent_id: str,
    prompt: str,
    max_retries: int = 0,
    timeout_seconds: int = DEFAULT_NODE_TIMEOUT,
    path: str = "",
) -> str:
    """Call an agent and return its text output. Retries with exponential backoff on failure.

    Args:
        agent_id: The agent to invoke.
        prompt: The prompt to send.
        max_retries: Number of retries on failure (exponential backoff).
        timeout_seconds: Max seconds to wait per attempt. 0 = no timeout.
        path: Names this call within the execution, for durable ones.
    """
    if flow := automations.current.get():
        answer = await flow.agent(path, agent_id, prompt, retries=max_retries, seconds=timeout_seconds, memory=True)
        return answer.text or "[No output]" if answer.ok else f"[Error: {answer.text}]"

    from app.core.orchestrator import orchestrator
    from app.core.agent_manager import agent_manager
    from app.core.turn_run import TurnRun
    from app.db.session import async_session_factory

    if not agent_manager.is_running(agent_id):
        return f"[Agent {agent_id} is not running]"

    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        turn = TurnRun()
        try:
            # Pass a db session so purpose-based smart routing, daily budget
            # checks, and memory injection apply — same path as chat.
            async with async_session_factory() as db:
                coro = orchestrator.route_message(
                    agent_id=agent_id, message=prompt, db=db, turn=turn
                )
                if timeout_seconds and timeout_seconds > 0:
                    result = await asyncio.wait_for(coro, timeout=timeout_seconds)
                else:
                    result = await coro
            return result.get("output", "[No output]")
        except asyncio.TimeoutError:
            last_error = TimeoutError(
                f"Agent {agent_id} timed out after {timeout_seconds}s"
            )
            logger.warning(f"Agent {agent_id} timed out after {timeout_seconds}s (attempt {attempt + 1})")
            if attempt >= max_retries or turn.acted:
                break
            wait = RETRY_BACKOFF_BASE ** attempt
            await asyncio.sleep(wait)
        except Exception as e:
            last_error = e
            if attempt < max_retries and not turn.acted:
                wait = RETRY_BACKOFF_BASE ** attempt
                logger.warning(
                    f"Agent {agent_id} attempt {attempt + 1} failed: {e}. "
                    f"Retrying in {wait}s..."
                )
                await asyncio.sleep(wait)
            else:
                logger.error(f"Agent {agent_id} failed after {attempt + 1} attempts: {e}")
                break

    if turn.acted:
        return (f"[Error: {last_error}. Not tried again, because the agent had already used a tool "
                "that may have taken effect]")
    return f"[Error after {max_retries + 1} attempts: {last_error}]"


def _agent_ids_in(value: Any) -> set[str]:
    """Every agent id mentioned anywhere in a workflow definition."""
    if isinstance(value, dict):
        found = {v for k, v in value.items() if k in ("agent_id", "agentId") and isinstance(v, str)}
        for v in value.values():
            found |= _agent_ids_in(v)
        for k in ("agent_ids", "agentIds", "participant_agent_ids"):
            found |= {a for a in value.get(k) or [] if isinstance(a, str)}
        return found
    if isinstance(value, list):
        return set().union(*(_agent_ids_in(v) for v in value)) if value else set()
    return set()


async def _agents_in(db: Any, definition: dict, seen: set[str] | None = None) -> set[str]:
    """All agents whose answers can get into the workflow: also those of its sub-workflows and discussions."""
    from sqlalchemy import func, select

    from app.models.agent import Agent
    from app.models.workflow import Workflow

    seen = set() if seen is None else seen
    found = _agent_ids_in(definition)
    for node in definition.get("nodes", []):
        data = node.get("data") or {}
        if node.get("type") == "discussion":
            names = [n.strip().lower() for n in
                     [*str(data.get("participant_names") or "").split(","), str(data.get("moderator_name") or "")]]
            found |= set((await db.execute(select(Agent.id).where(
                func.lower(Agent.name).in_([n for n in names if n])))).scalars())
        elif node.get("type") == "sub_workflow" and (sub_id := data.get("workflow_id")) and sub_id not in seen:
            seen.add(sub_id)
            if sub := await db.get(Workflow, sub_id):
                found |= await _agents_in(db, sub.definition or {}, seen)
    return found


async def execute_workflow_enhanced(
    workflow_id: str,
    initial_input: str = "",
    current_depth: int = 0,
    progress_callback: Callable[[list], Any] | None = None,
    resume: list[dict] | None = None,
    path: str = "",
) -> dict[str, Any]:
    """Execute a workflow; see ``_execute_workflow`` for the node types.

    One agent's output feeds the next node, so a workflow with a private agent
    in it runs under private_local from start to finish.

    At an approval gate the state is saved with the request: one frame for this
    workflow, then one for each sub-workflow down to the gate. Its approval comes back
    as ``resume`` and continues that one execution, so nothing before the gate runs twice
    and the approval can't serve another execution.
    """
    from app.core.action_policy import enforced_scope
    from app.core.execution_profile import agents_are_private, profile_scope
    from app.db.session import async_session_factory
    from app.models.workflow import Workflow

    async with async_session_factory() as db:
        workflow = await db.get(Workflow, workflow_id)
        ids = await _agents_in(db, workflow.definition or {}) if workflow else set()
        private = await agents_are_private(db, ids)
        enforce = bool(workflow and workflow.enforce_approvals)
    if private and (flow := automations.current.get()):
        await flow.keep_private()  # also what comes after the workflow, such as a job's email
    with profile_scope(private), enforced_scope(enforce):
        result = await _execute_workflow(workflow_id, initial_input, current_depth, progress_callback, resume, path)
    if current_depth == 0 and not automations.current.get() and (gate := result.pop("gate", None)):
        await _ask_at_gate(workflow_id, gate)
    return result


async def _permissions(db: Any, definition: dict) -> str:
    """What the workflow's agents may do, as a fingerprint. An approval doesn't cover rights given later."""
    from sqlalchemy import select

    from app.models.agent import Agent

    agents = (await db.execute(select(Agent).where(
        Agent.id.in_(await _agents_in(db, definition))).order_by(Agent.id))).scalars()
    return _fingerprint({a.id: [a.execution_profile, a.capabilities, sorted(a.enabled_tools or []), a.is_archived]
                         for a in agents})


def _gate_request(workflow_id: str, gate: dict, where: dict):
    """``where``: how the execution is found when the answer comes."""
    from sqlalchemy import func

    from app.core.system_settings import sys_settings
    from app.models.approval_request import ApprovalRequest, ApprovalStatus

    inner = gate["frames"][-1]
    return ApprovalRequest(
        workflow_id=workflow_id, node_id=inner["node_id"], title=gate["title"], description=gate["description"],
        context={"input": gate["input"], "results_so_far": inner["results"], **where},
        status=ApprovalStatus.pending.value,
        expires_at=func.clock_timestamp() + timedelta(hours=float(sys_settings.get("workflow_approval_hours"))),
    )


async def _ask_at_gate(workflow_id: str, gate: dict) -> None:
    from app.core import gate_stats
    from app.db.session import async_session_factory

    async with async_session_factory() as db:
        db.add(_gate_request(workflow_id, gate, {"execution": gate["frames"]}))
        await db.commit()
    gate_stats.count("workflow gate", "request", "asked")


def approved(frames: list[dict]) -> list[dict]:
    """The saved state, going on past the gate at which it stopped."""
    return [*frames[:-1], {**frames[-1], "approved": frames[-1]["node_id"]}]


# ── Durable executions (app/core/automations.py) ─────────────────────────────


async def run_in(flow: automations.Flow, workflow_id: str, first_input: str) -> dict:
    """Go on with the workflow from the flow's saved state. Raises Waiting while an agent works.

    The result's status is success or failed; at a gate the flow has ended and it is waiting_approval.
    """
    from app.core import gate_stats

    frames = flow.state.get("frames")
    if frames and flow.gate_approved:
        frames = approved(frames)

    async def progress(logs: list) -> None:
        await _show(workflow_id, "running", logs)

    result = await execute_workflow_enhanced(workflow_id, first_input, progress_callback=progress, resume=frames)
    if gate := result.pop("gate", None):
        flow.state["frames"] = gate["frames"]
        await _show(workflow_id, "waiting_approval", result["logs"])
        await flow.ask(_gate_request(workflow_id, gate, {"automation": flow.id}))
        gate_stats.count("workflow gate", "request", "asked")
    return result


async def _show(workflow_id: str, status: str, logs: list, db: Any = None) -> None:
    from app.db.session import async_session_factory
    from app.models.workflow import Workflow

    if db is None:
        async with async_session_factory() as db:
            await _show(workflow_id, status, logs, db)
            await db.commit()
            return
    if workflow := await db.get(Workflow, workflow_id):
        workflow.last_run_status, workflow.last_run_logs = status, logs


async def _workflow_steps(flow: automations.Flow) -> None:
    result = await run_in(flow, flow.source_id, flow.state.get("input", ""))
    if flow.ended:
        return

    async def apply(db):
        await _show(flow.source_id, result["status"], result["logs"], db)

    ok = result["status"] == "success"
    problem = next((entry["message"] for entry in reversed(result["logs"]) if entry["type"] == "error"), "")
    await flow.finish("succeeded" if ok else "failed", None if ok else problem or "The workflow failed.", apply)


automations.STEPS["workflow"] = _workflow_steps


def _fingerprint(definition: dict) -> str:
    return hashlib.sha256(json.dumps(definition, sort_keys=True, default=str).encode()).hexdigest()


async def _execute_workflow(
    workflow_id: str,
    initial_input: str = "",
    current_depth: int = 0,
    progress_callback: Callable[[list], Any] | None = None,
    resume: list[dict] | None = None,
    path: str = "",
) -> dict[str, Any]:
    """
    Enhanced workflow executor supporting:
      - input: static text input (falls back to initial_input if value is empty)
      - agent: LLM agent node (prompt template with {input})
      - conditional: route to true/false branch based on LLM evaluation
      - parallel: execute multiple branches concurrently, join results
      - approval_gate: pause and create a pending ApprovalRequest
      - loop: repeat a prompt N times, feeding output back as input
      - sub_workflow: execute another workflow as a node

    Returns a dict with:
      - status: "success" | "failed" | "waiting_approval"
      - logs: list of log entries
      - results: {node_id -> output}
      - final_output: joined output of all terminal nodes
    """
    from app.db.session import async_session_factory
    from app.models.workflow import Workflow

    if current_depth > 10:
        return {
            "status": "failed", 
            "logs": [{"type": "error", "message": "Max sub-workflow recursion depth reached (10)"}], 
            "results": {},
            "final_output": ""
        }

    flow = automations.current.get()
    logs: list[dict] = list(resume[0].get("logs", [])) if resume else []
    results: dict[str, str] = {}

    def log(node_id: str | None, type: str, message: str):
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "node_id": node_id,
            "type": type,
            "message": message,
        }
        logs.append(entry)
        logger.info(f"[workflow:{workflow_id}] [{type}] {message[:200]}")

    async with async_session_factory() as db:
        workflow = await db.get(Workflow, workflow_id)
        if not workflow or not workflow.is_active:
            return {"status": "failed", "logs": logs, "results": {}, "final_output": ""}

        definition = workflow.definition or {}
        nodes = definition.get("nodes", [])
        edges = definition.get("edges", [])
        permissions = await _permissions(db, definition)

    if not nodes:
        return {"status": "failed", "logs": [{"type": "error", "message": "Empty workflow"}], "results": {}, "final_output": ""}

    node_map, successors, predecessors = _build_graph(nodes, edges)

    # Validate graph is a DAG (no cycles)
    try:
        exec_order = _topo_sort(node_map, predecessors)
    except ValueError as e:
        log(None, "error", str(e))
        return {"status": "failed", "logs": logs, "results": {}, "final_output": ""}

    # Track which nodes to skip (pruned by conditional routing)
    skipped: set[str] = set()
    # Track parallel fan-in: node -> list of inputs gathered
    parallel_inputs: dict[str, list[str]] = {}

    here = resume[0] if resume else None
    if here:
        if here["workflow_id"] != workflow_id or here["definition"] != _fingerprint(definition):
            log(None, "error", "The workflow was changed while it was under way. Start it again.")
            return {"status": "failed", "logs": logs, "results": {}, "final_output": ""}
        if any(f.get("approved") for f in resume) and here.get("permissions", permissions) != permissions:
            log(None, "error", "What its agents may do was changed after the approval was asked for. Start it again.")
            return {"status": "failed", "logs": logs, "results": {}, "final_output": ""}
        initial_input, results = here["initial_input"], dict(here["results"])
        skipped, parallel_inputs = set(here["skipped"]), dict(here["parallel_inputs"])

    def frame(node_id: str) -> dict:
        return {"workflow_id": workflow_id, "node_id": node_id, "definition": _fingerprint(definition), "permissions": permissions,
                "initial_input": initial_input, "results": dict(results), "skipped": sorted(skipped),
                "parallel_inputs": dict(parallel_inputs), "logs": list(logs)}

    async def save(node_id: str) -> None:
        """This node is done and is never done again, whatever happens to the process."""
        if flow:
            flow.state["frames"] = [*(flow.state.get("frames") or [])[:current_depth], frame(node_id)]
            await flow.save()

    for node_id in exec_order:
        if here and node_id in here["results"]:
            continue  # done before the gate
        if node_id in skipped:
            log(node_id, "info", f"Skipping node {node_id} (pruned by conditional)")
            continue

        node = node_map[node_id]
        node_type = node.get("type", "")
        data = node.get("data", {})

        # Gather input from all predecessor results
        pred_ids = predecessors.get(node_id, [])
        input_parts = [results[p] for p in pred_ids if p in results and p not in skipped]

        # For parallel fan-in: collect deferred inputs
        if node_id in parallel_inputs:
            input_parts = parallel_inputs[node_id] + input_parts

        # Feed initial_input to start nodes (nodes with no predecessors)
        if not pred_ids and initial_input:
            input_parts = [initial_input] + input_parts

        input_text = "\n".join(input_parts).strip()

        # ─── INPUT ────────────────────────────────────────────────────────────
        if node_type == "input":
            value = data.get("value", "")
            results[node_id] = value if value else input_text
            log(node_id, "info", f"Input node '{data.get('label', node_id)}':\n{results[node_id]}")

        # ─── AGENT ────────────────────────────────────────────────────────────
        elif node_type == "agent":
            agent_id = data.get("agent_id", "")
            prompt_template = data.get("prompt", "{input}")
            prompt = prompt_template.replace("{input}", input_text)
            node_retries = int(data.get("max_retries", DEFAULT_MAX_RETRIES))
            node_timeout = int(data.get("timeout_seconds", DEFAULT_NODE_TIMEOUT))
            log(node_id, "info", f"Agent node '{data.get('label', node_id)}' → agent {agent_id}" +
                (f" (retries: {node_retries})" if node_retries else "") +
                (f" (timeout: {node_timeout}s)" if node_timeout != DEFAULT_NODE_TIMEOUT else ""))
            if progress_callback:
                await progress_callback(list(logs))
            output = await _invoke_agent(agent_id, prompt, max_retries=node_retries, timeout_seconds=node_timeout,
                                         path=f"{path}/{node_id}")
            results[node_id] = output
            is_error = output.startswith("[Error") or output.startswith("[Agent")
            log(node_id, "error" if is_error else "success", f"Agent output:\n{output}")

        # ─── CONDITIONAL ──────────────────────────────────────────────────────
        elif node_type == "conditional":
            condition = data.get("condition", "")
            eval_agent_id = data.get("agent_id", "")
            log(node_id, "info", f"Conditional '{data.get('label', node_id)}': evaluating — {condition!r}")

            passed = await _evaluate_condition(condition, input_text, eval_agent_id or None, f"{path}/{node_id}")
            result_label = "TRUE" if passed else "FALSE"
            results[node_id] = input_text  # pass input through unchanged
            log(node_id, "info", f"Condition result: {result_label}")

            # Prune the branch that wasn't taken
            for (tgt, handle) in successors.get(node_id, []):
                if handle == "true" and not passed:
                    skipped.add(tgt)
                elif handle == "false" and passed:
                    skipped.add(tgt)

        # ─── PARALLEL ─────────────────────────────────────────────────────────
        elif node_type == "parallel":
            # Fan-out: execute all direct successors concurrently
            child_ids = [tgt for (tgt, _) in successors.get(node_id, [])]
            log(node_id, "info", f"Parallel node '{data.get('label', node_id)}': fan-out to {child_ids}")
            if any(node_map.get(c, {}).get("type") == "approval_gate" for c in child_ids):
                # It would be passed without asking anyone.
                log(node_id, "error", "An approval gate can't come directly after a parallel node.")
                return {"status": "failed", "logs": logs, "results": results, "final_output": ""}

            async def run_branch(child_id: str) -> tuple[str, str]:
                child_node = node_map.get(child_id, {})
                child_data = child_node.get("data", {})
                child_type = child_node.get("type", "")
                if child_type == "agent":
                    tmpl = child_data.get("prompt", "{input}")
                    prompt = tmpl.replace("{input}", input_text)
                    retries = int(child_data.get("max_retries", DEFAULT_MAX_RETRIES))
                    timeout = int(child_data.get("timeout_seconds", DEFAULT_NODE_TIMEOUT))
                    output = await _invoke_agent(
                        child_data.get("agent_id", ""), prompt,
                        max_retries=retries, timeout_seconds=timeout, path=f"{path}/{node_id}/{child_id}",
                    )
                    return child_id, output
                return child_id, input_text

            branch_results = await automations.together(*[run_branch(cid) for cid in child_ids])
            for child_id, output in branch_results:
                results[child_id] = output
                log(child_id, "success", f"Parallel branch '{child_id}':\n{output}")

            # Mark child nodes as already executed so the main loop skips them
            skipped.update(child_ids)

            # Find the first downstream node after all branches and feed joined results
            all_outputs = [out for _, out in branch_results]
            joined = "\n\n---\n\n".join(all_outputs)
            results[node_id] = joined

        # ─── APPROVAL GATE ────────────────────────────────────────────────────
        elif node_type == "approval_gate":
            title = data.get("label", "Workflow Approval Required")
            if here and here.get("approved") == node_id:
                log(node_id, "success", "Approved by the reviewer. Continuing.")
                results[node_id] = input_text
            else:
                log(node_id, "warning", f"Workflow paused at '{title}' — approval required.")
                gate = {"title": title, "input": input_text, "frames": [frame(node_id)],
                        "description": data.get("description")
                        or f"Workflow paused at '{title}'. Review and approve to continue."}
                return {"status": "waiting_approval", "logs": logs, "results": results, "final_output": "", "gate": gate}

        # ─── LOOP ─────────────────────────────────────────────────────────────
        elif node_type == "loop":
            agent_id = data.get("agent_id", "")
            prompt_template = data.get("prompt", "{input}")
            max_iterations = int(data.get("max_iterations", 3))
            node_retries = int(data.get("max_retries", DEFAULT_MAX_RETRIES))
            node_timeout = int(data.get("timeout_seconds", DEFAULT_NODE_TIMEOUT))
            log(node_id, "info",
                f"Loop node '{data.get('label', node_id)}': {max_iterations} iterations, agent {agent_id}")
            if progress_callback:
                await progress_callback(list(logs))

            current = input_text
            for i in range(max_iterations):
                prompt = prompt_template.replace("{input}", current)
                output = await _invoke_agent(agent_id, prompt, max_retries=node_retries, timeout_seconds=node_timeout,
                                             path=f"{path}/{node_id}/{i}")
                log(node_id, "info", f"Loop iteration {i + 1}/{max_iterations}:\n{output}")
                current = output

            results[node_id] = current
            log(node_id, "success", f"Loop complete. Final output:\n{current}")

        # ─── DISCUSSION ───────────────────────────────────────────────────────
        elif node_type == "discussion":
            disc_type = data.get("discussion_type", "brainstorm")
            disc_title = data.get("label", "Workflow Discussion")
            disc_topic = data.get("topic", "{input}")
            disc_topic = disc_topic.replace("{input}", input_text)
            participant_names = [
                n.strip()
                for n in data.get("participant_names", "").split(",")
                if n.strip()
            ]
            moderator_name = data.get("moderator_name", "").strip() or None
            max_rounds = int(data.get("max_rounds", 2))

            log(node_id, "info",
                f"Discussion node '{disc_title}': type={disc_type}, "
                f"participants={participant_names}, rounds={max_rounds}")
            if progress_callback:
                await progress_callback(list(logs))

            if flow:
                # Its rounds aren't durable runs. One that is cut off isn't held again.
                await flow.once(f"discussion {path}/{node_id}")
            try:
                from sqlalchemy import select
                from app.models.agent import Agent
                from app.models.discussion import Discussion as DiscModel
                from app.core.discussion_engine import discussion_engine

                async with async_session_factory() as db:
                    # Resolve participant names to IDs
                    participant_ids = []
                    for pname in participant_names:
                        result = await db.execute(
                            select(Agent).where(Agent.name.ilike(pname))
                        )
                        agent = result.scalars().first()
                        if agent:
                            participant_ids.append(agent.id)
                        else:
                            log(node_id, "warning", f"Participant '{pname}' not found")

                    # Resolve moderator
                    moderator_id = None
                    if moderator_name:
                        result = await db.execute(
                            select(Agent).where(Agent.name.ilike(moderator_name))
                        )
                        mod_agent = result.scalars().first()
                        if mod_agent:
                            moderator_id = mod_agent.id

                    if not participant_ids:
                        results[node_id] = "[No participants found for discussion]"
                        log(node_id, "error", "No valid participants resolved")
                        await save(node_id)
                        continue

                    disc = DiscModel(
                        title=disc_title,
                        topic=disc_topic,
                        type=disc_type,
                        participant_agent_ids=participant_ids,
                        moderator_agent_id=moderator_id,
                        max_rounds=max_rounds,
                        messages=[],
                    )
                    db.add(disc)
                    await db.commit()
                    await db.refresh(disc)
                    disc_id = disc.id

                # Run the discussion engine
                summary = ""
                action_items = []
                async for event in discussion_engine.run(disc_id):
                    if event.get("type") == "summary":
                        summary = event.get("summary", "")
                        action_items = event.get("action_items", [])
                    elif event.get("type") == "error":
                        log(node_id, "error", f"Discussion error: {event.get('message')}")

                output_parts = [f"DISCUSSION SUMMARY:\n{summary}"]
                if action_items:
                    output_parts.append(
                        "ACTION ITEMS:\n" + "\n".join(f"- {item}" for item in action_items)
                    )
                results[node_id] = "\n\n".join(output_parts)
                log(node_id, "success", f"Discussion concluded:\n{results[node_id]}")

            except Exception as e:
                results[node_id] = f"[Discussion failed: {e}]"
                log(node_id, "error", f"Discussion failed: {e}")

        # ─── SUB-WORKFLOW ─────────────────────────────────────────────────────
        elif node_type == "sub_workflow":
            sub_id = data.get("workflow_id", "")
            log(node_id, "info", f"Sub-workflow node '{data.get('label', node_id)}': executing {sub_id}")
            
            within = (resume[1:] or None) if here and here["node_id"] == node_id else None
            if flow and not within:
                await save(node_id)  # what the sub-workflow saves goes below this
            sub_result = await execute_workflow_enhanced(
                sub_id, initial_input=input_text, current_depth=current_depth + 1, resume=within,
                path=f"{path}/{node_id}")
            
            # Merge logs
            for sl in sub_result.get("logs", []):
                logs.append({**sl, "message": f"[{data.get('label', node_id)}] {sl['message']}"})
                
            if sub_result["status"] == "waiting_approval":
                gate = sub_result["gate"]
                gate["frames"].insert(0, frame(node_id))
                return {"status": "waiting_approval", "logs": logs, "results": results, "final_output": "", "gate": gate}
            
            if sub_result["status"] == "failed":
                results[node_id] = "[Sub-workflow failed]"
                log(node_id, "error", f"Sub-workflow {sub_id} failed.")
            else:
                results[node_id] = sub_result.get("final_output", "")
                log(node_id, "success", f"Sub-workflow {sub_id} finished.")

        else:
            log(node_id, "warning", f"Unknown node type '{node_type}' — skipping")
            results[node_id] = input_text
        await save(node_id)

    # Calculate final output: join all nodes that have no successors and were not skipped
    final_parts = []
    for node_id in exec_order:
        if node_id not in skipped and not successors.get(node_id):
            if node_id in results:
                final_parts.append(results[node_id])
    
    final_output = "\n\n---\n\n".join(final_parts).strip()

    return {"status": "success", "logs": logs, "results": results, "final_output": final_output}
