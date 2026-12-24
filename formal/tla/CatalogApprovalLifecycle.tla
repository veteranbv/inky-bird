---- MODULE CatalogApprovalLifecycle ----
\* @covers: src/inky_bird_frame/catalog.py
\* @covers: src/inky_bird_frame/display_node.py
\* Models atomic pending-to-approved catalog promotion with crash recovery,
\* immutability against conflicting candidates, rejection move-before-rewrite,
\* explicit withdrawal rollback, and pull-only display panel update with
\* SIGTERM deferral until state.json is atomically committed.
EXTENDS Naturals

CONSTANTS MaxCrashes

VARIABLES
    \* Persisted catalog/pending/rejected state for one taxon (plate versions P1, P2)
    pendingPlate,       \* {"none", "P1", "P2"}
    pendingManifest,    \* BOOLEAN (manifest.json present in pending/<taxon>)
    stagingPlate,       \* {"none", "P1", "P2"}
    approvedPlate,      \* {"none", "P1", "P2"}
    approvedValid,      \* BOOLEAN (checksums & manifest complete)
    indexPlate,         \* {"none", "P1", "P2"}
    rejectedCount,      \* 0..2
    withdrewP1,         \* BOOLEAN (explicit withdrawal occurred before P2 approval)
    \* Approval / withdrawal worker PC
    catPc,              \* {"idle", "staged", "renamed", "unlinked", "withdrawing"}
    catCandidate,       \* {"none", "P1", "P2"}
    \* Display node state (pull-only, separate host/process)
    displayPc,          \* {"idle", "fetched", "deferred_draw", "deferred_write", "stopped"}
    panelPlate,         \* {"none", "P1", "P2"}
    statePlate,         \* {"none", "P1", "P2"}
    fetchedPlate,       \* {"none", "P1", "P2"}
    sigtermDeferred,    \* BOOLEAN
    sigtermPending,     \* BOOLEAN
    crashesLeft         \* 0..MaxCrashes

vars == <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
          indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
          displayPc, panelPlate, statePlate, fetchedPlate,
          sigtermDeferred, sigtermPending, crashesLeft>>

Plates == {"none", "P1", "P2"}

TypeOK ==
    /\ pendingPlate \in Plates
    /\ pendingManifest \in BOOLEAN
    /\ stagingPlate \in Plates
    /\ approvedPlate \in Plates
    /\ approvedValid \in BOOLEAN
    /\ indexPlate \in Plates
    /\ rejectedCount \in 0..2
    /\ withdrewP1 \in BOOLEAN
    /\ catPc \in {"idle", "staged", "renamed", "unlinked", "withdrawing"}
    /\ catCandidate \in Plates
    /\ displayPc \in {"idle", "fetched", "deferred_draw", "deferred_write", "stopped"}
    /\ panelPlate \in Plates
    /\ statePlate \in Plates
    /\ fetchedPlate \in Plates
    /\ sigtermDeferred \in BOOLEAN
    /\ sigtermPending \in BOOLEAN
    /\ crashesLeft \in 0..MaxCrashes

Init ==
    /\ pendingPlate = "P1"
    /\ pendingManifest = TRUE
    /\ stagingPlate = "none"
    /\ approvedPlate = "none"
    /\ approvedValid = FALSE
    /\ indexPlate = "none"
    /\ rejectedCount = 0
    /\ withdrewP1 = FALSE
    /\ catPc = "idle"
    /\ catCandidate = "none"
    /\ displayPc = "idle"
    /\ panelPlate = "none"
    /\ statePlate = "none"
    /\ fetchedPlate = "none"
    /\ sigtermDeferred = FALSE
    /\ sigtermPending = FALSE
    /\ crashesLeft = MaxCrashes

\* ---------------------------------------------------------------------------
\* Catalog Approval Lifecycle (src/inky_bird_frame/catalog.py:825-944)
\* ---------------------------------------------------------------------------

\* Stage verified pending candidate into .staging (clears prior staging first).
ApproveStage == \* src/inky_bird_frame/catalog.py:893-926
    /\ catPc = "idle"
    /\ pendingPlate # "none"
    /\ pendingManifest = TRUE
    /\ (approvedPlate = "none" \/ ~approvedValid)
    /\ stagingPlate' = pendingPlate
    /\ approvedPlate' = "none"
    /\ approvedValid' = FALSE
    /\ catCandidate' = pendingPlate
    /\ catPc' = "staged"
    /\ UNCHANGED <<pendingPlate, pendingManifest, indexPlate, rejectedCount, withdrewP1,
                   displayPc, panelPlate, statePlate, fetchedPlate,
                   sigtermDeferred, sigtermPending, crashesLeft>>

\* Interruption after staging before atomic rename leaves catalog untouched.
\* A kill leaves the staged copy; a stop signal or a failed copy removes it.
ApproveCrashAfterStage == \* src/inky_bird_frame/catalog.py:923-935
    /\ catPc = "staged"
    /\ crashesLeft > 0
    /\ crashesLeft' = crashesLeft - 1
    /\ stagingPlate' \in {stagingPlate, "none"}
    /\ catPc' = "idle"
    /\ catCandidate' = "none"
    /\ UNCHANGED <<pendingPlate, pendingManifest, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, displayPc, panelPlate, statePlate,
                   fetchedPlate, sigtermDeferred, sigtermPending>>

\* Atomic rename from .staging into catalog/species/<taxon>.
ApproveRename == \* src/inky_bird_frame/catalog.py:928-935
    /\ catPc = "staged"
    /\ approvedPlate' = stagingPlate
    /\ approvedValid' = TRUE
    /\ stagingPlate' = "none"
    /\ catPc' = "renamed"
    /\ UNCHANGED <<pendingPlate, pendingManifest, indexPlate, rejectedCount, withdrewP1,
                   catCandidate, displayPc, panelPlate, statePlate, fetchedPlate,
                   sigtermDeferred, sigtermPending, crashesLeft>>

\* Crash after rename before _discard_pending: next approval recovers same candidate.
ApproveCrashAfterRename == \* src/inky_bird_frame/catalog.py:928-942
    /\ catPc = "renamed"
    /\ crashesLeft > 0
    /\ crashesLeft' = crashesLeft - 1
    /\ catPc' = "idle"
    /\ catCandidate' = "none"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, displayPc, panelPlate, statePlate,
                   fetchedPlate, sigtermDeferred, sigtermPending>>

\* Recovery path when destination already holds the same valid approved candidate.
ApproveRecoverSameCandidate == \* src/inky_bird_frame/catalog.py:895-904
    /\ catPc = "idle"
    /\ pendingPlate # "none"
    /\ pendingManifest = TRUE
    /\ approvedValid = TRUE
    /\ approvedPlate = pendingPlate
    /\ stagingPlate' = "none"
    /\ pendingManifest' = FALSE
    /\ pendingPlate' = "none"
    /\ indexPlate' = approvedPlate
    /\ UNCHANGED <<approvedPlate, approvedValid, rejectedCount, withdrewP1, catPc, catCandidate,
                   displayPc, panelPlate, statePlate, fetchedPlate,
                   sigtermDeferred, sigtermPending, crashesLeft>>

\* Conflicting pending candidate when another valid plate is approved: refused!
ApproveRefuseConflicting == \* src/inky_bird_frame/catalog.py:905-908
    /\ catPc = "idle"
    /\ pendingPlate # "none"
    /\ pendingManifest = TRUE
    /\ approvedValid = TRUE
    /\ approvedPlate # pendingPlate
    /\ UNCHANGED vars

\* _discard_pending unlinks manifest.json FIRST, then removes directory.
ApproveDiscardUnlinkManifest == \* src/inky_bird_frame/catalog.py:828
    /\ catPc = "renamed"
    /\ pendingManifest' = FALSE
    /\ catPc' = "unlinked"
    /\ UNCHANGED <<pendingPlate, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catCandidate,
                   displayPc, panelPlate, statePlate, fetchedPlate,
                   sigtermDeferred, sigtermPending, crashesLeft>>

ApproveDiscardFinishAndIndex == \* src/inky_bird_frame/catalog.py:829-830, 942-944
    /\ catPc = "unlinked"
    /\ pendingPlate' = "none"
    /\ indexPlate' = approvedPlate
    /\ catPc' = "idle"
    /\ catCandidate' = "none"
    /\ UNCHANGED <<pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   rejectedCount, withdrewP1, displayPc, panelPlate, statePlate,
                   fetchedPlate, sigtermDeferred, sigtermPending, crashesLeft>>

\* ---------------------------------------------------------------------------
\* Explicit Withdrawal (src/inky_bird_frame/catalog.py:956-992)
\* ---------------------------------------------------------------------------

WithdrawCopyToRejected == \* src/inky_bird_frame/catalog.py:977-989
    /\ catPc = "idle"
    /\ approvedValid = TRUE
    /\ approvedPlate = "P1"
    /\ pendingPlate = "none"
    /\ rejectedCount < 2
    /\ rejectedCount' = rejectedCount + 1
    /\ catCandidate' = approvedPlate
    /\ catPc' = "withdrawing"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, withdrewP1, displayPc, panelPlate, statePlate, fetchedPlate,
                   sigtermDeferred, sigtermPending, crashesLeft>>

WithdrawRemoveSuccess == \* src/inky_bird_frame/catalog.py:990-992
    /\ catPc = "withdrawing"
    /\ approvedPlate' = "none"
    /\ approvedValid' = FALSE
    /\ indexPlate' = "none"
    /\ pendingPlate' = "P2"
    /\ pendingManifest' = TRUE
    /\ withdrewP1' = TRUE
    /\ catCandidate' = "none"
    /\ catPc' = "idle"
    /\ UNCHANGED <<stagingPlate, rejectedCount, displayPc, panelPlate, statePlate,
                   fetchedPlate, sigtermDeferred, sigtermPending, crashesLeft>>

WithdrawRollbackOnRemovalFailure == \* src/inky_bird_frame/catalog.py:693-712
    /\ catPc = "withdrawing"
    /\ rejectedCount > 0
    /\ rejectedCount' = rejectedCount - 1
    /\ catCandidate' = "none"
    /\ catPc' = "idle"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, withdrewP1, displayPc, panelPlate, statePlate, fetchedPlate,
                   sigtermDeferred, sigtermPending, crashesLeft>>

\* Introduce a conflicting pending candidate P2 while P1 is approved to test refusal.
StageConflictingCandidate == \* External pending candidate for already-approved taxon
    /\ catPc = "idle"
    /\ approvedValid = TRUE
    /\ approvedPlate = "P1"
    /\ pendingPlate = "none"
    /\ pendingPlate' = "P2"
    /\ pendingManifest' = TRUE
    /\ UNCHANGED <<stagingPlate, approvedPlate, approvedValid, indexPlate, rejectedCount,
                   withdrewP1, catPc, catCandidate, displayPc, panelPlate, statePlate,
                   fetchedPlate, sigtermDeferred, sigtermPending, crashesLeft>>

\* Reject conflicting pending candidate (src/inky_bird_frame/catalog.py:995-1013)
RejectPending == \* src/inky_bird_frame/catalog.py:1006-1012
    /\ catPc = "idle"
    /\ pendingPlate = "P2"
    /\ approvedPlate = "P1"
    /\ rejectedCount < 2
    /\ pendingPlate' = "none"
    /\ pendingManifest' = FALSE
    /\ rejectedCount' = rejectedCount + 1
    /\ UNCHANGED <<stagingPlate, approvedPlate, approvedValid, indexPlate, withdrewP1,
                   catPc, catCandidate, displayPc, panelPlate, statePlate, fetchedPlate,
                   sigtermDeferred, sigtermPending, crashesLeft>>

\* ---------------------------------------------------------------------------
\* Pull-Only Display Node Cycle & SIGTERM Deferral
\* (src/inky_bird_frame/display_node.py:58-77, 405-572)
\* ---------------------------------------------------------------------------

DisplayFetchVerified == \* src/inky_bird_frame/display_node.py:418-423, 532-544
    /\ displayPc = "idle"
    /\ indexPlate # "none"
    /\ indexPlate # statePlate
    /\ fetchedPlate' = indexPlate
    /\ displayPc' = "fetched"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   panelPlate, statePlate, sigtermDeferred, sigtermPending, crashesLeft>>

DisplayEnterDeferral == \* src/inky_bird_frame/display_node.py:545
    /\ displayPc = "fetched"
    /\ sigtermDeferred' = TRUE
    /\ displayPc' = "deferred_draw"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   panelPlate, statePlate, fetchedPlate, sigtermPending, crashesLeft>>

DisplayDrawPanel == \* src/inky_bird_frame/display_node.py:546
    /\ displayPc = "deferred_draw"
    /\ panelPlate' = fetchedPlate
    /\ displayPc' = "deferred_write"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   statePlate, fetchedPlate, sigtermDeferred, sigtermPending, crashesLeft>>

DisplayReceiveSigterm == \* src/inky_bird_frame/display_node.py:65-69
    /\ sigtermDeferred = TRUE
    /\ sigtermPending = FALSE
    /\ displayPc \in {"deferred_draw", "deferred_write"}
    /\ sigtermPending' = TRUE
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   displayPc, panelPlate, statePlate, fetchedPlate, sigtermDeferred, crashesLeft>>

DisplayWriteStateAndExitDeferral == \* src/inky_bird_frame/display_node.py:547-560, 72-76
    /\ displayPc = "deferred_write"
    /\ statePlate' = fetchedPlate
    /\ sigtermDeferred' = FALSE
    /\ IF sigtermPending
       THEN /\ displayPc' = "stopped"
            /\ sigtermPending' = FALSE
       ELSE /\ displayPc' = "idle"
            /\ sigtermPending' = FALSE
    /\ fetchedPlate' = "none"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   panelPlate, crashesLeft>>

DisplayRestartAfterStop == \* Service manager restarts display cycle on next timer tick
    /\ displayPc = "stopped"
    /\ displayPc' = "idle"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   panelPlate, statePlate, fetchedPlate, sigtermDeferred, sigtermPending,
                   crashesLeft>>

Terminated ==
    /\ catPc = "idle"
    /\ approvedPlate = "P2"
    /\ indexPlate = "P2"
    /\ pendingPlate = "none"
    /\ displayPc = "idle"
    /\ panelPlate = "P2"
    /\ statePlate = "P2"
    /\ UNCHANGED vars

Next ==
    \/ ApproveStage
    \/ ApproveCrashAfterStage
    \/ ApproveRename
    \/ ApproveCrashAfterRename
    \/ ApproveRecoverSameCandidate
    \/ ApproveRefuseConflicting
    \/ ApproveDiscardUnlinkManifest
    \/ ApproveDiscardFinishAndIndex
    \/ WithdrawCopyToRejected
    \/ WithdrawRemoveSuccess
    \/ WithdrawRollbackOnRemovalFailure
    \/ StageConflictingCandidate
    \/ RejectPending
    \/ DisplayFetchVerified
    \/ DisplayEnterDeferral
    \/ DisplayDrawPanel
    \/ DisplayReceiveSigterm
    \/ DisplayWriteStateAndExitDeferral
    \/ DisplayRestartAfterStop
    \/ Terminated

\* ---------------------------------------------------------------------------
\* Safety Invariants
\* ---------------------------------------------------------------------------

\* Approved catalog entry is always valid when present (atomic rename from .staging).
ApprovedAlwaysValid ==
    (approvedPlate # "none") => approvedValid

\* Approved P1 is never implicitly overwritten by P2 without explicit withdrawal.
NoImplicitOverwriteOfApproved ==
    (approvedPlate = "P2") => withdrewP1

\* Never lose a plate during approval: either pending holds it or approved already holds it.
NoPlateLostDuringApproval ==
    (catPc \in {"staged", "renamed", "unlinked"}) =>
        (pendingPlate = catCandidate \/ approvedPlate = catCandidate)

\* Display node never exits deferral (idle or stopped) with panel and state.json disagreeing.
DisplayPanelMatchesStateAtRest ==
    (displayPc \in {"idle", "stopped"}) => (panelPlate = statePlate)

\* Display state never advances before panel draw completes.
StateNeverAheadOfPanel ==
    (displayPc = "deferred_draw") => (statePlate = panelPlate)

\* SIGTERM is only ever deferred while inside the panel-draw/state-write critical section.
DeferralScopedToCriticalSection ==
    sigtermDeferred <=> (displayPc \in {"deferred_draw", "deferred_write"})
====
