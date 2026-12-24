#!/bin/bash
# Run by the com.sutra.stack LaunchAgent at login. Waits for Docker Desktop
# (which starts itself at login), then runs ./start.sh, which brings up the
# containers and loads the Smart Organizer and Fleet bridges. Safe to run again.
cd "$(dirname "$0")/.." || exit 1
export PATH="/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin:$PATH"
for _ in $(seq 1 90); do                      # up to 7.5 minutes
    docker info >/dev/null 2>&1 && break
    sleep 5
done
docker info >/dev/null 2>&1 || { echo "$(date) Docker did not start; giving up"; exit 1; }
echo "$(date) Docker is up; starting Sutra"
./start.sh
