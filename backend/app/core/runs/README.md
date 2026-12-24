# Durable runs

A chat turn that survives a dropped connection, a crash or a restart. Off unless `RUNS_API_ENABLED=true`. `/api/chat` and `/api/chat/stream` work as before either way.

## API

| Call | Does |
| --- | --- |
| `GET /api/runs/capabilities` | `{"enabled": true, "version": 1, ...}`. Check this first; don't guess from a failure |
| `POST /api/runs/` with `Idempotency-Key` | Starts a run (201). Same key and same request: the same run (200). Same key, other request: 422 |
| `GET /api/runs/{id}` | State, result, and each tool call with its status |
| `GET /api/runs/{id}/events?after=N` | Server-sent events after number N, until the run ends. `Last-Event-ID` works too; `stream=false` returns a list |
| `POST /api/runs/{id}/cancel`, `/pause`, `/resume` | See below |
| `POST /api/runs/{id}/confirm` | Keeps a tentative run, see below |
| `POST /api/runs/{id}/effects/{effect}/resolve` | `{"outcome": "applied" or "not_applied", "note", "resume"}` |

The request body is the chat body plus `background`, `deadline_seconds` and `tentative`. Keys and runs belong to the signed-in user; anyone else gets 404. A key is remembered as long as the run's metadata (30 days).

## Rules for clients

- Event numbers start at 1, have no gaps and are stored before they are sent. Remember the last one you handled, reconnect with it, ignore any you have seen.
- Show the text of `token` events in order. On `resumed` or `text_reset`, drop text with a number above `keep_text_through_seq`: that model call was abandoned and is repeated. The number can be 0: then all text so far is replaced by the next `token`. This happens after a crash, when the last words of a saved step had not been stored.
- The last event is `succeeded`, `failed`, `cancelled` or `outcome_unknown`. The content of `succeeded` is the whole reply. After an `outcome_unknown` that a person has answered, `queued` follows and the run goes on.
- If a task needs durability and `enabled` is false, report that. Don't send it to chat instead.

## Tentative runs

For speech: the answer is worked out while the person may still go on speaking. Start the run with `"tentative": true`.

- It never has tools, not even after it is confirmed. Naming tools together with `tentative` is refused (422). If the request may need a tool, wait until the person has finished and start an ordinary run.
- Until it is confirmed, nothing of it is in the conversation, and no fact, memory or project switch follows from it. A request that switches project waits for the confirmation before the model is asked.
- `confirm` keeps it, also after it has ended. `cancel` withdraws it, also after it has ended, and empties its text. Whichever comes first counts; `confirm` after `cancel` is refused (409).

## Stopping

| Request | Model call under way | Tool with effects under way | Afterwards |
| --- | --- | --- | --- |
| Pause | Dropped, repeated on resume | Finishes, result kept | `paused`; resume continues from the last step |
| Cancel | Dropped | Gets `RUNS_CANCEL_GRACE_SECONDS` to finish, then is cut off | `cancelled`, or `outcome_unknown` if it was cut off |
| Deadline | Dropped | As cancel | `failed` with code `deadline`, or `outcome_unknown` |
| Shutdown | Dropped | As cancel | Back in the queue |

No tool starts after any of these. A cancel isn't weakened by a later pause.

## After a crash

Another executor takes the run once its lease (`RUNS_LEASE_SECONDS`) has run out.

| When it stopped | What happens |
| --- | --- |
| During a model call | That call is repeated |
| Before a tool was recorded | The tool runs, for the first time |
| During a read-only tool | It runs again |
| During any other tool, or it raised an error part-way | `outcome_unknown`. Never repeated; a person answers with `resolve` |
| After a tool's result was recorded | The result is reused |

Every executor write checks a lease number that goes up with each takeover, so an executor that was asleep or stuck can't write or start another tool. A tool it had already started can still finish; it is then reported as unknown.

Permissions are checked again on recovery: the stricter of then and now applies, a private run stays private, and a run stops if its user is inactive or its agent lost access to memories it had already read.

Unlisted tools count as having effects (`app/core/read_only_tools.py`). Add your own read-only ones with `READ_ONLY_TOOLS`. Work that another agent does through `ask_agent` is covered as one action. Agents that run as a command-line program (Claude Code, Codex) and composed agents are refused.

## What is kept

| Data | Kept |
| --- | --- |
| Saved steps | Until the run ends (with an unknown action, as long as private content) |
| Message text, tool arguments and results in run tables | `RUNS_CONTENT_RETENTION_DAYS`, 7 |
| Other run and event data | `RUNS_EVENT_RETENTION_DAYS`, 30 |
| Actions with an unknown outcome | Until someone answers, whatever their age |

The conversation itself is in `messages`, and traces in `execution_traces`, as for any chat; these settings don't affect them. Deleting a conversation empties its finished runs at the next hourly cleanup.
