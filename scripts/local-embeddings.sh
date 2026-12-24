#!/usr/bin/env bash
# Serve a local embedding model for Sutra with llama.cpp. Downloads nothing.
#
#   scripts/local-embeddings.sh /path/to/nomic-embed-text-v1.5.Q4_K_M.gguf
#
# Listens on 127.0.0.1:8083 (LOCAL_EMBEDDING_URL). Use it by setting
# EMBEDDING_PROVIDER=local; agents on private_local always use it. With another
# model, also set LOCAL_EMBEDDING_MODEL and the LOCAL_EMBEDDING_*_PREFIX values.
set -euo pipefail

MODEL="${1:-${LOCAL_EMBEDDING_GGUF:-}}"
PORT="${LOCAL_EMBEDDING_PORT:-8083}"

if [[ -z "$MODEL" || ! -f "$MODEL" ]]; then
  echo "usage: $0 /path/to/embedding-model.gguf" >&2
  exit 1
fi
command -v llama-server >/dev/null || { echo "llama-server not found (brew install llama.cpp)" >&2; exit 1; }

# CPU only: a small model answers in milliseconds there, and leaves GPU memory
# to the chat model.
exec llama-server --model "$MODEL" --embedding --pooling mean \
  --host 127.0.0.1 --port "$PORT" \
  --ctx-size 2048 --batch-size 2048 --ubatch-size 2048 --parallel 1 \
  --n-gpu-layers 0 --threads 4 --no-webui
