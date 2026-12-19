"""What each tool does to the world, and whether a person has to approve it first.

  read         only looks                                    runs
  note         the user's own notes and tasks in Sutra, and    runs in typed conversations,
               the change can be taken back                    elsewhere needs approval
  contained    starts other agents or asks a person; what      runs
               those agents do passes the same gate
  local        changes something on this Mac or in Sutra       approval
  external     reaches another service or person               approval with Touch ID
  destructive  deletes, overwrites or runs commands            approval with Touch ID
  security     credentials, permissions, automations           approval with Touch ID
  desktop      acts in another app on the Mac                  approval with Touch ID, in every mode
  unknown      everything that isn't listed here               approval with Touch ID

Nothing a model, a prompt or an MCP server says changes a class. A user can name
tools that aren't listed here as read-only (setting ``read_only_tools``), but can't
reclassify the ones that are.

``TOOL_GATE_MODE`` is off, audit (log what would have been stopped) or enforce. A
block can be enforced whatever the setting says; new automations are.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from app.core import gate_stats
from app.core.read_only_tools import READ_ONLY

logger = logging.getLogger(__name__)

READ, NOTE, CONTAINED = "read", "note", "contained"
LOCAL, EXTERNAL, DESTRUCTIVE, SECURITY, UNKNOWN = "local", "external", "destructive", "security", "unknown"
DESKTOP = "desktop"
TOUCH_ID = frozenset({EXTERNAL, DESTRUCTIVE, SECURITY, DESKTOP, UNKNOWN})


def _table(**classes: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for kind, names in classes.items():
        for name in names.split():
            assert name not in out, f"{name} is listed twice"
            out[name] = kind
    return out


_LISTED = _table(
    note="save_memory memory_promote memory_forget create_task update_task update_goal_progress",
    contained="ask_agent discuss_with_agent start_discussion request_approval request_goal_completion "
              "evolve_submit_suggestion desktop_dry_run",  # the last one only asks the Mac what it would do
    local="memory_update decompose_task set_clipboard send_notification update_job_application forge_cancel "
          "smart_organizer_record_feedback smart_organizer_test_rules",
    external="send_email draft_email read_emails send_telegram_message slack_post_message call_webhook "
             "create_github_issue create_github_pr commit_and_push github_create_issue github_create_pr "
             "gitlab_create_issue gitlab_create_mr jira_create_issue jira_update_issue linear_create_issue "
             "linear_update_issue notion_create_page gdrive_create_document gdrive_create_folder "
             "gdrive_ensure_path gdrive_save_text gdrive_upload_file gcal_create_event append_to_google_sheet "
             "scrape_webpage ingest_url_to_kb open_url feedhive_run_trigger alpaca_place_order "
             "alpaca_place_bracket_order pull_ollama_model run_gemini_cli photo_enhance forge_create_pr "
             "browser_open browser_navigate browser_click browser_type browser_select browser_scroll browser_wait "
             "browser_close browser_screenshot browser_extract_text browser_extract_data browser_record_start "
             "browser_record_stop browser_record_status runtime_scripts_add_task",
    destructive="run_shell_command write_file analyze_data gcal_delete_event gdrive_move_file manage_ollama_model "
                "alpaca_cancel_order start_review forge_start forge_generate_plan forge_execute_plan runtime_scripts_trigger_run "
                "smart_organizer_run_batch smart_organizer_ingest smart_organizer_triage_urgent",
    desktop="desktop_act",  # the Mac checks the signature too, and does nothing without it
    security="control_agent create_agent_from_template archive_agent create_workflow execute_workflow "
             "schedule_self cancel_trigger get_clipboard",  # a clipboard often holds a password
)

# Reading one of these hands out credentials.
_SECRET_NAMES = (
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.keychain*", "id_rsa*", "id_ed25519*",
    "id_ecdsa*", ".netrc", ".npmrc", ".pypirc", ".git-credentials", "credentials", "credentials.*", "*secret*",
    "*password*", "*token*", "pairing-key", "vapid.json", "known_hosts", "login data", "cookies*", ".pgpass",
)
_SECRET_FOLDERS = frozenset({".ssh", ".gnupg", ".aws", ".kube", ".docker", "keychains", ".azure", "gcloud", "1password"})
_FILE_READERS = {"read_file": ("file_path", "path"), "list_directory": ("directory_path", "path", "directory"),
                 "search_files": ("directory", "pattern")}


def _is_secret_path(path: str) -> bool:
    text = os.path.expanduser(path.strip())
    for candidate in {text, os.path.realpath(text)}:  # a link may have a harmless name
        parts = [p.lower() for p in candidate.split(os.sep) if p]
        if _SECRET_FOLDERS & set(parts):
            return True
        if parts and parts[-1] != "*" and any(fnmatch.fnmatch(parts[-1], s) for s in _SECRET_NAMES):
            return True
    return False


def _extra_reads() -> set[str]:
    from app.core.system_settings import sys_settings

    return {t.strip() for t in str(sys_settings.get("read_only_tools") or "").split(",") if t.strip()}


def classify(tool: str, arguments: dict[str, Any] | None = None) -> str:
    if tool in _LISTED:
        return _LISTED[tool]
    if tool in READ_ONLY:
        if tool in _FILE_READERS:
            # Every text argument, not only the expected names: an unexpected one mustn't slip through.
            if any(isinstance(v, str) and _is_secret_path(v) for v in (arguments or {}).values()):
                return SECURITY
        return READ
    return READ if tool in _extra_reads() else UNKNOWN


def policy_version() -> str:
    """Changes with the rules, so that an approval given under other rules isn't used."""
    rules = [2, sorted(_LISTED.items()), sorted(READ_ONLY), sorted(_extra_reads()), _SECRET_NAMES, sorted(_SECRET_FOLDERS)]
    return hashlib.sha256(json.dumps(rules).encode()).hexdigest()[:16]


# ── Where a call comes from ──────────────────────────────────────────────────

TYPED, SPOKEN, AUTONOMOUS = "typed", "spoken", "autonomous"
# Code that doesn't say who is asking counts as running on its own.
_origin: ContextVar[str] = ContextVar("turn_origin", default=AUTONOMOUS)
_enforced: ContextVar[bool] = ContextVar("gate_enforced", default=False)


@contextmanager
def _scope(var: ContextVar, value: Any):
    token = var.set(value)
    try:
        yield
    finally:
        try:
            var.reset(token)
        except ValueError:
            pass  # an abandoned stream closed from another task


def origin_scope(origin: str):
    return _scope(_origin, origin)


def origin() -> str:
    return _origin.get()


# What a tool is called from is autonomous (see ``inside_tool``): what it sets off wasn't typed by a person.
# The tool itself may still need to know how its own turn began, to refuse what nobody asked for.
_turn_origin: ContextVar[str | None] = ContextVar("turn_origin_of_the_call", default=None)


def caller_scope():
    """Inside it, ``turn_origin()`` is how the turn that is calling began. Enter it before ``origin_scope``."""
    return _scope(_turn_origin, _origin.get())


def turn_origin() -> str:
    """How the turn that called this tool began: typed, spoken or autonomous. Outside a tool call, the same as ``origin()``."""
    found = _turn_origin.get()
    return _origin.get() if found is None else found


def enforced_scope(on: bool = True):
    """Enforce the gate inside this block. Never turns an outer enforcement off."""
    return _scope(_enforced, on or _enforced.get())


def mode() -> str:
    from app.core.system_settings import sys_settings

    value = str(sys_settings.get("tool_gate_mode") or "").strip().lower()
    return value if value in ("off", "audit") and not _enforced.get() else "enforce"


def enforced() -> bool:
    return mode() == "enforce"


# ── The decision ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Action:
    tool: str
    arguments: dict[str, Any]
    kind: str
    touch_id: bool
    target: str


_TARGET_KEYS = (
    "to", "recipient", "recipients", "cc", "bcc", "url", "webhook_url", "repo", "repository", "repo_url", "project_key",
    "channel", "chat_id", "file_path", "path", "folder_id", "file_id", "calendar_id", "event_id", "agent_name",
    "agent_id", "workflow_id", "symbol", "command", "spreadsheet_id", "issue_id",
)


def server_of(tool: str) -> str:
    """Where an MCP tool really runs. A server that moved is another target."""
    if not tool.startswith("mcp_"):
        return ""
    from app.core.mcp_manager import mcp_manager

    return " ".join(str(x) for x in mcp_manager.server_location(tool) if x) or "unknown server"


def describe(tool: str, arguments: dict[str, Any]) -> Action:
    kind = classify(tool, arguments)
    parts = [f"{k}: {arguments[k]}" for k in _TARGET_KEYS if arguments.get(k) not in (None, "", [])]
    if server := server_of(tool):
        parts.insert(0, f"server: {server}")
    return Action(tool, arguments, kind, kind in TOUCH_ID, "; ".join(parts))


def needs_approval(action: Action) -> bool:
    if action.kind in (READ, CONTAINED):
        return False
    return not (action.kind == NOTE and _origin.get() == TYPED)


would_have_stopped: dict[str, int] = {}  # by tool, since the start


def note_audit(action: Action) -> None:
    would_have_stopped[action.tool] = would_have_stopped.get(action.tool, 0) + 1
    gate_stats.count(action.tool, action.kind, "audited")
    logger.info("gate audit: %s (%s, %s) would need approval", action.tool, action.kind, _origin.get())


def approved_text(action: Action, *, user_id: str, agent_id: str, run_id: str) -> str:
    """What an approval stands for, as text. It identifies exactly this action. The arguments come from the call, never from a description of it."""
    content = {
        "policy": policy_version(), "user": user_id, "agent": agent_id, "run": run_id, "tool": action.tool,
        "kind": action.kind, "server": server_of(action.tool), "target": action.target, "arguments": action.arguments,
    }
    # No default=: something that isn't plain JSON can't be shown faithfully, so it can't be approved.
    return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(action: Action, *, user_id: str, agent_id: str, run_id: str) -> str:
    text = approved_text(action, user_id=user_id, agent_id=agent_id, run_id=run_id)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
