"""Asking the Mac what it would do (app/core/desktop.py). There is no tool that does it."""

from langchain_core.tools import tool

DESKTOP_TOOL_IDS = {"desktop_dry_run"}


def create_desktop_tools(agent_id: str):
    @tool
    async def desktop_dry_run(steps: list[dict]) -> str:
        """Ask the Mac what some steps in a Mac app would be and need. Nothing is done, and it can't be done yet.

        Args:
            steps: One to five steps, all in one app (TextEdit, Preview, Notes or Finder). Each has "action" and "app", and:
                look_at_window: nothing more. bring_forward: nothing more.
                open_document and show_in_finder: "path", complete. show_in_finder only with app Finder.
                type_text: "window", "control", "text". press: "window", "control".
        """
        from app.core import automations, desktop

        user = automations.acting_for.get()
        if user is None:
            return "This can only be asked in a durable run or an automation."
        try:
            return await desktop.wait(await desktop.ask(user, agent_id, steps))
        except desktop.Refused as e:
            return f"Nothing was asked. {e}"

    return [desktop_dry_run]
