#!/usr/bin/env bash
# End-to-end demo of the application check, in a throwaway directory.
#   1. good backup                    -> files PASS (0), app PASSES (0)
#   2. backup that missed a file
#      nobody had listed              -> files PASS (0), app FAILS  (1)
#   3. app image that does not exist  -> app check ERRORS (2)
# Needs: restic, python3 and rootless podman (not root). The first run pulls a
# Red Hat UBI Python image. Uses the installed tool, or else this checkout.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
for tool in restic podman; do
  command -v "$tool" >/dev/null || { echo "demo: $tool not found" >&2; exit 2; }
done
if command -v rhel-recovery-verifier >/dev/null; then
  rrv() { rhel-recovery-verifier "$@"; }
else
  rrv() { PYTHONPATH="$here/../src" python3 -m rhel_recovery_verifier "$@"; }
fi

lab=$(mktemp -d)
trap 'chmod -R u+w "$lab" 2>/dev/null; rm -rf "$lab"' EXIT
export RESTIC_REPOSITORY="$lab/repo" RESTIC_PASSWORD_FILE="$lab/password" \
       RESTIC_CACHE_DIR="$lab/cache"
mkdir "$lab/drills" "$lab/scratch"

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
run() { set +e; "$@"; code=$?; set -e; }
drill() {
  run rrv drill --manifest "$lab/manifest.json" --snapshot latest \
    --workdir "$lab/drills" --report "$lab/drill.json"
  restored=$(python3 -c 'import json, sys
print(json.load(open(sys.argv[1]))["payload_root"])' "$lab/drill.json")
}
app_check() {
  run rrv app-check --manifest "$lab/manifest.json" --root "$restored" \
    --app "${1:-$here/documents-app.profile.json}" --workdir "$lab/scratch"
}

step "Prepare the app and record expectations BEFORE any backup"
cp -R "$here/documents-app" "$lab/source"
echo "(data/catalog.csv is not listed: an easy thing to forget)"
rrv create-manifest --source "$lab/source" --fixture-version documents-v1 \
  -o "$lab/manifest.json" \
  app/server.py config/app.conf uploads/invoice.txt uploads/contract.txt
head -c 32 /dev/urandom | base64 > "$lab/password"
restic init --quiet

step "1. Good backup: check the files, then start the app"
restic backup --quiet "$lab/source"
drill; files_good=$code
app_check; app_good=$code

step "2. The backup excluded data/catalog.csv: every listed file still matches"
restic backup --quiet --exclude "$lab/source/data/catalog.csv" "$lab/source"
drill; files_bad=$code
echo "-- the file check passed; now start the app --"
app_check; app_bad=$code

step "3. App image that does not exist: an error, not a verdict on the backup"
sed 's#"image": "[^"]*"#"image": "localhost/no-such-image:1"#' \
  "$here/documents-app.profile.json" > "$lab/broken.profile.json"
app_check "$lab/broken.profile.json"; app_error=$code

step "Result"
got="$files_good$app_good $files_bad$app_bad $app_error"
if [ "$got" = "00 01 2" ]; then
  echo "OK: good backup served its documents (0); the app caught a missing file"
  echo "    that the file check could not know about (1); no image is an error (2)."
else
  echo "UNEXPECTED: got '$got', expected '00 01 2'" >&2
  exit 1
fi
