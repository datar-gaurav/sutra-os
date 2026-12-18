"""Read-only check before the controlled desktop trial (Preview). Changes nothing.

    docker compose exec -T backend python - < scripts/desktop_trial_preflight.py

Says what is in place and what activation would still have to change. Nothing here turns anything on:
activation is a separate decision, and the last step is always the owner's finger in the Mac app.
"""
import asyncio

from sqlalchemy import select

from app.config import settings
from app.core import desktop
from app.db.session import async_session_factory
from app.models.agent import Agent


def line(ok, text):
    print(("  ok   " if ok else "  TODO ") + text)


async def main():
    print("Sutra side")
    line(settings.desktop_mode.strip().lower() == "dry_run",
         f"DESKTOP_MODE is '{settings.desktop_mode}' (dry_run now; 'on' is the activation step, then recreate backend)")
    line(settings.proactive_mode == "shadow", f"PROACTIVE_MODE is '{settings.proactive_mode}' (stays shadow)")
    line(desktop.APPS[1] == "Preview" or "Preview" in desktop.APPS, f"Preview is a supported app: {desktop.APPS}")
    async with async_session_factory() as db:
        for a in (await db.execute(select(Agent).where(Agent.name == "Voice"))).scalars():
            tools = list(a.enabled_tools or [])
            caps = a.capabilities or {}
            line("desktop_dry_run" in tools, f"Voice has desktop_dry_run: {'desktop_dry_run' in tools}")
            line("desktop_act" not in tools, "Voice does NOT have desktop_act yet (activation adds it)")
            line(bool(caps.get("mac_apps")), f"Voice has the capability mac_apps: {caps.get('mac_apps')}")
            line(a.execution_profile == "private_local", f"Voice execution profile: {a.execution_profile}")
    print("\nUse so far (GET /api/desktop/usage)")
    user = None
    async with async_session_factory() as db:
        from sqlalchemy import text
        row = (await db.execute(text("select user_id from desktop_requests order by created_at desc limit 1"))).first()
        user = row[0] if row else None
    if user:
        use = await desktop.usage(user)
        for mode in ("dry_run", "act"):
            u = use[mode]
            print(f"  {mode:8} requests={u['requests']} counted={u['counted']} first={u['first']} days_since_first={u['days_since_first']}")
        print("  still needed for S8.3:", use["real_use_still_needed"])
    else:
        print("  no desktop requests recorded yet")
    print("\nOn the Mac (check by eye, they are not readable from here)")
    print("  - Powerdial menu > Other apps: Preview ticked, 'dry run on'; 'Doing it' still off")
    print("  - the test file exists, e.g. ~/Documents/desktop-trial.pdf")


asyncio.run(main())
