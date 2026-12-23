#!/usr/bin/env bash
# End-to-end demo of a recovery drill with restic, in a throwaway directory.
#   1. good backup                      -> drill PASSES  (exit 0)
#   2. backup that excluded a folder    -> drill FAILS   (exit 1)
#   3. wrong repository password        -> drill ERRORS  (exit 2)
# Needs: restic and python3. Uses the installed tool, or else runs straight
# from this checkout (no install needed).
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
command -v restic >/dev/null || {
  echo "demo: restic not found (RHEL: sudo dnf install restic, from EPEL)" >&2; exit 2; }
if command -v backupcheckup >/dev/null; then
  tool() { backupcheckup "$@"; }
else
  tool() { PYTHONPATH="$here/../src" python3 -m backupcheckup "$@"; }
fi

lab=$(mktemp -d)
trap 'chmod -R u+w "$lab" 2>/dev/null; rm -rf "$lab"' EXIT
export RESTIC_REPOSITORY="$lab/repo" RESTIC_PASSWORD_FILE="$lab/password" \
       RESTIC_CACHE_DIR="$lab/cache"
mkdir "$lab/drills"

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
drill() {
  set +e
  tool drill --manifest "$lab/manifest.json" --snapshot latest \
    --workdir "$lab/drills" --cleanup "$@"
  code=$?
  set -e
}

step "Prepare source data and record expectations BEFORE any backup"
cp -R "$here/fixture-v1" "$lab/source"
chmod 0640 "$lab/source/config/app.conf"
chmod 0644 "$lab/source/data/records.csv" "$lab/source/uploads/sample.txt"
tool create-manifest --source "$lab/source" \
  --fixture-version fixture-v1 -o "$lab/manifest.json" \
  config/app.conf data/records.csv uploads/sample.txt
head -c 32 /dev/urandom | base64 > "$lab/password"
restic init --quiet

step "1. Good backup -> drill (expect PASS, exit 0)"
restic backup --quiet "$lab/source"
drill
good=$code

step "2. Backup that silently excluded uploads/ -> drill (expect FAIL, exit 1)"
restic backup --quiet --exclude "$lab/source/uploads" "$lab/source"
drill
bad=$code

step "3. Wrong password -> drill (expect ERROR, exit 2)"
echo "not-the-password" > "$lab/wrong-password"
RESTIC_PASSWORD_FILE="$lab/wrong-password" drill
broken=$code

step "Result"
if [ "$good" -eq 0 ] && [ "$bad" -eq 1 ] && [ "$broken" -eq 2 ]; then
  echo "OK: good backup passed (0), bad backup caught (1), broken access reported (2)."
else
  echo "UNEXPECTED: good=$good bad=$bad broken=$broken" >&2
  exit 1
fi
