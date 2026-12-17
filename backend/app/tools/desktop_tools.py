"""Asking the Mac what it would do, and asking it to do it (app/core/desktop.py)."""

from langchain_core.tools import tool

DESKTOP_TOOL_IDS = {"desktop_dry_run", "desktop_act"}


def create_desktop_tools(agent_id: str):
    @tool
    async def desktop_dry_run(steps: list[dict]) -> str:
        """Ask the Mac what some steps in a Mac app would be and need. Nothing is done.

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

    @tool
    async def desktop_act(steps: list[dict]) -> str:
        """Open a document, bring an app to the front or show a file on the user's Mac. The user approves exactly these steps with Touch ID.

        Args:
            steps: One to five steps, all in one app (TextEdit, Preview, Notes or Finder). Each has "action" and "app", and:
                bring_forward: nothing more. open_document (TextEdit or Preview): "path", complete.
                show_in_finder: "path", complete, only with app Finder.
        """
        from app.core import automations, desktop
        from app.core.runs.turn import current_call
        from app.core.turn_run import NotStarted

        user, call = automations.acting_for.get(), current_call.get()
        if user is None or call is None:
            raise NotStarted("This can only be asked in a durable run.")
        try:
            return await desktop.done(await desktop.act(user, agent_id, steps, call))
        except desktop.Refused as e:
            raise NotStarted(str(e)) from e

    return [desktop_dry_run, desktop_act]
