---- MODULE CatalogApprovalLifecycle ----
\* @covers: src/inky_bird_frame/catalog.py
\* @covers: src/inky_bird_frame/display_node.py
\* Models atomic pending-to-approved catalog promotion with crash recovery,
\* immutability against conflicting candidates, rejection move-before-rewrite,
\* explicit withdrawal rollback, and pull-only display panel update with
\* SIGTERM/SIGINT deferral until commit or exception. state.json forgets
\* its plate before the panel changes, so a draw that is cut off is repeated.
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
    displayPc,          \* {"idle", "fetched", "deferred_forget", "deferred_draw", "deferred_write", "stopped"}
    panelPlate,         \* {"none", "P1", "P2", "other"} (other: a partial draw or the owner's image)
    statePlate,         \* {"none", "P1", "P2"} (none: no plate is known to be on the panel)
    fetchedPlate,       \* {"none", "P1", "P2"}
    sigtermDeferred,    \* BOOLEAN
    sigtermPending,     \* BOOLEAN
    crashesLeft         \* 0..MaxCrashes

vars == <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
          indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
          displayPc, panelPlate, statePlate, fetchedPlate,
          sigtermDeferred, sigtermPending, crashesLeft>>

Plates == {"none", "P1", "P2"}
CriticalSection == {"deferred_forget", "deferred_draw", "deferred_write"}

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
    /\ displayPc \in {"idle", "fetched"} \cup CriticalSection \cup {"stopped"}
    /\ panelPlate \in Plates \cup {"other"}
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
\* (src/inky_bird_frame/display_node.py:57-76, 342-356, 429-602)
\* ---------------------------------------------------------------------------

DisplayFetchVerified == \* src/inky_bird_frame/display_node.py:443-448, 561-573
    /\ displayPc = "idle"
    /\ indexPlate # "none"
    /\ indexPlate # statePlate
    /\ fetchedPlate' = indexPlate
    /\ displayPc' = "fetched"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   panelPlate, statePlate, sigtermDeferred, sigtermPending, crashesLeft>>

DisplayEnterDeferral == \* src/inky_bird_frame/display_node.py:574
    /\ displayPc = "fetched"
    /\ sigtermDeferred' = TRUE
    /\ displayPc' = "deferred_forget"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   panelPlate, statePlate, fetchedPlate, sigtermPending, crashesLeft>>

\* state.json forgets the shown plate before the panel changes.
DisplayForgetShownPlate == \* src/inky_bird_frame/display_node.py:575, 342-345
    /\ displayPc = "deferred_forget"
    /\ statePlate' = "none"
    /\ displayPc' = "deferred_draw"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   panelPlate, fetchedPlate, sigtermDeferred, sigtermPending, crashesLeft>>

DisplayDrawPanel == \* src/inky_bird_frame/display_node.py:576
    /\ displayPc = "deferred_draw"
    /\ panelPlate' = fetchedPlate
    /\ displayPc' = "deferred_write"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   statePlate, fetchedPlate, sigtermDeferred, sigtermPending, crashesLeft>>

\* Power loss or an unmaskable kill in the middle of the draw.
DisplayDrawCutOff == \* src/inky_bird_frame/display_node.py:576
    /\ displayPc = "deferred_draw"
    /\ crashesLeft > 0
    /\ crashesLeft' = crashesLeft - 1
    /\ panelPlate' = "other"
    /\ fetchedPlate' = "none"
    /\ sigtermDeferred' = FALSE
    /\ sigtermPending' = FALSE
    /\ displayPc' = "idle"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate, statePlate>>

\* The owner draws an image by hand, under the lock of the display cycle.
DisplayShowOutsideRotation == \* src/inky_bird_frame/display_node.py:348-356
    /\ displayPc = "idle"
    /\ statePlate # "none"
    /\ statePlate' = "none"
    /\ panelPlate' = "other"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate, displayPc,
                   fetchedPlate, sigtermDeferred, sigtermPending, crashesLeft>>

DisplayReceiveSigterm == \* src/inky_bird_frame/display_node.py:65-69
    /\ sigtermDeferred = TRUE
    /\ sigtermPending = FALSE
    /\ displayPc \in CriticalSection
    /\ sigtermPending' = TRUE
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   displayPc, panelPlate, statePlate, fetchedPlate, sigtermDeferred, crashesLeft>>

ExitDeferral == \* src/inky_bird_frame/display_node.py:70-76
    /\ sigtermDeferred' = FALSE
    /\ displayPc' = IF sigtermPending THEN "stopped" ELSE "idle"
    /\ sigtermPending' = FALSE

\* A failed draw can leave partial pixels. A failed write leaves the drawn
\* plate unrecorded. A failed forget leaves the old plate and record intact.
DisplayExceptionAndExitDeferral == \* src/inky_bird_frame/display_node.py:574-590, 70-76
    /\ displayPc \in CriticalSection
    /\ ExitDeferral
    /\ panelPlate' = IF displayPc = "deferred_draw" THEN "other" ELSE panelPlate
    /\ fetchedPlate' = "none"
    /\ UNCHANGED <<pendingPlate, pendingManifest, stagingPlate, approvedPlate, approvedValid,
                   indexPlate, rejectedCount, withdrewP1, catPc, catCandidate,
                   statePlate, crashesLeft>>

DisplayWriteStateAndExitDeferral == \* src/inky_bird_frame/display_node.py:577-590, 70-76
    /\ displayPc = "deferred_write"
    /\ statePlate' = fetchedPlate
    /\ ExitDeferral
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
    \/ DisplayForgetShownPlate
    \/ DisplayDrawPanel
    \/ DisplayDrawCutOff
    \/ DisplayShowOutsideRotation
    \/ DisplayReceiveSigterm
    \/ DisplayExceptionAndExitDeferral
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

\* A plate that state.json names at rest is on the panel, so "unchanged" is never false.
DisplayPanelMatchesStateAtRest ==
    (displayPc \in {"idle", "stopped"}) => (statePlate \in {"none", panelPlate})

\* While the panel changes, state.json names no plate: a cut-off draw is repeated.
StateNeverAheadOfPanel ==
    (displayPc \in {"deferred_draw", "deferred_write"}) => (statePlate = "none")

DeferralScopedToCriticalSection ==
    sigtermDeferred <=> (displayPc \in CriticalSection)

\* Only a hard crash can bypass finally while a signal is pending.
PendingSignalReplayed ==
    [][(sigtermPending /\ ~sigtermDeferred' /\ crashesLeft' = crashesLeft)
       => (displayPc' = "stopped" /\ ~sigtermPending')]_vars

====
