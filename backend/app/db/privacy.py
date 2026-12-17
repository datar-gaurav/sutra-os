"""Keeps what private agents know away from turns that use cloud models.

Both kinds of agent share one database. Two rules, applied to every ORM query and not
left to each caller:

  written in a private turn  the row is marked ``private`` and stays so, also if the agent
                             is given a cloud model later
  read in an open turn       rows marked private, and rows of agents that are private now,
                             don't exist (``execution_profile.hides_private``)

A person in the app, and work outside a turn, see everything. Raw SQL isn't covered.
"""

from __future__ import annotations

from sqlalchemy import and_, event, inspect, or_, select, update
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria

from app.core.execution_profile import STANDARD, hides_private, is_private
from app.models.agent import Agent
from app.models.conversation import Conversation, Message
from app.models.error_log import ErrorLog
from app.models.goal import AgentGoal
from app.models.knowledge_base import Document, DocumentChunk
from app.models.memory import Memory
from app.models.project_decision import ProjectDecision
from app.models.task import Task
from app.models.trace import ExecutionTrace

# Model: the columns that hold text, and those that name an agent.
COVERED = {
    Memory: (("content",), ("agent_id",)),
    Task: (("title", "description", "notes"), ("assignee_agent_id", "creator_agent_id")),
    ProjectDecision: (("title", "decision", "reasoning"), ("agent_id",)),
    Conversation: (("title",), ("agent_id",)),
    ErrorLog: (("message", "context"), ("agent_id",)),
    ExecutionTrace: (("input_message",), ("agent_id",)),
    Document: (("title", "content"), ()),
    DocumentChunk: (("content",), ()),
    AgentGoal: (("title", "description", "progress_notes"), ("agent_id",)),
}


def _open(model, agents: tuple[str, ...]):
    """What an open turn may see of this table."""
    private_agents = select(Agent.id).where(Agent.execution_profile != STANDARD).scalar_subquery()
    columns = [getattr(model, a) for a in agents]
    return and_(model.private.is_(False), *(or_(c.is_(None), c.not_in(private_agents)) for c in columns))


def _criteria() -> list:
    limits = [with_loader_criteria(m, _open(m, agents), include_aliases=True) for m, (_, agents) in COVERED.items()]
    # Names what may be seen, not what is hidden: the limit on conversations applies inside this query too.
    seen = select(Conversation.id).where(_open(Conversation, ("agent_id",))).scalar_subquery()
    return [*limits, with_loader_criteria(Message, Message.conversation_id.in_(seen), include_aliases=True)]


@event.listens_for(Session, "do_orm_execute")
def _hide(state: ORMExecuteState) -> None:
    if hides_private() and (state.is_select or state.is_update or state.is_delete) and not state.is_column_load:
        state.statement = state.statement.options(*_criteria())


def _keep_private(session: Session, agent_id: str) -> None:
    """The agent may use cloud models from now on; what it knew before stays here."""
    for model, (_, agents) in COVERED.items():
        if not agents:
            continue
        session.execute(update(model).where(or_(*(getattr(model, a) == agent_id for a in agents))).values(private=True),
                        execution_options={"synchronize_session": False})


@event.listens_for(Session, "before_flush")
def _mark(session: Session, _context, _instances) -> None:
    for row in session.dirty:
        if isinstance(row, Agent):
            before = inspect(row).attrs.execution_profile.history.deleted
            if before and before[0] not in (None, STANDARD) and row.execution_profile == STANDARD:
                with session.no_autoflush:
                    _keep_private(session, row.id)
    if not is_private():
        return
    for row in [*session.new, *session.dirty]:
        text = COVERED.get(type(row))
        # Counting that a shared memory was used doesn't make it private; changing its text does.
        if text and (row in session.new or any(inspect(row).attrs[c].history.has_changes() for c in text[0])):
            row.private = True
