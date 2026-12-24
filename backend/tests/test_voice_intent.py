"""Meaning-based routing of spoken task questions: the guard, the tiers and what happens when a tier is away."""

import asyncio

from app.core import voice_intent as vi


class _Embedder:
    """Stands in for EmbeddingGemma: a text's vector is its character counts, so similar wording is close."""

    def __init__(self, away=False):
        self.away = away

    async def aembed(self, text, kind="document"):
        if self.away:
            return None
        v = [0.0] * 64
        for ch in text.lower():
            v[ord(ch) % 64] += 1.0
        return v


def _router(monkeypatch, away=False, high=0.97, low=0.80, margin=0.0):
    monkeypatch.setattr(vi, "embedding_service", _Embedder(away))
    r = vi.VoiceIntentRouter()
    r.high, r.low, r.margin = high, low, margin
    return r


def test_every_intent_has_examples_and_a_meaning():
    assert set(vi.PROTOTYPES) == set(vi.INTENTS) == set(vi.MEANING)
    assert all(len(p) >= 3 for p in vi.PROTOTYPES.values())


def test_anything_that_stops_or_silences_is_never_a_meaning_route(monkeypatch):
    r = _router(monkeypatch)
    for said in ["stop the music", "cancel that", "mute", "emergency stop", "bas kar", "थांब", "सगळं बंद कर", "Stop what's running"]:
        d = asyncio.run(r.route(said))
        assert (d.intent, d.tier) == (None, "guard"), said


def test_a_marathi_word_that_only_starts_like_stop_is_not_a_stop():
    assert vi._CRITICAL.search("माझ्या मंजुरीसाठी काही थांबलं आहे का?") is None
    assert vi._CRITICAL.search("what is stopping me") is None


def test_a_close_match_is_routed_by_meaning_alone(monkeypatch):
    r = _router(monkeypatch, high=0.90)
    d = asyncio.run(r.route("when is my next meeting"))
    assert (d.intent, d.tier) == ("next_meeting", "semantic")


def test_an_unsure_match_asks_the_model_and_its_answer_is_checked(monkeypatch):
    r = _router(monkeypatch, high=2.0, low=0.0)
    r.general_gap = 9.0
    asked = {}

    async def model(text, candidates):
        asked["candidates"] = candidates
        return candidates[0]

    monkeypatch.setattr(r, "ask_model", model)
    d = asyncio.run(r.route("when is my next meeting"))
    assert d.tier == "llm" and d.intent in vi.INTENTS and len(asked["candidates"]) == 3

    async def nothing(text, candidates):
        return None

    monkeypatch.setattr(r, "ask_model", nothing)
    d = asyncio.run(r.route("when is my next meeting"))
    assert (d.intent, d.tier) == (None, "none")


def test_without_the_model_tier_an_unsure_match_is_left_unsure_and_nothing_is_answered(monkeypatch):
    r = _router(monkeypatch, high=2.0, low=0.0)
    r.general_gap = 9.0  # never "general" here
    d = asyncio.run(r.route("when is my next meeting", use_llm=False))
    assert (d.intent, d.tier) == (None, "unsure") and len(d.candidates) == 3


def test_a_question_far_from_every_example_goes_to_the_assistant(monkeypatch):
    r = _router(monkeypatch, high=0.99, low=0.9999)
    assert asyncio.run(r.route("zzzzzz qqqq")).intent is None


def test_when_the_embedder_is_away_nothing_is_routed(monkeypatch):
    r = _router(monkeypatch, away=True)
    d = asyncio.run(r.route("what is my day like"))
    assert (d.intent, d.tier) == (None, "unavailable")


def test_the_model_tier_can_only_name_a_candidate(monkeypatch):
    class Resp:
        content = "stop_everything"

    class Llm:
        async def ainvoke(self, _):
            return Resp()

    from app.core import llm_registry as reg

    monkeypatch.setattr(reg.llm_registry, "get_chat_model", lambda **k: Llm())
    r = vi.VoiceIntentRouter()
    assert asyncio.run(r.ask_model("x", ["day", "tomorrow", "briefing"])) is None
    Resp.content = "Day"
    assert asyncio.run(r.ask_model("x", ["day", "tomorrow", "briefing"])) == "day"

    class Down:
        async def ainvoke(self, _):
            raise RuntimeError("away")

    monkeypatch.setattr(reg.llm_registry, "get_chat_model", lambda **k: Down())
    assert asyncio.run(r.ask_model("x", ["day"])) is None


def test_the_endpoint_does_nothing_while_off(monkeypatch):
    from app.api.routes import voice
    from app.config import settings

    monkeypatch.setattr(settings, "voice_intent_mode", "off")
    out = asyncio.run(voice.route_intent(voice.IntentRequest(text="when is my next meeting")))
    assert out == {"mode": "off", "intent": None, "tier": "off"}


def test_a_question_nearer_to_ordinary_conversation_skips_the_model_tier(monkeypatch):
    r = _router(monkeypatch, high=2.0, low=0.0)
    r.general_gap = 0.0
    called = []

    async def model(text, candidates):
        called.append(text)
        return "day"

    monkeypatch.setattr(r, "ask_model", model)
    d = asyncio.run(r.route("tell me a joke"))  # one of the general-conversation examples, word for word
    assert (d.intent, d.tier) == (None, "general") and not called


def test_kal_asks_which_day_never_guesses(monkeypatch):
    r = _router(monkeypatch, high=0.0, low=0.0)
    for said in ["kal ka schedule bata do", "कल मेरी मीटिंग है क्या"]:
        d = asyncio.run(r.route(said))
        if d.tier == "clarify":
            assert d.options == ["tomorrow", "day"] and d.intent is None
    assert vi._KAL.search("kal ka schedule") and vi._KAL.search("कल का") and not vi._KAL.search("kalpana")


def test_a_confident_near_tie_between_confusable_answers_asks(monkeypatch):
    r = _router(monkeypatch, high=0.0, low=0.0)
    r.clarify_margin = 1.0  # any tie counts
    d = asyncio.run(r.route("what is on my calendar today"))
    top2 = {i for i, _ in d.top[:2]}
    assert (d.tier == "clarify") == (top2 in vi.CONFUSABLE)


# --- the deferred model tier (shadow mode): never in the way of a turn, never loads the model

def _deferred(monkeypatch, idle=True, quiet=0.0, patience=0.4):
    r = _router(monkeypatch, high=2.0, low=0.0)
    r.general_gap = 9.0
    calls = []

    async def model(text, candidates):
        calls.append(text)
        return "day"

    async def is_idle():
        return idle

    monkeypatch.setattr(r, "ask_model", model)
    monkeypatch.setattr(vi, "model_is_idle", is_idle)
    return vi.DeferredModelTier(r, quiet=quiet, patience=patience), r, calls


def _run_deferred(tier, r, text="when is my next meeting"):
    async def go():
        d = await r.route(text, use_llm=False)
        ticket = tier.start(text, d)
        for _ in range(100):
            await asyncio.sleep(0.02)
            if tier.get(ticket)["status"] == "done":
                break
        return tier.get(ticket)

    return asyncio.run(go())


def test_the_deferred_model_tier_answers_when_nobody_is_using_the_model(monkeypatch):
    tier, r, calls = _deferred(monkeypatch)
    out = _run_deferred(tier, r)
    assert out["status"] == "done" and out["tier"] == "llm" and out["intent"] == "day" and len(calls) == 1


def test_an_interactive_turn_holds_the_model_tier_back_until_it_ends(monkeypatch):
    from app.core.priority import priority_gate

    tier, r, calls = _deferred(monkeypatch, patience=0.3)
    with priority_gate.turn(local=True):
        out = _run_deferred(tier, r)
    assert out["tier"] == "skipped" and calls == []  # the turn lasted longer than the patience: the model was never asked


def test_a_background_agent_run_holds_it_back_too(monkeypatch):
    from app.core.priority import priority_gate

    tier, r, calls = _deferred(monkeypatch, patience=0.3)
    priority_gate.background_runs += 1
    try:
        out = _run_deferred(tier, r)
    finally:
        priority_gate.background_runs -= 1
    assert out["tier"] == "skipped" and calls == []


def test_an_unloaded_or_busy_model_is_never_woken_by_it(monkeypatch):
    tier, r, calls = _deferred(monkeypatch, idle=False, patience=0.3)
    out = _run_deferred(tier, r)
    assert out["tier"] == "skipped" and calls == []


def test_the_model_tier_runs_one_question_at_a_time_and_old_tickets_are_dropped(monkeypatch):
    tier, r, _ = _deferred(monkeypatch)
    tier.cap = 2

    async def go():
        d = await r.route("when is my next meeting", use_llm=False)
        a, _ = tier.start("x", d), tier.start("y", d)
        assert tier.start("z", d) is None  # a full queue drops the new one, never delays a turn
        await asyncio.sleep(0.3)
        tier.tickets[a]["at"] -= 10_000
        tier.start("w", d)
        return a

    a = asyncio.run(go())
    assert tier.get(a) is None


def test_the_model_idle_check_does_not_ask_a_model_that_is_not_loaded(monkeypatch):
    import httpx

    class Resp:
        def __init__(self, state, requests):
            self._d = {"models": {"qwen": {"state": state, "requests": requests}}}

        def json(self):
            return self._d

    class Client:
        answer = Resp("stopped", 0)

        def __init__(self, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return Client.answer

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(vi.settings, "model_keeper_url", "http://127.0.0.1:8090")
    assert asyncio.run(vi.model_is_idle()) is False
    Client.answer = Resp("ready", 1)
    assert asyncio.run(vi.model_is_idle()) is False
    Client.answer = Resp("ready", 0)
    assert asyncio.run(vi.model_is_idle()) is True
