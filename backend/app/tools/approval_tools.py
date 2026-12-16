"""LangChain tools for agents to request human approval before high-stakes actions."""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

from langchain_core.tools import tool

from app.db.session import async_session_factory

logger = logging.getLogger(__name__)

APPROVAL_TOOL_IDS = {"request_approval"}

def create_approval_tools(agent_id: str):
    """Create approval tools bound to a specific agent as the requester."""

    @tool
    async def request_approval(
        title: str,
        description: str,
        category: str = "general",
        risk_level: str = "medium",
        reasoning: str = "",
        alternatives: str = "",
        risk_assessment: str = "",
        recommended_action: str = "",
        action_payload: str = "",
        expires_in_minutes: int = 60,
    ) -> str:
        """Request human approval before proceeding with a high-stakes action.

        Use this tool when you need to take an action that is:
        - financial: involves money, budget, or purchasing decisions
        - external: sends emails, posts to social media, contacts external parties
        - destructive: deletes data, files, or makes irreversible changes
        - strategic: major decisions affecting product direction or organization

        An approval starts the prompt in action_payload as a task of yours. It doesn't
        approve single actions: those are shown to the user one by one, with their exact content.

        Args:
            title: Short title for the approval request (max 300 chars).
            description: Clear description of what you want to do and why.
            category: One of: financial, external, destructive, strategic, general.
            risk_level: One of: low, medium, high, critical.
            reasoning: Your reasoning for why this action is needed.
            alternatives: Other options you considered.
            risk_assessment: What could go wrong if this proceeds.
            recommended_action: What you recommend the human approve.
            action_payload: JSON string with the action to execute if approved.
                            Format: {"type": "run_prompt", "prompt": "..."}
            expires_in_minutes: Minutes until this request expires (default 60).

        Returns JSON with the approval_id and status message.
        """
        valid_categories = {"financial", "external", "destructive", "strategic", "general"}
        valid_risk_levels = {"low", "medium", "high", "critical"}

        if category not in valid_categories:
            category = "general"
        if risk_level not in valid_risk_levels:
            risk_level = "medium"

        context = {
            "reasoning": reasoning,
            "alternatives": alternatives,
            "risk_assessment": risk_assessment,
            "recommended_action": recommended_action,
        }

        parsed_payload = None
        if action_payload:
            try:
                parsed_payload = json.loads(action_payload)
            except json.JSONDecodeError:
                parsed_payload = {"raw": action_payload}

        # The agent's "auto_approve_below" is no longer used: the model states the risk itself,
        # so it would be approving its own request.
        from app.models.approval_request import ApprovalRequest

        async with async_session_factory() as db:
            expires_at = datetime.now(timezone.utc) + timedelta(minutes=expires_in_minutes)

            req = ApprovalRequest(
                title=title,
                description=description,
                category=category,
                risk_level=risk_level,
                context=context,
                action_payload=parsed_payload,
                requester_agent_id=agent_id,
                expires_at=expires_at,
            )
            db.add(req)
            await db.commit()
            await db.refresh(req)

            logger.info(f"Agent {agent_id} created approval request {req.id}: {title!r}")

            try:
                from app.api.websocket import ws_manager
                await ws_manager.broadcast({
                    "type": "approval_requested",
                    "approval_id": req.id,
                    "title": title,
                    "risk_level": risk_level,
                    "category": category,
                    "requester_agent_id": agent_id,
                })
            except Exception as e:
                logger.warning(f"WebSocket broadcast failed for approval {req.id}: {e}")

            # Notify via Telegram (fire-and-forget)
            try:
                from app.integrations.telegram_bot import notify_approval_via_telegram
                asyncio.create_task(notify_approval_via_telegram(
                    approval_id=req.id,
                    title=title,
                    description=description,
                    category=category,
                    risk_level=risk_level,
                    agent_id=agent_id,
                ))
            except Exception as e:
                logger.debug(f"Telegram approval notification skipped: {e}")

            return json.dumps({
                "approval_id": req.id,
                "status": "pending",
                "message": (
                    f"Approval request submitted to human reviewers. "
                    f"Request ID: {req.id}. "
                    f"I have paused this action and am awaiting human sign-off. "
                    f"The request expires in {expires_in_minutes} minutes. "
                    f"You can review it at /approvals."
                ),
            })

    return [request_approval]
