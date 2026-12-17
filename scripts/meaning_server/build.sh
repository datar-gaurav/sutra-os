#!/usr/bin/env bash
# Build the small program that turns texts into vectors with macOS's own models (see main.swift).
# Needs Xcode or its command line tools. Downloads nothing. Then add to ~/.config/sutra-models/keeper.json
# the "meaning" entry from model_keeper.example.json, and in backend/.env:
#   EMBEDDING_PROVIDER=local
#   LOCAL_EMBEDDING_URL=http://host.docker.internal:8090/meaning/v1
#   LOCAL_EMBEDDING_MODEL=macos
#   LOCAL_EMBEDDING_QUERY_PREFIX=
#   LOCAL_EMBEDDING_DOCUMENT_PREFIX=
#   EMBEDDING_QUERY_TIMEOUT_MS=1500
set -euo pipefail
out="${1:-$HOME/.local/share/sutra/meaning-server}"
mkdir -p "$(dirname "$out")"
swiftc -O "$(dirname "$0")/main.swift" -o "$out.new"
mv "$out.new" "$out"
echo "$out"
