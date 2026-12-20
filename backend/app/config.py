"""Application configuration using Pydantic BaseSettings."""

import os
import logging

from cryptography.fernet import Fernet
from pydantic import field_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)


# Where services running on the Mac are, seen from this process.
_HOST = "host.docker.internal" if os.path.exists("/.dockerenv") else "127.0.0.1"


class Settings(BaseSettings):
    """Global application settings loaded from environment variables."""

    # App
    app_name: str = "Sutra"
    debug: bool = False  # Must be explicitly enabled; never default to True in prod
    sql_echo: bool = False  # logs every statement with its values: personal data, and hundreds of MB a day

    # Database
    database_url: str = "postgresql+asyncpg://sutra:sutra_dev@localhost:5432/sutra"

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # Execution profile for the whole system: "standard" or "private_local".
    # private_local applies to every agent and background job; agents can also
    # opt in one by one.
    execution_profile: str = "standard"
    # "connected" or "private_local" for the whole installation; see app/core/deployment.py.
    # private_local can't be undone in the UI, and Sutra doesn't start unless its network
    # protection works. Not set, it counts as private_local once there is a private agent.
    deployment_profile: str = ""
    # Programs a private deployment may start besides a few that only describe the machine.
    # Sutra can't see what they connect to.
    private_local_allowed_programs: str = ""
    # Hosts besides this machine that private turns may contact (comma-separated).
    # "mlflow" is the tracing container of the bundled Compose file.
    private_local_allowed_hosts: str = "mlflow"

    # Ollama
    ollama_base_url: str = "http://localhost:11434"
    # JSON object of per-model options, keyed by Ollama model name (a key without
    # a tag matches every tag). Supported: num_ctx (int), keep_alive ("30m", -1, …).
    # Unlisted models keep Ollama's default context and keep_alive "1m".
    ollama_model_options: str = ""

    # LLM API Keys (optional — managed via UI but can be seeded from env)
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    google_api_key: str = ""
    openrouter_api_key: str = ""
    perplexity_api_key: str = ""
    groq_api_key: str = ""
    clod_api_key: str = ""
    nvidia_nim_api_key: str = ""
    google_dev_api_mode: str = "N"

    # Google OAuth 2.0 (for Gmail Integration)
    cadence_bridge_url: str = ""
    cadence_bridge_token: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""

    # Drive file ID of the candidate's master resume — used as ground truth
    # by the Resume Critic in the review loop. Can also be set via env var
    # MASTER_RESUME_DRIVE_FILE_ID or through Settings UI.
    master_resume_drive_file_id: str = ""

    # GitHub Integration
    github_token: str | None = None

    # Slack
    slack_bot_token: str = ""
    slack_signing_secret: str = ""
    slack_app_token: str = ""  # For Socket Mode

    # WhatsApp (Meta Cloud API via pywa)
    whatsapp_phone_number_id: str = ""
    whatsapp_access_token: str = ""
    whatsapp_verify_token: str = "sutra-whatsapp-verify"  # Custom string for webhook verification
    whatsapp_app_secret: str = ""  # For validating webhook signatures (optional)

    # Telegram
    telegram_bot_token: str = ""
    # SHA-256 of tokens that became known. Telegram stays off with them, and works again with a new one.
    telegram_blocked_tokens: str = ""
    telegram_default_chat_id: str = ""  # Default chat/user ID for proactive agent messages

    # Security — both MUST be set via environment / .env
    secret_key: str = ""
    encryption_key: str = ""  # For API key vault — auto-generated if empty

    # CORS — comma-separated list of allowed origins
    cors_origins: str = (
        "http://localhost:3000,http://localhost:3001,"
        "http://127.0.0.1:3000,http://127.0.0.1:3001"
    )

    # Content-Security-Policy header value (configurable per environment)
    csp_header: str = "default-src 'none'; frame-ancestors 'none'"

    # JWT
    jwt_access_token_expire_minutes: int = 60
    jwt_refresh_token_expire_days: int = 7

    # Celery
    celery_broker_url: str = "redis://localhost:6379/0"
    celery_result_backend: str = "redis://localhost:6379/1"

    # Agent Tools configuration
    allowed_agent_file_paths: str = ""  # Comma-separated list of allowed absolute paths for agent file access

    # Browser Automation — playbook directory (relative to backend/ or absolute)
    playbooks_dir: str = "data/playbooks"

    # Skills — filesystem-backed manifests
    custom_skills_dir: str = "data/skills"      # writable volume for user-authored skills
    skill_routing_enabled: bool = True          # global toggle; per-agent override on Agent.skill_routing_enabled
    skill_router_strategy: str = "embedding"    # "embedding" | "llm" | "hybrid"
    skill_routing_threshold: float = 0.4        # cosine threshold for embedding strategy
    skill_router_top_k: int = 2                 # max skills to load per turn
    skill_router_ambiguity_delta: float = 0.05  # hybrid: top1−top2 below this → defer to LLM
    skill_router_llm_model: str = "llama3.1:8b" # Ollama model for LLM/hybrid routing

    # Scheduled check-ins — cron expression in America/Los_Angeles timezone
    # Default: 8:00 AM Pacific (handles DST automatically)
    checkin_cron: str = "0 8 * * *"

    # Forge — autonomous feature implementation engine
    forge_max_concurrent: int = 1             # max parallel forge requests
    forge_workspace_root: str = "/tmp/sutra-forge"  # temp clone directory
    forge_default_provider: str = "groq"      # default LLM provider for forge coding
    forge_default_model: str = "qwen/qwen3.8-27b"  # default LLM model for forge coding
    forge_recursion_limit: int = 25           # LangGraph step limit for coding agent
    forge_rate_limit_max_retries: int = 5     # max retries on rate-limit errors
    forge_rate_limit_base_delay: float = 2.0  # base delay (seconds) for exponential backoff
    # Forge queue scheduler — cron in America/Los_Angeles (PST/PDT)
    # Default: 7:00 PM Pacific every day  →  "0 19 * * *"
    forge_queue_cron: str = "0 19 * * *"

    # Fleet — multi-repo orchestrator. Sutra triages + queues; a host-side
    # worker (outside Docker, so it can use Gemini CLI's OAuth at ~/.gemini/)
    # claims jobs, runs Gemini CLI with macOS Seatbelt sandbox, pushes the
    # branch, and opens a PR. The worker auths via fleet_worker_token.
    fleet_repos: str = ""                              # comma-separated "owner/repo" list to triage
    fleet_max_concurrent: int = 1                       # server-side cap; host adds its own flock
    fleet_workspace_root: str = "~/agent_workspaces"    # host path; the worker expands ~
    fleet_worker_token: str = ""                        # shared secret the host worker presents
    fleet_triage_provider: str = "google"               # llm_registry provider for triage
    fleet_triage_model: str = "gemini-2.5-flash"        # cheap+fast triage model
    fleet_gemini_model: str = "gemini-2.5-pro"          # model the host-worker invokes
    fleet_triage_cron: str = "0 */1 * * *"              # hourly; only enqueues when queue is empty
    # Host worker is a long-running daemon on 127.0.0.1:<port>. Sutra (in Docker)
    # reaches it via host.docker.internal. Dispatch is event-driven (fired the
    # moment a job is enqueued) with a watchdog cron that picks up any stuck
    # queued jobs in case the host was offline.
    fleet_worker_url: str = "http://host.docker.internal:7476"
    fleet_watchdog_cron: str = "*/15 * * * *"           # every 15 min
    fleet_dispatch_timeout_sec: float = 5.0             # how long to wait on /run

    # Claude Code — subscription-backed provider. A purpose slot with provider
    # "claude_code" sends the whole chat turn to the host Fleet worker, which
    # runs the `claude` CLI with the user's Claude login (POST /exec/claude).
    # Uses fleet_worker_url + fleet_worker_token.
    # "chat": they only answer, through scripts/chat_worker, without any tool. "agent": as command-line
    # agents through the Fleet worker, where they may change files and run commands.
    cli_agents_mode: str = "chat"
    chat_worker_url: str = "http://host.docker.internal:7479"
    chat_worker_token: str = ""
    # The rest of this block holds for "agent" only.
    claude_code_permission_mode: str = "acceptEdits"    # default | acceptEdits | plan
    claude_code_allowed_tools: str = ""                 # comma-separated, e.g. "Bash(python3:*)"
    claude_code_timeout_sec: int = 900                  # per turn; worker caps it too
    claude_code_max_turns: int = 0                      # 0 = CLI default

    # Codex — same idea on a ChatGPT subscription (provider "codex"). The
    # worker runs `codex exec --json` with the host's `codex login`.
    codex_sandbox_mode: str = "workspace-write"         # read-only | workspace-write
    codex_reasoning_effort: str = ""                    # "" = Codex config default; low|medium|high…
    codex_timeout_sec: int = 900                        # per turn; worker caps it too

    # Social Pulse — trending content research
    social_pulse_cron: str = "*/30 * * * *"  # every 30 min
    social_pulse_default_subreddits: str = "technology,programming,business,marketing,worldnews"

    # ── Job Discovery ──────────────────────────────────────────────────────
    # Google Programmable Search (Custom Search Engine) — used by the
    # discovery adapter to broaden search beyond seeded ATS boards. Free
    # tier is 100 queries/day; we hard-cap per scheduled run below.
    google_cse_api_key: str = ""
    google_cse_id: str = ""
    # Hard cap on CSE queries fired in a single scheduled job run.
    job_discovery_cse_query_cap: int = 50
    # Default User-Agent for direct ATS adapters. Source operators block
    # blank or python-default UAs aggressively.
    job_discovery_user_agent: str = "SutraOS-JobDiscovery/0.1 (+https://github.com/anthropic/sutra)"
    # USCIS H-1B Employer Data Hub — refreshed quarterly by APScheduler.
    # Format: "minute hour day month dow" — 3am UTC on the 1st of every 3rd month.
    h1b_refresh_cron: str = "0 3 1 */3 *"

    # SMTP Notifications
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_pass: str = ""
    smtp_from: str = ""

    # ── Resilience & Performance (Phase 5.2 / 5.4) ─────────────────────────
    # LLM retry
    llm_retry_max_retries: int = 2
    llm_retry_base_delay: float = 1.0
    llm_retry_max_delay: float = 10.0

    # Circuit breaker
    circuit_breaker_failure_threshold: int = 5
    circuit_breaker_window_seconds: int = 60
    circuit_breaker_cooldown_seconds: int = 30

    # Agent watchdog
    watchdog_check_interval: int = 60
    watchdog_timeout_multiplier: int = 3
    watchdog_max_restarts: int = 3

    # Model calls to OpenAI-compatible servers: longest wait without any bytes
    llm_request_timeout_seconds: int = 120
    # Hidden reasoning, per model and kind of request; see app/core/thinking.py.
    # Off by default for voice, tool selection and memory extraction.
    # When a model fails: "say" uses the agent's next one and says so, "off" reports the failure
    model_fallback: str = "say"
    # What one request may spend when its agent sets nothing (app/core/turn_budget.py). 0: no limit.
    turn_token_budget: int = 0
    turn_tool_call_budget: int = 15
    model_thinking: str = ""
    # Let a user's turn stop a background agent's model call, which is then sent
    # again. Costs some repeated work; tools are never repeated.
    background_interrupt_inference: bool = False
    # Add a note to a reply that says it did something (asked an agent, sent a
    # message, saved, ran) when no matching tool ran in that turn.
    claim_check_enabled: bool = True

    # Prompt cache
    prompt_cache_ttl: int = 1800          # seconds (30 min)
    prompt_cache_max_messages: int = 3    # last N messages in cache key
    # S1.4: "stable" keeps the prompt prefix identical across turns (local
    # prompt-cache reuse); "legacy" restores the old per-turn system messages.
    prompt_cache_layout: str = "stable"

    # Conversation windowing
    conversation_window_size: int = 20
    # Older messages leave the window this many at a time, so the prompt prefix
    # stays cacheable between steps.
    conversation_window_step: int = 10
    summary_llm_provider: str = "groq"
    summary_llm_model: str = "openai/gpt-oss-20b"
    summary_cache_ttl: int = 3600         # 1 hour

    # More tools that only read (see app/core/read_only_tools.py), comma-separated.
    read_only_tools: str = ""

    # ── Approval of actions (S3, app/core/action_policy.py) ────────────────
    # off, audit (log what would need approval) or enforce. New workflows, jobs, triggers
    # and goals and background runs are always enforced. An unknown value means enforce.
    tool_gate_mode: str = "audit"

    # ── Durable runs (S2B, app/core/runs) ──────────────────────────────────
    workflow_approval_hours: float = 24     # a workflow's approval gate; single actions always have 10 minutes
    runs_api_enabled: bool = False          # /api/runs; chat is the same either way
    runs_lease_seconds: int = 30            # a crashed executor's runs continue after this
    runs_max_concurrent: int = 4            # of which at most one background run
    runs_deadline_seconds: int = 900        # default time limit of a run
    runs_cancel_grace_seconds: int = 10     # for an action under way to finish before it is cut off
    runs_content_retention_days: float = 7  # message text, tool arguments and results
    runs_event_retention_days: float = 30   # everything else; unresolved actions are always kept

    activity_api_enabled: bool = False      # /api/activity: a list for the inbox of another app (S5)

    # ── Proactive suggestions (S6, app/core/proactive) ─────────────────────
    proactive_mode: str = "off"             # off, or shadow: records what it would suggest, and says nothing
    proactive_timezone: str = "America/Los_Angeles"  # for the quiet hours and the limit per day
    signal_key_git: str = ""                # at least 32 characters, the same for scripts/git_signals.py
    signal_key_cadence: str = ""            # at least 32 characters, the same for scripts/cadence_signals.py
    # Meaning-based routing of spoken task questions (see app/core/voice_intent.py): off | shadow | on.
    voice_intent_mode: str = "off"
    # Intents the Mac answers itself but that need data it lacks right now (comma list); such a question goes to the Voice agent, which has the tools.
    voice_intent_exclude: str = ""
    voice_intent_high: float = 0.91
    voice_intent_margin: float = 0.0
    voice_intent_low: float = 0.60
    voice_intent_provider: str = "qwen-local"
    voice_intent_model: str = "qwen4-local"
    voice_intent_keeper_model: str = "qwen"  # the keeper's name for the model behind voice_intent_model
    voice_intent_llm_timeout: float = 8.0
    voice_intent_clarify_margin: float = 0.02   # two confusable answers this close: ask which
    voice_intent_semantic_gap: float = 0.10     # the shortcut also needs this much lead over the best general-conversation example
    voice_intent_general_gap: float = 0.0       # a question this much nearer to ordinary conversation skips the model tier
    # Weekly counts without names, for finding patterns later: automations, approvals, reviews, task_titles. Empty: none.
    pattern_sources: str = ""
    confidential_workspaces: str = ""       # names of projects and repositories that are never counted, comma-separated

    # ── Mac apps (S8, app/core/desktop.py) ─────────────────────────────────
    desktop_mode: str = "off"               # off, dry_run (the Mac says what it would do) or on (it also opens documents and shows files, each approved with Touch ID)

    # ── Repository reviews (S4, app/core/reviews.py) ───────────────────────
    review_enabled: bool = False            # nothing starts a review by itself, also when this is on
    review_worker_token: str = ""           # at least 32 characters, the same for scripts/review_worker
    review_agent_id: str = ""               # explains failures: python -m app.cli.review_analyst. Empty: none

    # ── Memory (Phase 5.1) ─────────────────────────────────────────────────
    # "deferred" queues extraction until the assistant is idle; "immediate" runs
    # it right after each reply (the old behaviour); "off" disables it.
    memory_extraction_mode: str = "deferred"
    background_idle_seconds: int = 60       # quiet time before background model work
    background_max_defer_minutes: int = 30  # longest wait under memory pressure
    memory_decay_half_life_days: int = 7
    memory_consolidation_age_days: int = 14
    memory_consolidation_decay_threshold: float = 0.1
    memory_archival_delete_days: int = 90
    memory_core_max_tokens: int = 2000
    # Nightly maintenance. Deleting (including merging old memories into a
    # summary) happens only if enabled; a dry run changes nothing at all.
    memory_auto_delete_enabled: bool = False
    memory_maintenance_dry_run: bool = False
    memory_search_mode: str = "hybrid"      # "hybrid", "semantic" or "keyword"
    memory_critical_limit: int = 20         # per agent; all of them are always in context
    memory_maintenance_cron: str = "0 3 * * *"

    # Project memory
    project_compaction_cron: str = "30 3 * * *"
    project_files_root: str = "data/projects"

    # Embeddings: "auto" (OpenAI if a key is set, else Ollama), "local" (the
    # server below) or "none". private_local turns always use the local server.
    embedding_provider: str = "auto"
    local_embedding_url: str = "http://127.0.0.1:8083/v1"
    local_embedding_model: str = "nomic-embed-text-v1.5"
    local_embedding_query_prefix: str = "search_query: "
    local_embedding_document_prefix: str = "search_document: "
    embedding_query_timeout_ms: int = 250   # then fall back to keyword matching
    # scripts/model_keeper.py. In Docker, Sutra learns from it how short the Mac's memory is.
    model_keeper_url: str = ""
    embedding_idle_seconds: int = 2         # quiet time before embedding new memories

    # Embedding batcher
    embedding_batch_size: int = 20
    embedding_flush_interval: float = 0.3

    # ── Evolve — self-improving platform agent ─────────────────────────────
    evolve_daily_cron: str = "0 6 * * *"  # 6 AM PT daily
    evolve_competitor_cron: str = "0 9 * * 1"  # 9 AM PT Mondays
    evolve_competitor_repos: str = "crewAIInc/crewAI,microsoft/autogen,langchain-ai/langgraph,langgenius/dify"

    # ── Alerting ────────────────────────────────────────────────────────
    alert_evaluation_interval_minutes: int = 30
    alert_default_cooldown_minutes: int = 30
    alert_auto_resolve_enabled: str = "true"

    # ── MLflow / LLMOps Tracing ───────────────────────────────────────────
    mlflow_enabled: bool = False
    mlflow_tracking_uri: str = "http://mlflow:5000"
    mlflow_experiment: str = "sutra-agent-runs"
    rag_eval_enabled: bool = False
    # Judge model used by the LLM-as-judge RAG eval loop. Only invoked when
    # rag_eval_enabled=True AND the eval CLI/Celery task is explicitly run.
    # Format: "<provider>/<model>". Kept cheap by default.
    rag_eval_judge_provider: str = "anthropic"
    rag_eval_judge_model: str = "claude-haiku-4-5-20251001"

    # ── Voice (STT + TTS) ──────────────────────────────────────────────────
    # Local services run on the host (Metal-accelerated). Backend in Docker
    # reaches them via host.docker.internal; local-dev uses localhost.
    whisper_local_url: str = f"http://{_HOST}:8081"  # whisper.cpp server
    kokoro_local_url: str = f"http://{_HOST}:8880"   # kokoro-fastapi (OpenAI-compatible)
    xtts_local_url: str = f"http://{_HOST}:8020"     # XTTS-v2 server (content pipeline only)
    # Cloud fallbacks (optional — managed via UI vault, seeded from env)
    elevenlabs_api_key: str = ""
    openai_tts_api_key: str = ""  # if empty, falls back to openai_api_key
    # Voice defaults
    voice_default_tts_provider: str = "kokoro_local"
    voice_default_stt_provider: str = "whisper_local"
    voice_default_voice_id: str = "af_bella"  # Kokoro female default
    voice_max_audio_seconds: int = 120  # cap on inbound voice length
    voice_telegram_summary_chars: int = 150  # transcript echo length on Telegram

    # ── Rate Limits ────────────────────────────────────────────────────────
    rate_limit_chat: str = "200/hour"
    rate_limit_auth_login: str = "10/hour"
    rate_limit_auth_register: str = "20/hour"
    rate_limit_auth_refresh: str = "60/hour"

    # ── Code execution ─────────────────────────────────────────────────────
    # Who does Forge's coding work: "builtin" (in-process pipeline),
    # "shakha" (optional plugin via the fleet worker on the Mac), or
    # "disabled". Unknown values behave as disabled.
    code_executor: str = "builtin"

    # ── Registration ───────────────────────────────────────────────────────
    # The first account is always allowed and becomes the owner. After that,
    # /auth/register is closed unless ALLOW_REGISTRATION=true. Deliberately
    # env-only (not in system_settings.SETTINGS_SCHEMA) so a logged-in session
    # cannot reopen sign-ups from the Settings UI.
    allow_registration: bool = False

    @field_validator("encryption_key", mode="before")
    @classmethod
    def ensure_encryption_key(cls, v: str) -> str:
        """Auto-generate an ephemeral Fernet key if ENCRYPTION_KEY is not set."""
        if not v:
            key = Fernet.generate_key().decode()
            logger.warning(
                "ENCRYPTION_KEY is not set — generated an ephemeral key. "
                "LLM API keys encrypted this session will NOT be recoverable after restart. "
                "Set ENCRYPTION_KEY in .env to persist encrypted secrets."
            )
            return key
        return v

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",  # Allow extra environment variables without crashing
    }


settings = Settings()
