# Notifications

Inky Bird includes the open-source Apprise Python library. It translates
one local configuration into each provider's API. You do not need an Apprise
account, hosted Apprise service, or separate notification container.

You do need an account or server for the destination you choose. Pushover needs
a Pushover account and application token. Discord needs a channel webhook. A
self-hosted ntfy or Gotify destination needs that server. Email needs a mailbox
or SMTP relay. Credentials stay in private configuration and never enter the
bird catalog.

## Basic setup

The commands below use `inky-bird-frame`, the older name of the `inky-bird`
command; both run the same program. On a native installation, run the managed
copy instead, as shown in
[Find your installation's names and paths](troubleshooting.md#find-your-installations-names-and-paths).

1. Copy one destination example from `config.example.toml` into your private `config.toml`.
2. Replace the placeholders with the credentials supplied by that service.
3. Set `enabled = true` under `[notifications]`.
4. Validate without sending:

   ```bash
   inky-bird-frame config validate --config /path/to/config.toml
   ```

5. Send one test to every configured destination:

   ```bash
   inky-bird-frame notifications test --config /path/to/config.toml
   ```

6. Inspect redacted delivery state:

   ```bash
   inky-bird-frame notifications status --config /path/to/config.toml
   ```

The native installers run `notifications dispatch` on the configured retry
interval. Other service managers should schedule the same command. After
fixing a destination, requeue its dead letters with:

```bash
inky-bird-frame notifications retry --config /path/to/config.toml
```

Status and validation output includes the destination name, scheme, subscribed
events, and queue counts. It never includes service URLs or credentials.

## Events and noise controls

Each destination has its own `events` list:

| Event | Sent when |
| --- | --- |
| `discovery` | A refresh finds species absent from the last complete refresh. One notice names them all; the first refresh names every species found |
| `generation_approved` | A new plate passes factual and visual review |
| `terminal_error` | A taxon exhausts automated quality review and needs an explicit retry |
| `degraded` | A transient operation crosses the configured count or duration threshold |
| `recovered` | A previously reported transient degradation succeeds again |
| `publication_error` | Public catalog publication crosses the degradation threshold |
| `publication_recovered` | Public catalog publication succeeds after a reported degradation |
| `display_stale` | No display update has completed for three rotation intervals, with a 60-minute minimum, or a display keeps fetching the catalog without completing an update |
| `display_recovered` | A display update completes again after a `display_stale` notice |

The controller's HTTP server records the display's most recent catalog fetch
in `display-last-fetch.json` through `POST /v1/display-fetch` and records a
completed update through `POST /v1/display-success` in
`display-last-success.json`, both under `state_dir`. Each request contains only
the fixed JSON object `{"schema_version": 1}`. Staleness is measured
against completed updates: `display_stale` is raised when no update has
completed for three times `schedule.rotation_minutes` (minimum 60 minutes),
and also when a current display node keeps fetching the catalog without ever
completing an update, so a panel that fails before its first success is still
detected. Ordinary catalog reads never refresh either signal or mask a silent
display. Browser requests with an `Origin` header cannot write either signal.
The endpoints are otherwise unauthenticated inside the trusted network, so a
client that deliberately calls them can imitate a display node. Catalog `GET`
and `HEAD` requests never write heartbeat state. `display_recovered` is sent once updates resume.

The controller checks display staleness each time it runs `notifications
dispatch`, so display monitoring runs only when `[notifications]` has
`enabled = true`. With notifications off, nothing checks for a stale display.
A stale display counts as a degradation, so the threshold and cooldown below
also apply to it.

An empty wall view is a pause, not a failure. When the display uses the wall
address (`.../wall`), its latest fetch was recorded on that route within the
stale threshold, and the selected wall view is empty, the display check reports
`paused: true` and `stale: false` and sends no notice. Moving from stale to
paused records neither a degradation nor a recovery, so an earlier "Display
updates are stale" notice stays open until real updates resume. A display that
reads `/v1/catalog`, or that stops fetching, still raises the stale notice.

Right after the controller's web server starts, the display may not have
reported to it yet. For one rotation interval plus the display's startup delay,
its rotation jitter and five minutes, a display check that would otherwise
report a stale display reports `resuming: true` and `stale: false` instead. It
neither opens nor closes a stale notice. A display that is up to date, or
paused on an empty wall view, reports as usual.
The start time is kept in `controller-started.json` under `state_dir`. A real
outage that begins just before a restart is therefore reported up to that much
later.

A refilled wall view gets the same grace, because the display completes its
next update only at its next rotation. The grace runs from the last display
check that found the wall view empty, kept in `wall-last-empty.json` under
`state_dir`.

Routine successes do not notify. Transient failures notify only after
`degradation_failure_threshold` consecutive failures or
`degradation_window_minutes` has elapsed. `cooldown_minutes` suppresses repeat
notices while the same service remains unhealthy. Recovery sends once, and
only after a degradation notice was sent.

A partial refresh still updates the active catalog from healthy providers. For
discovery notices, it remembers taxa seen before and during the outage until
all configured providers succeed again. Their return is not a new discovery;
genuinely new taxa from healthy providers can still notify. If upgrading while
the previous refresh was degraded, the first complete refresh establishes a
reliable comparison without a discovery notice.

Each species is announced as new at most once per calendar year (UTC). One
notice counts every new species and names the first ten, so the first refresh
of a new installation, or a widened observation window, sends a single notice
with a count rather than one per species. A species that returns next year is
announced again. Inky remembers this year's announced species in
`new-species-notices.json` under `state_dir` (mode `0600`). Deleting it can
repeat this year's notices. Each refresh still compares against the species
the previous refresh found, even while notifications are off or no destination
subscribes to `discovery`. Species found during that time are not announced
when notifications are turned on later, unless they leave the list and return.

A plate approval notifies once per approved plate, so a replacement plate for
the same bird is announced too. A notice that matches one still queued or
already delivered is not sent again; the outbox remembers the last 1,000
delivered notices. A queued notice or health record that cannot be saved leaves
a warning in the service log. A new-species record that cannot be saved leaves
no warning; this year's notice can then repeat. If two refreshes finish at the
same moment, one can overwrite the other's record, with the same result.

A refresh failure of any kind counts toward the "Bird discovery is degraded"
alert, except when another refresh is already running.

## Delivery reliability

Application work commits before notification delivery. A provider outage cannot
roll back discovery, generation, publication, or display state.

The controller stores a durable private outbox under `state_dir`. It records
each destination separately. If Discord succeeds and Pushover fails, only
Pushover is retried. The first retry waits `delivery_retry_minutes`; each later
wait doubles, up to 6 hours (or `delivery_retry_minutes` if that is longer).
After `max_delivery_attempts`, the message moves to a visible dead-letter count
for inspection. With the defaults (5 minutes, 20 attempts) that happens after
about 82 hours of failures. A bounded event ledger prevents completed messages
from being resent after a restart. Each attempt is recorded before the message
is sent and each delivery right after it, so a stop can repeat only the send in
progress. A stopped attempt counts toward `max_delivery_attempts` too. If the
outbox cannot be written, nothing is sent. A slow provider cannot block or
overwrite application events.

`notifications status` shows `pending`, `dead_letters`, `oldest_pending_at`,
`next_attempt_at` and a `retry` object with `first_delay_minutes`,
`max_delay_minutes`, `max_delivery_attempts` and `dead_letter_after_minutes`.
`status` and the controller doctor (`notification_dead_letters`) also report
dead letters. After fixing a destination, `notifications retry` puts dead
letters back in the queue and tries to deliver them.

`GET /health` and `GET /wall/health` include `notification_dead_letters` for
uptime monitors: a count, `0` when nothing has stopped retrying (including an
installation that never queued a notice), or `null` when the notification state
cannot be read.

## Provider setup

### Pushover

Create a Pushover application, then use its user key and application token:

```toml
[[notifications.destinations]]
name = "pushover"
url = "pover://USER_KEY@APP_TOKEN"
events = ["discovery", "generation_approved", "terminal_error", "degraded", "recovered"]
```

Pushover is a hosted service. Apprise talks directly to it; there is no intermediary.

### Discord

In the desired Discord channel, open **Edit Channel > Integrations > Webhooks**, create a webhook,
and copy its URL. Put the webhook ID and token into the Apprise form:

```toml
[[notifications.destinations]]
name = "discord"
url = "discord://WEBHOOK_ID/WEBHOOK_TOKEN"
events = ["generation_approved", "terminal_error"]
```

That is the complete user flow. No bot, OAuth application, or Apprise account is required.

### ntfy

For the hosted ntfy service, choose a hard-to-guess private topic:

```toml
url = "ntfy://PRIVATE_TOPIC"
```

For a self-hosted TLS endpoint:

```toml
url = "ntfys://ntfy.example.com/PRIVATE_TOPIC"
```

Public topic names are bearer secrets: anyone who knows one may be able to publish or subscribe
unless access control is enabled.

### Gotify

Create an application in the self-hosted Gotify UI and use its application token:

```toml
url = "gotifys://gotify.example.com/APP_TOKEN"
```

### Slack

Use the three components from a Slack incoming-webhook token:

```toml
url = "slack://TOKEN_A/TOKEN_B/TOKEN_C"
```

### Email

SMTP URLs often contain punctuation that must be percent-encoded:

```toml
[[notifications.destinations]]
name = "email"
url = "mailtos://USER:PASSWORD@mail.example.com/recipient@example.com"
events = ["terminal_error", "degraded", "recovered"]
```

Use `url_env` instead of `url` only when your service manager injects that environment variable
into every application process, as Docker does from `controller.env`. Both native installers
(macOS LaunchAgents and Linux systemd) reject `url_env` because their services do not inherit the
installer's shell environment; use `url` in the private mode-0600 TOML file there.

### Home Assistant

Create a long-lived access token in the Home Assistant profile, then configure:

```toml
url = "hassios://homeassistant.example.com/LONG_LIVED_ACCESS_TOKEN"
```

### Generic JSON webhook

For an HTTPS endpoint that accepts Apprise's JSON payload:

```toml
url = "jsons://webhook.example.com/path"
```

Use the dedicated Discord, Slack, and Home Assistant schemes when available. Their authentication
and payload behavior are provider-aware; the generic webhook is for endpoints with no dedicated
Apprise plugin.

## Destination restrictions

The controller accepts these schemes for both literal and environment URLs.

- Hosted services use `pover`, `pushover`, `discord`, `slack` or `tgram`.
- Other services use `ntfy`, `ntfys`, `gotify`, `gotifys`, `hassios`, `mailto` or `mailtos`.
- Webhooks use `json`, `jsons`, `xml`, `xmls`, `form`, `forms`, `http` or `https`.

Apprise still checks provider support and URL syntax. Keep certificate verification enabled.
Use a remote host. The controller rejects localhost and loopback, link-local, unspecified
and multicast IP literals. It does not resolve DNS names during validation.

## Secret handling

- Never add a real service URL to `config.example.toml`, documentation, issues, logs, or catalog
  files.
- Keep the deployed `config.toml` outside the Git checkout.
- Use `url_env` when a service URL is injected by a secret manager or service manager (Docker;
  not the native installers).
- URL-encode usernames, passwords, tokens, paths, and recipients when they contain URL-reserved
  characters.
- Rotate a token immediately if its full URL appears in terminal output or version control.
