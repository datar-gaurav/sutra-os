#!/bin/bash
set -e

echo "═══════════════════════════════════════════════"
echo "  🎨 Sutra Frontend — Starting Up"
echo "═══════════════════════════════════════════════"

# ── Install dependencies if needed ───────────────
if [ ! -d "node_modules" ]; then
    echo "📦 Installing dependencies..."
    npm install
fi

# ── Wait for backend API ─────────────────────────
echo "⏳ Waiting for backend API..."
# Inside Docker, localhost is this container, not the backend.
BACKEND_URL="${BACKEND_HEALTH_URL:-${NEXT_PUBLIC_API_URL:-http://localhost:8000}}"
MAX_RETRIES=30
RETRY=0
until curl -sf "${BACKEND_URL}/api/system/health" > /dev/null 2>&1; do
    RETRY=$((RETRY + 1))
    if [ $RETRY -ge $MAX_RETRIES ]; then
        echo "  ⚠️  Backend not reachable after ${MAX_RETRIES} attempts, starting anyway..."
        break
    fi
    echo "  ⏳ Backend not ready yet... (${RETRY}/${MAX_RETRIES})"
    sleep 1
done

if [ $RETRY -lt $MAX_RETRIES ]; then
    echo "  ✅ Backend is ready"
fi

echo ""
echo "═══════════════════════════════════════════════"
echo "  ⚡ Starting Sutra Frontend"
echo "  📍 http://0.0.0.0:3001"
echo "═══════════════════════════════════════════════"
echo ""

# ── Start server (prod by default, dev if NEXT_DEV=1) ────────────
if [ "${NEXT_DEV:-0}" = "1" ]; then
    echo "  🛠  Mode: Development (hot-reload)"
    exec npm run dev -- -H 0.0.0.0 -p 3001
else
    echo "  🚀 Mode: Production"
    npm run build
    exec npm run start -- -H 0.0.0.0 -p 3001
fi
