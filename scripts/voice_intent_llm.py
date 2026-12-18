"""Runs the model tier over the unsure zone of a scores file (from voice_intent_scores.py). Inside the backend container.
   python /tmp/voice_intent_llm.py /tmp/scores.json LOW HIGH > llm.json"""
import asyncio, json, sys, time
from app.core.voice_intent import voice_intent_router as r

async def main(path, lo, hi):
    rows = json.load(open(path)); out = {}
    for row in rows:
        s = row["ranked"][0][1]
        if lo <= s < hi:
            t0 = time.monotonic()
            pick = await r._ask_model(row["text"], [i for i, _ in row["ranked"][:3]])
            out[row["id"]] = {"pick": pick, "ms": int((time.monotonic() - t0) * 1000)}
    json.dump(out, sys.stdout)
asyncio.run(main(sys.argv[1], float(sys.argv[2]), float(sys.argv[3])))
