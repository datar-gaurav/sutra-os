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
    asked = {}

    async def model(text, candidates):
        asked["candidates"] = candidates
        return candidates[0]

    monkeypatch.setattr(r, "_ask_model", model)
    d = asyncio.run(r.route("when is my next meeting"))
    assert d.tier == "llm" and d.intent in vi.INTENTS and len(asked["candidates"]) == 3

    async def nothing(text, candidates):
        return None

    monkeypatch.setattr(r, "_ask_model", nothing)
    d = asyncio.run(r.route("when is my next meeting"))
    assert (d.intent, d.tier) == (None, "none")


def test_without_the_model_tier_an_unsure_match_goes_to_the_assistant(monkeypatch):
    r = _router(monkeypatch, high=2.0, low=0.0)
    d = asyncio.run(r.route("when is my next meeting", use_llm=False))
    assert (d.intent, d.tier) == (None, "none")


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
    assert asyncio.run(r._ask_model("x", ["day", "tomorrow", "briefing"])) is None
    Resp.content = "Day"
    assert asyncio.run(r._ask_model("x", ["day", "tomorrow", "briefing"])) == "day"

    class Down:
        async def ainvoke(self, _):
            raise RuntimeError("away")

    monkeypatch.setattr(reg.llm_registry, "get_chat_model", lambda **k: Down())
    assert asyncio.run(r._ask_model("x", ["day"])) is None


def test_the_endpoint_does_nothing_while_off(monkeypatch):
    from app.api.routes import voice
    from app.config import settings

    monkeypatch.setattr(settings, "voice_intent_mode", "off")
    out = asyncio.run(voice.route_intent(voice.IntentRequest(text="when is my next meeting")))
    assert out == {"mode": "off", "intent": None, "tier": "off"}
