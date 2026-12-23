<p align="center">
  <img src="docs/assets/banner.svg" alt="BackupCheckup: your backup says success. Prove you can restore." width="100%">
</p>

<p align="center">
  <a href="https://github.com/DaudCloud-sudo/backupcheckup/actions/workflows/ci.yml"><img src="https://github.com/DaudCloud-sudo/backupcheckup/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/RHEL-9%20%7C%2010-ee0000" alt="RHEL 9 | 10">
  <img src="https://img.shields.io/badge/python-3.9%2B-3776ab?logo=python&logoColor=white" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/dependencies-0-3ddc84" alt="Zero dependencies">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="Apache-2.0"></a>
</p>

**A backup that was never test-restored is a hope, not a plan.** A required folder was excluded, a file changed silently, or the restored data has permissions the service can't read. The backup log said *success* every night.

**BackupCheckup is a regular check-up for your [restic](https://restic.net) backups.** It restores one into a fresh folder and compares every required file against a manifest recorded **before** the backup (exact SHA-256 content and exact Linux permissions). Then it can start the restored app and check that it serves the right documents. You get one result: an exit code for scripts and a JSON report for people.

- **For engineers:** one command restores a restic snapshot into a fresh folder, verifies it and exits `0` `1` `2` with a JSON report. Needs Python 3.9+ and restic; no Python packages.
- **For the record:** with the daily timer enabled, each run leaves a dated JSON report (the newest 14 are kept by default). Metrics are written for Prometheus; you add the alert rule.

<p align="center"><a href="https://github.com/DaudCloud-sudo/backupcheckup/releases/download/v0.5.0/backupcheckup-demo.mp4"><img src="docs/assets/demo.gif" alt="Demo video: the backup reports success and every listed file matches, but the restored app does not start. After fixing the backup, both checks pass." width="92%"></a></p>

<p align="center"><sub>A real run with restic and rootless Podman, about 75 seconds. <a href="https://github.com/DaudCloud-sudo/backupcheckup/releases/download/v0.5.0/backupcheckup-demo.mp4">Download the video (MP4)</a></sub></p>

## What it adds to a backup exit code

| | Backup job says "OK" | **BackupCheckup** |
|---|:---:|:---:|
| The files *your service needs* are in the restore | ❌ not checked | ✅ every required file |
| Content matches what existed before the backup | ❌ | ✅ SHA-256 per file |
| Permissions are exactly what the service expects | ❌ | ✅ exact mode bits |
| Damage reported with file, check, expected and actual | ❌ | ✅ |
| The restored app starts and serves the recorded bytes | ❌ | ✅ `app-check`, by hand |
| Automation-ready result | backup exit code only | ✅ `0` pass · `1` fail · `2` error + JSON |
| Files checked again every day | ❌ | ✅ systemd timer + Prometheus metrics |

**Built to fail closed**

- **An incomplete run is not a pass.** `0` only when every check ran and passed. Unreadable files, bad input or a failed report write return `2`.
- **Read-only and isolated.** It never writes into the restore and refuses a manifest or report stored inside it. It doesn't follow symlinks, and it rejects `..` and absolute paths.
- **Expectations are independent.** They come from the source before the backup, never from the files under test.
- **Honest scope.** Every report lists what was *not* checked (for files: owner, ACLs, xattrs, SELinux labels, application start), so a pass is never over-read.
- **Best for files that should not change.** The manifest is a fixed record. If a listed file changes legitimately, the next drill fails until you run `create-manifest` again before a backup. Don't list live database files or logs.
- **Zero dependencies.** Python standard library only. Runs on the stock Python of RHEL 9 (3.9) and RHEL 10 (3.12).

## How it works

<p align="center"><img src="docs/assets/how-it-works.svg" alt="Record expectations, back up, restore to a fresh directory, verify" width="100%"></p>

## Quick start

Needs `python3` and `restic` (RHEL: `sudo dnf install restic`, from EPEL).

```bash
git clone https://github.com/DaudCloud-sudo/backupcheckup.git && cd backupcheckup
./examples/demo.sh
```

<p align="center"><img src="docs/assets/terminal.svg" alt="A good backup passes, a backup missing a folder fails, a wrong password is reported as an error" width="92%"></p>

In a throwaway folder, the demo backs up sample data and runs three drills. A good backup **passes** (exit 0). A backup that silently left out a folder **fails** (exit 1). A wrong password is reported as an **error** (exit 2). It ends with `OK: good backup passed (0), bad backup caught (1), broken access reported (2).`

With rootless Podman, `./examples/demo-app.sh` shows the application check: a backup where every listed file matches, but the app can't start.

To use the tool on your own data, install it: `python3 -m pip install --user .`

## Use it on your data

```bash
# 1. Once, before backups: record what a good restore must contain
backupcheckup create-manifest --source /srv/app --fixture-version 2026-12-06 \
  -o /etc/recovery/app.manifest.json  config/app.conf data/records.csv uploads/invoice.pdf

# 2. Any time (or from cron): restore the latest snapshot into a fresh folder and verify it
export RESTIC_REPOSITORY=/backup/restic RESTIC_PASSWORD_FILE=/etc/restic/password
backupcheckup drill --manifest /etc/recovery/app.manifest.json \
  --snapshot latest --workdir /var/lib/restore-drills --cleanup
```

`drill` resolves `latest` to an exact snapshot ID and records it. It restores into a new folder under `--workdir`, calling restic with `--no-lock` so your repository is never written to. It kills restic if it exceeds `--timeout` (default 1 hour), and writes `report.json` next to the restore. Already restored the files yourself? Use `verify --manifest … --root <restored dir>` instead.

| Exit | Meaning |
|:---:|---|
| `0` | Every required check ran and passed |
| `1` | A required file is missing, changed, not a regular file or has the wrong mode; or the restored app did not start or served something else |
| `2` | The run could not complete: restic or Podman failed or timed out, wrong password, bad input, unreadable file, report not written |

Manifest, app profile and report formats are in [docs/REFERENCE.md](docs/REFERENCE.md).

## Check that the app works, not only its files

A manifest only knows the files you thought of. If the backup missed one you never listed, every check passes and the service still doesn't start. `app-check` starts the restored app and asks it for real documents:

<p align="center"><img src="docs/assets/app-check.svg" alt="Every listed file passes, but the restored app cannot start because the backup missed data/catalog.csv" width="92%"></p>

```bash
# app.profile.json: how to start the app, and which URL must return which file from the manifest
# {"schema_version": 1, "image": "registry.access.redhat.com/ubi9/python-312-minimal:latest",
#  "mount": "/srv/app", "command": ["python3", "app/server.py"], "port": 8080,
#  "documents": [{"url": "/documents/1", "path": "uploads/invoice.pdf"}]}

# run the drill without --cleanup; it prints where the files were restored to
backupcheckup app-check --manifest /etc/recovery/app.manifest.json \
  --root <restored dir> --app app.profile.json --workdir /var/tmp
```

- **It can't touch production.** The container has no network at all (`--network=none`), so a restored app with live credentials can't send mail or write to a real database. Documents are fetched from inside the container's network namespace.
- **It can't touch the restore.** The app runs on a private copy, deleted afterwards. Only that copy is relabelled for SELinux.
- **Least privilege.** Rootless Podman as your own user, no capabilities, no new privileges. Root is refused.
- **What it can't check:** apps that need another service, such as a database server, to start. It runs by hand and isn't part of the daily timer, whose sandbox blocks containers on purpose.

## Run it every day

```bash
sudo ./systemd/install.sh     # user backupcheckup, venv in /opt, units, /etc/backupcheckup
cd /etc/backupcheckup
sudo /opt/backupcheckup/bin/backupcheckup create-manifest --source /srv/app \
  --fixture-version "$(date +%F)" -o app.manifest.json  config/app.conf data/records.csv
sudo cp example.env app.env   # set MANIFEST, RESTIC_REPOSITORY, RESTIC_PASSWORD_FILE
# the drill user must read the manifest, the restic password and a local repository (incl. its parent dirs)
sudo chgrp backupcheckup app.manifest.json /etc/restic/password && sudo chmod 0640 app.manifest.json /etc/restic/password
sudo systemctl start backupcheckup@app.service          # first drill now
sudo systemctl enable --now backupcheckup@app.timer     # then daily
```

- **One instance per system:** `backupcheckup@<name>` reads `/etc/backupcheckup/<name>.env`.
- **Least privilege:** it runs as the unprivileged `backupcheckup` user in a systemd sandbox where the whole OS, including your backups, is read-only. It runs at low CPU and I/O priority.
- **A bad backup is a failed unit:** exit `1` or `2` marks `backupcheckup@app.service` failed, so your existing systemd monitoring sees it. Details are in `journalctl -u backupcheckup@app`.
- **Bounded disk use:** restored files are deleted after each drill. The newest 14 reports are kept (`KEEP`).
- **Alert on silence, not only on failure:** `/var/lib/backupcheckup/<name>/backupcheckup.prom` feeds the node_exporter textfile collector. Alert on `time() - backupcheckup_last_success_timestamp_seconds > 2*86400`.

## Tested on

Alpha software with no known production users. RHEL 9 is covered by a UBI 9 container in CI, not by a RHEL 9 host.

- **RHEL 10.3** VMware guest, SELinux **enforcing**, restic 0.20.0: a good backup passed; restores with a missing, changed, wrong-mode or symlinked file were each caught, as was a backup that excluded a folder; a wrong password returned exit 2. The repository was left byte-for-byte unchanged.
- **systemd on RHEL 10 (UBI init container):** `install.sh`, then scheduled drills as the service user (then called `recovery-drill`) with the full sandbox. A good backup passed. A backup missing a folder failed the unit (exit 1). Metrics kept the last success time. The repository was byte-identical afterwards.
- **CI on every change:** Red Hat UBI 9 (Python 3.9) and UBI 10 (Python 3.12), Ubuntu (Python 3.12, 3.13), lint, package build, real-restic integration tests and both demos, the second with real rootless Podman.
- **SELinux enforcing, on every change:** CI boots an AlmaLinux 10 VM (RHEL-compatible). It runs the `app-check` tests and `demo-app.sh` as an ordinary user, then installs the systemd units: a good backup passes, and a backup missing a folder fails the unit. `app-check` has not been run on a RHEL host yet.

## Roadmap

- [x] **v0.1:** file verification: presence, SHA-256, mode, extra files, JSON report
- [x] **v0.2:** `drill`: restic restore into a fresh folder, timeouts, read-only repository access, stage-by-stage report
- [x] **v0.3:** scheduled drills: hardened systemd timer, retention, Prometheus metrics
- [x] **v0.4:** `app-check`: start the restored app in rootless Podman, offline, and compare the documents it serves
- [x] **v0.5:** new name, BackupCheckup, and a demo video
- [ ] **Manifest per snapshot:** so files that change legitimately don't fail the next drill
- [ ] **Scheduled app check:** in its own systemd unit, without weakening the drill's sandbox

## How it is made

- **Idea, design and architecture decisions:** [Daud](https://github.com/DaudCloud-sudo), the owner of this project.
- **Code:** written with AI coding agents. Since v0.4, a second AI (OpenAI Codex) reviews the changes.
- **Trust the tests, not the author:** CI tests every change (see [Tested on](#tested-on)), and you can run both demos yourself.

Until v0.4 this project was called `rhel-recovery-verifier`. Coming from there? See [Upgrading](docs/REFERENCE.md#upgrading-from-rhel-recovery-verifier).

## License

[Apache-2.0](LICENSE). Issues and pull requests are welcome. Please use synthetic data only.
