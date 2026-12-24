"""EmbeddingGemma 2 as a local embedding server (OpenAI-compatible), for Sutra's memory search.

    python server.py 8084 [--dim 256] [--device cpu|mps] [--dtype bfloat16|float32]

POST /v1/embeddings {"input": ["..."]}   GET /health
Runs on this Mac only (127.0.0.1). Text is embedded as given: Sutra puts the prompts in front itself
(LOCAL_EMBEDDING_QUERY_PREFIX="task: search result | query: ", LOCAL_EMBEDDING_DOCUMENT_PREFIX="title: none | text: ").
Vectors are cut to --dim (Matryoshka) and normalised. The model name it reports is the vector space:
change RECIPE when anything below changes, so old vectors are never compared with new ones.
Needs sentence-transformers >= 6.1 and the weights from huggingface.co/google/embeddinggemma-2 (Apache 2.0).
"""
import argparse, json, os, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RECIPE = 1
MODEL_DIR = os.path.expanduser(os.environ.get("GEMMA_EMBED_DIR", "~/models/litert/embgemma2"))
MOST_TEXTS, MOST_BYTES = 64, 4 << 20

ap = argparse.ArgumentParser()
ap.add_argument("port", type=int)
ap.add_argument("--dim", type=int, default=256)
ap.add_argument("--device", default="cpu")
ap.add_argument("--dtype", default="bfloat16")
args = ap.parse_args()
NAME = f"embeddinggemma-2-{args.dim}-r{RECIPE}"
lock, model = threading.Lock(), None


def load():
    global model
    if model is None:
        import torch
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(MODEL_DIR, device=args.device, model_kwargs={"torch_dtype": getattr(torch, args.dtype)})
    return model


def embed(texts):
    import numpy as np
    with lock:
        v = load().encode(texts, convert_to_numpy=True, normalize_embeddings=False, batch_size=16)
    v = np.asarray(v, dtype=np.float32)[:, : args.dim]
    return (v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-9)).tolist()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(data)))
        self.end_headers(); self.wfile.write(data)

    def do_GET(self):
        self._send(200 if self.path == "/health" else 404, {"ok": True, "model": NAME} if self.path == "/health" else {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") not in ("/v1/embeddings", "/embeddings"):
            return self._send(404, {"error": "not found"})
        n = int(self.headers.get("content-length") or 0)
        if n > MOST_BYTES:
            return self._send(413, {"error": "too large"})
        try:
            texts = json.loads(self.rfile.read(n))["input"]
            texts = [texts] if isinstance(texts, str) else texts
            assert isinstance(texts, list) and texts and len(texts) <= MOST_TEXTS and all(isinstance(t, str) for t in texts)
        except Exception:
            return self._send(400, {"error": f"send 1 to {MOST_TEXTS} texts as {{\"input\": [...]}}"})
        vectors = embed(texts)
        self._send(200, {"object": "list", "model": NAME, "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)]})


if __name__ == "__main__":
    load()  # fail at once, not at the first question
    ThreadingHTTPServer(("127.0.0.1", args.port), H).serve_forever()
