# What can act, and what controls it

Agents' tools all pass one gate (`app/core/action_policy.py`, `TurnRun.tool_call` and
`DurableTurn.tool_call`). This is the list of everything **outside** it that reaches another
service, starts a program or runs an agent. `tests/test_execution_paths.py` fails when code gains
such a place that isn't listed here.

In a private deployment the network guard (`execution_profile.py`) also refuses every address that
isn't on this Mac, whatever the table says.

Kinds of control:

- **gate** runs an agent, whose tools pass the gate. In enforce mode an action that needs approval waits for it.
- **permission** acts without an agent. A signed-in person permits exactly this set-up, and any
  change ends the permission (`service_permissions.py`). Set-ups from before S3.1 go on in audit mode.
- **person** only runs when a signed-in person or a program with their API key asks for it.
- **model** sends a prompt to the model provider that the user configured.
- **reads** fetches public pages or the state of a service. It changes nothing there, but the
  address or the search words leave the Mac.
- **reply** answers in the chat that a message came from, or notifies the user's own chat.

## Agents and automations

| File | Does | Control |
|---|---|---|
| `core/runs/executor.py` | durable runs | gate, can wait for approval |
| `agents/factory.py` | builds agents | gate |
| `core/approval_requests.py` | starts a prompt a person approved, if durable runs are off | gate, always enforced |
| `core/workflow_engine.py` | agent steps of workflows | gate, can wait for approval if durable; a workflow's own gates wait 24 hours |
| `core/goal_engine.py` | check-ins and triggers | gate, can wait for approval if durable |
| `core/resume_review_loop.py` | agents that improve a résumé; reads it from Drive | gate, person |
| `api/routes/chat.py` | chat | gate, person |
| `cli/gemini.py` | command-line agent | gate, person |
| `core/scheduler.py` | jobs: agents (gate); n8n, Docker scripts, email and Telegram output (permission); hourly fleet triage (permission) | gate, permission |
| `core/webhook_service.py` | outgoing webhooks | permission |
| `core/voice_intent.py` | meaning-based routing of spoken task questions: reads the local model keeper's status (this Mac only, never starts a model) and asks the already-loaded local model for a one-word answer. It can only name one of eight read-only summaries; it starts, sends and changes nothing | person (API key), reads (this Mac), model (local only); shadow mode never runs it while a turn is active |

New jobs, workflows, triggers and check-ins are durable (`core/automations.py`): each agent step is a
durable run. Those from before S3 run in memory until the gate is enforced. Steps without an agent
(n8n, Docker, messages, discussions) are recorded before they begin. One that was cut off is reported
as unknown and isn't repeated.

## Coding agents

| File | Does | Control |
|---|---|---|
| `core/forge_engine.py` | clones a repository, runs tests, pushes a branch, opens a pull request | a person approves the plan. Only a signed-in person can skip that (`auto_approve_plan`) |
| `core/code_executor/builtin.py` | opens Forge's pull request | as above |
| `core/fleet_orchestrator.py` | picks GitHub issues for a coding agent | permission if scheduled; person otherwise (API keys refused in enforce mode) |
| `core/fleet_dispatcher.py` | wakes the worker on this Mac | only for jobs that exist |
| `core/cli_agent_executor.py` | coding agents on the command line, whose own actions can't be checked one by one | refused whenever the gate is enforced |
| `core/evolve_service.py` | reads competitors' repositories | reads; its proposals need approval |

Reviews (`core/reviews.py`) start nothing in this process. The worker in `scripts/review_worker` runs a
commit's tests on the Mac, in a sandbox or a container without network or access to anything but its copy.
Only it knows the repositories and commands. A signed-in person or allowed screen starts one; an agent needs Touch ID.
Nothing starts one by itself.

## Tool servers and browser

| File | Does | Control |
|---|---|---|
| `core/mcp_manager.py` | calls tool servers, starts local ones | gate for each call; only a signed-in person can set up one that runs a program |
| `core/browser_session_manager.py` | browser for the browser tools | gate |

## Messages

| File | Does | Control |
|---|---|---|
| `integrations/slack_bot.py` | answers in Slack | gate, reply |
| `integrations/telegram_bot.py` | answers in Telegram, announces approvals; can reject, never approve | gate, reply |
| `integrations/whatsapp_bot.py` | answers in WhatsApp | gate, reply |
| `core/agent_manager.py` | says in Telegram that an agent is online | reply; not for private agents |
| `api/routes/email.py` | tests an email account | person |
| `api/routes/integrations.py` | tests an integration | person |
| `api/routes/auth_google.py` | signs in to Google | person |

## Models, search and checks

| File | Does | Control |
|---|---|---|
| `core/llm_registry.py` | lists models, checks providers | model |
| `core/model_check.py` | asks each provider which models it offers | model, person |
| `core/thinking.py` | asks a model server what it supports | model |
| `core/ollama_options.py` | asks Ollama about a model | model |
| `core/local_embeddings.py` | embeddings on this Mac | model |
| `core/local_models.py` | asks the model keeper on this Mac whether a model runs | model |
| `core/stt_service.py` | speech to text | model |
| `core/tts_service.py` | text to speech | model |
| `core/voice_registry.py` | lists voices | model |
| `api/routes/rate_limits.py` | reads a provider's limits | model, person |
| `core/rag_service.py` | fetches a page that a person adds to a knowledge base, or embeds text | reads, model |
| `core/social_pulse_service.py` | reads public posts for chosen keywords | reads |
| `api/routes/social_pulse.py` | checks keywords and feeds | reads, person |
| `core/job_discovery/http.py` | reads job boards | reads |
| `core/job_discovery/h1b_loader.py` | reads public visa data | reads |
| `core/deployment.py` | proves at startup that the network guard works | local address that doesn't exist |
