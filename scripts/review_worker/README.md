# Review worker

Runs the tests of one commit in a sealed copy and sends what it saw to Sutra. It needs macOS, because its
sandbox is `sandbox-exec`, and only Python's standard library.

## Start it

1. Copy `repos.example.json` to a folder outside the repository and put in your paths.
2. In Sutra's `.env`: `REVIEW_ENABLED=true` and `REVIEW_WORKER_TOKEN=` with the output of
   `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`. Restart Sutra.
3. `REVIEW_WORKER_TOKEN=<the same> python3 scripts/review_worker/worker.py /path/to/repos.json`

Then open Reviews in Sutra. Only the owner and admins see it. Nothing starts a review by itself.
`REVIEW_AGENT_ID` is optional: a private agent that adds an explanation when tests fail.

## What a commit under review can do

It runs as you, but it can only read and write its own copy, and read system files, the tools in
`/opt/homebrew` and the folders in `read`. It has no network, none of your environment, keys, Keychain or
services, and it can't reach Sutra, Powerdial, databases or model servers on this Mac.
Time, memory, processes, disk and output are limited. Whatever it leaves running is ended.

Things to know:

- **Never put a folder with secrets in `read`.** A test can print what it reads, and the output goes to Sutra.
- Ports on this Mac that nothing listened on when the tests started aren't blocked. A service you start
  meanwhile could be reached. So could a port the tests themselves open, from your local network.
- Commands come only from `repos.json`. Sutra sends a name and a commit, nothing else.
- Dependencies are those installed for your checkout. A commit that needs others will fail or say "could not run".
