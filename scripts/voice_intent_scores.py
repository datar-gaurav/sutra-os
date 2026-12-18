"""Raw embedding scores for a labeled utterance file. Run inside the backend container:
   docker compose cp backend/app/core/voice_intent.py backend:/app/app/core/ ; docker compose cp <dataset> backend:/tmp/d.jsonl
   docker compose exec -T backend python /tmp/voice_intent_scores.py /tmp/d.jsonl > scores.json
"""
import asyncio, json, sys, time
from app.core.voice_intent import voice_intent_router as r

async def main(path):
    rows = [json.loads(l) for l in open(path)]
    out = []
    await r.scores("warm up")
    for row in rows:
        t0 = time.monotonic()
        ranked = await r.scores(row["text"])
        row["ms"] = int((time.monotonic() - t0) * 1000)
        row["ranked"] = ranked
        out.append(row)
    json.dump(out, sys.stdout, ensure_ascii=False)
asyncio.run(main(sys.argv[1]))
