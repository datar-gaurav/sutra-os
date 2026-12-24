"""Build, inspect or drop a second memory-vector index (memory_embeddings is keyed by model, so indexes never mix).

    docker compose exec -T -e LOCAL_EMBEDDING_URL=http://host.docker.internal:8090/gemma/v1 \
      -e LOCAL_EMBEDDING_MODEL=embeddinggemma-2 \
      -e "LOCAL_EMBEDDING_QUERY_PREFIX=task: search result | query: " \
      -e "LOCAL_EMBEDDING_DOCUMENT_PREFIX=title: none | text: " \
      backend python - build < scripts/embedding_index.py        # or: status | drop

build   embeds every live memory that has no vector in this index (what Sutra itself does in the background)
status  vectors per index, and live memories that this index misses
drop    deletes this index's vectors only (the rollback). Memories and other indexes are not touched.
"""
import asyncio, sys

from sqlalchemy import delete, func, select

from app.core.local_embeddings import local_embedder
from app.core.memory_extraction import embed_memories
from app.db.session import async_session_factory as F
from app.models.memory import Memory
from app.models.memory_embedding import MemoryEmbedding


async def main(what):
    async with F() as db:
        if await local_embedder.embed(["."], "document", timeout=60.0) is None:
            sys.exit("the embedding server doesn't answer")
        identity = local_embedder.identity
        if what == "build":
            for _ in range(200):
                before = (await db.execute(select(func.count()).select_from(MemoryEmbedding).where(MemoryEmbedding.model == identity))).scalar()
                await embed_memories([], db); await db.commit()
                after = (await db.execute(select(func.count()).select_from(MemoryEmbedding).where(MemoryEmbedding.model == identity))).scalar()
                if after == before:
                    break
        elif what == "drop":
            n = (await db.execute(delete(MemoryEmbedding).where(MemoryEmbedding.model == identity))).rowcount
            await db.commit(); print(f"dropped {n} vectors of {identity}")
        live = (await db.execute(select(func.count()).select_from(Memory).where(Memory.is_deleted == False))).scalar()  # noqa: E712
        have = (await db.execute(select(func.count()).select_from(MemoryEmbedding).join(Memory, Memory.id == MemoryEmbedding.memory_id)
                                 .where(MemoryEmbedding.model == identity, Memory.is_deleted == False))).scalar()  # noqa: E712
        print(f"{identity}: {have} of {live} live memories have a vector here")
        for model, dim, n in (await db.execute(select(MemoryEmbedding.model, MemoryEmbedding.dim, func.count()).group_by(MemoryEmbedding.model, MemoryEmbedding.dim))).all():
            print(f"  index {model} dim {dim}: {n}")

asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "status"))
