"""A model's own reasoning is removed from the front of a reply, and nothing else is."""

from app.core.reasoning_leak import LeakFilter, starts_with_reasoning, strip

LEAKED = (
    'The user is asking in Marathi: "Which sweet does my sister like?"\n\n'
    "Looking at the memories:\n"
    '- "माझ्या बहिणीचा वाढदिवस ३ मे रोजी आहे आणि तिला पेढे आवडतात. (eval, 8 Dec 2026)" - This says "My sister\'s birthday is on May 3 and she likes peda."\n'
    '- "My sister\'s birthday is on 3 May. (eval, 18 Dec 2026)" - This doesn\'t mention sweets.\n\n'
    "So the answer is that she likes peda (पेढे). Let me answer in Marathi.\n\n"
    "I should not mention the penicillin allergy since it's not relevant to this question.\n"
    "तुमच्या बहिणीला **पेढे** आवडतात! 💜\n\nतसे, तिचा वाढदिवस ३ मे रोजी आहे."
)


def test_the_real_leak_is_removed_and_the_answer_kept():
    out = strip(LEAKED)
    assert out.startswith("तुमच्या बहिणीला **पेढे** आवडतात!") and "The user is asking" not in out
    assert "penicillin" not in out and "३ मे रोजी आहे." in out


def test_normal_replies_are_untouched():
    for text in (
        "Your sister's birthday is on 3 May.",
        "I'll help you email Priya. Let me first check if I have her address.",
        "The user has to restart the app.",                     # one such line is an answer, not a transcript
        "The user interface is slow because of the cache.\nRestart it.",
        "Looking at your calendar, you are free at 4.\nWant me to book it?",
        "17 × 23 = 391",
        "",
    ):
        assert strip(text) == text


def test_if_only_reasoning_would_be_left_the_reply_is_kept():
    text = "The user is asking about tea.\nLooking at the memories:\n- \"tea\" - nothing\n"
    assert strip(text) == text


def test_streaming_a_normal_reply_flows_at_once():
    f = LeakFilter()
    out = [f.feed(w) for w in ("Your sister's ", "birthday is on ", "3 May, and she likes peda sweets very much indeed, especially the ones from the old shop.", " More.")]
    assert "".join(out) + f.finish() == "Your sister's birthday is on 3 May, and she likes peda sweets very much indeed, especially the ones from the old shop. More."
    assert out[2] != "" and not f.removed


def test_streaming_a_leak_is_held_and_cleaned():
    f = LeakFilter()
    shown = "".join(f.feed(LEAKED[i:i + 7]) for i in range(0, len(LEAKED), 7))
    assert shown == ""                      # nothing of the reasoning went out
    assert f.finish() == strip(LEAKED) and f.removed


def test_a_short_reply_is_released_at_the_end():
    f = LeakFilter()
    assert f.feed("Paris.") == "" and f.finish() == "Paris."


def test_starts_with_reasoning():
    assert starts_with_reasoning("The user is asking about X")
    assert not starts_with_reasoning("Paris is the capital.")


def test_a_short_line_before_a_slow_tool_is_shown_at_once():
    f = LeakFilter()
    assert f.feed("I'll send it. ") == ""  # still deciding
    assert f.settle() == "I'll send it. "  # the model's message ended or a tool began
    assert f.feed("Done.") == "Done."  # and what follows flows straight through
    assert f.finish() == ""


def test_settling_does_not_let_a_reasoning_opening_through():
    f = LeakFilter()
    assert f.feed("The user is asking") == ""
    assert f.settle() == ""
    assert f.finish() == "The user is asking"  # one line alone is kept: strip needs a whole transcript
