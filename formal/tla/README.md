# Formal TLA+ Specifications

This directory holds executable TLA+ specifications for high-consequence
concurrency, crash-recovery, locking, and state-transition invariants in
`inky-bird`. Every specification models verified production code and is
model-checked by TLC in CI.

## Conventions

- Every `<Spec>.tla` file has a matching `<Spec>.cfg` file with the same stem.
- Each `<Spec>.tla` declares `---- MODULE <Spec> ----`, ends with `====`, and
  extends only standard TLA+ modules (`Naturals`, `FiniteSets`) so specs run
  identically under CI's pinned `v1.7.4` `tla2tools.jar` and newer local TLC
  builds.
- Each `<Spec>.cfg` defines `INIT`, `NEXT`, and safety `INVARIANTS`.
- Valid terminal states include an explicit `Terminated` stuttering step so TLC
  deadlock checking stays enabled by default.
- Action comments annotate real source lines with `\* <repo-relative-path>:line`
  anchors, and headers declare `\* @covers: <repo-relative-path>` for every
  covered module. Omit `\* @sync-commit:` on squash-merged specs so
  `check_spec_drift.py` tracks each spec's git history automatically.

## Running Locally

Both `check_spec_drift.py` and `run_tlc.py` use the Python standard library
only. `run_tlc.py` executes TLC inside an isolated temporary directory so no
`states/` or `*_TTrace_*.tla` files touch the working tree.

```bash
# Check all specs for broken anchors and git commit drift (strict mode)
python3 formal/tla/check_spec_drift.py --repo . --strict --format text

# Check PR-scoped drift against origin/main on a feature branch
python3 formal/tla/check_spec_drift.py --repo . --strict --pr-base origin/main --format text

# Run all specs with action coverage and fail closed on dead actions
python3 formal/tla/run_tlc.py --workers 1 --coverage 1 --fail-on-dead-actions

# Run a single spec with JSON output
python3 formal/tla/run_tlc.py --spec NotificationOutboxLifecycle --workers 1 --coverage 1 --fail-on-dead-actions --json
```

## CI Verification

`.github/workflows/ci.yml` runs the `tla` job with full git history
(`fetch-depth: 0`) whenever `formal/tla/`, `.github/workflows/ci.yml`, or any
covered module changes. The job runs `check_spec_drift.py --repo . --strict`
(with `--pr-base` on pull requests) and `run_tlc.py --workers 1 --coverage 1
--fail-on-dead-actions` against SHA-256-pinned upstream `tlaplus/tlaplus`
`v1.7.4` `tla2tools.jar`
(`936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`).

## Specification Inventory

| Spec | Config | Covered Files | Key Invariants |
| :--- | :--- | :--- | :--- |
| `NotificationOutboxLifecycle.tla` | `NotificationOutboxLifecycle.cfg` | `src/inky_bird_frame/notifications.py` | `TypeOK`, `NoLostRecovery`, `CooldownRespected`, `NoStaleIncidentReuse`, `RecoveryMatchesDegradation`, `NoSilentDeliveryWithoutDestination`, `DispatchLockConsistent`, `MergePreservesRequeued`, `AtMostOneUnsavedSend`, `EverySendIsCounted`, `AttemptsStayWithinLimit` |
| `RetryRequestLifecycle.tla` | `RetryRequestLifecycle.cfg` | `src/inky_bird_frame/retry_requests.py`, `src/inky_bird_frame/recovery.py`, `src/inky_bird_frame/controller.py` | `TypeOK`, `SingleCycleHolder`, `ApprovedNeverReplacedByBrowser`, `ActivePreparingProtected`, `InterruptedPreparationHeld`, `HoldBlocksGeneration` |
| `CatalogApprovalLifecycle.tla` | `CatalogApprovalLifecycle.cfg` | `src/inky_bird_frame/catalog.py`, `src/inky_bird_frame/display_node.py` | `TypeOK`, `ApprovedAlwaysValid`, `NoImplicitOverwriteOfApproved`, `NoPlateLostDuringApproval`, `DisplayPanelMatchesStateAtRest`, `StateNeverAheadOfPanel`, `DeferralScopedToCriticalSection` |

The catalog model also checks `PendingSignalReplayed`, a transition property. A pending
SIGTERM or SIGINT must stop the display on a successful or exceptional exit from
the critical section. Only a hard crash skips cleanup.
