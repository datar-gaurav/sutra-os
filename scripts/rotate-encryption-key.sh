#!/bin/bash
# Replaces ENCRYPTION_KEY, with a backup before and a check after. Sutra is off for a few minutes.
#
#   scripts/rotate-encryption-key.sh check    # only counts what is encrypted; nothing is stopped or changed
#   scripts/rotate-encryption-key.sh rotate
#
# If a step fails before the new key is in use, the old one stays and Sutra starts again with it.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
ENV=backend/.env
TOOL=(docker compose run --rm --no-deps -T --entrypoint python backend -m app.cli.rotate_encryption_key)

[ "${1:-}" = check ] && exec "${TOOL[@]}" check </dev/null
[ "${1:-}" = rotate ] || { sed -n '2,7p' "$0"; exit 2; }
[ "$(grep -c '^ENCRYPTION_KEY=.' $ENV)" = 1 ] || { echo "$ENV must have exactly one ENCRYPTION_KEY."; exit 1; }
[ "$(docker compose exec -T db psql -U "${POSTGRES_USER:-sutra}" -d "${POSTGRES_DB:-sutra}" -Atc "select count(*) from env_vars where key = 'ENCRYPTION_KEY'")" = 0 ] \
  || { echo "ENCRYPTION_KEY is also saved in Sutra's settings. Remove it there first."; exit 1; }

read -r -p "Sutra stops for a few minutes, and unfinished runs wait. Type 'rotate' to go on: " answer
[ "$answer" = rotate ] || exit 1

BACKUP="${SUTRA_BACKUPS:-$HOME/sutra-backups}/encryption-key-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP"
step="stopping Sutra"
failed() {
  echo
  if [ "$step" = done ]; then return; fi
  if [ "$step" = "putting the new key in place" ]; then
    echo "FAILED while $step. The database already has the new key. It is in $BACKUP/new-key."
    echo "Put it into ENCRYPTION_KEY in $ENV, then run ./start.sh. Don't start Sutra before that."
  elif [ "$step" = "starting Sutra with the new key" ]; then
    echo "FAILED while $step. The key was changed. See: docker compose logs backend"
    echo "To go back to before: the database and settings are in $BACKUP."
  elif [ "$step" = "encrypting again" ] && ! "${TOOL[@]}" check </dev/null >/dev/null 2>&1; then
    # The answer may have been lost after it was finished, so the database is asked, not assumed.
    echo "FAILED while $step, and the old key doesn't open everything. Sutra stays off."
    echo "Try the key in $BACKUP/new-key: put it into ENCRYPTION_KEY in $ENV and run: $0 check"
  else
    echo "FAILED while $step. Nothing was changed. Starting Sutra with the old key."
    docker compose up -d
  fi
}
trap failed EXIT

docker compose stop backend celery frontend mlflow
step="making the backup"
docker compose exec -T db pg_dump -U "${POSTGRES_USER:-sutra}" -Fc "${POSTGRES_DB:-sutra}" > "$BACKUP/database.dump"
docker compose exec -T db pg_restore --list < "$BACKUP/database.dump" > /dev/null  # it can be read
cp "$ENV" "$BACKUP/backend.env"
step="checking the old key"
"${TOOL[@]}" check </dev/null
step="encrypting again"
python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())' > "$BACKUP/new-key"
"${TOOL[@]}" rotate < "$BACKUP/new-key"
step="putting the new key in place"
python3 - "$ENV" "$BACKUP/new-key" <<'PY'
import os, re, sys
env, key = sys.argv[1], open(sys.argv[2]).read().strip()
text, n = re.subn(r"(?m)^ENCRYPTION_KEY=.*$", lambda _: "ENCRYPTION_KEY=" + key, open(env).read())
assert n == 1
with open(env + ".new", "w") as f:
    f.write(text)
    f.flush()
    os.fsync(f.fileno())
os.replace(env + ".new", env)
PY
step="starting Sutra with the new key"
"${TOOL[@]}" check </dev/null
docker compose up -d
for _ in $(seq 60); do curl -sf -o /dev/null http://localhost:8000/docs && break; sleep 2; done
curl -sf -o /dev/null http://localhost:8000/docs
rm "$BACKUP/new-key"
step=done
echo "Done. The new key is in $ENV. The backup in $BACKUP opens only with the old key, which is in it too:"
echo "delete that folder once you are sure, or the old key isn't really gone."
