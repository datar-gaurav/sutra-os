"""Durable agent runs: a chat turn that survives disconnects, crashes and restarts.

Postgres is the only record. A run is claimed under a lease, saves LangGraph's
state after every step, and records each tool call before it starts. After a
crash another executor continues from the last step; a tool that may already
have acted is never repeated.

  store.py        leases, fenced writes, numbered events, API operations, retention
  checkpoints.py  LangGraph checkpoint saver over the run tables
  tools.py        which tools are safe to repeat
  turn.py         one run's tool record and retry rules (extends TurnRun)
  executor.py     claims runs and drives the orchestrator

Off unless RUNS_API_ENABLED. /api/chat and /api/chat/stream don't use any of this.
"""
