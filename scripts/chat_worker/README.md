# Claude and Codex, only to ask

Lets Sutra's agents on `claude_code` and `codex` answer questions with your subscriptions. They can't change files,
run commands, use git or connectors, or look anything up. `worker.py` says how that is enforced, `chat.sb` is the
sandbox. Agents that keep their data on this Mac can't ask them, and for the others Sutra checks what they pass on
(`backend/app/core/outside.py`).

Install:

1. `mkdir -p ~/.config/sutra-chat-worker && umask 077 && openssl rand -hex 32 > ~/.config/sutra-chat-worker/token`
2. `~/.config/sutra-chat-worker/config.json`: `{"token_file": "~/.config/sutra-chat-worker/token", "port": 7479}`
3. `backend/.env`: `CHAT_WORKER_TOKEN=` the same token. `CLI_AGENTS_MODE=chat` is the default.
4. Copy `com.sutra.chat-worker.plist` to `~/Library/LaunchAgents`, replace `__PROJECT_DIR__` and `__HOME__`, and
   `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.sutra.chat-worker.plist`

Remove: `launchctl bootout gui/$(id -u)/com.sutra.chat-worker` and delete the file.

A new version of either CLI may bring new tools. They stay out of reach: the sandbox doesn't depend on their names, and
an event the worker doesn't know ends the run.
