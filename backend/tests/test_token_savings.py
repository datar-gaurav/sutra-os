"""Each step of a turn sends what came before it again: older tool results go shortened."""

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agents.factory import OLD_RESULT, shorten_old_tool_results


def test_only_older_long_tool_results_are_shortened():
    page = "price " * 2000
    messages = [HumanMessage("Apple's closing price?")]
    for i in range(4):
        messages += [AIMessage("", tool_calls=[{"name": "scrape_webpage", "args": {}, "id": str(i)}]),
                     ToolMessage(page if i != 1 else "Failed", tool_call_id=str(i), name="scrape_webpage")]
    sent = shorten_old_tool_results(messages)
    results = [m.content for m in sent if isinstance(m, ToolMessage)]
    assert len(results[0]) < OLD_RESULT + 120 and "shortened" in results[0]
    assert results[1] == "Failed" and results[2] == page and results[3] == page
    assert messages[2].content == page  # the saved state isn't changed
    assert len(sent) == len(messages)
