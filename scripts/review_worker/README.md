# Review worker

Runs the tests of one commit in a sealed copy and sends what it saw to Sutra. It needs macOS, because its
sandbox is `sandbox-exec`, and only Python's standard library. Tests in a container also need Docker.

## Start it

1. Copy `repos.example.json` to a folder outside the repository and put in your paths.
2. In Sutra's `.env`: `REVIEW_ENABLED=true` and `REVIEW_WORKER_TOKEN=` with the output of
   `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`. Restart Sutra.
3. `REVIEW_WORKER_TOKEN=<the same> python3 scripts/review_worker/worker.py /path/to/repos.json`

Then open Reviews in Sutra. Only the owner and admins see it. Nothing starts a review by itself.
`REVIEW_AGENT_ID` is optional: an agent that explains failures. `python -m app.cli.review_analyst <provider> <model>`
in the backend makes one with the settings it needs: private, no tools, no memory, no network.

## Stop everything

`python3 scripts/review_worker/worker.py --stop` ends every review on this Mac at once, also when Sutra doesn't
answer. Stop the worker too (Ctrl-C) if it should take no more. The Stop button on the Reviews page ends one review.

## Two ways to run the tests

| | With `"image"` | Without |
| --- | --- | --- |
| Runs in | a Docker container | a macOS sandbox |
| Network | a loopback of its own | none, only Unix sockets in its copy |
| For | tests that start servers, so most | tests without TCP, or that need macOS |

In both it has none of your files, environment, keys, Keychain or services, and can't reach Sutra, Powerdial,
databases or model servers. Nothing it opens can be reached from this Mac or your network, and a service you start
meanwhile can't be reached by it. Time, memory, processes, disk and output are limited.

In a container it can't see any folder of this Mac: the copy goes in through a pipe. The image must be on this Mac
already; a review downloads nothing. `services` get containers of their own on the same closed loopback.

Things to know:

- **Never use an image or a `read` folder with secrets in it.** A test can print what it reads, and the output goes to
  Sutra. `hide` covers folders of an image. Images of Sutra's backend built before `backend/.dockerignore` existed
  contain its `.env` in `/app`.
- Commands come only from `repos.json`. Sutra sends a name and a commit, nothing else.
- Dependencies are those of the image or your checkout. A commit that needs others will fail or say "could not run".

## Results

| Result | Means |
| --- | --- |
| Passed | Exit code 0, and tests were counted |
| Failed | At least one test failed twice in a row |
| Flaky | Tests failed, but not the same ones when the commit was tested again |
| Inconclusive | The tests ran but didn't settle it: a limit, a contradiction, or the repeat didn't finish |
| Could not run | Nothing was tested |
