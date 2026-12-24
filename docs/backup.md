# Backup and restore

Back up the controller before an update, host migration, storage change, or
manual private-data removal. The display node caches approved images and keeps
its last rendered plate without power; its state is replaceable. The controller
holds the durable data that matters.

## What to protect

The paths under `[controller]` in the private `config.toml` are the source of
truth:

| Data | Why it matters | Sensitivity |
| --- | --- | --- |
| `config.toml` | Provider credentials, notification destinations, paths, schedules, and private location | Secret and private |
| Optional `native-access.env` beside the native config | Persistent OIDC client secret used by the serving service | Secret |
| `private.env` beside the config of a [system service](#a-system-service), or another file named in `INKY_BIRD_ENV_FILE` | Provider keys, notification URLs, OIDC client secret and publication token | Secret |
| Optional `native-tls.env` and its referenced CA bundle | Native client trust for providers, sign-in and the controller | Public certificates; integrity-sensitive |
| `catalog_dir` | Approved plates, manifests, and index | Reusable art; may also hold local-only approved work |
| `state_dir` | Observations, collections, imports, retries, notifications, owner access, run history and optional Bird Buddy refresh token | Private and credential-sensitive |
| `workspace_dir` | Current generated work and downloaded references | Private working data |

Copies kept beside `config.toml` hold the same credentials and need the same
protection: `config.toml.previous` (the file before the latest browser save),
`config.toml.original` (the operator's file kept at the first browser
adoption) and any `config.toml.invalid-<UTC time>` that `config install` kept.

Relative paths resolve from the directory that contains `config.toml`. Record
the resolved source and restore paths with the backup. A source checkout,
virtual environment, container image, and display cache can be recreated and do
not replace a state backup.

Bird Buddy authentication lives in `state_dir/birdbuddy-auth.json`. It holds
two refresh tokens: the current one and the last one Bird Buddy accepted, kept
for one retry when the current one is rejected. It can also hold the current
access token and its expiry. All of them make every backup that includes the
file credential-sensitive. The feeder history also records, per feeder, when
its full confirmed history was last read (`confirmed_history_checked_at`) and
with which manual-sightings setting. `birdbuddy-detections.json`, eBird
Archive state, BirdNET Analyzer state, discovery snapshots, and run records
contain private species and time history even when they contain no account
credentials or precise location.

Each history file can have a private `.previous` copy beside it (mode `0600`):
`birdbuddy-detections.json.previous` after a sync that changes the history, and
`ebird-archive-observations.json.previous` or
`birdnet-analyzer-detections.json.previous` after a browser import replaces
existing history. Back them up and remove them together with their history.

Some files can be rebuilt and may be left out of a backup. Each history has a
summary beside it (`ebird-archive-observations-summary.json`,
`birdnet-analyzer-detections-summary.json`, `birdbuddy-detections-summary.json`)
with species names, counts and dates, no places. A missing or out-of-date
summary is rebuilt from its history automatically, including after you restore
an older history file, so restore order does not change. `plate-thumbnails/`
holds small copies of approved plates for grid views and rebuilds itself.
`birdbuddy-backoff.json` (a wait Bird Buddy asked for),
`catalog-publish-verified.json` (the last full publication check),
`controller-started.json`, `wall-last-empty.json` and
`new-species-notices.json` can also be left out;
leaving out the last one can repeat this year's new-species notices.

The browser also keeps private owner and session state in this directory.
Treat a backup containing it as credential-sensitive even without Bird Buddy.
Named selections in `journal.json` can reveal travel and personal interests.
They supplement, and do not replace, `collection.json`, which holds the birds
you added to your frame.
`presentation-access.json` holds hashed screen/status credentials, expiry and
private view choices. Keep it with the matching owner state. Restore can restore
previously valid access; revoke lost screens and credentials after recovery.
Temporary history/community previews may contain private source selections.
Stop browser serving as well as scheduled writers before copying these files.

Keep `retry-requests.json` and `owner-operations.json` with the matching state.
They distinguish waiting requests from interrupted work. Restoring an older
runtime over newer records can lose that distinction. Use its matching full
backup, not a hand-edited queue. `retry-wake-listener.lock` is a process lock,
not a queue or a saved running status. Do not remove it to stop a scheduler or
clear a request.

Codex and optional GitHub authentication are separate from the application
paths. Reauthentication on a restored host is safer than copying those stores.
If an operator chooses to back them up, the backup must receive the same
protection as a password or long-lived token.

## Native controller backup

The commands below run in `bash` or `zsh` on the controller, as the account
that runs Inky. Each block that can stop on a failed check is wrapped in
parentheses, so a failure prints an error and ends only that block, not your
terminal session. Stop and resolve any error before running the next block.

### A system service

A controller installed with `--service-account` keeps its files where only its
account and root can read them. Run the steps below in one root shell
(`sudo -s`), with these differences:

- In step 1, skip the name resolver and set the names yourself. These are for
  the account `inky-bird` on Linux without `--install-root`; on macOS the
  install root is `/opt/inky-bird`:

  ```bash
  FAMILY=inky-bird
  INSTALL_ROOT=/srv/inky-bird
  IBF="$INSTALL_ROOT/app/.venv/bin/inky-bird"
  CONFIG="$INSTALL_ROOT/config/config.toml"
  ```

- Run each `"$IBF"` command as the account, with its private environment file:

  ```bash
  sudo -u "$FAMILY" env INKY_BIRD_ENV_FILE="$INSTALL_ROOT/config/private.env" \
    "$IBF" config validate --config "$CONFIG"
  ```

- On macOS, its jobs are LaunchDaemons. In the steps, write `system` for
  `gui/$(id -u)` and `/Library/LaunchDaemons` for `$HOME/Library/LaunchAgents`.
  The scheduler log is `$INSTALL_ROOT/logs/scheduler.log`.

To restore one, see [Restore a system service](#restore-a-system-service).

### 1. Find your installation's names and paths

Clean installs use the `inky-bird` service names. Installs that began under the
old repository name keep `inky-bird-frame`. Ask the installer's own name
resolver which one this computer has. Run it from your Inky source checkout:

```bash
cd /path/to/your/inky-bird/checkout
NATIVE_NAMES=$(python3 src/inky_bird_frame/native_names.py) &&
  eval "$NATIVE_NAMES" &&
  printf 'family: %s\napplication: %s\nconfig: %s\n' \
    "$service_prefix" "$app_dir" "$config_path"
```

It prints the service family, the managed application directory and the
default configuration path, and stops with an error when both families are
installed. If setup used `--app-dir`, `--support-dir` or a different `--config`
path, use those values instead. Then set the variables used below:

```bash
FAMILY="$service_prefix"
IBF="$app_dir/.venv/bin/inky-bird"
CONFIG="$config_path"
```

`IBF` is the managed command's full path; a bare `inky-bird` command is not on
the service account's `PATH`.

### 2. Prepare a private destination

Create a backup directory on encrypted storage and restrict it to the controller
operator. Keep it outside the source checkout and outside any public issue
attachment.

```bash
BACKUP=/path/to/private-backup/inky-bird
mkdir -p "$BACKUP"
chmod 700 "$BACKUP"
```

Set these paths from the deployment’s private configuration. Use absolute,
resolved paths; do not copy the placeholders.

```bash
WORKSPACE=/absolute/path/to/workspace
CATALOG=/absolute/path/to/catalog
STATE=/absolute/path/to/controller-state
```

Validate the configuration before stopping services:

```bash
"$IBF" config validate --config "$CONFIG"
```

### 3. Quiesce scheduled work

Do not copy controller state while refresh, generation, notification dispatch,
or publication is writing it. The steps below record what is running, wait for
any job to finish and then stop it. The restart in step 5 starts only what was
recorded, so work you had paused on purpose stays paused.

App-managed installations (the default from `config init`) run one
`scheduler` service instead of per-job timers. Stopping the scheduler also ends
a job that it is running. Before stopping it, check its log: the newest
`job_started` line should already have a matching `job_finished` or
`job_failed` line. On systemd Linux, read it with
`journalctl -u "$FAMILY-scheduler.service" -n 20`; on macOS, with
`tail -n 20 "$support_dir/logs/scheduler.log"`.

#### On systemd Linux

1. Record which services and timers are running. This also checks that
   `FAMILY` names the installed controller. Units that are not installed are
   skipped.

   ```bash
   (
     RECORD="$BACKUP/native-active-systemd-units.txt"
     load=$(systemctl show --property=LoadState --value "$FAMILY-controller.service")
     [ "$load" = loaded ] ||
       { echo "No installed $FAMILY-controller.service; check FAMILY" >&2; exit 1; }
     : > "$RECORD" && chmod 600 "$RECORD"
     for unit in controller.service scheduler.service refresh.timer generate.timer \
       catalog-publish.timer notifications.timer; do
       state=$(systemctl is-active "$FAMILY-$unit" 2>/dev/null || true)
       case "$state" in
         active) echo "$FAMILY-$unit" | tee -a "$RECORD" ;;
         inactive | failed | unknown) ;;
         *) echo "Not settled yet, try again shortly: $FAMILY-$unit ($state)" >&2; exit 1 ;;
       esac
     done
   )
   ```

2. Stop the recorded timers:

   ```bash
   (
     while IFS= read -r unit; do
       case "$unit" in
         *.timer) sudo systemctl stop "$unit" || exit 1 ;;
       esac
     done < "$BACKUP/native-active-systemd-units.txt"
   )
   ```

3. Stop the scheduler and the controller, if they were running. This checks
   the separate job services and stops nothing if one is still running; on an
   app-managed install, first check the scheduler log as described above. If a
   job is running, wait for it to finish and run this step again. Do not go
   back to step 1: its new record would miss the timers that step 2 stopped.

   ```bash
   (
     for job in refresh generate catalog-publish notifications; do
       state=$(systemctl is-active "$FAMILY-$job.service" 2>/dev/null || true)
       case "$state" in
         inactive | failed | unknown) ;;
         *) echo "A job is still running: $FAMILY-$job.service ($state)" >&2; exit 1 ;;
       esac
     done
     for unit in "$FAMILY-scheduler.service" "$FAMILY-controller.service"; do
       if grep -Fxq "$unit" "$BACKUP/native-active-systemd-units.txt"; then
         sudo systemctl stop "$unit" || exit 1
       fi
     done
   )
   ```

4. Confirm that no job is running and everything recorded has stopped. Do not
   copy until this step prints nothing:

   ```bash
   (
     for job in refresh generate catalog-publish notifications; do
       state=$(systemctl is-active "$FAMILY-$job.service" 2>/dev/null || true)
       case "$state" in
         inactive | failed | unknown) ;;
         *) echo "A job is still running: $FAMILY-$job.service ($state)" >&2; exit 1 ;;
       esac
     done
     while IFS= read -r unit; do
       state=$(systemctl is-active "$unit" 2>/dev/null || true)
       case "$state" in
         inactive | failed) ;;
         *) echo "Still running: $unit ($state)" >&2; exit 1 ;;
       esac
     done < "$BACKUP/native-active-systemd-units.txt"
   )
   ```

#### On macOS

1. Record which LaunchAgents are loaded. This also checks that `FAMILY` names
   the installed controller:

   ```bash
   (
     RECORD="$BACKUP/native-loaded-launchagents.txt"
     [ -f "$HOME/Library/LaunchAgents/com.$FAMILY.serve.plist" ] ||
       { echo "No installed com.$FAMILY.serve LaunchAgent; check FAMILY" >&2; exit 1; }
     : > "$RECORD" && chmod 600 "$RECORD"
     for label in serve scheduler refresh generate catalog-publish notifications; do
       if launchctl print "gui/$(id -u)/com.$FAMILY.$label" >/dev/null 2>&1; then
         echo "$label" | tee -a "$RECORD"
       fi
     done
   )
   ```

2. Unload the recorded agents. Unloading an agent can end a job that is
   running. This checks the separate job services and unloads nothing if one is
   running; on an app-managed install, first check the scheduler log as
   described above. Use `bootout` only when no job is running and the scheduler
   log shows no unfinished job. If a job is running, wait for it to finish and
   run this step again:

   ```bash
   (
     for label in refresh generate catalog-publish notifications; do
       job="gui/$(id -u)/com.$FAMILY.$label"
       if launchctl print "$job" 2>/dev/null | grep -q 'state = running'; then
         echo "A job is still running: com.$FAMILY.$label" >&2; exit 1
       fi
     done
     while IFS= read -r label; do
       launchctl bootout "gui/$(id -u)/com.$FAMILY.$label" || exit 1
     done < "$BACKUP/native-loaded-launchagents.txt"
   )
   ```

3. Confirm that none is still loaded. Do not copy until this step prints
   nothing:

   ```bash
   (
     while IFS= read -r label; do
       if launchctl print "gui/$(id -u)/com.$FAMILY.$label" >/dev/null 2>&1; then
         echo "Still loaded: com.$FAMILY.$label" >&2; exit 1
       fi
     done < "$BACKUP/native-loaded-launchagents.txt"
   )
   ```

An operator-managed installation with its own LaunchDaemons, not made with
`--service-account`, follows that operator's own stop and start procedure.

### 4. Copy a consistent snapshot

`rsync -a` preserves timestamps and permission bits. The separate destination
directories make restore targets explicit even when the original paths live in
different parent directories.

```bash
mkdir -p "$BACKUP/config" "$BACKUP/workspace" "$BACKUP/catalog" "$BACKUP/state"
rsync -a "$CONFIG" "$BACKUP/config/config.toml"
for name in native-access.env native-tls.env private.env; do
  if [ -f "$(dirname "$CONFIG")/$name" ]; then
    rsync -a "$(dirname "$CONFIG")/$name" "$BACKUP/config/$name"
    chmod 600 "$BACKUP/config/$name"
  fi
done
rsync -a "$WORKSPACE/" "$BACKUP/workspace/"
rsync -a "$CATALOG/" "$BACKUP/catalog/"
rsync -a "$STATE/" "$BACKUP/state/"
chmod 600 "$BACKUP/config/config.toml"
```

While writers are still stopped, checksum the copied file contents. These
commands produce no output when the backup matches the source:

```bash
cmp "$CONFIG" "$BACKUP/config/config.toml"
for name in native-access.env native-tls.env private.env; do
  if [ -f "$(dirname "$CONFIG")/$name" ]; then
    cmp "$(dirname "$CONFIG")/$name" "$BACKUP/config/$name"
  fi
done
rsync -acni --delete "$WORKSPACE/" "$BACKUP/workspace/"
rsync -acni --delete "$CATALOG/" "$BACKUP/catalog/"
rsync -acni --delete "$STATE/" "$BACKUP/state/"
```

Record the application release or commit, the service family and the four
original absolute paths beside the backup. If using `native-tls.env`, separately
back up its referenced public CA bundle and record its original path and
verified fingerprint. Restore that bundle with protected ownership before
starting a recovered role. If `controller.tls_certificate` and
`controller.tls_private_key` are set, or `public_catalog.checkout_dir` is used,
copy those files or that checkout too; they are outside the four directories
above, and the private key needs the same protection as `config.toml`. The same
goes for the file `INKY_BIRD_ENV_FILE` names, unless it is `private.env` beside
`config.toml`. Do not put credentials into that note.

### 5. Restart and verify

Start only what step 1 of section 3 recorded.

#### On systemd Linux

1. Start the recorded units, in the recorded order. This first checks that
   the record names only Inky's own units and starts nothing if it does not:

   ```bash
   (
     RECORD="$BACKUP/native-active-systemd-units.txt"
     while IFS= read -r unit; do
       case "$unit" in
         "$FAMILY"-controller.service | "$FAMILY"-scheduler.service | \
           "$FAMILY"-refresh.timer | "$FAMILY"-generate.timer | \
           "$FAMILY"-catalog-publish.timer | "$FAMILY"-notifications.timer) ;;
         *) echo "Unexpected unit in the record: $unit" >&2; exit 1 ;;
       esac
     done < "$RECORD"
     while IFS= read -r unit; do sudo systemctl start "$unit" || exit 1; done < "$RECORD"
   )
   ```

2. Confirm that each one is running:

   ```bash
   (
     while IFS= read -r unit; do
       systemctl is-active "$unit" || exit 1
     done < "$BACKUP/native-active-systemd-units.txt"
   )
   ```

#### On macOS

1. Load the recorded agents again. This first checks that the record names
   only Inky's own agents and that each is still installed, and loads nothing
   if not:

   ```bash
   (
     RECORD="$BACKUP/native-loaded-launchagents.txt"
     AGENTS="$HOME/Library/LaunchAgents"
     while IFS= read -r label; do
       case "$label" in
         serve | scheduler | refresh | generate | catalog-publish | notifications) ;;
         *) echo "Unexpected label in the record: $label" >&2; exit 1 ;;
       esac
       plist="$AGENTS/com.$FAMILY.$label.plist"
       [ -f "$plist" ] || { echo "Recorded LaunchAgent is missing: $plist" >&2; exit 1; }
     done < "$RECORD"
     while IFS= read -r label; do
       launchctl bootstrap "gui/$(id -u)" "$AGENTS/com.$FAMILY.$label.plist" || exit 1
     done < "$RECORD"
   )
   ```

2. Confirm that each one is loaded:

   ```bash
   (
     while IFS= read -r label; do
       launchctl print "gui/$(id -u)/com.$FAMILY.$label" >/dev/null || exit 1
     done < "$BACKUP/native-loaded-launchagents.txt"
   )
   ```

Restored systemd timers schedule their next activation. Several macOS
LaunchAgents, including the scheduler, use `RunAtLoad` and may run immediately
when bootstrapped; preserving the recorded set prevents the backup itself from
resuming intentionally suspended work.

If no installed component was deliberately suspended before the backup, finish
with `"$IBF" doctor controller --config "$CONFIG"`. When a component was already
stopped, the service-specific checks above are authoritative and `doctor` is
expected to report that intentional suspension.

## Native controller restore

Stage the same release that created the backup before restoring. Preserve the
current destination as a separate recovery copy; do not merge an unverified
backup over the only working state. The supported setup command performs a
persisted refresh immediately and enables scheduled work, so do not run it
until the restored baseline has passed the checks below. That refresh runs in
the foreground on systemd Linux and through `RunAtLoad` on macOS.

On a new host, follow the native [installation guide](installation.md) through
cloning the project, but stop before its setup command. On either a new or an
existing host, start a new shell in that source checkout and re-declare the
paths recorded with the backup. Replace every placeholder with the actual
private path before continuing:

```bash
cd /path/to/your/inky-bird/checkout
BACKUP=/path/to/private-backup/inky-bird
CONFIG=/absolute/path/to/config.toml
WORKSPACE=/absolute/path/to/workspace
CATALOG=/absolute/path/to/catalog
STATE=/absolute/path/to/controller-state
HEALTH_URL=http://127.0.0.1:8793/health
```

Set `HEALTH_URL` to the controller's actual local bind address and port. A
wildcard bind such as `0.0.0.0` is checked through `127.0.0.1`.

1. Prepare the matching tagged checkout and environment without running setup:

   ```bash
   INKY_VERSION=vX.Y.Z
   git fetch --tags --prune
   git checkout --detach "$INKY_VERSION"
   uv sync --extra controller --locked
   ```

2. On an existing host, find the installation's names and stop the
   controller and scheduled jobs as described above. A new host has no
   installed services to stop.
3. Move any existing files and folders at the recorded paths aside, then
   restore as the controller account. This refuses to restore, and copies
   nothing, while anything is still at a recorded path:

   ```bash
   (
     dir=$(dirname "$CONFIG")
     for target in "$CONFIG" "$WORKSPACE" "$CATALOG" "$STATE" \
       "$dir/native-access.env" "$dir/native-tls.env" "$dir/private.env"; do
       [ ! -e "$target" ] && [ ! -L "$target" ] ||
         { echo "Move this aside before restoring: $target" >&2; exit 1; }
     done
     mkdir -p "$dir" "$WORKSPACE" "$CATALOG" "$STATE"
     rsync -a "$BACKUP/config/config.toml" "$CONFIG" && chmod 600 "$CONFIG"
     for name in native-access.env native-tls.env private.env; do
       [ ! -f "$BACKUP/config/$name" ] ||
         { rsync -a "$BACKUP/config/$name" "$dir/$name" && chmod 600 "$dir/$name"; }
     done
     rsync -a "$BACKUP/workspace/" "$WORKSPACE/" && rsync -a "$BACKUP/catalog/" "$CATALOG/" &&
       rsync -a "$BACKUP/state/" "$STATE/"
   )
   ```

4. Confirm that the controller account owns the restored paths. If a privileged
   operator performed the copy, correct ownership to the actual service account
   before starting anything; do not copy a placeholder user or group.
5. With every installed service and timer still stopped, inspect the restored
   files without contacting providers:

   ```bash
   uv run inky-bird config validate --config "$CONFIG"
   uv run inky-bird catalog validate --catalog "$CATALOG"
   uv run inky-bird status --config "$CONFIG"
   ```

6. Test HTTP serving without installing or enabling a service. Run the server
   in one terminal, check it from another, then stop it with Control-C:

   ```bash
   uv run inky-bird serve --config "$CONFIG"
   ```

   ```bash
   curl --fail --silent "$HEALTH_URL"
   ```

7. Run `uv run inky-bird discover --config "$CONFIG"` as a deliberate
   live provider check and inspect its JSON output. It does not replace the
   saved observation snapshot. Bird Buddy is the narrow stateful exception:
   authenticated discovery rotates its saved refresh token and makes the saved
   session in the recovery copy stale. Keep the old controller stopped; if you
   revert to it, run an explicit `birdbuddy login` before discovery.
8. Before activation, verify Codex authentication as the controller account.
   On a new host, use one of the login methods from the installation guide
   first. When catalog publication is enabled, also install GitHub CLI and
   verify or restore its owner authentication:

   ```bash
   codex login status
   # Only when public_catalog.enabled = true:
   gh auth status --hostname github.com
   # If that status fails:
   gh auth login --hostname github.com --web
   gh auth setup-git
   ```

9. Once the offline baseline, HTTP health, provider result, and required
   credentials are correct, activate the restored controller. This is the point
   where setup triggers the persisted refresh and installs or reloads scheduled
   services:

   ```bash
   uv run inky-bird setup controller \
     --config "$CONFIG" --source-dir "$PWD" --yes
   uv run inky-bird doctor controller --config "$CONFIG"
   uv run inky-bird status --config "$CONFIG"
   ```

If the restore moves data to different paths, edit the private configuration
before validation. Do not rewrite state-file contents or catalog manifests to
perform a path migration.

### Restore a system service

On a new host, first create the account and the install root as in the
installation guide, for
[Linux](installation.md#linux-controller-as-a-system-service) or
[macOS](installation.md#macos-controller-as-a-system-service). Use the names
from [A system service](#a-system-service) and do steps 1 to 3 above in a root
shell, without `uv sync`. Then give the files to the account:

```bash
for folder in config home state logs; do
  if [ -d "$INSTALL_ROOT/$folder" ]; then
    chown -R "$FAMILY:$FAMILY" "$INSTALL_ROOT/$folder"
  fi
done
chown -R "$FAMILY:$FAMILY" "$WORKSPACE" "$CATALOG" "$STATE"
chmod 700 "$INSTALL_ROOT/config"
```

If it makes plates, sign the account in to Codex as in step 8. Then leave the
root shell and run the system installer from the checkout. Do not run
`setup controller`: it installs services for the user who runs it. On macOS,
use `./deploy/install-controller.sh` with the same option:

```bash
sudo env UV_BIN="$(command -v uv)" ./deploy/install-controller-systemd.sh --service-account inky-bird
```

It checks the restored configuration as the account before it changes a
service, so steps 5 to 7 are not needed. Finish with `doctor controller`, run
as the account like the other `"$IBF"` commands.

## Docker backup

Compose stores application data in three named volumes:

- `controller-data` contains `/data`, including private configuration, approved
  catalog, state, workspace, and optional Bird Buddy authentication;
- `codex-auth` contains Codex authentication; and
- `github-auth` contains optional publication authentication.

The host-side `config.toml`, `.env`, and any `controller.env` or `access.env`
files are also required to reproduce the deployment. Include alternate files
selected through `INKY_BIRD_ENV` or `INKY_ACCESS_ENV`; the commands below use
the default names. Treat all these artifacts as credential-sensitive. Owner
access state and private history need protection even without Bird Buddy.

### 1. Stop writers

Run these steps from the directory containing the release bundle, in one shell.
Run each block on its own and stop at the first error.

1. Create the protected backup directory and name the files used below. Set
   `HEALTH_URL` to the published host port from `INKY_BIRD_PORT`; the default
   is shown.

   ```bash
   BACKUP=/path/to/private-backup/inky-bird-docker
   mkdir -p "$BACKUP"
   chmod 700 "$BACKUP"
   DOCKER_STATE="$BACKUP/docker-running-services.txt"
   HEALTH_URL=http://127.0.0.1:8793/health
   ```

2. Record which services are running, then stop the writers. A running
   `bootstrap` is still writing the catalog, so this stops nothing while it
   runs: wait for it to exit and run this step again instead of interrupting it.

   ```bash
   (
     docker compose ps --status running --services > "$DOCKER_STATE" ||
       { echo "Could not capture running Compose services" >&2; exit 1; }
     chmod 600 "$DOCKER_STATE"
     while IFS= read -r service; do
       case "$service" in
         controller | scheduler) ;;
         bootstrap)
           echo "Bootstrap is still running; wait for it to exit before backup" >&2; exit 1 ;;
         *) echo "Unexpected running service in $DOCKER_STATE: $service" >&2; exit 1 ;;
       esac
     done < "$DOCKER_STATE"
     docker compose stop scheduler controller bootstrap && docker compose ps --all
   )
   ```

3. Confirm that none of them is still running. Do not continue until this step
   prints nothing:

   ```bash
   (
     STOPPED_STATE="$BACKUP/docker-running-after-stop.txt"
     docker compose ps --status running --services > "$STOPPED_STATE" ||
       { echo "Could not verify stopped Compose services" >&2; exit 1; }
     chmod 600 "$STOPPED_STATE"
     for service in scheduler controller bootstrap; do
       if grep -Fxq "$service" "$STOPPED_STATE"; then
         echo "Compose writer is still running: $service" >&2; exit 1
       fi
     done
   )
   ```

Do not use `docker compose down --volumes`; that deletes the state being backed
up.

### 2. Archive the volumes and host files

1. Archive the controller volume through the project image. The temporary
   container runs `tar` instead of the application and does not start the
   scheduler:

   ```bash
   (
     if [ ! -f "$BACKUP/docker-running-services.txt" ]; then
       echo "Stop the writers first: the record of running services is missing" >&2
       exit 1
     fi
     docker compose run --rm --no-deps -T --entrypoint tar controller \
       -C /data -czf - . > "$BACKUP/controller-data.tar.gz"
     chmod 600 "$BACKUP/controller-data.tar.gz"
     tar -tzf "$BACKUP/controller-data.tar.gz" >/dev/null
   )
   ```

2. Copy the host files:

   ```bash
   cp config.toml .env "$BACKUP/"
   chmod 600 "$BACKUP/config.toml" "$BACKUP/.env"
   for private_env in controller.env access.env; do
     if [ -f "$private_env" ]; then
       cp "$private_env" "$BACKUP/" && chmod 600 "$BACKUP/$private_env"
     fi
   done
   ```

3. Reauthenticate Codex and GitHub after restore unless policy requires backing
   up their credential volumes. If you include them, archive them through the
   scheduler service and protect the result like a password:

   ```bash
   docker compose run --rm --no-deps -T --entrypoint tar scheduler \
     -C /home/inky/.codex -czf - . > "$BACKUP/codex-auth.tar.gz"
   docker compose run --rm --no-deps -T --entrypoint tar scheduler \
     -C /home/inky/.config -czf - . > "$BACKUP/github-auth.tar.gz"
   chmod 600 "$BACKUP/codex-auth.tar.gz" "$BACKUP/github-auth.tar.gz"
   tar -tzf "$BACKUP/codex-auth.tar.gz" >/dev/null
   tar -tzf "$BACKUP/github-auth.tar.gz" >/dev/null
   ```

### 3. Restart

Validate the complete saved service set before restarting anything. Then start
only the containers that were running before the backup, controller first.
`docker compose start` does not recreate dependencies or rerun `bootstrap`.

1. Check the record from step 1:

   ```bash
   (
     [ -f "$DOCKER_STATE" ] || { echo "Missing the service record from step 1" >&2; exit 1; }
     while IFS= read -r service; do
       case "$service" in
         controller | scheduler) ;;
         *) echo "Unexpected service in $DOCKER_STATE: $service" >&2; exit 1 ;;
       esac
     done < "$DOCKER_STATE"
   )
   ```

2. Start the controller if it was running, and wait until it answers:

   ```bash
   (
     if grep -Fxq controller "$DOCKER_STATE"; then
       docker compose start controller || exit 1
       curl --fail --silent --show-error \
         --retry 12 --retry-connrefused --retry-delay 5 "$HEALTH_URL" || exit 1
     fi
   )
   ```

3. Start the scheduler if it was running:

   ```bash
   if grep -Fxq scheduler "$DOCKER_STATE"; then docker compose start scheduler; fi
   ```

4. Confirm that every recorded service is running again:

   ```bash
   (
     RESTARTED_STATE="$BACKUP/docker-running-after-restart.txt"
     docker compose ps --status running --services > "$RESTARTED_STATE" ||
       { echo "Could not verify restarted Compose services" >&2; exit 1; }
     chmod 600 "$RESTARTED_STATE"
     while IFS= read -r service; do
       grep -Fxq "$service" "$RESTARTED_STATE" ||
         { echo "Recorded Compose service did not restart: $service" >&2; exit 1; }
     done < "$DOCKER_STATE"
     docker compose ps --all
   )
   ```

## Docker restore

Restore into a distinct Compose project so the original named volumes remain
untouched until the restored controller passes validation. Run every restore
command with the same project name.

1. Download and extract the same release bundle. Start a new shell in that
   bundle, re-declare the private backup location, then restore its `.env`,
   host-side `config.toml`, and any provider/access environment files:

   ```bash
   cd /path/to/inky-bird-docker
   BACKUP=/path/to/private-backup/inky-bird-docker
   HEALTH_URL=http://127.0.0.1:8793/health
   cp "$BACKUP/.env" "$BACKUP/config.toml" .
   chmod 600 .env config.toml
   for private_env in controller.env access.env; do
     if [ -f "$BACKUP/$private_env" ]; then
       cp "$BACKUP/$private_env" .
       chmod 600 "$private_env"
     fi
   done
   ```

   Set `HEALTH_URL` to the controller's published host port from
   `INKY_BIRD_PORT`; the default is shown.
2. Choose a restore project name that does not appear in `docker compose ls` or
   in the matching volume-label query. If the original deployment exists on
   this host, also copy its exact project name from `docker compose ls`; do not
   infer it from the directory or `.env`. Leave `ORIGINAL_PROJECT` empty on a
   migration host.

   ```bash
   docker compose ls --all
   ORIGINAL_PROJECT=
   RESTORE_PROJECT=inky-bird-frame-restore
   ```

   Check that the restore name is unused, then create the new project volumes
   without starting services. If it refuses because the name is in use, it
   created nothing: choose a different name and run it again.

   ```bash
   (
     [ -z "$(docker compose -p "$RESTORE_PROJECT" ps --all --quiet)" ] ||
       { echo "Restore project already has containers: $RESTORE_PROJECT" >&2; exit 1; }
     label="label=com.docker.compose.project=$RESTORE_PROJECT"
     [ -z "$(docker volume ls --quiet --filter "$label")" ] ||
       { echo "Restore project already has volumes: $RESTORE_PROJECT" >&2; exit 1; }
     for volume in controller-data codex-auth github-auth; do
       if docker volume inspect "${RESTORE_PROJECT}_${volume}" >/dev/null 2>&1; then
         echo "Restore volume already exists: ${RESTORE_PROJECT}_${volume}" >&2; exit 1
       fi
     done
     docker compose -p "$RESTORE_PROJECT" create
   )
   ```

3. Restore the controller archive through the project image:

   ```bash
   docker compose -p "$RESTORE_PROJECT" run \
     --rm --no-deps -T --entrypoint tar controller \
     -C /data -xzf - < "$BACKUP/controller-data.tar.gz"
   ```

4. If credential volumes were deliberately archived, restore them through the
   scheduler service. Otherwise, authenticate Codex and optional GitHub
   publication again.

   ```bash
   docker compose -p "$RESTORE_PROJECT" run \
     --rm --no-deps -T --entrypoint tar scheduler \
     -C /home/inky/.codex -xzf - < "$BACKUP/codex-auth.tar.gz"
   docker compose -p "$RESTORE_PROJECT" run \
     --rm --no-deps -T --entrypoint tar scheduler \
     -C /home/inky/.config -xzf - < "$BACKUP/github-auth.tar.gz"
   ```

5. Before starting services, check the restored files without contacting
   providers:

   ```bash
   docker compose -p "$RESTORE_PROJECT" run --rm --no-deps scheduler \
     config validate --config /data/config.toml
   docker compose -p "$RESTORE_PROJECT" run --rm --no-deps scheduler \
     catalog validate --catalog /data/catalog
   docker compose -p "$RESTORE_PROJECT" run --rm --no-deps scheduler \
     status --config /data/config.toml
   ```

6. On a same-host restore, stop the original project and confirm it is down.
   On a migration host `ORIGINAL_PROJECT` is empty and this does nothing:

   ```bash
   if [ -n "$ORIGINAL_PROJECT" ]; then
     docker compose -p "$ORIGINAL_PROJECT" stop scheduler controller bootstrap
     docker compose -p "$ORIGINAL_PROJECT" ps --all
   fi
   ```

7. Start only the restored controller, which runs the one-shot bootstrap
   first. Do not start the scheduler yet:

   ```bash
   docker compose -p "$RESTORE_PROJECT" up --detach controller
   docker compose -p "$RESTORE_PROJECT" run --rm --no-deps scheduler \
     catalog validate --catalog /data/catalog
   docker compose -p "$RESTORE_PROJECT" ps
   curl --fail --silent "$HEALTH_URL"
   ```

Bird Buddy permits one current rotating refresh token. `birdbuddy status` reads
only the restored local state and does not rotate that token. The authenticated
`discover` in the next step does rotate it, so the original project's saved
session becomes stale even though its volume is untouched. Keep the original
controller stopped. If you return to it after validating Bird Buddy on the
restored copy, run an explicit `birdbuddy login` there; do not query Bird Buddy
from both controllers.

8. Complete the deliberate provider check below through a one-off container and
   inspect the command's JSON output. It does not replace the saved observation
   snapshot. After the restored catalog, state, provider result, and controller
   health are correct, enable scheduled work:

   ```bash
   docker compose -p "$RESTORE_PROJECT" run --rm --no-deps scheduler \
     discover --config /data/config.toml
   docker compose -p "$RESTORE_PROJECT" up --detach scheduler
   docker compose -p "$RESTORE_PROJECT" ps
   ```

9. If the restored project becomes the live deployment, add
   `COMPOSE_PROJECT_NAME=<the chosen restore project name>` to the private
   `.env` so future unprefixed Compose commands target these restored volumes.
   Keep the original project and volumes until the new deployment has passed
   the full validation and an operator has deliberately retired the old copy.

Do not restore one application-state directory into a different volume layout
or combine state from separate controllers.

## Validate a restore

Use the same application release that created the backup for the first
validation. The native and Docker procedures above run configuration, catalog,
and status checks before starting scheduled writers. `status` is read-only; it
does not rebuild the catalog or change controller state.

When Bird Buddy is enabled, also run `birdbuddy status --config
/path/to/config.toml` to inspect its local attestation, selected feeder, and
history. This does not contact Bird Buddy or prove the token remains valid.
When eBird Archive is enabled, run `ebird archive status --config
/path/to/config.toml` and compare its aggregate counts and date range with the
pre-backup record. Use `/data/config.toml` and the same Compose prefix for those
commands in Docker.

After the read-only baseline and HTTP health pass, run `discover` once as a
deliberate live provider check and inspect that command's JSON result. Discovery
does not replace the saved observation snapshot. For Bird Buddy it does detect
a revoked session and rotate the saved refresh token. `refresh`, including the
immediate refresh triggered by native setup, is the explicit persisted-state
transition. Enable native setup or the Docker scheduler only after the live
provider result is correct.

Confirm that:

- the catalog validates with the expected species count;
- collection, approved, queued, deferred, and failed counts are plausible;
- configured providers complete or return an actionable, redacted error;
- the display can fetch and show an approved plate; and
- notification and publication credentials are reauthenticated or deliberately
  restored before those optional jobs are enabled.

Only after this baseline passes should you follow the normal release upgrade
procedure.

## Private-data lifecycle and removal

Disabling a provider stops future collection but does not silently delete its
history. That makes the change reversible and prevents a configuration typo
from erasing data.

- Remove a provider from `discovery.sources` to stop querying or reading it.
- `birdbuddy logout --yes` removes local Bird Buddy authentication and
  authorization-attestation state. It deliberately preserves accumulated
  detection history.
- `collection remove TAXON_ID --dry-run` and the same command without
  `--dry-run` remove one species from persistent local membership; they do not
  delete its reusable approved plate.
- eBird Archive, BirdNET Analyzer, and Bird Buddy history remain in their named
  mode-`0600` state files, with their `.previous` copies and summaries, until
  the operator deliberately removes that private state.

There is no safe selective command for completely purging one provider. Removing
only its named history file is **provider-owned history removal**, not complete
erasure: derived state such as `discovery.json`, `active-catalog.json`,
`generation-queue.json`, `collection.json`, `generation-retries.json`,
`profiles/`, `runs/`, `pending/`, `failed/`, `rejected/`, and `workspace_dir`
may still reveal species, counts, timestamps, research, or generated artifacts.
Once observations have been merged, shared derived state cannot be attributed
safely to one provider. Do not hand-edit those derived JSON files.

If the provider being removed is the only source, set `sources = []` rather
than deleting the setting: an empty list is valid and a refresh with no sources
makes no requests to observation services, while a missing `sources` setting
selects the default iNaturalist source.

For provider-owned history removal, first disable the provider, quiesce every
writer, and make a separately protected recovery backup if policy permits. The
history files are `ebird-archive-observations.json`,
`birdnet-analyzer-detections.json`, and `birdbuddy-detections.json`. Remove the
provider's `.previous` copy and `-summary.json` file with it; both hold the
same species history. Use
`birdbuddy logout --yes` for Bird Buddy authentication rather than editing or
selectively deleting fields from `birdbuddy-auth.json`. Remove the corresponding
`*-taxonomy-crosswalk.json` file too when cached species-resolution history is in
scope. Remove only the intended files with normal filesystem administration,
then run one successful foreground refresh while scheduled writers remain
stopped. This rebuilds `discovery.json` and `active-catalog.json` through the
controller's normal locks; it does not erase the other retained state listed
above.

```bash
# Native managed runtime; set IBF and CONFIG as in "Find your installation's
# names and paths" above
"$IBF" refresh --config "$CONFIG"

# Docker Compose, from the release bundle
docker compose run --rm --no-deps scheduler refresh --config /data/config.toml
```

Inspect the refresh result and verify the expected missing-history or logged-out
state before restarting scheduled work or disposing of the recovery copy.

If policy requires clearing all controller observation and generation state,
keep writers stopped and replace both the private `state_dir` and `workspace_dir`
with fresh empty directories. This removes collection membership, queues,
retries, provider imports, Bird Buddy authentication, notification history,
research, and retained run or failure evidence. It does **not** remove private
`config.toml` values, Codex or GitHub authentication stores, service logs,
backups, or snapshots. Remove unwanted providers and credentials from the
private configuration before refresh; any enabled live source can repopulate
the fresh state. Only after the replacement configuration validates, reauthorize
or reimport the sources you intend to keep, perform a controlled refresh, and
verify the new state before discarding the protected recovery copy. Do not copy
selected derived files back into the fresh directories.

Deleting live state does not remove copies from backups, snapshots, or remote
storage. Apply the same retention decision to every copy. Public catalog plates
are location-neutral and contain no account or observation history, so private
history removal does not require deleting reusable catalog art.
