<p align="center">
  <img src="docs/assets/banner.svg" alt="BackupCheckup: know that your backup really restores. For restic on Linux, free and open source." width="100%">
</p>

<p align="center">
  <a href="https://github.com/DaudCloud-sudo/backupcheckup/actions/workflows/ci.yml"><img src="https://github.com/DaudCloud-sudo/backupcheckup/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/DaudCloud-sudo/backupcheckup/releases/latest"><img src="https://img.shields.io/github/v/release/DaudCloud-sudo/backupcheckup?color=0b5d41" alt="Latest release"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B-0b5d41" alt="Python 3.9+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-0b5d41" alt="Apache-2.0"></a>
</p>

**Your backup job says "success" every night. Would your files really come back?**

A folder was left out, a file changed, the permissions are wrong: the backup job still says "success". You find out on the day you need it.

BackupCheckup finds out earlier. It restores your [restic](https://restic.net) backup into a separate folder, checks every file you listed, and can start your app from the restored copy. You get a clear answer and a report you can read, print or send.

<table>
  <tr>
    <td width="50%"><img src="docs/assets/report-passed.png" alt="Report page with a green header: this backup passed its check-up. All 5 listed files came back exactly as recorded."></td>
    <td width="50%"><img src="docs/assets/report-failed.png" alt="Report page with a red header: this backup failed its check-up. One file has changed content and one file is missing from the backup."></td>
  </tr>
</table>

## What you get

- **An answer in plain words.** Passed, failed or could not check, with the exact files that are missing or changed.
- **A report to share.** One web page that works offline and prints well, for a client, a manager or your own records.
- **A test of the app, not only its files.** It can start the restored app, with no network access, and check that it serves the right documents.
- **A check every day.** Run it from a systemd timer, with metrics for Prometheus alerts.
- **Your live files stay untouched.** It restores into a new folder and never writes to your backup repository.

## See it work

<p align="center"><a href="https://github.com/DaudCloud-sudo/backupcheckup/releases/download/v0.6.0/backupcheckup-demo.mp4"><img src="docs/assets/demo.gif" alt="Demo: the backup reports success and every listed file is fine, but the restored app does not start. After the backup is fixed, both checks pass and the result becomes a report page." width="92%"></a></p>

<p align="center"><sub>A real run with restic and Podman, about 90 seconds. <a href="https://github.com/DaudCloud-sudo/backupcheckup/releases/download/v0.6.0/backupcheckup-demo.mp4">Download the video (MP4)</a></sub></p>

## Try it

You need Linux, Python 3.9+ and restic (`sudo apt install restic`, or on RHEL `sudo dnf install restic` from EPEL). The demo uses sample data in a temporary folder, so it touches nothing of yours.

```bash
git clone https://github.com/DaudCloud-sudo/backupcheckup.git && cd backupcheckup
./examples/demo.sh
```

It checks a good backup, a backup that left out a folder, and a repository with the wrong password. With Podman installed, `./examples/demo-app.sh` also shows the app check.

## Use it on your own backup

<p align="center"><img src="docs/assets/how-it-works.svg" alt="Four steps: list the files that matter, back up as usual, restore to a separate folder, get a clear answer" width="100%"></p>

**Install it** from the cloned folder with `python3 -m pip install --user .` (on Ubuntu and Debian: `pipx install .`).

**1. List the files that matter.** Do this once, before a backup:

```bash
backupcheckup create-manifest --source /srv/app --fixture-version 2026-12-24 \
  -o app.manifest.json  config/app.conf data/records.csv uploads/invoice.pdf
```

**2. Check your latest backup:**

```bash
export RESTIC_REPOSITORY=/backup/restic RESTIC_PASSWORD_FILE=/etc/restic/password
mkdir -p ~/restore-checks
backupcheckup drill --manifest app.manifest.json --snapshot latest \
  --workdir ~/restore-checks --cleanup --report result.json
```

<p align="center"><img src="docs/assets/terminal.svg" alt="Terminal output of a failed check: 2 of 3 files present, uploads/sample.txt is missing from the backup" width="92%"></p>

**3. Turn the result into a page you can share:**

```bash
backupcheckup report result.json -o result.html --title "Customer documents"
```

The page shows server names and file paths, so read it before you send it to someone.

| Exit code | Meaning |
|:---:|---|
| `0` | **Passed.** Every check ran and passed |
| `1` | **Failed.** A file is missing or changed, or the restored app doesn't work |
| `2` | **Could not check.** For example a wrong password or a full disk. This is never shown as a pass |

Do several servers share one repository? Add `--host web01`, so that `latest` means the latest backup of that server. All options are in the [reference](docs/REFERENCE.md).

## Check that the app starts

A list only contains the files you thought of. If the backup missed a file you never listed, every file check passes and the app still doesn't start. That is the case in the video above.

Describe once how your app starts, and which address must return which file:

```json
{
  "schema_version": 1,
  "image": "registry.access.redhat.com/ubi9/python-312-minimal:latest",
  "mount": "/srv/app",
  "command": ["python3", "app/server.py"],
  "port": 8080,
  "documents": [{"url": "/documents/1", "path": "uploads/invoice.pdf"}]
}
```

Run the check from step 2 without `--cleanup`, then start the app from the folder shown as "Restored to":

```bash
backupcheckup app-check --manifest app.manifest.json \
  --root <restored folder> --app app.profile.json --workdir /var/tmp
```

The app runs in rootless Podman on a private copy, with no network at all. So a restored app that still has real passwords can't send mail or change a real database. Apps that need another service to start, such as a database server, can't be checked this way yet.

## Check every day

```bash
sudo ./systemd/install.sh     # creates the user, the service and /etc/backupcheckup
cd /etc/backupcheckup
sudo /opt/backupcheckup/bin/backupcheckup create-manifest --source /srv/app \
  --fixture-version "$(date +%F)" -o app.manifest.json  config/app.conf data/records.csv
sudo cp example.env app.env   # set MANIFEST, RESTIC_REPOSITORY, RESTIC_PASSWORD_FILE
# the service user must be able to read the list, the restic password and a local repository
sudo chgrp backupcheckup app.manifest.json /etc/restic/password
sudo chmod 0640 app.manifest.json /etc/restic/password
sudo systemctl start backupcheckup@app.service          # first check now
sudo systemctl enable --now backupcheckup@app.timer     # then every day
```

A bad backup shows up as a failed service, so your existing monitoring can see it. The newest 14 reports are kept, and restored files are deleted after each check. The service runs as its own user and can't write to your system or your backups. [Metrics and alert examples](docs/REFERENCE.md#metrics-prometheus-textfile)

## Is it right for you?

**A good fit:** Linux servers backed up with restic, and files that should not change by themselves, such as configuration, uploads, invoices and other issued documents.

**Not a fit yet:** live database files and logs. The list is a fixed record, so when a listed file changes for a good reason, run `create-manifest` again before the next backup.

**What it doesn't check:** file owners, ACLs, extended attributes and SELinux labels. Every report says so, so that a pass is not read as more than it is.

This is young software with no known production users. Keep your other backup checks, and please [report what breaks](https://github.com/DaudCloud-sudo/backupcheckup/issues).

<details>
<summary><b>How it is tested</b></summary>

- **On every change:** Ubuntu (Python 3.12, 3.13) and containers with Red Hat's UBI 9 (Python 3.9) and UBI 10 (Python 3.12). Both demos run with real restic, the second one with real rootless Podman.
- **With SELinux enforcing, on every change:** an AlmaLinux 10 virtual machine runs the app check as an ordinary user. It then installs the systemd service: a good backup passes, and a backup that left out a folder fails the service.
- **On a RHEL 10.3 virtual machine, by hand, with an early version:** good, missing, changed, wrong-permission and symlinked files, an excluded folder and a wrong password all gave the right result. The repository was unchanged, byte for byte.
- **Not tested yet:** the app check on a RHEL host, and anything on a RHEL 9 host (only in a container).

</details>

## What's next

- **A new list for every backup,** so that files that change for a good reason don't fail the next check
- **The app check on a schedule,** in its own service

[Released versions](https://github.com/DaudCloud-sudo/backupcheckup/releases) · [Reference](docs/REFERENCE.md)

## How it is made

- **Idea, design and architecture decisions:** [Daud](https://github.com/DaudCloud-sudo), the owner of this project.
- **Code:** written with AI coding agents. Before a release, an AI also tries to break it: OpenAI Codex up to v0.5, Claude for v0.6.
- **Don't take our word for it:** the tests run on every change, and you can run both demos yourself.

Until v0.4 this project was called `rhel-recovery-verifier`. See [Upgrading](docs/REFERENCE.md#upgrading-from-rhel-recovery-verifier).

## License

[Apache-2.0](LICENSE). Issues and pull requests are welcome. Please use sample data only.
