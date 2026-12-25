---
name: verify-inky-bird-formal
description: >-
  Verify inky-bird formal TLA+ models and source-code sync whenever changing
  notifications, retry requests, recovery, controller generation/approval,
  catalog promotion/withdrawal, or display-node update files, or when editing
  specs under formal/tla/. Runs strict drift checks and TLC with zero dead
  actions.
---

# Verify Inky Bird Formal Models

Use this skill before finishing any change that touches a file covered by the
executable TLA+ specifications under `formal/tla/`, or any edit to the specs
themselves.

## Why TLA+ and TLC

These three models verify concurrency, locking, crash-recovery, signal-deferral,
and outbox-merge invariants across process and thread boundaries where unit
tests rarely exercise every interleaving. Bounded model checking with TLC
exhaustively explores every reachable state inside explicit finite bounds in
under a second, both locally via `formal/tla/run_tlc.py` and in
`.github/workflows/ci.yml` against SHA-256-pinned `tla2tools.jar` `v1.7.4`
(`936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`).

## Sync Policy

Per `formal/tla/README.md`, specs declare explicit `\* @covers: <path>` headers
and inline `\* <repo-relative-path>:<line>` action anchors, and omit
`\* @sync-commit:` on squash-merged `main` so `formal/tla/check_spec_drift.py`
tracks each spec's git last-modified commit automatically (and checks PR diffs
with `--pr-base` on pull requests).

## Coverage Map

### Notification Outbox and Health Lifecycle

Guarded promise: concurrent degradation and recovery callers never lose a
recovery alert, bypass alert cooldowns, reuse a recovered incident ID, silently
mark an alert delivered with no subscribed destination, or drop concurrently
requeued dead letters during dispatch merge.
Harm if broken: silent alert drops, alert storms, or permanent recovery
suppression during controller and display outages.

| Spec | Covered Files | Invariants | Explicit Bounds |
| :--- | :--- | :--- | :--- |
| `NotificationOutboxLifecycle.tla` / `.cfg` | `src/inky_bird_frame/notifications.py` | `TypeOK`, `NoLostRecovery`, `CooldownRespected`, `NoStaleIncidentReuse`, `RecoveryMatchesDegradation`, `NoSilentDeliveryWithoutDestination`, `DispatchLockConsistent`, `MergePreservesRequeued`, `AtMostOneUnsavedSend`, `EverySendIsCounted`, `AttemptsStayWithinLimit` | `Destinations = {"d1", "d2"}`, `MaxIncidents = 2`, `MaxAttempts = 2`, `MaxClock = 3` |

### Browser Retry Intents and Operator Recovery

Guarded promise: browser retry requests never replace approved artwork, hold
generation whenever preparation is queued, running, or interrupted, and
serialize explicit CLI `--replace-approved` recovery with `prepare_retry_requests`
under `exclusive_cycle_lock`.
Harm if broken: silent overwrite of approved artwork, lost crash holds, or
concurrent mutation of an in-flight retry preparation.

| Spec | Covered Files | Invariants | Explicit Bounds |
| :--- | :--- | :--- | :--- |
| `RetryRequestLifecycle.tla` / `.cfg` | `src/inky_bird_frame/retry_requests.py`, `src/inky_bird_frame/recovery.py`, `src/inky_bird_frame/controller.py` | `TypeOK`, `SingleCycleHolder`, `ApprovedNeverReplacedByBrowser`, `ActivePreparingProtected`, `InterruptedPreparationHeld`, `HoldBlocksGeneration` | `MaxCrashes = 1`, single taxon lifecycle across browser, cycle, and CLI actors |

### Catalog Promotion and Display-Node Signal Deferral

Guarded promise: catalog promotion never exposes partial entries, never
overwrites an approved plate without explicit withdrawal, recovers cleanly from
crashes after rename, and display updates defer `SIGTERM`/`SIGINT` until both
the panel draw and atomic `state.json` write complete.
Harm if broken: torn or corrupted approved catalog entries, accidental plate
replacement, or panel pixels diverging from persisted display rotation state.

| Spec | Covered Files | Invariants | Explicit Bounds |
| :--- | :--- | :--- | :--- |
| `CatalogApprovalLifecycle.tla` / `.cfg` | `src/inky_bird_frame/catalog.py`, `src/inky_bird_frame/display_node.py` | `TypeOK`, `ApprovedAlwaysValid`, `NoImplicitOverwriteOfApproved`, `NoPlateLostDuringApproval`, `DisplayPanelMatchesStateAtRest`, `StateNeverAheadOfPanel`, `DeferralScopedToCriticalSection` | `MaxCrashes = 1`, two plate generations (`P1`, `P2`) |

## Assumptions and Exclusions

- **Unmaskable `SIGKILL` windows:** `CatalogApprovalLifecycle.tla` excludes
  `SIGKILL` between `show_on_inky` and `_write_state` (only deferrable
  `SIGTERM`/`SIGINT` can be held by `_defer_termination`).
- **Two-file crash boundary in notifications:** `NotificationOutboxLifecycle.tla`
  models atomic single-file writes (`write_json_atomic`) and handled enqueue
  failures, excluding a hard power loss strictly between writing
  `notifications.json` and updating `notification-health.json`.
- **External network delivery:** Apprise destination delivery is modeled as
  per-destination atomic confirmation or failure; provider-side at-least-once
  deduplication sits outside local controller state.
- **Unmodeled paths:** Image rendering, Codex generation attempts, HTTP
  authentication, and catalog GitHub PR publication are covered by unit and
  property-based tests rather than these three TLA+ models.

## Verification Workflow

Run all commands from the repository root.

### 1. Check Spec Drift and Source Anchors

Full-history strict check:

```bash
python3 formal/tla/check_spec_drift.py --repo . --strict --format text
```

PR-scoped strict check on a feature branch:

```bash
python3 formal/tla/check_spec_drift.py --repo . --strict --pr-base origin/main --format text
```

### 2. Run TLC Model Checking With Coverage and Dead-Action Enforcement

```bash
python3 formal/tla/run_tlc.py --workers 1 --coverage 1 --fail-on-dead-actions
```

Run one spec while iterating:

```bash
python3 formal/tla/run_tlc.py --spec NotificationOutboxLifecycle --workers 1 --coverage 1 --fail-on-dead-actions
```

With explicit JAR SHA-256 verification (matches CI `v1.7.4` JAR):

```bash
python3 formal/tla/run_tlc.py \
  --jar /path/to/tla2tools.jar \
  --expected-sha256 936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88 \
  --workers 1 --coverage 1 --fail-on-dead-actions
```

### 3. Read the Verdict: Real Code Bug vs. Modeling Error

- **Drift check (`check_spec_drift.py`):**
  - Exit `0`: all specs are `in_sync` with valid `@covers` headers and
    `path:line` anchors.
  - Exit `2`: at least one spec is `stale`, has `broken_anchors`, or is
    `unanchored` / `ambiguous_anchors` under `--strict`. Re-run with
    `--format json` for exact anchor lines and stale commits.
  - Exit `1`: CLI usage or git runtime error (confirm full history is present).
- **Model check (`run_tlc.py`):**
  - Exit `0`: every spec completed without errors, satisfied all invariants,
    had no deadlocks, and fired every action at least once (`dead=0`).
  - Exit `1`: invariant violation, deadlock, dead action (`0` hits), timeout,
    or missing completion banner/coverage output.
  - Exit `2`: missing `java`/`tla2tools.jar`, unpaired `.tla`/`.cfg`, or SHA-256
    mismatch.
- **Separating a real bug from modeling drift:**
  1. Map each step in TLC's counterexample trace back to its `\* <path>:<line>`
     anchor in the `.tla` file and inspect the real Python implementation.
  2. If the real code allows that sequence of steps, that is a real product
     bug. Fix the code and add a regression test; never weaken an invariant to
     make TLC pass.
  3. If the real code already prevents a step the model took (for example,
     after adding a lock or guard), update the `.tla` action and its line
     anchors to match the code, then re-run TLC and `check_spec_drift.py`.
  4. If an action reports `0` hits (dead action), inspect its guard; fix the
     unsatisfiable guard or remove the obsolete action only after verifying the
     code path no longer exists.

### 4. Inspect Counterexamples and Reachable Graphs Visually

To compile a spec's reachable state graph into a Mermaid diagram or summarize
shortest counterexample paths and dead actions in plain English, invoke the
`statechart` skill by name.

### 5. Keep Specs Synced After Future Changes

Update a `.tla` spec only after confirming every modeled action, guard,
atomicity boundary, and `path:line` anchor matches the changed code and both
`check_spec_drift.py --repo . --strict` and `run_tlc.py --workers 1 --coverage 1
--fail-on-dead-actions` pass. For periodic post-merge reconciliation across
`formal/tla/`, use the `maintain-formal-verification-skill` skill.
