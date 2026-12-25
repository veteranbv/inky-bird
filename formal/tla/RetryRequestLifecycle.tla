---- MODULE RetryRequestLifecycle ----
\* @covers: src/inky_bird_frame/retry_requests.py
\* @covers: src/inky_bird_frame/recovery.py
\* @covers: src/inky_bird_frame/controller.py
\* Models cross-boundary browser retry intents (retry-requests.json), controller
\* cycle preparation and holds (prepare_retry_requests, _retry_preparation_holds),
\* crash-interrupted preparation reconciliation, and explicit CLI operator recovery
\* including --replace-approved serialized under exclusive_cycle_lock.
\* Bird discovery (discover_species in controller.py) is outside this model: it
\* changes none of the state below.
EXTENDS Naturals

CONSTANTS MaxCrashes

VARIABLES
    cycleLock,          \* {"free", "cycle", "cli"}
    \* Local taxon catalog/state
    catalogState,       \* {"failed", "eligible", "approved"}
    \* Latest retry-requests.json record for the taxon ("none" when absent)
    reqStatus,          \* {"none", "queued", "preparing", "eligible", "approved", "blocked"}
    reqOutcome,         \* {"none", "prepared", "already_approved", "interrupted", "retained_state"}
    reqRunNow,          \* BOOLEAN
    \* Generation cycle state
    cyclePc,            \* {"idle", "reconciled", "preparing", "generating"}
    prepSawApproved,    \* BOOLEAN (whether taxon was approved when preparation started)
    lastGenReqStatus,   \* {"none", "queued", "preparing", "eligible", "approved", "blocked"}
    \* CLI operator --replace-approved state
    cliPc,              \* {"idle", "completing"}
    \* Crash tracking
    interruptedPendingReconcile, \* BOOLEAN (crash left preparing behind)
    crashesLeft         \* 0..MaxCrashes

vars == <<cycleLock, catalogState, reqStatus, reqOutcome, reqRunNow,
          cyclePc, prepSawApproved, lastGenReqStatus, cliPc,
          interruptedPendingReconcile, crashesLeft>>

ReqStatuses == {"none", "queued", "preparing", "eligible", "approved", "blocked"}

TypeOK ==
    /\ cycleLock \in {"free", "cycle", "cli"}
    /\ catalogState \in {"failed", "eligible", "approved"}
    /\ reqStatus \in ReqStatuses
    /\ reqOutcome \in {"none", "prepared", "already_approved", "interrupted", "retained_state"}
    /\ reqRunNow \in BOOLEAN
    /\ cyclePc \in {"idle", "reconciled", "preparing", "generating"}
    /\ prepSawApproved \in BOOLEAN
    /\ lastGenReqStatus \in ReqStatuses
    /\ cliPc \in {"idle", "completing"}
    /\ interruptedPendingReconcile \in BOOLEAN
    /\ crashesLeft \in 0..MaxCrashes

Init ==
    /\ cycleLock = "free"
    /\ catalogState = "failed"
    /\ reqStatus = "none"
    /\ reqOutcome = "none"
    /\ reqRunNow = FALSE
    /\ cyclePc = "idle"
    /\ prepSawApproved = FALSE
    /\ lastGenReqStatus = "none"
    /\ cliPc = "idle"
    /\ interruptedPendingReconcile = FALSE
    /\ crashesLeft = MaxCrashes

\* ---------------------------------------------------------------------------
\* Browser Owner: queue_retries (src/inky_bird_frame/retry_requests.py:96-140)
\* Runs under retry-requests.lock without taking exclusive_cycle_lock.
\* Deduplicates active {"queued", "preparing"} rows; explicitly renews others.
\* ---------------------------------------------------------------------------

OwnerQueueNew == \* src/inky_bird_frame/retry_requests.py:107-139
    /\ reqStatus \in {"none", "eligible", "approved", "blocked"}
    /\ reqStatus' = "queued"
    /\ reqOutcome' = "none"
    /\ reqRunNow' = FALSE
    /\ UNCHANGED <<cycleLock, catalogState, cyclePc, prepSawApproved,
                   lastGenReqStatus, cliPc, interruptedPendingReconcile, crashesLeft>>

OwnerDeduplicateRunNow == \* src/inky_bird_frame/retry_requests.py:128-138
    /\ reqStatus \in {"queued", "preparing"}
    /\ reqRunNow = FALSE
    /\ reqRunNow' = TRUE
    /\ UNCHANGED <<cycleLock, catalogState, reqStatus, reqOutcome,
                   cyclePc, prepSawApproved, lastGenReqStatus, cliPc,
                   interruptedPendingReconcile, crashesLeft>>

\* ---------------------------------------------------------------------------
\* Generation Cycle (src/inky_bird_frame/controller.py:3648-3703,
\* src/inky_bird_frame/retry_requests.py:180-252)
\* Serialized under exclusive_cycle_lock.
\* ---------------------------------------------------------------------------

CycleStartReconcile == \* src/inky_bird_frame/retry_requests.py:186-198
    /\ cyclePc = "idle"
    /\ cycleLock = "free"
    /\ cycleLock' = "cycle"
    /\ IF reqStatus = "preparing"
       THEN /\ reqStatus' = "blocked"
            /\ reqOutcome' = "interrupted"
            /\ interruptedPendingReconcile' = FALSE
       ELSE UNCHANGED <<reqStatus, reqOutcome, interruptedPendingReconcile>>
    /\ cyclePc' = "reconciled"
    /\ prepSawApproved' = FALSE
    /\ UNCHANGED <<catalogState, reqRunNow, lastGenReqStatus, cliPc, crashesLeft>>

CycleBeginPrepare == \* src/inky_bird_frame/retry_requests.py:207-225
    /\ cyclePc = "reconciled"
    /\ cycleLock = "cycle"
    /\ reqStatus = "queued"
    /\ reqStatus' = "preparing"
    /\ reqOutcome' = "none"
    /\ prepSawApproved' = (catalogState = "approved")
    /\ cyclePc' = "preparing"
    /\ UNCHANGED <<cycleLock, catalogState, reqRunNow, lastGenReqStatus, cliPc,
                   interruptedPendingReconcile, crashesLeft>>

CyclePrepareAlreadyApproved == \* src/inky_bird_frame/retry_requests.py:226-228
    /\ cyclePc = "preparing"
    /\ cycleLock = "cycle"
    /\ catalogState = "approved"
    /\ reqStatus' = "approved"
    /\ reqOutcome' = "already_approved"
    /\ cyclePc' = "generating"
    /\ UNCHANGED <<cycleLock, catalogState, reqRunNow, prepSawApproved, lastGenReqStatus,
                   cliPc, interruptedPendingReconcile, crashesLeft>>

CyclePrepareSucceed == \* src/inky_bird_frame/retry_requests.py:233-252
    /\ cyclePc = "preparing"
    /\ cycleLock = "cycle"
    /\ catalogState # "approved"
    /\ catalogState' = "eligible"
    /\ reqStatus' = "eligible"
    /\ reqOutcome' = "prepared"
    /\ cyclePc' = "generating"
    /\ UNCHANGED <<cycleLock, reqRunNow, prepSawApproved, lastGenReqStatus, cliPc,
                   interruptedPendingReconcile, crashesLeft>>

CyclePrepareBlocked == \* src/inky_bird_frame/retry_requests.py:245-246
    /\ cyclePc = "preparing"
    /\ cycleLock = "cycle"
    /\ catalogState = "failed"
    /\ reqStatus' = "blocked"
    /\ reqOutcome' = "retained_state"
    /\ cyclePc' = "generating"
    /\ UNCHANGED <<cycleLock, catalogState, reqRunNow, prepSawApproved, lastGenReqStatus,
                   cliPc, interruptedPendingReconcile, crashesLeft>>

\* Crash mid-preparation before saving final request outcome.
\* Kernel drops exclusive_cycle_lock; reqStatus remains "preparing" on disk.
CycleCrashDuringPrepare == \* src/inky_bird_frame/retry_requests.py:225-252
    /\ cyclePc = "preparing"
    /\ cycleLock = "cycle"
    /\ crashesLeft > 0
    /\ crashesLeft' = crashesLeft - 1
    /\ cycleLock' = "free"
    /\ cyclePc' = "idle"
    /\ prepSawApproved' = FALSE
    /\ interruptedPendingReconcile' = TRUE
    /\ UNCHANGED <<catalogState, reqStatus, reqOutcome, reqRunNow,
                   lastGenReqStatus, cliPc>>

CycleSkipPrepare == \* src/inky_bird_frame/retry_requests.py:199-200
    /\ cyclePc = "reconciled"
    /\ cycleLock = "cycle"
    /\ reqStatus # "queued"
    /\ cyclePc' = "generating"
    /\ UNCHANGED <<cycleLock, catalogState, reqStatus, reqOutcome, reqRunNow,
                   prepSawApproved, lastGenReqStatus, cliPc,
                   interruptedPendingReconcile, crashesLeft>>

\* _retry_preparation_holds (src/inky_bird_frame/controller.py:3360-3377)
\* Blocks generation whenever latest status is queued, preparing, or blocked.
CycleGenerateAndFinish == \* src/inky_bird_frame/controller.py:3688-3843
    /\ cyclePc = "generating"
    /\ cycleLock = "cycle"
    /\ IF catalogState = "eligible" /\ reqStatus \notin {"queued", "preparing", "blocked"}
       THEN /\ catalogState' = "approved"
            /\ lastGenReqStatus' = reqStatus
       ELSE UNCHANGED <<catalogState, lastGenReqStatus>>
    /\ cycleLock' = "free"
    /\ cyclePc' = "idle"
    /\ prepSawApproved' = FALSE
    /\ UNCHANGED <<reqStatus, reqOutcome, reqRunNow, cliPc,
                   interruptedPendingReconcile, crashesLeft>>

\* ---------------------------------------------------------------------------
\* Explicit CLI Operator Recovery (--replace-approved)
\* (src/inky_bird_frame/recovery.py:653-672, src/inky_bird_frame/controller.py:1986-2173)
\* Holds exclusive_cycle_lock across BOTH approved withdrawal AND
\* complete_operator_retry, preventing races against prepare_retry_requests.
\* ---------------------------------------------------------------------------

CliReplaceStart == \* src/inky_bird_frame/controller.py:1997-2170
    /\ cliPc = "idle"
    /\ cycleLock = "free"
    /\ catalogState = "approved"
    /\ cycleLock' = "cli"
    /\ catalogState' = "eligible"
    /\ cliPc' = "completing"
    /\ UNCHANGED <<reqStatus, reqOutcome, reqRunNow, cyclePc, prepSawApproved,
                   lastGenReqStatus, interruptedPendingReconcile, crashesLeft>>

CliReplaceComplete == \* src/inky_bird_frame/controller.py:2171
    /\ cliPc = "completing"
    /\ cycleLock = "cli"
    /\ IF reqStatus \in {"queued", "preparing", "blocked"}
       THEN /\ reqStatus' = "eligible"
            /\ reqOutcome' = "prepared"
            /\ interruptedPendingReconcile' = FALSE
       ELSE UNCHANGED <<reqStatus, reqOutcome, interruptedPendingReconcile>>
    /\ cycleLock' = "free"
    /\ cliPc' = "idle"
    /\ UNCHANGED <<catalogState, reqRunNow, cyclePc, prepSawApproved,
                   lastGenReqStatus, crashesLeft>>

Terminated ==
    /\ catalogState = "approved"
    /\ cyclePc = "idle"
    /\ cliPc = "idle"
    /\ cycleLock = "free"
    /\ reqStatus \in {"none", "eligible", "approved"}
    /\ UNCHANGED vars

Next ==
    \/ OwnerQueueNew
    \/ OwnerDeduplicateRunNow
    \/ CycleStartReconcile
    \/ CycleBeginPrepare
    \/ CyclePrepareAlreadyApproved
    \/ CyclePrepareSucceed
    \/ CyclePrepareBlocked
    \/ CycleCrashDuringPrepare
    \/ CycleSkipPrepare
    \/ CycleGenerateAndFinish
    \/ CliReplaceStart
    \/ CliReplaceComplete
    \/ Terminated

\* ---------------------------------------------------------------------------
\* Safety Invariants
\* ---------------------------------------------------------------------------

\* Mutual exclusion on exclusive_cycle_lock between generation cycle and CLI recovery.
SingleCycleHolder ==
    ~((cyclePc # "idle") /\ (cliPc # "idle"))

\* Browser preparation never clears or replaces an approved catalog plate.
ApprovedNeverReplacedByBrowser ==
    (cyclePc = "generating" /\ prepSawApproved) => (catalogState = "approved")

\* A taxon with an active preparing request from a cycle is never overwritten
\* to eligible by a concurrent CLI completion while the cycle is preparing.
ActivePreparingProtected ==
    (cyclePc = "preparing") => (reqStatus = "preparing")

\* An interrupted preparation stays held (preparing until reconciled to blocked/interrupted
\* or explicitly superseded by CLI recovery).
InterruptedPreparationHeld ==
    interruptedPendingReconcile => (reqStatus = "preparing")

\* Generation never runs while a preparation hold is active.
HoldBlocksGeneration ==
    lastGenReqStatus \notin {"queued", "preparing", "blocked"}
====
