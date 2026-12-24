# Reference

## Commands

```text
backupcheckup create-manifest --source DIR --fixture-version LABEL -o FILE [--force] PATH...
backupcheckup verify --manifest FILE --root DIR [--report FILE] [--snapshot-id ID] [--format text|json]
backupcheckup drill  --manifest FILE --snapshot ID|latest --workdir DIR [--repo REPO] [--password-file F]
                              [--host NAME] [--path DIR] [--payload-subdir REL] [--timeout SEC] [--restic BIN] [--report FILE] [--cleanup] [--format text|json]
                              [--keep N] [--name NAME] [--metrics-file FILE]
backupcheckup app-check --manifest FILE --root DIR --app FILE --workdir DIR [--start-timeout SEC] [--timeout SEC]
                              [--podman BIN] [--report FILE] [--snapshot-id ID] [--format text|json]
backupcheckup report REPORT -o FILE [--title TEXT] [--force]
```

- `create-manifest` reads the **source** tree. Run it before the backup, never on restored files. It refuses to overwrite an existing file without `--force` and refuses an output path inside the source.
- `verify` is read-only. `--manifest` and `--report` must be outside `--root`. `--report` is written atomically (temp file + rename) and never replaces the manifest.
- `drill` runs five stages and stops at the first execution error; later stages are marked `skipped`:

  | Stage | Does | Error (exit 2) when |
  |---|---|---|
  | `preflight` | Checks `--workdir`, runs `restic version`, creates a fresh `drill-<time>-<random>/` run directory | restic missing or failing, workdir missing |
  | `resolve_snapshot` | `restic snapshots --json <ref>` → exactly one snapshot; its full ID is recorded and used from here on | wrong password, no or several matches, invalid output |
  | `restore` | `restic restore <id> --target <run>/restore` | non-zero exit, or `--timeout` exceeded (process group killed) |
  | `locate_payload` | Finds the restored copy of the backed-up directory. Works for `restic backup /srv/app`, `restic backup app` and `cd /srv/app && restic backup .` | not found, ambiguous, not a directory, or several backup paths without `--payload-subdir` |
  | `verify` | Same checks as `verify` | — (problems found are exit 1) |

  Every restic call uses `--no-lock`, has no terminal (it never prompts) and keeps the last 8 KiB of stderr. Repository and password come from `--repo`/`--password-file` or restic's own environment variables. User:password in repository URLs is redacted in reports. Exit codes 10, 11, 12 and 130 are labelled using restic's documentation. `--cleanup` removes the restored files after verification, also when the drill stops early, and keeps the report; a failed cleanup is exit 2. `--report` and `--metrics-file` are refused if they would replace the manifest, the restic password or repository file, or each other, or if they lie inside a local repository. `--workdir` must be outside it too.

  Choosing the backup:
  - `--host NAME` and `--path /absolute/path` narrow down `--snapshot latest`. Use them when several servers share one repository: without them, `latest` is the newest backup of *any* server. If none of the listed files is in the chosen backup, the report warns that it may be the wrong one.
  - `--payload-subdir DIR` picks the folder to verify inside the restore; `.` is the restore itself. You need it for backups with several paths, or when the result says the restored copy is ambiguous.

  Stopping a drill: Ctrl+C, `SIGTERM` and `SIGHUP` stop restic, apply `--cleanup`, set the exit code metric to 2 and exit with 2.

  Scheduling options:
  - `--keep N` keeps only the newest N run directories in `--workdir`; the current run and runs still in progress are always kept. Only real directories named like `drill-YYYYMMDDTHHMMSS-xxxxxxxx` (UTC, so ordering survives daylight-saving changes) are removed. Anything else in the work directory, including symlinks, is never touched. A run that cannot be removed is a warning, not an error.
  - `--name` (default `default`; letters, digits, `.`, `_`, `-`) labels the metrics and is recorded as `drill.name`.
  - `--metrics-file` writes the metrics below, atomically, mode 0644. Its directory must exist. A failed write is exit 2, and the saved report says so. A drill that stops before it can produce a report, for example because the manifest is unreadable, still sets the exit code metric to 2.

- `report` turns the JSON report of any check into one web page. It exits `0` when the page was written, **whatever the result of the check was**, so use the exit code of the check itself in scripts. The page has no scripts and loads nothing. It escapes every name and message, and its own policy blocks scripts and network access. It refuses files that are not complete reports or that contradict themselves, never replaces the JSON report, and replaces another file only with `--force`. The page contains host names and paths, and is created readable only by you (mode 0600). It is a view: keep the JSON report as the record.

### Text output

The last line is always `RESULT: PASSED|FAILED|ERROR (exit N)`, followed by `fixture=` and `snapshot=` when known. The text above it is for people and can change between versions: use the exit code or `--format json` in scripts. Colour is used only in a terminal; set `NO_COLOR=1` to turn it off. The text shows the first 20 problems and 5 other files; the JSON report has all of them.

## Manifest (`schema_version` 1)

```json
{
  "schema_version": 1,
  "fixture_version": "fixture-v1",
  "files": [
    {"path": "config/app.conf", "sha256": "ea86c443…", "mode": "0640"}
  ]
}
```

| Field | Rule |
|---|---|
| `path` | Relative, `/`-separated; no empty, `.` or `..` components |
| `sha256` | 64 lowercase hex digits |
| `mode` | 4 octal digits, compared exactly (including setuid, setgid and sticky) |

Unknown keys, duplicate keys, duplicate paths and files over 10 MiB are rejected (exit 2). See [`examples/fixture-v1.manifest.json`](../examples/fixture-v1.manifest.json).

## Application check

`app-check` needs Linux, rootless Podman 4 or newer and `nsenter` (util-linux). It refuses to run as root. `--manifest`, `--app`, `--workdir` and `--report` must be outside `--root`.

### App profile (`schema_version` 1)

```json
{
  "schema_version": 1,
  "image": "registry.access.redhat.com/ubi9/python-312-minimal:latest",
  "mount": "/srv/documents",
  "command": ["python3", "app/server.py"],
  "port": 8080,
  "documents": [{"url": "/documents/1", "path": "uploads/invoice.txt"}]
}
```

| Field | Rule |
|---|---|
| `image` | Image reference. Pulled if not present; its ID is recorded. Pin a digest for repeatable runs |
| `mount` | Absolute path where the app sees the restored tree; also its working directory |
| `command` | Arguments after the image; `[]` uses the image's own command |
| `port` | Port the app listens on, on `127.0.0.1` or all addresses. It is never published on the host |
| `documents` | 1 to 50 pairs: `GET url` must answer `200` with exactly the bytes the manifest records for `path` |

All fields are required; unknown keys are rejected. Redirects aren't followed.

### Stages

| Stage | Does | Exit 1 when | Exit 2 when |
|---|---|---|---|
| `preflight` | Checks user and Podman, creates a scratch directory in `--workdir` | | run as root, no Podman |
| `image` | Finds or pulls the image | | pull failed or exceeded `--timeout` |
| `copy` | Copies `--root` into the scratch directory (`cp -a --reflink=auto`) | | unreadable file, disk full, `--timeout` |
| `start` | Starts the container, waits up to `--start-timeout` for an HTTP answer below 500 | the command can't be started, the app exits or never answers | Podman refused to create the container |
| `fetch` | Requests every document within `--timeout` in total | the app exits | the fetch itself could not run |

The container and the scratch copy are always removed, also after Ctrl+C or SIGTERM. If that fails, the result is exit 2, even when every document matched.

The checks are `app_running` (path `(application)`) and one `served_sha256` per document. A document that was never requested, because the app was not available or the time ran out, is `not_run`. On failure, `application.log_tail` holds the last lines the app logged, so **the report can contain whatever your app logs**.

### Isolation

| Podman option | Why |
|---|---|
| `--network=none` | The restored app holds real configuration. It gets loopback only, so it can't reach any other system |
| `--userns=keep-id --user=<you>` | The app runs as the owner of the restored files, so modes like `0640` behave as on the host |
| `--cap-drop=all`, `--security-opt=no-new-privileges` | No capabilities, none to gain |
| `--volume=<copy>:<mount>:rw,Z` | SELinux stays on. `Z` relabels files, which is why the app gets a copy and never your restore |
| `--image-volume=ignore` | A volume declared by the image could hide restored files, and the app would serve the image's data instead |
| `--timeout` | Podman stops the container by itself if the tool is killed |

Documents are requested through `podman unshare nsenter --net=…`, from inside the container's network namespace. The helper refuses to run in the host's namespace, and the container must still be the same live process afterwards, so another service on the same port can't answer for the app. This limits accidents. It is not a sandbox for hostile data.

**Not covered:** apps that need another service to start, ownership (everything runs as you), and the original SELinux labels.

## Checks

Each manifest entry gets three checks:

| Check | Fails when |
|---|---|
| `required_file` | Missing, a directory, a FIFO or other non-regular file, or a symlink anywhere in its path |
| `sha256` | Content differs from the manifest |
| `mode` | Permission bits differ from the manifest |

Each check ends as `passed`, `failed`, `error` (could not be performed, such as permission denied) or `not_run` (skipped because `required_file` failed). Files not named in the manifest are listed as `extra_files`; they never fail a run.

**Result:** any `error` → `2`; otherwise any `failed` → `1`; otherwise `0`.

## Report (`schema_version` 1)

Top-level fields: `status`, `exit_code`, `scope`, `tool`, `run` (UTC start/finish, duration), `environment` (Python, platform), `snapshot_id`, `manifest` (path, its SHA-256, fixture version), `payload_root`, `error` (execution error, or `null`), `summary` (counts), `checks`, `extra_files`, `warnings` and `not_covered`. `scope` is `file_recovery`, or `application_recovery` for `app-check`.

`drill` adds a `drill` object: `repository` (redacted), `requested_snapshot`, `snapshot` (id, short_id, time, hostname, paths), `restic` (binary, version), `run_dir`, `cleanup` and `stages`. Each stage has `name`, `status` (`passed`, `error` or `skipped`), `duration_seconds`, an optional `detail`, and on restic errors `restic` (command, exit_code, timed_out, stderr_tail).

`app-check` adds an `application` object: `image`, `image_id`, `mount`, `command`, `port`, `profile_sha256`, `podman` (binary, version), `ready_seconds`, `stages`, `log_tail` and `cleanup`.

For `verify` and `drill`, `not_covered` always lists `owner_group`, `acl`, `xattr`, `selinux_label` and `application_recovery` as `not_run`. A file-level pass proves file recovery only. It doesn't prove application recovery or survival of host loss. For `app-check` it lists `file_recovery`, `unlisted_documents`, `external_dependencies`, `owner_group` and `selinux_label`: run `verify` or `drill` as well.

## Metrics (Prometheus textfile)

All gauges carry `drill="<name>"`.

| Metric | Meaning |
|---|---|
| `backupcheckup_last_run_timestamp_seconds` | Unix time the last drill finished |
| `backupcheckup_last_success_timestamp_seconds` | Unix time of the last drill that passed; carried over while later drills fail, absent until the first pass |
| `backupcheckup_exit_code` | `0` passed, `1` failed, `2` error |
| `backupcheckup_duration_seconds` | Duration of the last drill |
| `backupcheckup_checks{status=...}` | Checks in the last drill by status (`passed`, `failed`, `error`, `not_run`) |

Example alerts:

```yaml
- alert: RecoveryDrillFailing
  expr: backupcheckup_exit_code != 0
- alert: NoSuccessfulRecoveryDrill
  expr: time() - backupcheckup_last_success_timestamp_seconds > 2 * 86400
```

Point the node_exporter textfile collector at `/var/lib/backupcheckup/<name>/`, or symlink the file into its directory.

## systemd

| File | Installed to | Purpose |
|---|---|---|
| `systemd/install.sh` | | creates user `backupcheckup`, venv `/opt/backupcheckup`, config dir `/etc/backupcheckup` (0750 root:backupcheckup), installs the units; safe to re-run to upgrade |
| `backupcheckup@.service` | `/etc/systemd/system/` | one drill: `--snapshot ${SNAPSHOT} --keep ${KEEP} --cleanup --metrics-file`, work dir `/var/lib/backupcheckup/<name>` |
| `backupcheckup@.timer` | `/etc/systemd/system/` | `OnCalendar=daily`, `RandomizedDelaySec=1h`, `Persistent=true` |
| `example.env` | `/etc/backupcheckup/` | template for `<name>.env`: `MANIFEST`, `RESTIC_REPOSITORY`, `RESTIC_PASSWORD_FILE`, optional `SNAPSHOT`, `TIMEOUT`, `KEEP`, `DRILL_OPTIONS` (more `drill` options, such as `--host web01`) |

- **Access the drill user needs:** read access to the manifest, the env file and the restic password file (group `backupcheckup`, mode 0640). For a local repository it also needs read access to the repository and search (`x`) access to every parent directory. `restic init` creates a missing parent as 0700. Remote repositories need only the credentials. It never needs write access to the repository.
- **Sandbox:** `ProtectSystem=strict` (everything read-only except `/var/lib/backupcheckup/<name>` and `/var/cache/backupcheckup/<name>`), `ProtectHome=read-only`, `PrivateTmp`, `NoNewPrivileges`, an empty capability set, kernel and namespace protections, and `UMask=0077`. `systemd-analyze security` rates it 3.7 OK.
- **Priority:** `Nice=10` and `IOSchedulingClass=idle`. A `TimeoutStartSec=6h` backstop sits above the drill's own `TIMEOUT`.
- **Change the schedule:** `systemctl edit backupcheckup@<name>.timer`, then add `[Timer]`, `OnCalendar=` (empty, to reset) and your schedule.

## Upgrading from `rhel-recovery-verifier`

v0.5 changes names, not behaviour. Manifests, app profiles and exit codes stay the same.

| Was | Now |
|---|---|
| command and package `rhel-recovery-verifier` | `backupcheckup` |
| `recovery-drill@<name>.service` and `.timer`, user `recovery-drill` | `backupcheckup@<name>`, user `backupcheckup` |
| `/opt/rhel-recovery-verifier`, `/etc/rhel-recovery-verifier`, `/var/lib/recovery-drill` | `/opt/backupcheckup`, `/etc/backupcheckup`, `/var/lib/backupcheckup` |
| metrics `recovery_drill_*` in `recovery_drill.prom` | `backupcheckup_*` in `backupcheckup.prom` |

With scheduled drills: disable the old timers, run the new `systemd/install.sh`, copy your manifests and `.env` files to `/etc/backupcheckup` (update `MANIFEST=`), give the group `backupcheckup` read access to them, the restic password file and a local repository, then enable `backupcheckup@<name>.timer`. The installer never touches the old files.

Monitoring needs two changes, or your alerts go quiet:

1. Point the node_exporter textfile collector at the folder `/var/lib/backupcheckup/<name>/`. If you use a symlink, link to `backupcheckup.prom` in that folder. The old file is no longer updated.
2. Use the new metric names in your alert rules, then check that Prometheus shows `backupcheckup_last_run_timestamp_seconds`.

To keep the last success time as well, copy the old file before you enable the new timer. The tool still reads the old metric name:

```bash
sudo install -d -o backupcheckup -g backupcheckup /var/lib/backupcheckup/<name>
sudo install -m 0644 -o backupcheckup -g backupcheckup \
  /var/lib/recovery-drill/<name>/recovery_drill.prom \
  /var/lib/backupcheckup/<name>/backupcheckup.prom
```
