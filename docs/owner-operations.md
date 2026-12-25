# Owner actions and saved outcomes

In **Manage**, **Sources** offers **Check sources now**. **In the works** lets
you choose up to 32 birds to try again at once. Notifications offers a real delivery test
and, when needed, retry of existing dead letters. Each action has a separate
confirmation. Host repair, advanced correction-source selection and replacing a kept plate
remain operator workflows.

A refresh uses the same controller operation and notification bookkeeping as
the CLI. Partial provider failures remain isolated. Existing generation policy
can act on newly eligible birds later. A refresh does not start a model itself.

A browser retry saves a durable request without waiting for the generation
lock. The next generation cycle prepares requests in order, using the CLI's
typed recovery function to retain correction guidance and archive earlier work.
If discovery is missing, stale or from older source settings, requests stay
queued without changing their recovery state. They continue after a usable
refresh; you do not need to submit them again.
Repeated pending requests for the same bird are deduplicated. A plate you kept
is not redrawn, and a new plate still waits for you to look at it.

Choose **Try at the next check** to wait for the normal schedule. **Try as soon
as possible** asks the existing scheduler to
refresh sources and check generation after its current job finishes. When other
work, such as a command you started yourself, holds the generation lock, the
scheduler tries again every minute until your request is prepared. This action
is available only while generation is enabled and Inky's scheduler is running.
Installations that use separate system timers can use the scheduled queue.
Neither action starts a model in the web service or interrupts an active plate.
Generation must be enabled, discovery must be healthy, and ordinary attempt,
research and sourced-review limits still apply. Generation can use your AI
allowance or incur costs.

**In the works** updates automatically. It shows what is being drawn now, what
is next up, birds Inky will try again on its own, **New plates** waiting for
you, plates that need a hand (**Needs a hand**) and your recent requests to try
again. A next-check time is a scheduler observation, not a
promised start or finish time. Recorded failures show safe categories and, when
available, retained attempt counts and numeric review scores. Raw provider or
model errors stay in private operator evidence.

Sources also updates automatically. Each card separates checking now, idle,
failed and unknown activity. First recorded run, last start/finish and last
success come from recorded checks. Earlier first-run history is unknown; no
timestamp is inferred from file creation. A stale heartbeat is not shown as
running. Recent detections and reports show the latest dated record per species
in the selected window, up to 100 species. They are not a continuous event
stream or proof that a station is recording. Imported archives remain separate.
If discovery merged several providers, the latest timestamp does not identify
which provider supplied it. The UI labels that timestamp as merged and omits it
from provider-specific detection times rather than inventing provenance.

A collection with birds that have no plate offers **Ask for the missing
plates**. The preview separates birds that already have a plate, existing
requests, holds and names Inky could not match. Confirming with **Ask for these
plates** adds only new requests to the existing queue. It does not record a
bird as noted, put birds on your frame, clear a hold, start a model or change
the wall.

A **New plate** opens for private inspection. The browser shows the uncropped
plate, readable facts, saved review scores and cited sources. **Keep this plate**
requires the same mandatory publication validation as the catalog and
applies only to the exact files inspected. Changed files need a new review.
Approval can make art eligible for the existing publisher; published copies
cannot be recalled. **Send this plate back** requires a reason and keeps the plate privately. It
does not start another attempt. An unfinished plate stays visible under **Needs
a hand** with guidance for whoever runs Inky, not hidden as an empty queue.

**Add to my frame** and **Remove from my frame** on a bird's page change one
bird in one tap and offer **Undo**. Inky asks first only when Undo could not put
things back: removing a bird that has no plate yet, or a change that also moves
other birds, such as birds left in an older plate queue. **Add every bird with
a plate** always shows what will change and waits for **Change my frame**. Each
change is checked against the configuration and the frame's revision it was
previewed with; a change made in another tab, or a newly approved plate, sends
you back to look again. These changes use the CLI's collection operation and
reach the wall frame at its next refresh while it shows **On my frame** or
**On my frame · added by you**. They never record a bird as noted or
start a model. Collections and Favorites stay separate.

A notification test sends an actual external message to each configured
destination. Its outcome reports failed destinations separately from successful
deliveries. A dead-letter retry uses the existing outbox and preserves its
per-destination delivery history. A completed operation does not mean that every
destination accepted a message.

## Browser disconnection and restart

Inky writes a private receipt before starting work. The receipt moves through
pending and running to succeeded or failed. You can reload its outcome page or
open **Recent requests** on Sources, In the works or Notifications without
repeating the request. The browser sends a
new random request identifier for a deliberately new action. Reusing an
identifier with the same choices returns the original operation. Different
choices with that identifier fail.

Only one owner operation can run at once, including across service processes.
There is no unbounded waiting queue for arbitrary operations. The separate,
bounded retry-intent list feeds the existing generation queue at a safe cycle
boundary. Scheduled CLI cycles retain their state and cycle locks. The worker
never accepts shell text, executable paths or a model command.

If the service stops before saving a confirmed outcome, the receipt becomes
**interrupted**. Inky does not infer success or automatically replay the action.
History imports are the narrow exception: a matching commit marker stored in
the same atomic history write proves that step succeeded. The receipt can then
report the confirmed history outcome, not a successful trip save. See
[history imports](history-imports.md) for the separate confirmation steps,
source-file retention and trip recovery.
Inspect the source, work or notification state before an explicit retry.
Generation-off mode, review holds and existing retry rules remain in force.
An interrupted receipt can coexist with an already-saved retry intent. Check
In the works before submitting again. If retry preparation itself was interrupted,
Inky holds the species for inspection rather than replaying archive operations
or starting generation from ambiguous state. A new explicit request can resolve
that hold after inspection.
Successful operator CLI recovery also clears the matching browser hold. A
malformed retry-state file still needs operator repair; generation fails closed
without stopping unrelated scheduler jobs.

Each action validates and uses one captured configuration. If that file has
already changed when the worker loads it, Inky refuses the old request. A later
save cannot redirect an in-flight action to a different source or destination.
Reload and review a refused action again. Environment-backed credentials must also
be available to the browser service for manual source refresh or delivery. A
managed deployment that injects those credentials only into the scheduler can
continue its scheduled work, but cannot claim browser tests have access to them.
Configure that service environment through the operator workflow. Never copy a
vault service token into Inky.

## Private storage and limits

Receipts live in `state_dir/owner-operations.json` with mode `0600`, under the
existing catalog-state lock. A separate private operation lock prevents two
workers from running at once. Symlinks, insecure permissions and malformed state
fail closed. Raw exceptions, server payloads, secrets and bootstrap credentials
are not saved in receipts or shown in operation outcomes. A failed import shows
the importer's own message, for example "eBird archive is missing required
columns: …", unless that message names a path or URL; then it stays generic.
An action refused because settings changed shows "Settings changed. Reload and
review this action again."

Completed and interrupted receipts are retained for up to seven days. That
gives time to inspect an interrupted task after a weekend. When the store passes
256 receipts or 1 MiB of serialized state, the oldest finished outcomes are
removed first; a single result is bounded to 16 KiB. Pending and running
receipts, and the one being finished or polled, are never removed. New work is
refused only when unfinished receipts alone fill the store: "Too many owner
operations are unfinished. Wait for them before continuing." Cleanup removes
only receipts, never source history, generation work or plates.

So the replay guarantee is: up to 256 recent outcomes within seven days. Once an
outcome is removed, its outcome page stops resolving, and repeating the same
request identifier runs the work again instead of returning the stored outcome.
An import commit is still checked against its preview and revision.

Back up receipts with the rest of the stopped controller state. A receipt is
evidence of an operation outcome, not a replacement for its source data or a
complete rollback backup.

Retry intents live in `state_dir/retry-requests.json`, bounded to 256 records;
completed records can be evicted, unresolved blocked requests cannot. A new
explicit request replaces that bird's prior outcome while retaining its hold
until preparation completes. Activity lives in
`state_dir/activity.json`. Both files use atomic mode-`0600` writes and private
locks. Activity is advisory; it does not authorize work. When activity is
read, an invalid value or a field from a newer release is dropped and the rest
of its entry is kept. Back up both with the
rest of controller state. Removing a receipt does not cancel an accepted retry.
