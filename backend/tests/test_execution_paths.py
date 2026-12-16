"""S3.1: every place that can act is listed in docs/execution-paths.md, with what controls it.

A new one fails here until somebody has decided about it.
"""

import re
from pathlib import Path

APP = Path(__file__).parents[1] / "app"
DOC = Path(__file__).parents[2] / "docs" / "execution-paths.md"

# Calls that reach another service, start a program or run an agent.
ACTS = re.compile(r"""
    \b_?httpx\.(AsyncClient|Client|post|get|put|request)\( | \baiohttp\.ClientSession\( | \brequests\.(get|post|put)\(
  | \bsubprocess\.(run|Popen|call|check_\w+)\( | \bcreate_subprocess_(exec|shell)\( | \bos\.system\(
  | \bdocker\.from_env\( | \bsmtplib\.SMTP | \bimaplib\.IMAP | \burlopen\( | \basync_playwright\(\)
  | \bGithub\( | \bAsyncApp\( | \bBot\( | \bgoogleapiclient\b | \bstdio_client\( | \bsse_client\(
  | \borchestrator\.(route|stream)_message\( | \bcreate_react_agent\( | \bsend_telegram_message\(
""", re.X)


def test_every_path_that_acts_is_listed():
    found = {}
    for path in sorted(APP.rglob("*.py")):
        name = path.relative_to(APP).as_posix()
        if name.startswith("tools/"):
            continue  # agents reach these through the gate only; see the next test
        code = "\n".join(line for line in path.read_text().splitlines() if not line.lstrip().startswith("#"))
        if hits := sorted({m.group(0).strip() for m in ACTS.finditer(code)}):
            found[name] = hits
    listed = set(re.findall(r"^\| `([\w/]+\.py)` \|", DOC.read_text(), re.M))
    assert {n: h for n, h in found.items() if n not in listed} == {}, "decide what controls these, then list them"
    assert listed - found.keys() == set(), "these don't act any more"


def test_tools_are_only_handed_out_behind_the_gate():
    """Whatever builds an agent with tools wraps them in the gate."""
    for path in APP.rglob("*.py"):
        text = path.read_text()
        assert text.count("ToolNode(") == text.count("awrap_tool_call="), path
    users = {p.relative_to(APP).as_posix() for p in APP.rglob("*.py")
             if "get_tools_by_ids(" in p.read_text() and not p.relative_to(APP).as_posix().startswith("tools/")}
    assert users == {"agents/factory.py"}
