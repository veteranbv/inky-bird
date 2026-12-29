---- MODULE NotificationOutboxLifecycle ----
\* @covers: src/inky_bird_frame/notifications.py
\* Models concurrent degradation/recovery incident tracking, outbox deduplication,
\* per-destination partial delivery, empty-target refusal, dead-letter requeue,
\* a dispatcher that saves every step and can be stopped between any two of them,
\* and concurrent outbox changes under _notification_lock and
\* notifications-dispatch.lock.
EXTENDS Naturals, FiniteSets

CONSTANTS
    Destinations,       \* e.g. {"d1", "d2"}
    MaxIncidents,       \* e.g. 2
    MaxAttempts,        \* e.g. 2
    MaxClock            \* e.g. 3

VARIABLES
    clock,              \* 1..MaxClock
    nextIncident,       \* 1..(MaxIncidents + 1)
    notifLock,          \* {"free", "d1", "d2", "rec", "disp"}
    dispatchLock,       \* BOOLEAN
    \* Persisted notification-health.json for one service key
    healthPresent,      \* BOOLEAN
    healthIncident,     \* 0..MaxIncidents
    healthCount,        \* 0..2
    healthNotified,     \* BOOLEAN
    healthLastNotice,   \* 0..MaxClock (0 means no notice yet)
    \* Persisted notifications.json outbox state (item1 + concurrent item2)
    degradedQueued,     \* SUBSET (1..MaxIncidents)
    degradedNoticeTimes,\* SUBSET (1..MaxClock)
    recoveredQueued,    \* SUBSET (1..MaxIncidents)
    activeItemStatus,   \* {"none", "pending", "dead", "delivered"}
    activeItemAttempts, \* saved attempts, see AttemptsStayWithinLimit
    activeItemDelivered,\* SUBSET Destinations
    \* Second outbox item tracking concurrent enqueue/requeue during a dispatch
    sideItemStatus,     \* {"dead", "pending"}
    sideRequeued,       \* BOOLEAN ghost history: sideItem was requeued from dead_letters
    configuredTargets,  \* SUBSET Destinations (may change between dispatches)
    \* Worker program counters (two degrade callers, one recover caller, one dispatcher)
    d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
    d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued,
    rPc, rInc,
    dispPc, dispWaiting, dispUnsaved

vars == <<clock, nextIncident, notifLock, dispatchLock,
          healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
          degradedQueued, degradedNoticeTimes, recoveredQueued,
          activeItemStatus, activeItemAttempts, activeItemDelivered,
          sideItemStatus, sideRequeued, configuredTargets,
          d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
          d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued,
          rPc, rInc,
          dispPc, dispWaiting, dispUnsaved>>

ItemStatuses == {"none", "pending", "dead", "delivered"}

TypeOK ==
    /\ clock \in 1..MaxClock
    /\ nextIncident \in 1..(MaxIncidents + 1)
    /\ notifLock \in {"free", "d1", "d2", "rec", "disp"}
    /\ dispatchLock \in BOOLEAN
    /\ healthPresent \in BOOLEAN
    /\ healthIncident \in 0..MaxIncidents
    /\ healthCount \in 0..2
    /\ healthNotified \in BOOLEAN
    /\ healthLastNotice \in 0..MaxClock
    /\ degradedQueued \subseteq (1..MaxIncidents)
    /\ degradedNoticeTimes \subseteq (1..MaxClock)
    /\ recoveredQueued \subseteq (1..MaxIncidents)
    /\ activeItemStatus \in ItemStatuses
    /\ activeItemAttempts \in Nat
    /\ activeItemDelivered \subseteq Destinations
    /\ sideItemStatus \in {"dead", "pending"}
    /\ sideRequeued \in BOOLEAN
    /\ configuredTargets \subseteq Destinations
    /\ d1Pc \in {"idle", "enqueuing", "finishing", "done"}
    /\ d1Inc \in 0..MaxIncidents
    /\ d1Time \in 0..MaxClock
    /\ d1ShouldNotify \in BOOLEAN
    /\ d1Enqueued \in BOOLEAN
    /\ d2Pc \in {"idle", "enqueuing", "finishing", "done"}
    /\ d2Inc \in 0..MaxIncidents
    /\ d2Time \in 0..MaxClock
    /\ d2ShouldNotify \in BOOLEAN
    /\ d2Enqueued \in BOOLEAN
    /\ rPc \in {"idle", "enqueuing", "finishing", "done"}
    /\ rInc \in 0..MaxIncidents
    /\ dispPc \in {"idle", "sending", "saving"}
    /\ dispWaiting \subseteq Destinations
    /\ dispUnsaved \subseteq Destinations

Init ==
    /\ clock = 1
    /\ nextIncident = 1
    /\ notifLock = "free"
    /\ dispatchLock = FALSE
    /\ healthPresent = FALSE
    /\ healthIncident = 0
    /\ healthCount = 0
    /\ healthNotified = FALSE
    /\ healthLastNotice = 0
    /\ degradedQueued = {}
    /\ degradedNoticeTimes = {}
    /\ recoveredQueued = {}
    /\ activeItemStatus = "none"
    /\ activeItemAttempts = 0
    /\ activeItemDelivered = {}
    /\ sideItemStatus = "dead"
    /\ sideRequeued = FALSE
    /\ configuredTargets = Destinations
    /\ d1Pc = "idle" /\ d1Inc = 0 /\ d1Time = 0 /\ d1ShouldNotify = FALSE /\ d1Enqueued = FALSE
    /\ d2Pc = "idle" /\ d2Inc = 0 /\ d2Time = 0 /\ d2ShouldNotify = FALSE /\ d2Enqueued = FALSE
    /\ rPc = "idle" /\ rInc = 0
    /\ dispPc = "idle"
    /\ dispWaiting = {} /\ dispUnsaved = {}

\* ---------------------------------------------------------------------------
\* Degrade Worker 1 (src/inky_bird_frame/notifications.py:654-712)
\* Holds reentrant _notification_lock across health write, safe_notify, and
\* notified/last_notice update.
\* ---------------------------------------------------------------------------

D1Begin == \* src/inky_bird_frame/notifications.py:667-697
    /\ d1Pc = "idle"
    /\ notifLock = "free"
    /\ IF healthPresent
       THEN /\ healthCount < 2
            /\ d1Inc' = healthIncident
            /\ nextIncident' = nextIncident
            /\ healthIncident' = healthIncident
            /\ healthCount' = healthCount + 1
            /\ healthNotified' = healthNotified
            /\ healthLastNotice' = healthLastNotice
            /\ d1ShouldNotify' = (healthLastNotice = 0)
       ELSE /\ nextIncident <= MaxIncidents
            /\ d1Inc' = nextIncident
            /\ nextIncident' = nextIncident + 1
            /\ healthIncident' = nextIncident
            /\ healthCount' = 1
            /\ healthNotified' = FALSE
            /\ healthLastNotice' = 0
            /\ d1ShouldNotify' = TRUE
    /\ healthPresent' = TRUE
    /\ d1Time' = clock
    /\ clock' = IF clock < MaxClock THEN clock + 1 ELSE clock
    /\ IF (IF healthPresent THEN healthLastNotice = 0 ELSE TRUE)
       THEN /\ notifLock' = "d1"
            /\ d1Pc' = "enqueuing"
       ELSE /\ notifLock' = "free"
            /\ d1Pc' = "done"
    /\ d1Enqueued' = FALSE
    /\ UNCHANGED <<dispatchLock, degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

D1EnqueueOk == \* src/inky_bird_frame/notifications.py:698-704
    /\ d1Pc = "enqueuing"
    /\ notifLock = "d1"
    /\ degradedQueued' = degradedQueued \cup {d1Inc}
    /\ degradedNoticeTimes' = degradedNoticeTimes \cup {d1Time}
    /\ IF activeItemStatus = "none"
       THEN /\ activeItemStatus' = "pending"
            /\ activeItemAttempts' = 0
            /\ activeItemDelivered' = {}
       ELSE UNCHANGED <<activeItemStatus, activeItemAttempts, activeItemDelivered>>
    /\ d1Enqueued' = TRUE
    /\ d1Pc' = "finishing"
    /\ UNCHANGED <<clock, nextIncident, notifLock, dispatchLock,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   recoveredQueued, sideItemStatus, sideRequeued, configuredTargets, d1Inc, d1Time, d1ShouldNotify,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

D1EnqueueFail == \* src/inky_bird_frame/notifications.py:449-459
    /\ d1Pc = "enqueuing"
    /\ notifLock = "d1"
    /\ d1Enqueued' = FALSE
    /\ d1Pc' = "finishing"
    /\ UNCHANGED <<clock, nextIncident, notifLock, dispatchLock,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   sideItemStatus, sideRequeued, configuredTargets, d1Inc, d1Time, d1ShouldNotify,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

D1Finish == \* src/inky_bird_frame/notifications.py:705-712
    /\ d1Pc = "finishing"
    /\ notifLock = "d1"
    /\ IF d1Enqueued /\ healthPresent /\ healthIncident = d1Inc
       THEN /\ healthNotified' = TRUE
            /\ healthLastNotice' = d1Time
       ELSE UNCHANGED <<healthNotified, healthLastNotice>>
    /\ notifLock' = "free"
    /\ d1Pc' = "done"
    /\ UNCHANGED <<clock, nextIncident, dispatchLock,
                   healthPresent, healthIncident, healthCount,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

\* ---------------------------------------------------------------------------
\* Degrade Worker 2 (concurrent caller racing against D1 and R)
\* ---------------------------------------------------------------------------

D2Begin == \* src/inky_bird_frame/notifications.py:667-697
    /\ d2Pc = "idle"
    /\ notifLock = "free"
    /\ IF healthPresent
       THEN /\ healthCount < 2
            /\ d2Inc' = healthIncident
            /\ nextIncident' = nextIncident
            /\ healthIncident' = healthIncident
            /\ healthCount' = healthCount + 1
            /\ healthNotified' = healthNotified
            /\ healthLastNotice' = healthLastNotice
            /\ d2ShouldNotify' = (healthLastNotice = 0)
       ELSE /\ nextIncident <= MaxIncidents
            /\ d2Inc' = nextIncident
            /\ nextIncident' = nextIncident + 1
            /\ healthIncident' = nextIncident
            /\ healthCount' = 1
            /\ healthNotified' = FALSE
            /\ healthLastNotice' = 0
            /\ d2ShouldNotify' = TRUE
    /\ healthPresent' = TRUE
    /\ d2Time' = clock
    /\ clock' = IF clock < MaxClock THEN clock + 1 ELSE clock
    /\ IF (IF healthPresent THEN healthLastNotice = 0 ELSE TRUE)
       THEN /\ notifLock' = "d2"
            /\ d2Pc' = "enqueuing"
       ELSE /\ notifLock' = "free"
            /\ d2Pc' = "done"
    /\ d2Enqueued' = FALSE
    /\ UNCHANGED <<dispatchLock, degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued, rPc, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

D2EnqueueOk == \* src/inky_bird_frame/notifications.py:698-704
    /\ d2Pc = "enqueuing"
    /\ notifLock = "d2"
    /\ degradedQueued' = degradedQueued \cup {d2Inc}
    /\ degradedNoticeTimes' = degradedNoticeTimes \cup {d2Time}
    /\ d2Enqueued' = TRUE
    /\ d2Pc' = "finishing"
    /\ UNCHANGED <<clock, nextIncident, notifLock, dispatchLock,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   recoveredQueued, activeItemStatus, activeItemAttempts, activeItemDelivered,
                   sideItemStatus, sideRequeued, configuredTargets, d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Inc, d2Time, d2ShouldNotify, rPc, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

D2Finish == \* src/inky_bird_frame/notifications.py:705-712
    /\ d2Pc = "finishing"
    /\ notifLock = "d2"
    /\ IF d2Enqueued /\ healthPresent /\ healthIncident = d2Inc
       THEN /\ healthNotified' = TRUE
            /\ healthLastNotice' = d2Time
       ELSE UNCHANGED <<healthNotified, healthLastNotice>>
    /\ notifLock' = "free"
    /\ d2Pc' = "done"
    /\ UNCHANGED <<clock, nextIncident, dispatchLock,
                   healthPresent, healthIncident, healthCount,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

\* ---------------------------------------------------------------------------
\* Recover Worker (src/inky_bird_frame/notifications.py:715-752)
\* Holds reentrant _notification_lock across health read, safe_notify, and pop.
\* ---------------------------------------------------------------------------

RBeginUnnotified == \* src/inky_bird_frame/notifications.py:725-734
    /\ rPc = "idle"
    /\ notifLock = "free"
    /\ healthPresent = TRUE
    /\ healthNotified = FALSE
    /\ healthPresent' = FALSE
    /\ healthIncident' = 0
    /\ healthCount' = 0
    /\ healthNotified' = FALSE
    /\ healthLastNotice' = 0
    /\ rPc' = "done"
    /\ UNCHANGED <<clock, nextIncident, notifLock, dispatchLock,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

RBeginNotified == \* src/inky_bird_frame/notifications.py:725-737
    /\ rPc = "idle"
    /\ notifLock = "free"
    /\ healthPresent = TRUE
    /\ healthNotified = TRUE
    /\ notifLock' = "rec"
    /\ rInc' = healthIncident
    /\ rPc' = "enqueuing"
    /\ UNCHANGED <<clock, nextIncident, dispatchLock,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued,
                   dispPc, dispWaiting, dispUnsaved>>

REnqueueOk == \* src/inky_bird_frame/notifications.py:738-747
    /\ rPc = "enqueuing"
    /\ notifLock = "rec"
    /\ recoveredQueued' = recoveredQueued \cup {rInc}
    /\ rPc' = "finishing"
    /\ UNCHANGED <<clock, nextIncident, notifLock, dispatchLock,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

REnqueueFail == \* src/inky_bird_frame/notifications.py:745-747
    /\ rPc = "enqueuing"
    /\ notifLock = "rec"
    /\ notifLock' = "free"
    /\ rPc' = "idle"
    /\ rInc' = 0
    /\ UNCHANGED <<clock, nextIncident, dispatchLock,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued,
                   dispPc, dispWaiting, dispUnsaved>>

RFinish == \* src/inky_bird_frame/notifications.py:748-752
    /\ rPc = "finishing"
    /\ notifLock = "rec"
    /\ healthPresent' = FALSE
    /\ healthIncident' = 0
    /\ healthCount' = 0
    /\ healthNotified' = FALSE
    /\ healthLastNotice' = 0
    /\ notifLock' = "free"
    /\ rPc' = "done"
    /\ rInc' = 0
    /\ UNCHANGED <<clock, nextIncident, dispatchLock,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued,
                   dispPc, dispWaiting, dispUnsaved>>

\* ---------------------------------------------------------------------------
\* Outbox Dispatch, Empty-Target Refusal, Stops, and Concurrent Requeue
\* (src/inky_bird_frame/notifications.py:259-370, 625-651)
\* ---------------------------------------------------------------------------

ConfigDropDestinations == \* Operator removes subscribed destinations before dispatch
    /\ configuredTargets # {}
    /\ activeItemStatus = "pending"
    /\ dispPc = "idle"
    /\ configuredTargets' = {}
    /\ UNCHANGED <<clock, nextIncident, notifLock, dispatchLock,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemStatus, activeItemAttempts, activeItemDelivered, sideItemStatus, sideRequeued,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

ConfigRestoreDestinations == \* Operator restores destinations after dead-lettering
    /\ configuredTargets = {}
    /\ activeItemStatus = "dead"
    /\ dispPc = "idle"
    /\ configuredTargets' = Destinations
    /\ UNCHANGED <<clock, nextIncident, notifLock, dispatchLock,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemStatus, activeItemAttempts, activeItemDelivered, sideItemStatus, sideRequeued,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

\* Reads the outbox and saves the new attempt count before anything is sent. If that
\* save fails, nothing happens, which is the same as this step not being taken.
DispatchStart == \* src/inky_bird_frame/notifications.py:274-302, 309-316
    /\ dispPc = "idle"
    /\ dispatchLock = FALSE
    /\ notifLock = "free"
    /\ activeItemStatus = "pending"
    /\ activeItemAttempts < MaxAttempts
    /\ dispatchLock' = TRUE
    /\ dispPc' = "sending"
    /\ dispWaiting' = configuredTargets \ activeItemDelivered
    /\ activeItemAttempts' = activeItemAttempts + 1
    /\ UNCHANGED <<clock, nextIncident, notifLock, activeItemStatus, activeItemDelivered,
                   dispUnsaved,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc>>

\* A stop during the last attempt leaves the item pending with no attempts left.
\* The next dispatch finishes it without a send.
DispatchExhausted == \* src/inky_bird_frame/notifications.py:300-308, 338-346
    /\ dispPc = "idle"
    /\ dispatchLock = FALSE
    /\ notifLock = "free"
    /\ activeItemStatus = "pending"
    /\ activeItemAttempts >= MaxAttempts
    /\ activeItemStatus' =
         IF configuredTargets # {} /\ configuredTargets \subseteq activeItemDelivered
         THEN "delivered"
         ELSE "dead"
    /\ UNCHANGED <<clock, nextIncident, notifLock, dispatchLock,
                   activeItemAttempts, activeItemDelivered,
                   dispPc, dispWaiting, dispUnsaved,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc>>

\* Delivery runs outside _notification_lock while holding notifications-dispatch.lock.
\* URL policy rejection at src/inky_bird_frame/notifications.py:755-762 counts as a failed send.
DispatchSend == \* src/inky_bird_frame/notifications.py:318-326
    /\ dispPc = "sending"
    /\ \E destination \in dispWaiting :
        /\ dispWaiting' = dispWaiting \ {destination}
        /\ \/ /\ dispUnsaved' = dispUnsaved \cup {destination}
              /\ dispPc' = "saving"
           \/ UNCHANGED <<dispUnsaved, dispPc>> \* the provider refused it
    /\ UNCHANGED <<clock, nextIncident, notifLock, dispatchLock,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc>>

\* _save_item reads the outbox again, so a side item requeued meanwhile is kept.
DispatchSave == \* src/inky_bird_frame/notifications.py:327-328, 349-370
    /\ dispPc = "saving"
    /\ notifLock = "free"
    /\ activeItemDelivered' = activeItemDelivered \cup dispUnsaved
    /\ dispUnsaved' = {}
    /\ dispPc' = "sending"
    /\ UNCHANGED <<clock, nextIncident, notifLock, dispatchLock,
                   activeItemStatus, activeItemAttempts, dispWaiting,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc>>

\* The last delivery and "delivered" are one save in the code. Splitting them here
\* only adds a stop in between, after which the item is finished without a send.
DispatchFinish == \* src/inky_bird_frame/notifications.py:329-346
    /\ dispPc = "sending"
    /\ dispWaiting = {}
    /\ notifLock = "free"
    /\ activeItemStatus' =
         IF configuredTargets # {} /\ configuredTargets \subseteq activeItemDelivered
         THEN "delivered"
         ELSE IF activeItemAttempts >= MaxAttempts THEN "dead" ELSE "pending"
    /\ dispatchLock' = FALSE
    /\ dispPc' = "idle"
    /\ UNCHANGED <<clock, nextIncident, notifLock, activeItemAttempts, activeItemDelivered,
                   dispWaiting, dispUnsaved,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc>>

\* A stop signal or power loss ends the dispatcher; the kernel frees its locks and
\* only what was saved remains.
DispatchStopped ==
    /\ dispPc # "idle"
    /\ dispatchLock' = FALSE
    /\ dispPc' = "idle"
    /\ dispWaiting' = {}
    /\ dispUnsaved' = {}
    /\ UNCHANGED <<clock, nextIncident, notifLock,
                   activeItemStatus, activeItemAttempts, activeItemDelivered,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   sideItemStatus, sideRequeued, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc>>

\* requeue_dead_letters takes _notification_lock (not dispatch lock) and moves
\* dead_letters into pending; can run concurrently with an active dispatcher.
RequeueDeadLetters == \* src/inky_bird_frame/notifications.py:625-651
    /\ notifLock = "free"
    /\ (activeItemStatus = "dead" \/ sideItemStatus = "dead")
    /\ IF activeItemStatus = "dead"
       THEN /\ activeItemStatus' = "pending"
            /\ activeItemAttempts' = 0
       ELSE UNCHANGED <<activeItemStatus, activeItemAttempts>>
    /\ IF sideItemStatus = "dead"
       THEN /\ sideItemStatus' = "pending"
            /\ sideRequeued' = TRUE
       ELSE UNCHANGED <<sideItemStatus, sideRequeued>>
    /\ UNCHANGED <<clock, nextIncident, notifLock, dispatchLock,
                   healthPresent, healthIncident, healthCount, healthNotified, healthLastNotice,
                   degradedQueued, degradedNoticeTimes, recoveredQueued,
                   activeItemDelivered, configuredTargets,
                   d1Pc, d1Inc, d1Time, d1ShouldNotify, d1Enqueued,
                   d2Pc, d2Inc, d2Time, d2ShouldNotify, d2Enqueued, rPc, rInc,
                   dispPc, dispWaiting, dispUnsaved>>

Terminated ==
    /\ d1Pc = "done"
    /\ d2Pc = "done"
    /\ (rPc = "done" \/ ~healthPresent)
    /\ dispPc = "idle"
    /\ activeItemStatus \in {"none", "delivered"}
    /\ UNCHANGED vars

Next ==
    \/ D1Begin \/ D1EnqueueOk \/ D1EnqueueFail \/ D1Finish
    \/ D2Begin \/ D2EnqueueOk \/ D2Finish
    \/ RBeginUnnotified \/ RBeginNotified \/ REnqueueOk \/ REnqueueFail \/ RFinish
    \/ ConfigDropDestinations \/ ConfigRestoreDestinations
    \/ DispatchStart \/ DispatchExhausted \/ DispatchSend \/ DispatchSave \/ DispatchFinish \/ DispatchStopped
    \/ RequeueDeadLetters
    \/ Terminated

\* ---------------------------------------------------------------------------
\* Safety Invariants
\* ---------------------------------------------------------------------------

\* No lost recovery: when no health-mutating worker holds _notification_lock,
\* every incident that received a DEGRADED alert either already has a RECOVERED
\* alert queued or is still tracked in notification-health.json with notified=TRUE.
NoLostRecovery ==
    (notifLock \notin {"d1", "d2", "rec"}) =>
        \A inc \in degradedQueued :
            (inc \in recoveredQueued) \/ (healthPresent /\ healthIncident = inc /\ healthNotified)

\* Cooldown respected: within one unrecovered incident, at most one DEGRADED alert
\* is queued (no concurrent cooldown bypass by D1 and D2).
CooldownRespected ==
    Cardinality(degradedNoticeTimes) <= Cardinality(degradedQueued)

\* No stale incident_id reuse after recovery: once RECOVERED is queued for an
\* incident, health state never tracks that same incident again after R finishes.
NoStaleIncidentReuse ==
    (notifLock \notin {"rec"}) =>
        (healthPresent => healthIncident \notin recoveredQueued)

\* Every queued recovery corresponds to a previously notified degraded incident.
RecoveryMatchesDegradation ==
    recoveredQueued \subseteq degradedQueued

\* Never mark an outbox item delivered when no destination actually confirmed it.
NoSilentDeliveryWithoutDestination ==
    activeItemStatus = "delivered" => activeItemDelivered # {}

\* Dispatch lock is held iff dispatcher is active.
DispatchLockConsistent ==
    dispatchLock <=> (dispPc # "idle")

\* A side item requeued from dead_letters is never reverted back to dead by a dispatch.
MergePreservesRequeued ==
    sideRequeued => sideItemStatus = "pending"

\* A stop can repeat only the send in progress: every earlier one is already saved.
AtMostOneUnsavedSend ==
    Cardinality(dispUnsaved) <= 1

\* No send happens before its attempt is saved.
EverySendIsCounted ==
    dispUnsaved # {} => activeItemAttempts > 0

\* Stopping every attempt cannot buy the item more of them.
AttemptsStayWithinLimit ==
    activeItemAttempts <= MaxAttempts
====
