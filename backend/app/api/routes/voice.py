"""Voice API — STT transcription, TTS synthesis, voice catalog.

These endpoints are used by the frontend voice mode (Phase 2 push-to-talk
first, Phase 3 streaming) and by internal services that need to
synthesise/transcribe outside the chat hot-path.
"""

import logging

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.execution_profile import agents_are_private, profile_scope
from app.core.stt_service import STTError, transcribe
from app.core.tts_service import TTSError, synthesize
from app.core.voice_registry import voice_registry
from app.db.session import get_db
from app.models.agent import Agent

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voice", tags=["voice"])


class TranscribeResponse(BaseModel):
    text: str
    provider: str
    language: str | None = None


class SynthesizeRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    voice: str | None = None
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    provider: str | None = None
    format: str = Field(default="mp3", pattern="^(mp3|wav|ogg|flac|opus|pcm)$")
    agent_id: str | None = None  # applies that agent's execution profile


async def _is_private(db: AsyncSession, agent_id: str | None) -> bool:
    """Whether this speech must stay on the machine.

    If we can't tell whose it is, it must, as soon as any agent is private.
    """
    if agent_id and await db.get(Agent, agent_id):
        return await agents_are_private(db, [agent_id])
    private = await agents_are_private(db)
    if private:
        logger.info("Speech request without a known agent_id: using local services only")
    return private


@router.post("/transcribe", response_model=TranscribeResponse)
async def transcribe_endpoint(
    file: UploadFile = File(...),
    language: str = Form(default="en"),
    provider: str | None = Form(default=None),
    agent_id: str | None = Form(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Transcribe an uploaded audio file. Tries the configured STT chain in order."""
    audio = await file.read()
    if not audio:
        raise HTTPException(status_code=400, detail="empty audio")
    if len(audio) > 25 * 1024 * 1024:  # 25 MB matches OpenAI Whisper limit
        raise HTTPException(status_code=413, detail="audio file too large (>25MB)")
    mime = file.content_type or "audio/ogg"
    try:
        with profile_scope(await _is_private(db, agent_id)):
            result = await transcribe(audio, mime=mime, language=language, provider_override=provider)
    except STTError as e:
        logger.error("transcribe failed: %s", e)
        raise HTTPException(status_code=502, detail=f"transcription failed: {e}")
    return TranscribeResponse(text=result.text, provider=result.provider, language=result.language)


@router.post("/synthesize")
async def synthesize_endpoint(req: SynthesizeRequest, db: AsyncSession = Depends(get_db)):
    """Synthesise speech and return raw audio bytes with the appropriate Content-Type."""
    try:
        with profile_scope(await _is_private(db, req.agent_id)):
            result = await synthesize(
                text=req.text,
                voice=req.voice,
                speed=req.speed,
                provider_override=req.provider,
                output_format=req.format,
            )
    except TTSError as e:
        logger.error("synthesize failed: %s", e)
        raise HTTPException(status_code=502, detail=f"synthesis failed: {e}")
    return Response(
        content=result.audio,
        media_type=result.mime,
        headers={
            "X-Voice-Provider": result.provider,
            "X-Voice-Id": result.voice_id,
        },
    )


@router.get("/voices")
async def list_voices(provider: str | None = None):
    """List available voices, grouped by TTS provider.

    Frontend uses this to populate the per-agent voice picker.
    """
    try:
        voices = await voice_registry.list_voices(provider=provider)
    except Exception as e:
        logger.warning("list_voices failed: %s", e)
        voices = {}
    return {
        "providers": {
            "stt": voice_registry.list_stt_providers(),
            "tts": voice_registry.list_tts_providers(),
        },
        "defaults": {
            "tts_provider": settings.voice_default_tts_provider,
            "stt_provider": settings.voice_default_stt_provider,
            "voice_id": settings.voice_default_voice_id,
        },
        "voices": voices,
    }


@router.get("/health")
async def voice_health():
    """Liveness summary for the voice subsystem — used by the Settings UI."""
    out = {"stt": {}, "tts": {}}
    for name in voice_registry.list_stt_providers():
        out["stt"][name] = await voice_registry.health_check(name, "stt")
    for name in voice_registry.list_tts_providers():
        out["tts"][name] = await voice_registry.health_check(name, "tts")
    return out


class IntentRequest(BaseModel):
    text: str = Field(min_length=1, max_length=400)
    llm: bool = True  # False: embedding tier only (used to measure the tiers apart)
    defer: bool = False  # the model tier, if needed, runs later when nobody is using the model; the answer is a ticket
    matcher: str | None = None  # what the app's exact matcher decided; only a question it left alone needs the model tier
    evaluate: bool = False  # measurement only: run the model tier now even in shadow mode. The app never sends this.


def _answer(mode: str, d, extra: dict | None = None) -> dict:
    out = {
        "mode": mode, "intent": d.intent, "tier": d.tier, "score": round(d.score, 3), "margin": round(d.margin, 3), "gap": d.gap,
        "top": d.top, "ms": d.latency_ms, "embed_ms": d.embed_ms, "model_ms": d.model_ms,
    }
    if d.options:
        out["options"] = d.options
    return {**out, **(extra or {})}


@router.post("/intent")
async def route_intent(req: IntentRequest):
    """Which read-only task answer, if any, a spoken question asks for (VOICE_INTENT_MODE off | shadow | on).

    The answer names an intent and how it was decided. It never carries the text back, and it can only name a
    read-only answer; the client keeps its own exact matcher first and decides what to do with it. In shadow mode
    the model tier is deferred (see DeferredModelTier) so that it can never hold up a reply or wake the model.
    """
    from app.core.voice_intent import deferred_model_tier, voice_intent_router

    mode = settings.voice_intent_mode
    if mode not in ("shadow", "on"):
        return {"mode": "off", "intent": None, "tier": "off"}
    known = req.matcher not in (None, "", "none")  # the matcher already answered: only compare, no model tier
    shadow = (mode == "shadow" or req.defer) and not req.evaluate
    d = await voice_intent_router.route(req.text, use_llm=req.llm and not shadow and not known)
    skipped = {i.strip() for i in settings.voice_intent_exclude.split(",") if i.strip()}
    if skipped and (d.intent in skipped or skipped & set(d.options or [])):
        d.intent, d.options, d.tier = None, [], "general"  # the Voice agent answers it, with its tools
    if d.tier == "unsure" and shadow and not known and req.llm:
        ticket = deferred_model_tier.start(req.text, d)
        return _answer(mode, d, {"ticket": ticket} if ticket else None)
    return _answer(mode, d)


@router.get("/intent/{ticket}")
async def route_intent_result(ticket: str):
    """The deferred model tier's answer: pending, or done with the tier, intent and how long the model took."""
    from app.core.voice_intent import deferred_model_tier

    entry = deferred_model_tier.get(ticket)
    if entry is None:
        raise HTTPException(status_code=404, detail="Unknown or expired")
    return {k: v for k, v in entry.items() if k != "at"}
