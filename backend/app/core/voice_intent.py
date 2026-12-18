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


class VoiceIntentRouter:
    def __init__(self):
        self._vectors: list[tuple[str, list[float]]] = []
        self._lock = asyncio.Lock()
        self.high = settings.voice_intent_high
        self.margin = settings.voice_intent_margin
        self.low = settings.voice_intent_low

    async def _prototypes(self) -> list[tuple[str, list[float]]]:
        if self._vectors:
            return self._vectors
        async with self._lock:
            if self._vectors:
                return self._vectors
            built = []
            for intent, phrases in PROTOTYPES.items():
                for p in phrases:
                    v = await embedding_service.aembed(p, kind="document")
                    if v is None:
                        return []  # the embedder is away; try again next time
                    built.append((intent, v))
            self._vectors = built
        return self._vectors

    async def scores(self, text: str) -> list[tuple[str, float]] | None:
        protos = await self._prototypes()
        q = await embedding_service.aembed(text, kind="query")
        if not protos or q is None:
            return None
        best: dict[str, float] = {}
        for intent, v in protos:
            best[intent] = max(best.get(intent, -1.0), _cosine(q, v))
        return sorted(best.items(), key=lambda kv: kv[1], reverse=True)

    async def route(self, text: str, use_llm: bool = True) -> Decision:
        t0 = time.monotonic()
        text = (text or "").strip()[:300]

        def done(d: Decision) -> Decision:
            d.latency_ms = int((time.monotonic() - t0) * 1000)
            return d

        if not text:
            return done(Decision(None, "none"))
        if _CRITICAL.search(text):
            return done(Decision(None, "guard"))
        ranked = await self.scores(text)
        if ranked is None:
            return done(Decision(None, "unavailable"))
        top, second = ranked[0], ranked[1]
        d = Decision(None, "none", top[1], top[1] - second[1], [(i, round(s, 3)) for i, s in ranked[:3]])
        if top[1] >= self.high and d.margin >= self.margin:
            d.intent, d.tier = top[0], "semantic"
        elif top[1] >= self.low and use_llm:
            picked = await self._ask_model(text, [i for i, _ in ranked[:3]])
            if picked:
                d.intent, d.tier = picked, "llm"
        return done(d)

    async def _ask_model(self, text: str, candidates: list[str]) -> str | None:
        """The Voice agent's resident model picks one of the candidates, or says none. Any failure means none."""
        try:
            from langchain_core.messages import HumanMessage

            from app.core.llm_registry import llm_registry

            llm = llm_registry.get_chat_model(
                provider=settings.voice_intent_provider, model=settings.voice_intent_model,
                temperature=0.0, max_tokens=12, streaming=False, patient=False,
            )
            options = "\n".join(f"- {c}: {MEANING[c]}" for c in candidates)
            prompt = (
                "A user spoke to a personal assistant (English, Indian English, Marathi, Hindi or a mix). Decide whether they are asking "
                "for one of these read-only summaries of their own tasks and calendar.\n"
                f"{options}\n- none: anything else (weather, music, jokes, general questions, writing, reminders, other apps)\n\n"
                f'User said: "{text}"\n\nAnswer with exactly one word from the list: ' + ", ".join(candidates) + ", none."
            )
            resp = await asyncio.wait_for(llm.ainvoke([HumanMessage(content=prompt)]), timeout=settings.voice_intent_llm_timeout)
            word = re.sub(r"[^a-z_]", "", str(getattr(resp, "content", resp)).lower().split()[-1] if str(getattr(resp, "content", "")).strip() else "")
            return word if word in candidates else None
        except Exception as e:  # noqa: BLE001
            logger.info("voice intent: model tier unavailable (%s)", type(e).__name__)
            return None


voice_intent_router = VoiceIntentRouter()
