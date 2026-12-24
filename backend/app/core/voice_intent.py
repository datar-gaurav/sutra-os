"""Meaning-based routing of spoken questions to the task handler's read-only answers.

Powerdial's own matcher (exact phrases) stays first and is the only route for anything that acts or
stops something. This module adds, behind VOICE_INTENT_MODE (off | shadow | on):

  1. embedding tier: the utterance is compared with example phrases (EmbeddingGemma, already resident)
  2. language-model tier: only when the embedding result is unsure; the Voice agent's own resident model
     chooses among the top few candidates or "none"
  3. otherwise "none", and the general assistant answers as before

Every intent here is a read-only answer. Nothing that stops, opens, sends or changes anything can be
returned, so a wrong route can only read out the wrong summary.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field

from app.config import settings
from app.core.embeddings import embedding_service

logger = logging.getLogger(__name__)

INTENTS = ("running", "needs_me", "attention", "briefing", "day", "tomorrow", "next_meeting", "prepare")

# What each intent means, as shown to the language-model tier.
MEANING = {
    "running": "which tasks or agents are running right now",
    "needs_me": "what is waiting for the user's answer or approval",
    "attention": "what needs the user's attention: top priorities, urgent or overdue work, what to do first",
    "briefing": "a general summary or briefing of the day and tasks",
    "day": "today's calendar and meetings",
    "tomorrow": "tomorrow's calendar and meetings",
    "next_meeting": "the next meeting or call",
    "prepare": "help getting ready for the next meeting",
}

# Example phrases. Kept separate from the evaluation set (sutra-review/operations/voice-routing).
PROTOTYPES: dict[str, list[str]] = {
    "running": ["what tasks are running", "what is running right now", "are any tasks still running", "which agents are working",
                "सध्या कोणती कामे चालू आहेत", "abhi kya chal raha hai", "sadhya kaay chalu aahe"],
    "needs_me": ["what is waiting for me", "does anything need my answer", "is anything waiting for my approval", "do you need anything from me",
                 "माझ्या उत्तराची वाट आहे का", "mujhe kuch approve karna hai kya", "mala kahi uttar dyaycha aahe ka"],
    "attention": ["what needs my attention", "what is most urgent", "what should I do first", "what is overdue", "what are my priorities",
                  "what is at the top of my list", "आज मला कोणती कामे महत्त्वाची आहेत", "sabse zaroori kaam kya hai", "kaay urgent aahe"],
    "briefing": ["give me my briefing", "give me a summary of the day", "brief me", "catch me up",
                 "माझं ब्रीफिंग दे", "mujhe summary do", "majha briefing de"],
    "day": ["what is my day like", "what is on my calendar today", "what meetings do I have today", "how busy is my day",
            "आज माझ्या बैठका कोणत्या आहेत", "aaj meetings kaun si hain", "aaj kaay meetings aahet"],
    "tomorrow": ["what is on my calendar tomorrow", "what meetings do I have tomorrow", "how does tomorrow look",
                 "उद्या कोणत्या बैठका आहेत", "kal kya schedule hai", "udya kaay aahe"],
    "next_meeting": ["when is my next meeting", "what is my next call", "what meeting is next",
                     "माझी पुढची बैठक कधी आहे", "agli meeting kab hai", "pudhchi meeting kadhi"],
    "prepare": ["prepare me for my next meeting", "help me get ready for the next meeting", "what should I know before my next meeting",
                "पुढच्या बैठकीसाठी तयारी कर", "agli meeting ke liye taiyaar karo", "next meeting sathi tayari kar"],
}

# General conversation and other apps' work. Not an intent: a question that is nearer to these than to any intent
# is answered by the assistant without asking the model.
NEGATIVES = [
    "what is the weather like", "will it rain today", "tell me a joke", "play some music", "what is the capital of france",
    "how do I cook rice", "translate this into french", "write me a short poem", "who won the cricket match", "what is the price of petrol",
    "explain how this works", "what does this word mean", "how far is the airport", "set a timer for ten minutes", "remind me to call my mother",
    "send a message to a friend", "add milk to my shopping list", "how are you today", "tell me something interesting", "what is the news",
    "आज हवामान कसे आहे", "मला एक विनोद सांग", "चहा कसा बनवायचा", "गाणं लाव", "भारताची राजधानी कोणती",
    "aaj mausam kaisa hai", "ek joke sunao", "gaana chalao", "chai kaise banate hain", "cricket ka score kya hai", "mala ek goshta sang",
    "how do I run a good meeting", "what should we use for team chat", "how do I prepare for an interview", "what is a task in computing",
]

# Pairs the model and the embedder mix up. When the top two are one of these and close, the person is asked.
CONFUSABLE = [{"day", "tomorrow"}, {"attention", "day"}, {"needs_me", "attention"}, {"next_meeting", "prepare"}]

# "kal" means yesterday or tomorrow in Hindi and Marathi speech; no answer here is safe to guess.
_KAL = re.compile(r"(?<![\w\u0900-\u097F])(kal|कल)(?![\w\u0900-\u097F])", re.IGNORECASE)

def _bank() -> tuple[dict[str, list[str]], list[str]]:
    """Examples from the reviewed first half of the evaluation set (sutra-review/operations/voice-routing, dev rows only)."""
    from pathlib import Path

    try:
        data = json.loads((Path(__file__).with_name("voice_intent_bank.json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, []
    return data.get("examples", {}), data.get("general", [])


# Anything that stops, silences or cancels is never a candidate for a meaning-based route, in three languages.
_CRITICAL = re.compile(
    r"\b(stop|cancel|abort|mute|silence|quiet|shut up|emergency|halt|kill|pause|ruko|band kar|bas kar|thamb|thamba)\b"
    r"|(?<![\u0900-\u097F])(थांब|थांबा|बंद|रद्द|बस)(?![\u0900-\u097F])",  # whole Marathi words: "थांबलं" (is waiting) is not "थांब" (stop)
    re.IGNORECASE,
)


def _cosine(a: list[float], b: list[float]) -> float:
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


@dataclass
class Decision:
    intent: str | None  # None: the general assistant answers
    tier: str  # semantic | llm | none | guard | unavailable
    score: float = 0.0
    margin: float = 0.0
    top: list[tuple[str, float]] = field(default_factory=list)
    latency_ms: int = 0
    options: list[str] = field(default_factory=list)  # tier "clarify": the two answers to ask between
    candidates: list[str] = field(default_factory=list)  # tier "unsure": what the model tier may choose from
    embed_ms: int = 0
    model_ms: int = 0
    gap: float = 0.0  # best intent minus best general-conversation example


class VoiceIntentRouter:
    def __init__(self):
        self._vectors: list[tuple[str, list[float]]] = []
        self._negatives: list[list[float]] = []
        self._lock = asyncio.Lock()
        self.high = settings.voice_intent_high
        self.margin = settings.voice_intent_margin
        self.low = settings.voice_intent_low
        self.clarify_margin = settings.voice_intent_clarify_margin
        self.general_gap = settings.voice_intent_general_gap
        self.semantic_gap = settings.voice_intent_semantic_gap

    async def _prototypes(self) -> list[tuple[str, list[float]]]:
        if self._vectors:
            return self._vectors
        async with self._lock:
            if self._vectors:
                return self._vectors
            extra, general = _bank()
            wanted = [("", p) for p in NEGATIVES + general] + [
                (intent, p) for intent in PROTOTYPES for p in PROTOTYPES[intent] + extra.get(intent, [])
            ]
            vectors: list = []
            for _, p in wanted:  # one at a time: the embedding server takes one request at once and drops parallel ones
                v = await embedding_service.aembed(p, kind="document")
                if v is None:
                    return []  # the embedder is away; try again next time
                vectors.append(v)
            negatives = [v for (intent, _), v in zip(wanted, vectors) if not intent]
            built = [(intent, v) for (intent, _), v in zip(wanted, vectors) if intent]
            self._negatives = negatives
            self._vectors = built
        return self._vectors

    async def warm(self, tries: int = 6, every: float = 20.0) -> None:
        """Builds the example bank in the background after start-up; the embedding server may still be starting."""
        for _ in range(tries):
            await asyncio.sleep(every)
            if await self._prototypes():
                logger.info("voice intent: example bank ready (%d examples)", len(self._vectors))
                return

    async def scores(self, text: str) -> tuple[list[tuple[str, float]], float] | None:
        """Intents ranked by their best example, and the best general-conversation example's score."""
        protos = await self._prototypes()
        q = await embedding_service.aembed(text, kind="query")
        if not protos or q is None:
            return None
        best: dict[str, float] = {}
        for intent, v in protos:
            best[intent] = max(best.get(intent, -1.0), _cosine(q, v))
        neg = max((_cosine(q, v) for v in self._negatives), default=0.0)
        return sorted(best.items(), key=lambda kv: kv[1], reverse=True), neg

    def _clarify(self, a: str, b: str) -> bool:
        return {a, b} in CONFUSABLE

    async def route(self, text: str, use_llm: bool = True) -> Decision:
        """use_llm False: stop before the model tier; a question that needs it comes back as tier "unsure" with its candidates."""
        t0 = time.monotonic()
        text = (text or "").strip()[:300]

        def done(d: Decision) -> Decision:
            d.latency_ms = int((time.monotonic() - t0) * 1000)
            return d

        if not text:
            return done(Decision(None, "none"))
        if _CRITICAL.search(text):
            return done(Decision(None, "guard"))
        got = await self.scores(text)
        if got is None:
            return done(Decision(None, "unavailable"))
        ranked, neg = got
        top, second = ranked[0], ranked[1]
        d = Decision(None, "none", top[1], top[1] - second[1], [(i, round(s, 3)) for i, s in ranked[:3]], gap=round(top[1] - neg, 3))
        d.embed_ms = int((time.monotonic() - t0) * 1000)
        close = d.margin < self.clarify_margin and self._clarify(top[0], second[0])
        if top[1] >= self.high and d.margin >= self.margin and d.gap >= self.semantic_gap:
            d.intent, d.tier = top[0], "semantic"
        elif top[1] < self.low or d.gap <= -self.general_gap:
            d.tier = "general"  # nearer to ordinary conversation than to any question about tasks: no model call
            return done(d)
        else:
            d.tier = "unsure"
            d.candidates = [i for i, _ in ranked[:3]]
        if _KAL.search(text) and (d.intent or d.candidates[0]) in ("day", "tomorrow"):
            d.intent, d.tier, d.options = None, "clarify", ["tomorrow", "day"]
        elif d.tier == "semantic" and close:
            d.intent, d.tier, d.options = None, "clarify", [top[0], second[0]]
        elif d.tier == "unsure" and use_llm:
            t1 = time.monotonic()
            picked = await self.ask_model(text, d.candidates)
            d.model_ms = int((time.monotonic() - t1) * 1000)
            d = self.settle(d, picked, ranked)
        return done(d)

    def settle(self, d: Decision, picked: str | None, ranked: list[tuple[str, float]]) -> Decision:
        """Turns the model tier's answer into the decision. The model's own pick stands: second-guessing it with a
        question back asked too often when tried (evaluation round 1)."""
        d.intent, d.tier = (picked, "llm") if picked else (None, "none")
        return d

    async def ask_model(self, text: str, candidates: list[str]) -> str | None:
        """The Voice agent's resident model picks one of the candidates, or says none. Any failure means none."""
        try:
            from langchain_core.messages import HumanMessage

            from app.core.llm_registry import llm_registry

            llm = llm_registry.get_chat_model(
                provider=settings.voice_intent_provider, model=settings.voice_intent_model,
                temperature=0.0, max_tokens=24, streaming=False, patient=False,
            )
            # A one-word pick must not spend its few tokens on reasoning: with thinking on, the first try came back
            # empty every time and the retry (thinking off) cost a second round trip.
            if hasattr(llm, "thinking_override"):
                llm.thinking_override = "off"
            # The fuller wording. A shorter prompt was tried (about 100 tokens against about 330): it cut the wait to about a second but
            # the model then answered "none" to most real questions, so the fuller one stays.
            fixed = "\n".join(f"- {i}: {MEANING[i]}" for i in INTENTS)
            prompt = (
                "A user spoke to a personal assistant (English, Indian English, Marathi, Hindi or a mix). Decide whether they ask for one of "
                f"these read-only summaries of their own tasks and calendar:\n{fixed}\n- none: anything else (weather, music, jokes, "
                "general questions, writing, reminders, other apps)\n\n"
                f'User said: "{text}"\nLikeliest: {", ".join(candidates)}.\nAnswer with exactly one word: one of those, or none.'
            )
            resp = await asyncio.wait_for(llm.ainvoke([HumanMessage(content=prompt)]), timeout=settings.voice_intent_llm_timeout)
            content = str(getattr(resp, "content", resp)).strip().lower()
            word = re.sub(r"[^a-z_]", "", content.split()[-1]) if content else ""
            return word if word in candidates else None
        except Exception as e:  # noqa: BLE001
            logger.info("voice intent: model tier unavailable (%s)", type(e).__name__)
            return None


async def model_is_idle() -> bool:
    """Whether the resident chat model is loaded and serving nobody. Asking never loads it."""
    import httpx

    from app.core.execution_profile import is_local_url

    url = settings.model_keeper_url
    if not url or not is_local_url(url):
        return True  # no keeper: the model is not started on demand, so using it costs no load
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            status = (await client.get(f"{url.rstrip('/')}/status")).json()["models"][settings.voice_intent_keeper_model]
        return status["state"] == "ready" and not status["requests"]
    except Exception:  # noqa: BLE001
        return False


class DeferredModelTier:
    """The model tier for shadow mode: it runs when nobody is using the model, never loads it, and never holds a turn up.

    A question that needs the model tier is answered at once with what the embedding tier knows, and gets a ticket. The model
    is asked later, one question at a time, once no interactive turn or background agent run is active and the model is already
    loaded and idle. If that does not happen within `patience` seconds the ticket is skipped. The question's words are kept in
    memory only until then.
    """

    def __init__(self, router: VoiceIntentRouter, quiet: float = 3.0, patience: float = 90.0, keep: float = 300.0, cap: int = 40):
        self.router, self.quiet, self.patience, self.keep, self.cap = router, quiet, patience, keep, cap
        self.tickets: dict[str, dict] = {}
        self._one = asyncio.Semaphore(1)

    def start(self, text: str, d: Decision) -> str | None:
        import uuid

        now = time.monotonic()
        for k in [k for k, v in self.tickets.items() if now - v["at"] > self.keep]:
            del self.tickets[k]
        if sum(1 for v in self.tickets.values() if v["status"] == "pending") >= self.cap:
            return None
        ticket = uuid.uuid4().hex[:12]
        self.tickets[ticket] = {"status": "pending", "at": now}
        asyncio.get_running_loop().create_task(self._run(ticket, text, d))
        return ticket

    async def _run(self, ticket: str, text: str, d: Decision) -> None:
        from app.core.priority import priority_gate

        entry = self.tickets[ticket]
        t0 = time.monotonic()
        try:
            async with self._one:
                while True:
                    if time.monotonic() - t0 > self.patience:
                        entry.update(status="done", tier="skipped", intent=None, options=[], model_ms=0)
                        return
                    if not priority_gate.active and not priority_gate.background_runs and priority_gate.idle_seconds() >= self.quiet and await model_is_idle():
                        break
                    await asyncio.sleep(1.0)
                t1 = time.monotonic()
                picked = await self.router.ask_model(text, d.candidates)
                model_ms = int((time.monotonic() - t1) * 1000)
            out = self.router.settle(d, picked, d.top)
            entry.update(status="done", tier=out.tier, intent=out.intent, options=out.options, model_ms=model_ms, waited_s=int(t1 - t0))
        except Exception:  # noqa: BLE001
            entry.update(status="done", tier="skipped", intent=None, options=[], model_ms=0)

    def get(self, ticket: str) -> dict | None:
        return self.tickets.get(ticket)


voice_intent_router = VoiceIntentRouter()
deferred_model_tier = DeferredModelTier(voice_intent_router)
