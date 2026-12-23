# Prepares the demo video, off camera. Sourced by demo.tape.
# Everything shown is real: real restic, real rootless Podman, real results.
# Two things are only cosmetic: the result lines are coloured, and $RESTORED
# points at the folder the last drill printed, to keep the commands short.
# shellcheck shell=bash
demo_repo=$PWD
lab=${DEMO_LAB:?start this with demo/make-video.sh}
mkdir -p "$lab/drills" && cp -R "$demo_repo/examples/documents-app" "$lab/app"
cp "$demo_repo/examples/documents-app.profile.json" "$lab/profile.json"
cd "$lab" || return
export RESTIC_REPOSITORY=$lab/repo RESTIC_PASSWORD_FILE=$lab/password RESTIC_CACHE_DIR=$lab/cache
echo demo-only > password
restic init --quiet
command backupcheckup create-manifest --source app --fixture-version nightly -o app.json \
  app/server.py config/app.conf uploads/invoice.txt uploads/contract.txt
cat > nightly-backup.sh <<'SH'
#!/bin/sh
restic backup --quiet --exclude '*.csv' app && echo "Backup finished: success"
SH
chmod +x nightly-backup.sh
podman pull --quiet registry.access.redhat.com/ubi9/python-312-minimal:latest

backupcheckup() {
  command backupcheckup "$@" | sed -E \
    -e $'s/^(RESULT: PASSED.*)/\e[1;32m\\1\e[0m/' \
    -e $'s/^(RESULT: (FAILED|ERROR).*)/\e[1;31m\\1\e[0m/' \
    -e $'s/^(FAILED )/\e[1;31m\\1\e[0m/'
}
find_restored() {
  export RESTORED
  RESTORED=$(find drills/*/restore -type d -name app 2>/dev/null | sort | grep -v '/app/app$' | tail -1)
}
PROMPT_COMMAND=find_restored
PS1=$'\\[\e[1;36m\\]$ \\[\e[0m\\]'
clear
echo setup-done
