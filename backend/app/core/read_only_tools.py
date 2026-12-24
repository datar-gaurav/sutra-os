"""Which tools only read.

Used to decide what voice turns may call and what may run again after a crash.
Everything not listed counts as having effects. MCP servers can label their own
tools read-only, but a wrong label would let an action through, so those labels
are ignored; name the tool in READ_ONLY_TOOLS instead.

mail_recent and mail_read_message read Apple Mail through the Smart Organizer bridge and change nothing (unlike
read_emails, which fetches over IMAP).

read_emails is left out on purpose: fetching marks mail as read, so a repeat that
asks for unread mail would miss it.
"""

READ_ONLY = frozenset({
    "read_file", "list_directory", "search_files", "get_system_info", "list_processes", "get_clipboard",
    "search_memory", "search_knowledge_base", "read_skill_file", "list_playbooks", "load_playbook",
    "list_tasks", "get_task", "get_my_goals", "list_agent_templates", "list_workflows", "get_workflow_details",
    "list_my_triggers", "fleet_list_jobs", "open_tools", "runtime_scripts_list_tasks",
    "runtime_scripts_get_status", "feedhive_list_triggers", "evolve_get_platform_stats", "evolve_get_error_patterns",
    "evolve_get_system_errors", "notion_search", "notion_get_page", "notion_query_database",
    "linear_list_issues", "jira_search_issues", "slack_list_channels", "gitlab_list_issues",
    "github_list_issues", "github_get_file", "github_search_code", "gdrive_search_files", "gdrive_read_file",
    "gdrive_list_folder", "gcal_list_events", "read_review",
    "cadence_brief", "cadence_tasks", "cadence_goals", "cadence_agenda", "cadence_review", "mail_recent", "mail_read_message",
    "list_agents", "recent_activity",
})


def is_read_only(tool: str) -> bool:
    from app.core.system_settings import sys_settings

    extra = {t.strip() for t in str(sys_settings.get("read_only_tools") or "").split(",") if t.strip()}
    return tool in READ_ONLY or tool in extra
