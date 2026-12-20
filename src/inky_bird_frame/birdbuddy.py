"""Read-only Bird Buddy authentication, postcard ingestion, and private history."""

from __future__ import annotations

import base64
import fcntl
import json
import stat
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Final
from urllib.error import HTTPError

from . import lock_wait
from .birds import BirdBuddySpecies, ObservationWindow
from .errors import BusyError, DataSourceError
from .history_summary import SpeciesSummary, load_summary, parse_species_rows, write_summary
from .http import post_json, read_private_json, write_bytes_atomic, write_json_atomic
from .timeutil import parse_utc_timestamp

BIRDBUDDY_GRAPHQL_URL: Final = "https://graphql.app-api.prod.aws.mybirdbuddy.com/graphql"
BIRDBUDDY_PAGE_SIZE: Final = 50
# A seven-day feed would need more than 700 visits per day to reach this guard.
BIRDBUDDY_MAX_FEED_PAGES: Final = 100
# Confirmed history is normally far smaller than this 5,000-record bound. The
# cap prevents an undocumented pagination change from creating an unbounded
# controller cycle. A longer history is read as a partial snapshot, which can
# add evidence but never removes what it did not see.
BIRDBUDDY_MAX_CONFIRMED_PAGES: Final = 100
BIRDBUDDY_HISTORY_DAYS: Final = 366
# The feed is read every cycle; the full confirmed history only this often,
# which keeps the request count independent of how much media an account owns.
BIRDBUDDY_CONFIRMED_HISTORY_INTERVAL: Final = timedelta(days=1)
# A saved access token is used until this long before it expires.
ACCESS_TOKEN_RENEWAL_MARGIN: Final = timedelta(minutes=5)
ACCESS_TOKEN_MAX_REUSE: Final = timedelta(hours=12)
# Throttling without a usable Retry-After waits 15 minutes, doubling to 6 hours.
THROTTLE_FIRST_WAIT: Final = timedelta(minutes=15)
THROTTLE_MAX_WAIT: Final = timedelta(hours=6)
THROTTLE_HINT_LIMIT: Final = timedelta(days=1)
BACKOFF_SCHEMA_VERSION: Final = 1
AUTH_SCHEMA_VERSION: Final = 1
HISTORY_SCHEMA_VERSION: Final = 1
SUMMARY_SOURCE: Final = "birdbuddy"
AUTHORIZED_ACCESS_ATTESTATION: Final = (
    "I confirm that Bird Buddy has authorized automated API access for this account."
)

_SIGN_IN = """
mutation InkyBirdBuddyEmailSignIn($input: EmailSignInInput!) {
  authEmailSignIn(emailSignInInput: $input) {
    __typename
    ... on Auth {
      accessToken
      refreshToken
      me {
        feeders {
          __typename
          ... on FeederForMember { id name }
          ... on FeederForOwner { id name }
        }
      }
    }
  }
}
""".strip()

_REFRESH_TOKEN = """
mutation InkyBirdBuddyRefreshToken($input: RefreshTokenInput!) {
  authRefreshToken(refreshTokenInput: $input) {
    accessToken
    refreshToken
  }
}
""".strip()

_FEED_RECOGNIZED = """
query InkyBirdBuddyFeed($first: Int!, $after: String) {
  me {
    feed(first: $first, after: $after, filter: {feedItemTypes: [NEW_POSTCARD]}) {
      edges {
        cursor
        node {
          __typename
          ... on FeedItemNewPostcard {
            id
            createdAt
            inferenceConfidenceLevel
            feeder {
              __typename
              ... on FeederForMember { id }
              ... on FeederForOwner { id }
              ... on FeederForPublic { id }
              ... on FeederForRemoteGuest { id }
            }
            medias { __typename id }
            sightingReportPreview {
              sightings {
                __typename
                ... on SightingRecognizedBird {
                  species {
                    __typename
                    ... on SpeciesBird { id name scientificName }
                  }
                }
              }
            }
          }
        }
      }
      pageInfo { endCursor hasNextPage }
    }
  }
}
""".strip()

_FEED_UNLOCKED = """
query InkyBirdBuddyFeed($first: Int!, $after: String) {
  me {
    feed(first: $first, after: $after, filter: {feedItemTypes: [NEW_POSTCARD]}) {
      edges {
        cursor
        node {
          __typename
          ... on FeedItemNewPostcard {
            id
            createdAt
            inferenceConfidenceLevel
            feeder {
              __typename
              ... on FeederForMember { id }
              ... on FeederForOwner { id }
              ... on FeederForPublic { id }
              ... on FeederForRemoteGuest { id }
            }
            medias { __typename id }
            sightingReportPreview {
              sightings {
                __typename
                ... on SightingRecognizedBirdUnlocked {
                  species {
                    __typename
                    ... on SpeciesBird { id name scientificName }
                  }
                }
              }
            }
          }
        }
      }
      pageInfo { endCursor hasNextPage }
    }
  }
}
""".strip()

_FEED_QUERIES: Final = (_FEED_RECOGNIZED, _FEED_UNLOCKED)
_FEED_SIGHTING_TYPES: Final = (
    "SightingRecognizedBird",
    "SightingRecognizedBirdUnlocked",
)

_CONFIRMED_HISTORY = """
query InkyBirdBuddyConfirmedHistory($first: Int!, $after: String) {
  me {
    mediasOwned(first: $first, after: $after) {
      edges {
        node {
          origin
          feeder {
            __typename
            ... on FeederForMember { id }
            ... on FeederForOwner { id }
            ... on FeederForPublic { id }
            ... on FeederForRemoteGuest { id }
          }
          media { __typename id createdAt }
          species {
            __typename
            ... on SpeciesBird { id name scientificName }
          }
        }
      }
      pageInfo { endCursor hasNextPage }
    }
  }
}
""".strip()

_HIGH_CONFIDENCE: Final = "HIGH_CONFIDENCE"
_KNOWN_CONFIDENCE_LEVELS: Final = {_HIGH_CONFIDENCE, "LOW_CONFIDENCE"}

_CONFIRMED_FEEDER_SOURCE: Final = "selected_feeder"
_CONFIRMED_MANUAL_SOURCE: Final = "manual"
_CONFIRMED_SOURCES: Final = {
    _CONFIRMED_FEEDER_SOURCE,
    _CONFIRMED_MANUAL_SOURCE,
}
_FEEDER_REFERENCE_TYPES: Final = {
    "FeederForMember",
    "FeederForOwner",
    "FeederForPublic",
    "FeederForRemoteGuest",
}


@dataclass(frozen=True)
class BirdBuddyFeeder:
    feeder_id: str
    name: str
    role: str


class BirdBuddyFeederSelectionRequiredError(DataSourceError):
    """Structured feeder choices; browser adapters never parse exception text."""

    def __init__(self, feeders: list[BirdBuddyFeeder]) -> None:
        self.feeders = tuple(feeders)
        super().__init__(
            "Bird Buddy account has multiple feeders; rerun login with --feeder-id using one of: "
            + ", ".join(f"{feeder.name} ({feeder.feeder_id})" for feeder in feeders)
        )


class _GraphQLRejectedError(DataSourceError):
    """The API answered with GraphQL errors instead of data."""


class _RefreshRejectedError(DataSourceError):
    """Bird Buddy answered the token renewal with HTTP 401 or 403."""


class _SyncBusyError(BusyError, DataSourceError):
    """Another sync holds the lock; a source error the CLI still reports as busy."""


class _ThrottledError(DataSourceError):
    """Bird Buddy answered HTTP 429; ``retry_after`` is its parsed hint, if any."""

    def __init__(self, retry_after: datetime | timedelta | None) -> None:
        self.retry_after = retry_after
        super().__init__("Bird Buddy asked Inky to slow down; try again later")


_SESSION_INVALID: Final = "Bird Buddy session is invalid; run birdbuddy login again"


@dataclass(frozen=True)
class BirdBuddyAuthState:
    authorization_confirmed_at: str
    feeder: BirdBuddyFeeder
    refresh_token: str
    # The last token Bird Buddy accepted, kept for one retry when the current
    # token gets HTTP 401 or 403. Absent in state written by earlier releases.
    previous_refresh_token: str | None = None
    # The current access token and when Inky stops using it. Absent when the
    # token carried no readable expiry, and in state from earlier releases.
    access_token: str | None = None
    access_token_expires_at: str | None = None


@dataclass(frozen=True)
class PostcardSpecies:
    species_id: str
    common_name: str
    scientific_name: str


@dataclass(frozen=True)
class BirdBuddyPostcard:
    postcard_id: str
    observed_at: str
    species: tuple[PostcardSpecies, ...]
    media_ids: tuple[str, ...] = ()
    complete: bool = True
    # Species set from the owner's confirmed history rather than the feed.
    owner_confirmed: bool = False


@dataclass(frozen=True)
class ConfirmedSpeciesEvidence:
    species: PostcardSpecies
    observed_at: str
    source: str


@dataclass(frozen=True)
class _ConfirmedMediaRecord:
    media_id: str
    media_type: str
    observed_at: str
    source: str
    species: tuple[PostcardSpecies, ...]


@dataclass(frozen=True)
class ArchivedSpecies:
    species_id: str
    common_name: str
    scientific_name: str
    detection_count: int
    latest_detection_at: str


@dataclass(frozen=True)
class ArchivedPostcardLink:
    observed_at: str
    media_ids: tuple[str, ...]
    species_ids: tuple[str, ...]


@dataclass
class FeederHistory:
    history_started_at: str
    earliest_initial_feed_at: str | None
    last_successful_sync_at: str | None
    postcards: dict[str, BirdBuddyPostcard]
    archived_species: dict[str, ArchivedSpecies]
    confirmed_species: dict[tuple[str, str], ConfirmedSpeciesEvidence]
    archived_postcards: dict[tuple[str, ...], ArchivedPostcardLink] = field(default_factory=dict)
    archived_unlinked_latest: dict[str, str] = field(default_factory=dict)
    # When the full confirmed history was last read, and whether that read
    # included manual sightings. Absent in history from earlier releases.
    confirmed_history_checked_at: str | None = None
    confirmed_history_manual_sightings: bool | None = None
    confirmed_history_complete: bool | None = None


@dataclass(frozen=True)
class BirdBuddySyncStats:
    pages: int
    postcards_processed: int
    accepted_detections: int
    ignored_postcards: int
    duplicate_postcards: int
    reclassified_postcards: int
    history_started_at: str
    earliest_initial_feed_at: str | None
    last_successful_sync_at: str
    confirmed_pages: int = 0
    confirmed_records_processed: int = 0
    confirmed_records_accepted: int = 0
    manual_records_accepted: int = 0
    confirmed_records_ignored: int = 0
    confirmed_records_skipped: int = 0
    confirmed_history_complete: bool = True
    confirmed_history_checked: bool = True
    confirmed_history_checked_at: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "pages": self.pages,
            "postcards_processed": self.postcards_processed,
            "accepted_detections": self.accepted_detections,
            "ignored_postcards": self.ignored_postcards,
            "duplicate_postcards": self.duplicate_postcards,
            "reclassified_postcards": self.reclassified_postcards,
            "history_started_at": self.history_started_at,
            "earliest_initial_feed_at": self.earliest_initial_feed_at,
            "last_successful_sync_at": self.last_successful_sync_at,
            "confirmed_pages": self.confirmed_pages,
            "confirmed_records_processed": self.confirmed_records_processed,
            "confirmed_records_accepted": self.confirmed_records_accepted,
            "manual_records_accepted": self.manual_records_accepted,
            "confirmed_records_ignored": self.confirmed_records_ignored,
            "confirmed_records_skipped": self.confirmed_records_skipped,
            "confirmed_history_complete": self.confirmed_history_complete,
            "confirmed_history_checked": self.confirmed_history_checked,
            "confirmed_history_checked_at": self.confirmed_history_checked_at,
        }


@dataclass(frozen=True)
class BirdBuddySyncResult:
    species: list[BirdBuddySpecies]
    stats: BirdBuddySyncStats


@dataclass(frozen=True)
class _HistoryUpdate:
    history: FeederHistory
    duplicate_postcards: int
    reclassified_postcards: int


@dataclass(frozen=True)
class _ConfirmedHistoryFetch:
    evidence: list[ConfirmedSpeciesEvidence]
    pages: int
    records_processed: int
    records_accepted: int
    manual_records_accepted: int
    records_ignored: int
    species_by_media: dict[str, tuple[PostcardSpecies, ...]] = field(default_factory=dict)
    # Unrecognised records, or a history longer than the page bound, make the
    # snapshot partial: it may add or correct evidence but not remove any.
    records_skipped: int = 0
    complete: bool = True


def _auth_path(state_dir: Path) -> Path:
    return state_dir / "birdbuddy-auth.json"


def _history_path(state_dir: Path) -> Path:
    return state_dir / "birdbuddy-detections.json"


def _previous_history_path(state_dir: Path) -> Path:
    return state_dir / "birdbuddy-detections.json.previous"


def _backoff_path(state_dir: Path) -> Path:
    return state_dir / "birdbuddy-backoff.json"


@contextmanager
def _state_errors() -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        raise DataSourceError(
            "Bird Buddy could not use its state folder. Check its permissions and free space."
        ) from exc


@contextmanager
def _auth_lock(state_dir: Path) -> Iterator[None]:
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "birdbuddy-auth.lock").open("a+") as handle:
        lock_wait.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _history_lock(state_dir: Path) -> Iterator[None]:
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "birdbuddy-detections.lock").open("a+") as handle:
        lock_wait.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _sync_lock(state_dir: Path) -> Iterator[None]:
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "birdbuddy-sync.lock").open("a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise _SyncBusyError("Another Bird Buddy detection sync is already running") from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _require_private_file(path: Path, label: str) -> None:
    if path.is_symlink():
        raise DataSourceError(f"Refusing symlinked {label} state: {path.name}")
    permissions = stat.S_IMODE(path.stat().st_mode)
    if permissions & 0o077:
        raise DataSourceError(f"{label} state must use mode 0600: {path.name}")


def _read_json_object(path: Path, label: str) -> dict[str, object]:
    _require_private_file(path, label)
    try:
        value: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DataSourceError(f"Invalid {label} state: {path.name}") from exc
    if not isinstance(value, dict):
        raise DataSourceError(f"Invalid {label} state: {path.name}")
    return value


def _nonempty_string(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _parse_feeder(value: object) -> BirdBuddyFeeder | None:
    if not isinstance(value, dict):
        return None
    feeder_id = _nonempty_string(value.get("id"))
    name = _nonempty_string(value.get("name"))
    typename = _nonempty_string(value.get("__typename"))
    if (
        feeder_id is None
        or name is None
        or typename
        not in {
            "FeederForMember",
            "FeederForOwner",
        }
    ):
        return None
    return BirdBuddyFeeder(
        feeder_id=feeder_id,
        name=name,
        role="member" if typename == "FeederForMember" else "owner",
    )


def _graphql_data(payload: object, operation: str) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise DataSourceError(f"Bird Buddy {operation} response was not an object")
    errors = payload.get("errors")
    if isinstance(errors, list) and errors:
        raise _GraphQLRejectedError(f"Bird Buddy {operation} failed")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise DataSourceError(f"Bird Buddy {operation} response did not include data")
    return data


def _graphql_request(
    query: str,
    variables: dict[str, object],
    operation: str,
    *,
    access_token: str | None = None,
) -> dict[str, object]:
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else None
    try:
        payload = post_json(
            BIRDBUDDY_GRAPHQL_URL,
            {"query": query, "variables": variables},
            headers=headers,
            error_label="Bird Buddy API",
        )
    except DataSourceError as exc:
        cause = exc.__cause__
        if isinstance(cause, HTTPError) and cause.code == 429:
            hint = cause.headers.get("Retry-After") if cause.headers is not None else None
            raise _ThrottledError(_retry_after(hint)) from exc
        raise
    return _graphql_data(payload, operation)


def _retry_after(value: object) -> datetime | timedelta | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.isascii() and text.isdigit():
        limit = int(THROTTLE_HINT_LIMIT.total_seconds())
        return timedelta(seconds=min(int(text), limit) if len(text) <= 9 else limit)
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    return when.astimezone(UTC) if when.tzinfo is not None else None


def _access_token_expiry(access_token: str, issued: datetime) -> datetime | None:
    """Read the token's own expiry claim; None when it has no readable one."""
    parts = access_token.split(".")
    if len(parts) != 3:
        return None
    try:
        claims: object = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError:
        return None
    expiry = claims.get("exp") if isinstance(claims, dict) else None
    if not isinstance(expiry, int | float) or isinstance(expiry, bool):
        return None
    try:
        expires = datetime.fromtimestamp(expiry, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return min(expires, issued + ACCESS_TOKEN_MAX_REUSE)


def _with_access_token(
    state: BirdBuddyAuthState, access_token: str | None, issued: datetime
) -> BirdBuddyAuthState:
    expires = _access_token_expiry(access_token, issued) if access_token is not None else None
    if access_token is None or expires is None or expires - ACCESS_TOKEN_RENEWAL_MARGIN <= issued:
        return replace(state, access_token=None, access_token_expires_at=None)
    return replace(
        state,
        access_token=access_token,
        access_token_expires_at=expires.replace(microsecond=0).isoformat(),
    )


def _usable_access_token(state: BirdBuddyAuthState, current: datetime) -> str | None:
    expires = parse_utc_timestamp(state.access_token_expires_at)
    if state.access_token is None or expires is None:
        return None
    return state.access_token if current + ACCESS_TOKEN_RENEWAL_MARGIN < expires else None


def _authenticate(email: str, password: str) -> tuple[str, str, list[BirdBuddyFeeder]]:
    data = _graphql_request(
        _SIGN_IN,
        {"input": {"email": email, "password": password}},
        "authentication",
    )
    result = data.get("authEmailSignIn")
    if not isinstance(result, dict) or result.get("__typename") != "Auth":
        raise DataSourceError("Bird Buddy authentication failed")
    access_token = _nonempty_string(result.get("accessToken"))
    refresh_token = _nonempty_string(result.get("refreshToken"))
    me = result.get("me")
    feeder_values = me.get("feeders") if isinstance(me, dict) else None
    if access_token is None or refresh_token is None or not isinstance(feeder_values, list):
        raise DataSourceError("Bird Buddy authentication response was incomplete")
    feeders = [feeder for value in feeder_values if (feeder := _parse_feeder(value)) is not None]
    if not feeders:
        raise DataSourceError("Bird Buddy account has no accessible feeders")
    return access_token, refresh_token, feeders


def _select_feeder(feeders: list[BirdBuddyFeeder], feeder_id: str | None) -> BirdBuddyFeeder:
    if feeder_id is None:
        if len(feeders) == 1:
            return feeders[0]
        raise BirdBuddyFeederSelectionRequiredError(feeders)
    selected = next((feeder for feeder in feeders if feeder.feeder_id == feeder_id), None)
    if selected is None:
        raise DataSourceError("Selected Bird Buddy feeder is not accessible to this account")
    return selected


def _auth_payload(state: BirdBuddyAuthState) -> dict[str, object]:
    return {
        "schema_version": AUTH_SCHEMA_VERSION,
        "authorization_confirmed_at": state.authorization_confirmed_at,
        "feeder": {
            "id": state.feeder.feeder_id,
            "name": state.feeder.name,
            "role": state.feeder.role,
        },
        "refresh_token": state.refresh_token,
        **(
            {"previous_refresh_token": state.previous_refresh_token}
            if state.previous_refresh_token is not None
            else {}
        ),
        **(
            {
                "access_token": state.access_token,
                "access_token_expires_at": state.access_token_expires_at,
            }
            if state.access_token is not None and state.access_token_expires_at is not None
            else {}
        ),
    }


def _read_auth_state(state_dir: Path) -> BirdBuddyAuthState:
    path = _auth_path(state_dir)
    if path.is_symlink():
        raise DataSourceError(f"Refusing symlinked Bird Buddy authentication state: {path.name}")
    if not path.exists():
        raise DataSourceError("Bird Buddy is not authenticated; run birdbuddy login")
    value = _read_json_object(path, "Bird Buddy authentication")
    if value.get("schema_version") != AUTH_SCHEMA_VERSION:
        raise DataSourceError("Unsupported Bird Buddy authentication state schema")
    authorization_confirmed_at = _nonempty_string(value.get("authorization_confirmed_at"))
    refresh_token = _nonempty_string(value.get("refresh_token"))
    raw_previous = value.get("previous_refresh_token")
    previous_refresh_token = _nonempty_string(raw_previous)
    feeder_value = value.get("feeder")
    if isinstance(feeder_value, dict):
        feeder = BirdBuddyFeeder(
            feeder_id=_nonempty_string(feeder_value.get("id")) or "",
            name=_nonempty_string(feeder_value.get("name")) or "",
            role=_nonempty_string(feeder_value.get("role")) or "",
        )
    else:
        feeder = BirdBuddyFeeder("", "", "")
    if (
        authorization_confirmed_at is None
        or parse_utc_timestamp(authorization_confirmed_at) is None
        or refresh_token is None
        or (raw_previous is not None and previous_refresh_token is None)
        or not feeder.feeder_id
        or not feeder.name
        or feeder.role not in {"member", "owner"}
    ):
        raise DataSourceError("Invalid Bird Buddy authentication state")
    # A damaged saved access token is only a lost shortcut: renew instead.
    access_token = _nonempty_string(value.get("access_token"))
    access_token_expires_at = _nonempty_string(value.get("access_token_expires_at"))
    if access_token is None or parse_utc_timestamp(access_token_expires_at) is None:
        access_token = access_token_expires_at = None
    return BirdBuddyAuthState(
        authorization_confirmed_at,
        feeder,
        refresh_token,
        previous_refresh_token,
        access_token,
        access_token_expires_at,
    )


def login_birdbuddy(
    state_dir: Path,
    *,
    email: str,
    password: str,
    authorization_confirmed: bool,
    feeder_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, object]:
    if not authorization_confirmed:
        raise DataSourceError("Bird Buddy authorized-access confirmation is required")
    if not email.strip() or not password:
        raise DataSourceError("Bird Buddy email and password are required")
    access_token, refresh_token, feeders = _authenticate(email.strip(), password)
    feeder = _select_feeder(feeders, feeder_id)
    current = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    confirmed_at = current.isoformat()
    state = _with_access_token(
        BirdBuddyAuthState(confirmed_at, feeder, refresh_token), access_token, current
    )
    with _state_errors(), _auth_lock(state_dir):
        write_json_atomic(_auth_path(state_dir), _auth_payload(state), mode=0o600)
    return {
        "authenticated": True,
        "authorization_confirmed_at": confirmed_at,
        "feeder": {
            "id": feeder.feeder_id,
            "name": feeder.name,
            "role": feeder.role,
        },
        "least_privilege_guest": feeder.role == "member",
    }


def logout_birdbuddy(state_dir: Path) -> dict[str, object]:
    with _state_errors():
        with _auth_lock(state_dir):
            path = _auth_path(state_dir)
            if path.is_symlink():
                raise DataSourceError(
                    f"Refusing symlinked Bird Buddy authentication state: {path.name}"
                )
            removed = path.exists()
            if removed:
                _require_private_file(path, "Bird Buddy authentication")
                path.unlink()
        history_preserved = _history_path(state_dir).exists()
    return {
        "authenticated": False,
        "local_authentication_removed": removed,
        "history_preserved": history_preserved,
        "remote_token_revoked": False,
    }


def _refresh_access_token(refresh_token: str) -> tuple[str, str]:
    try:
        data = _graphql_request(
            _REFRESH_TOKEN,
            {"input": {"token": refresh_token}},
            "token refresh",
        )
    except _GraphQLRejectedError as exc:
        # The API gives no typed reason and this may be a temporary refusal,
        # so it neither claims the session is gone nor tries an older token.
        raise DataSourceError(
            "Bird Buddy did not renew the sign-in. If this continues, run birdbuddy login again"
        ) from exc
    except DataSourceError as exc:
        if isinstance(exc.__cause__, HTTPError) and exc.__cause__.code in {401, 403}:
            raise _RefreshRejectedError(_SESSION_INVALID) from exc
        raise
    tokens = data.get("authRefreshToken")
    access_token = _nonempty_string(tokens.get("accessToken")) if isinstance(tokens, dict) else None
    replacement = _nonempty_string(tokens.get("refreshToken")) if isinstance(tokens, dict) else None
    if access_token is None or replacement is None:
        raise DataSourceError("Bird Buddy returned an incomplete sign-in renewal; try again later")
    return access_token, replacement


def _renew_session(state: BirdBuddyAuthState) -> tuple[str, str, str]:
    """Return access token, replacement and the refresh token Bird Buddy accepted."""
    try:
        access_token, replacement = _refresh_access_token(state.refresh_token)
    except _RefreshRejectedError as rejection:
        previous = state.previous_refresh_token
        if previous is None or previous == state.refresh_token:
            raise
        # One retry covers a renewal Bird Buddy did not complete. It runs only
        # after a typed refusal of the current token, because sending a rotated
        # token can make a server revoke the whole sign-in. A second refusal
        # reports the current token's failure.
        try:
            access_token, replacement = _refresh_access_token(previous)
        except _RefreshRejectedError:
            raise rejection from rejection.__cause__
        return access_token, replacement, previous
    return access_token, replacement, state.refresh_token


def _session_access_token(
    state_dir: Path, current: datetime, *, refused: str | None = None
) -> tuple[str, BirdBuddyFeeder, bool]:
    """Return an access token, the feeder and whether the token was a saved one."""
    with _auth_lock(state_dir):
        state = _read_auth_state(state_dir)
        saved = _usable_access_token(state, current)
        if saved is not None and saved != refused:
            # Another sync may have renewed after this one read the refused token.
            return saved, state.feeder, True
        if refused is not None and state.access_token == refused:
            # Forget a token Bird Buddy refused before renewing, so a failed
            # renewal does not leave it to be tried again next cycle.
            state = replace(state, access_token=None, access_token_expires_at=None)
            write_json_atomic(_auth_path(state_dir), _auth_payload(state), mode=0o600)
        access_token, replacement, used_token = _renew_session(state)
        renewed = _with_access_token(
            BirdBuddyAuthState(
                state.authorization_confirmed_at,
                state.feeder,
                replacement,
                used_token,
            ),
            access_token,
            current,
        )
        try:
            write_json_atomic(_auth_path(state_dir), _auth_payload(renewed), mode=0o600)
        except OSError as exc:
            raise DataSourceError(
                "Bird Buddy renewed the sign-in, but Inky could not save it. Check the state "
                "folder's permissions and free space; if the next sync fails, run birdbuddy "
                "login again"
            ) from exc
    return access_token, state.feeder, False


def _access_refused(exc: DataSourceError) -> bool:
    cause = exc.__cause__
    return isinstance(exc, _GraphQLRejectedError) or (
        isinstance(cause, HTTPError) and cause.code in {401, 403}
    )


def _backoff_until(state_dir: Path, current: datetime) -> tuple[datetime | None, int]:
    """Read the saved throttling wait; an unreadable or implausible record means no wait."""
    path = _backoff_path(state_dir)
    if not path.exists() and not path.is_symlink():
        return None, 0
    try:
        value = read_private_json(path, maximum=4096)
    except DataSourceError:
        return None, 0
    if not isinstance(value, dict) or value.get("schema_version") != BACKOFF_SCHEMA_VERSION:
        return None, 0
    until = parse_utc_timestamp(value.get("not_before"))
    failures = value.get("failures")
    if (
        until is None
        or until > current + THROTTLE_HINT_LIMIT
        or not isinstance(failures, int)
        or isinstance(failures, bool)
    ):
        return None, 0
    return until, max(failures, 0)


def _record_throttling(
    state_dir: Path, current: datetime, hint: datetime | timedelta | None
) -> datetime:
    _, failures = _backoff_until(state_dir, current)
    failures += 1
    default = min(THROTTLE_FIRST_WAIT * 2 ** min(failures - 1, 16), THROTTLE_MAX_WAIT)
    if isinstance(hint, timedelta):
        until = current + min(max(hint, timedelta(minutes=1)), THROTTLE_HINT_LIMIT)
    elif isinstance(hint, datetime):
        until = min(max(hint, current + timedelta(minutes=1)), current + THROTTLE_HINT_LIMIT)
    else:
        until = current + default
    until = until.replace(microsecond=0)
    # A state folder that cannot take the record must not hide the throttling.
    with suppress(OSError):
        write_json_atomic(
            _backoff_path(state_dir),
            {
                "schema_version": BACKOFF_SCHEMA_VERSION,
                "not_before": until.isoformat(),
                "failures": failures,
            },
            mode=0o600,
        )
    return until


def _slow_down(until: datetime) -> DataSourceError:
    return DataSourceError(
        f"Bird Buddy asked Inky to slow down; Inky will try again after {until.isoformat()}"
    )


def _confirmed_history_due(
    history: FeederHistory | None, current: datetime, *, include_manual_sightings: bool
) -> bool:
    if history is None or history.confirmed_history_manual_sightings != include_manual_sightings:
        return True
    checked = parse_utc_timestamp(history.confirmed_history_checked_at)
    if checked is None:
        return True
    return not timedelta(0) <= current - checked < BIRDBUDDY_CONFIRMED_HISTORY_INTERVAL


def _feeder_id(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    if _nonempty_string(value.get("__typename")) not in _FEEDER_REFERENCE_TYPES:
        return None
    return _nonempty_string(value.get("id"))


def _parse_postcard(
    value: object,
    selected_feeder_id: str,
    selected_sighting_type: str | None = None,
) -> BirdBuddyPostcard | None:
    if not isinstance(value, dict) or value.get("__typename") != "FeedItemNewPostcard":
        return None
    postcard_id = _nonempty_string(value.get("id"))
    observed = parse_utc_timestamp(value.get("createdAt"))
    if (
        postcard_id is None
        or observed is None
        or _feeder_id(value.get("feeder")) != selected_feeder_id
    ):
        return None
    observed_at = observed.replace(microsecond=0).isoformat()
    media_values = value.get("medias")
    media_ids: set[str] = set()
    media_complete = isinstance(media_values, list)
    if isinstance(media_values, list):
        for media in media_values:
            media_id = _nonempty_string(media.get("id")) if isinstance(media, dict) else None
            media_type = (
                _nonempty_string(media.get("__typename")) if isinstance(media, dict) else None
            )
            if media_id is None or media_type is None:
                media_complete = False
                continue
            media_ids.add(media_id)
        if not media_ids:
            media_complete = False
    sorted_media_ids = tuple(sorted(media_ids))
    preview = value.get("sightingReportPreview")
    sightings = preview.get("sightings") if isinstance(preview, dict) else None
    if not isinstance(sightings, list):
        # A missing preview is an incomplete response, not an explicit
        # withdrawal. Ignore it so a transient schema/backend response cannot
        # delete a previously retained classification during reconciliation.
        return BirdBuddyPostcard(
            postcard_id,
            observed_at,
            (),
            media_ids=sorted_media_ids,
            complete=False,
        )
    confidence_level = _nonempty_string(value.get("inferenceConfidenceLevel"))
    if confidence_level is None:
        return BirdBuddyPostcard(
            postcard_id,
            observed_at,
            (),
            media_ids=sorted_media_ids,
            complete=False,
        )
    if confidence_level not in _KNOWN_CONFIDENCE_LEVELS:
        # An unrecognised level may be a server-side rename of a confident
        # result; it must not withdraw a retained classification.
        return BirdBuddyPostcard(
            postcard_id,
            observed_at,
            (),
            media_ids=sorted_media_ids,
            complete=False,
        )
    # An empty species tuple is a reconciliation tombstone. It lets a complete
    # feed refresh remove a previously accepted classification without storing
    # low-confidence or non-bird results in detection history.
    if confidence_level != _HIGH_CONFIDENCE:
        return BirdBuddyPostcard(
            postcard_id,
            observed_at,
            (),
            media_ids=sorted_media_ids,
            complete=media_complete,
        )
    species: dict[str, PostcardSpecies] = {}
    incomplete_recognized_sighting = False
    for sighting in sightings:
        if not isinstance(sighting, dict):
            incomplete_recognized_sighting = True
            continue
        typename = _nonempty_string(sighting.get("__typename"))
        if typename is None:
            incomplete_recognized_sighting = True
            continue
        if typename not in {
            "SightingRecognizedBird",
            "SightingRecognizedBirdUnlocked",
        }:
            continue
        # Each private-API query can select fields for only one union member.
        # The complementary member therefore has a typename but no species in
        # this response; its own query variant validates it independently.
        if selected_sighting_type is not None and typename != selected_sighting_type:
            continue
        species_value = sighting.get("species")
        if not isinstance(species_value, dict) or species_value.get("__typename") != "SpeciesBird":
            incomplete_recognized_sighting = True
            continue
        species_id = _nonempty_string(species_value.get("id"))
        common_name = _nonempty_string(species_value.get("name"))
        scientific_name = _nonempty_string(species_value.get("scientificName"))
        if species_id is None or common_name is None or scientific_name is None:
            incomplete_recognized_sighting = True
            continue
        parsed_species = PostcardSpecies(species_id, common_name, scientific_name)
        existing_species = species.get(species_id)
        if existing_species is not None and existing_species != parsed_species:
            incomplete_recognized_sighting = True
            continue
        species[species_id] = parsed_species
    if not species:
        return BirdBuddyPostcard(
            postcard_id,
            observed_at,
            (),
            media_ids=sorted_media_ids,
            complete=media_complete and not incomplete_recognized_sighting,
        )
    return BirdBuddyPostcard(
        postcard_id,
        observed_at,
        tuple(sorted(species.values(), key=lambda item: item.species_id)),
        media_ids=sorted_media_ids,
        complete=media_complete and not incomplete_recognized_sighting,
    )


def _fetch_postcard_variant(
    access_token: str,
    feeder_id: str,
    query: str,
    sighting_type: str | None = None,
    *,
    raw_postcards: dict[str, tuple[str | None, BirdBuddyPostcard | None, str | None]] | None = None,
) -> tuple[list[BirdBuddyPostcard], int, int, int]:
    postcards: dict[str, BirdBuddyPostcard] = {}
    raw_records = raw_postcards if raw_postcards is not None else {}
    after: str | None = None
    seen_cursors: set[str] = set()
    pages = 0
    processed = 0
    ignored = 0
    while True:
        if pages >= BIRDBUDDY_MAX_FEED_PAGES:
            raise DataSourceError("Bird Buddy feed exceeded the safe pagination limit")
        variables: dict[str, object] = {"first": BIRDBUDDY_PAGE_SIZE}
        if after is not None:
            variables["after"] = after
        data = _graphql_request(
            query,
            variables,
            "feed query",
            access_token=access_token,
        )
        me = data.get("me")
        feed = me.get("feed") if isinstance(me, dict) else None
        edges = feed.get("edges") if isinstance(feed, dict) else None
        page_info = feed.get("pageInfo") if isinstance(feed, dict) else None
        if not isinstance(edges, list) or not isinstance(page_info, dict):
            raise DataSourceError("Bird Buddy feed response was incomplete")
        pages += 1
        for edge in edges:
            processed += 1
            node = edge.get("node") if isinstance(edge, dict) else None
            postcard = _parse_postcard(node, feeder_id, sighting_type)
            raw_id = _nonempty_string(node.get("id")) if isinstance(node, dict) else None
            confidence = (
                _nonempty_string(node.get("inferenceConfidenceLevel"))
                if isinstance(node, dict)
                else None
            )
            if raw_id is not None:
                previous = raw_records.get(raw_id)
                if previous is not None and postcard is not None and previous[1] is not None:
                    previous_variant, previous_postcard, previous_confidence = previous
                    if previous_confidence != confidence:
                        raise DataSourceError(
                            "Bird Buddy returned inconsistent postcard confidence levels"
                        )
                    if previous_variant == sighting_type and previous_postcard != postcard:
                        raise DataSourceError(
                            "Bird Buddy feed returned conflicting duplicate postcards"
                        )
                # A postcard that is malformed (or another feeder's) in any copy
                # stays marked, so the sync can neither add nor withdraw it.
                malformed = postcard is None or (previous is not None and previous[1] is None)
                raw_records[raw_id] = (sighting_type, None if malformed else postcard, confidence)
            if postcard is None:
                ignored += 1
            else:
                existing = postcards.get(postcard.postcard_id)
                if existing is not None and existing != postcard:
                    raise DataSourceError(
                        "Bird Buddy feed returned conflicting duplicate postcards"
                    )
                postcards[postcard.postcard_id] = postcard
                if not postcard.complete or not postcard.species:
                    ignored += 1
        has_next = page_info.get("hasNextPage")
        if has_next is False:
            break
        if has_next is not True:
            raise DataSourceError("Bird Buddy feed response had invalid pagination state")
        cursor = _nonempty_string(page_info.get("endCursor"))
        if cursor is None or cursor in seen_cursors:
            raise DataSourceError("Bird Buddy feed returned a repeated pagination cursor")
        seen_cursors.add(cursor)
        after = cursor
    return list(postcards.values()), pages, processed, ignored


def _merge_postcard_variants(
    postcards: dict[str, BirdBuddyPostcard], incoming: BirdBuddyPostcard
) -> None:
    existing = postcards.get(incoming.postcard_id)
    if existing is None:
        postcards[incoming.postcard_id] = incoming
        return
    if existing.observed_at != incoming.observed_at:
        raise DataSourceError("Bird Buddy returned inconsistent postcard timestamps")
    species = {item.species_id: item for item in existing.species}
    for item in incoming.species:
        existing_species = species.get(item.species_id)
        if existing_species is not None and existing_species != item:
            raise DataSourceError("Bird Buddy returned conflicting species identities")
        species[item.species_id] = item
    media_ids_match = existing.media_ids == incoming.media_ids
    postcards[incoming.postcard_id] = BirdBuddyPostcard(
        existing.postcard_id,
        existing.observed_at,
        tuple(sorted(species.values(), key=lambda item: item.species_id)),
        media_ids=tuple(sorted(set(existing.media_ids) | set(incoming.media_ids))),
        complete=existing.complete and incoming.complete and media_ids_match,
    )


def _fetch_postcards(
    access_token: str,
    feeder_id: str,
) -> tuple[list[BirdBuddyPostcard], int, int, int]:
    postcards: dict[str, BirdBuddyPostcard] = {}
    raw_postcards: dict[str, tuple[str | None, BirdBuddyPostcard | None, str | None]] = {}
    variant_counts: dict[str, int] = {}
    total_pages = 0
    processed_per_variant: list[int] = []
    for query, sighting_type in zip(
        _FEED_QUERIES,
        _FEED_SIGHTING_TYPES,
        strict=True,
    ):
        incoming, pages, processed, _ = _fetch_postcard_variant(
            access_token,
            feeder_id,
            query,
            sighting_type,
            raw_postcards=raw_postcards,
        )
        total_pages += pages
        processed_per_variant.append(processed)
        for postcard in incoming:
            _merge_postcard_variants(postcards, postcard)
            variant_counts[postcard.postcard_id] = variant_counts.get(postcard.postcard_id, 0) + 1
    processed = max(processed_per_variant, default=0)
    malformed_ids = {raw_id for raw_id, (_, parsed, _) in raw_postcards.items() if parsed is None}
    complete_postcards = [
        postcard
        for postcard in postcards.values()
        if postcard.complete
        and postcard.postcard_id not in malformed_ids
        and variant_counts[postcard.postcard_id] == len(_FEED_QUERIES)
    ]
    accepted_postcards = sum(bool(postcard.species) for postcard in complete_postcards)
    ignored = max(0, processed - accepted_postcards)
    return complete_postcards, total_pages, processed, ignored


def _parse_confirmed_evidence(
    value: object,
    selected_feeder_id: str,
    *,
    include_manual_sightings: bool,
) -> _ConfirmedMediaRecord | None:
    if not isinstance(value, dict):
        raise DataSourceError("Bird Buddy confirmed history record was incomplete")
    origin = _nonempty_string(value.get("origin"))
    feeder_id = _feeder_id(value.get("feeder"))
    if origin == "POSTCARD":
        if feeder_id is None:
            raise DataSourceError("Bird Buddy confirmed history record was incomplete")
        if feeder_id != selected_feeder_id:
            return None
        source = _CONFIRMED_FEEDER_SOURCE
    elif origin == "CUSTOM_ID" and include_manual_sightings:
        source = _CONFIRMED_MANUAL_SOURCE
    elif origin in {"CUSTOM_ID", "WATCHING"}:
        return None
    else:
        raise DataSourceError("Bird Buddy confirmed history record had an unsupported origin")
    media = value.get("media")
    media_type = _nonempty_string(media.get("__typename")) if isinstance(media, dict) else None
    created_at = media.get("createdAt") if isinstance(media, dict) else None
    media_id = _nonempty_string(media.get("id")) if isinstance(media, dict) else None
    observed = parse_utc_timestamp(created_at)
    species_values = value.get("species")
    if (
        media_type is None
        or media_id is None
        or observed is None
        or not isinstance(species_values, list)
    ):
        raise DataSourceError("Bird Buddy confirmed history record was incomplete")
    observed_at = observed.astimezone(UTC).replace(microsecond=0).isoformat()
    species: dict[str, PostcardSpecies] = {}
    for item in species_values:
        if not isinstance(item, dict):
            raise DataSourceError("Bird Buddy confirmed history record was incomplete")
        species_type = _nonempty_string(item.get("__typename"))
        if species_type is None:
            raise DataSourceError("Bird Buddy confirmed history record was incomplete")
        if species_type != "SpeciesBird":
            continue
        species_id = _nonempty_string(item.get("id"))
        common_name = _nonempty_string(item.get("name"))
        scientific_name = _nonempty_string(item.get("scientificName"))
        if species_id is None or common_name is None or scientific_name is None:
            raise DataSourceError("Bird Buddy confirmed history record was incomplete")
        parsed_species = PostcardSpecies(species_id, common_name, scientific_name)
        existing_species = species.get(species_id)
        if existing_species is not None and existing_species != parsed_species:
            raise DataSourceError(
                "Bird Buddy confirmed history returned conflicting species identities"
            )
        species[species_id] = parsed_species
    return _ConfirmedMediaRecord(
        media_id,
        media_type,
        observed_at,
        source,
        tuple(sorted(species.values(), key=lambda candidate: candidate.species_id)),
    )


def _fetch_confirmed_history(
    access_token: str,
    feeder_id: str,
    *,
    include_manual_sightings: bool,
) -> _ConfirmedHistoryFetch:
    evidence: dict[tuple[str, str], ConfirmedSpeciesEvidence] = {}
    records_by_media: dict[str, _ConfirmedMediaRecord] = {}
    species_identities: dict[str, PostcardSpecies] = {}
    after: str | None = None
    seen_cursors: set[str] = set()
    pages = 0
    processed = 0
    accepted_records = 0
    accepted_manual_records = 0
    skipped_records = 0
    complete = True
    while True:
        if pages >= BIRDBUDDY_MAX_CONFIRMED_PAGES:
            complete = False
            break
        variables: dict[str, object] = {"first": BIRDBUDDY_PAGE_SIZE}
        if after is not None:
            variables["after"] = after
        data = _graphql_request(
            _CONFIRMED_HISTORY,
            variables,
            "confirmed history query",
            access_token=access_token,
        )
        me = data.get("me")
        connection = me.get("mediasOwned") if isinstance(me, dict) else None
        edges = connection.get("edges") if isinstance(connection, dict) else None
        page_info = connection.get("pageInfo") if isinstance(connection, dict) else None
        if not isinstance(edges, list) or not isinstance(page_info, dict):
            raise DataSourceError("Bird Buddy confirmed history response was incomplete")
        pages += 1
        for edge in edges:
            processed += 1
            node = edge.get("node") if isinstance(edge, dict) else None
            try:
                parsed = _parse_confirmed_evidence(
                    node,
                    feeder_id,
                    include_manual_sightings=include_manual_sightings,
                )
            except DataSourceError:
                skipped_records += 1
                complete = False
                continue
            if parsed is None:
                continue
            accepted_records += 1
            if parsed.source == _CONFIRMED_MANUAL_SOURCE:
                accepted_manual_records += 1
            existing_record = records_by_media.get(parsed.media_id)
            if existing_record is not None and existing_record != parsed:
                raise DataSourceError(
                    "Bird Buddy confirmed history returned conflicting media records"
                )
            records_by_media[parsed.media_id] = parsed
            for species in parsed.species:
                existing_identity = species_identities.get(species.species_id)
                if existing_identity is not None and existing_identity != species:
                    raise DataSourceError(
                        "Bird Buddy confirmed history returned conflicting species identities"
                    )
                species_identities[species.species_id] = species
                item = ConfirmedSpeciesEvidence(
                    species,
                    parsed.observed_at,
                    parsed.source,
                )
                key = (item.source, item.species.species_id)
                existing = evidence.get(key)
                if (
                    existing is None
                    or _newest_timestamp(existing.observed_at, item.observed_at) == item.observed_at
                ):
                    evidence[key] = item
        has_next = page_info.get("hasNextPage")
        if has_next is False:
            break
        if has_next is not True:
            raise DataSourceError(
                "Bird Buddy confirmed history response had invalid pagination state"
            )
        cursor = _nonempty_string(page_info.get("endCursor"))
        if cursor is None or cursor in seen_cursors:
            raise DataSourceError(
                "Bird Buddy confirmed history returned a repeated pagination cursor"
            )
        seen_cursors.add(cursor)
        after = cursor
    return _ConfirmedHistoryFetch(
        list(evidence.values()),
        pages,
        processed,
        accepted_records,
        accepted_manual_records,
        processed - accepted_records - skipped_records,
        {
            media_id: record.species
            for media_id, record in records_by_media.items()
            if record.source == _CONFIRMED_FEEDER_SOURCE
        },
        skipped_records,
        complete,
    )


def _parse_postcard_state(value: object) -> BirdBuddyPostcard:
    if not isinstance(value, dict):
        raise DataSourceError("Invalid Bird Buddy detection history")
    postcard_id = _nonempty_string(value.get("id"))
    observed_at = _nonempty_string(value.get("observed_at"))
    species_values = value.get("species")
    media_id_values = value.get("media_ids", [])
    if (
        postcard_id is None
        or observed_at is None
        or parse_utc_timestamp(observed_at) is None
        or not isinstance(species_values, list)
        or not isinstance(media_id_values, list)
    ):
        raise DataSourceError("Invalid Bird Buddy detection history")
    media_ids = tuple(
        media_id
        for item in media_id_values
        for media_id in [_nonempty_string(item)]
        if media_id is not None
    )
    if len(media_ids) != len(media_id_values) or len(set(media_ids)) != len(media_ids):
        raise DataSourceError("Invalid Bird Buddy detection history")
    species: list[PostcardSpecies] = []
    for item in species_values:
        if not isinstance(item, dict):
            raise DataSourceError("Invalid Bird Buddy detection history")
        species_id = _nonempty_string(item.get("id"))
        common_name = _nonempty_string(item.get("common_name"))
        scientific_name = _nonempty_string(item.get("scientific_name"))
        if species_id is None or common_name is None or scientific_name is None:
            raise DataSourceError("Invalid Bird Buddy detection history")
        species.append(PostcardSpecies(species_id, common_name, scientific_name))
    return BirdBuddyPostcard(
        postcard_id,
        observed_at,
        tuple(species),
        media_ids=tuple(sorted(media_ids)),
        owner_confirmed=value.get("owner_confirmed") is True,
    )


def _parse_archived_species(value: object, species_id: str) -> ArchivedSpecies:
    if not isinstance(value, dict):
        raise DataSourceError("Invalid Bird Buddy detection history")
    common_name = _nonempty_string(value.get("common_name"))
    scientific_name = _nonempty_string(value.get("scientific_name"))
    latest = _nonempty_string(value.get("latest_detection_at"))
    count = value.get("detection_count")
    if (
        common_name is None
        or scientific_name is None
        or latest is None
        or parse_utc_timestamp(latest) is None
        or not isinstance(count, int)
        or isinstance(count, bool)
        or count <= 0
    ):
        raise DataSourceError("Invalid Bird Buddy detection history")
    return ArchivedSpecies(species_id, common_name, scientific_name, count, latest)


def _parse_archived_postcard(value: object) -> ArchivedPostcardLink:
    if not isinstance(value, dict):
        raise DataSourceError("Invalid Bird Buddy detection history")
    observed_at = _nonempty_string(value.get("observed_at"))
    media_values = value.get("media_ids")
    species_values = value.get("species_ids")
    if (
        observed_at is None
        or parse_utc_timestamp(observed_at) is None
        or not isinstance(media_values, list)
        or not isinstance(species_values, list)
    ):
        raise DataSourceError("Invalid Bird Buddy detection history")
    media_ids = tuple(
        media_id
        for item in media_values
        for media_id in [_nonempty_string(item)]
        if media_id is not None
    )
    species_ids = tuple(
        species_id
        for item in species_values
        for species_id in [_nonempty_string(item)]
        if species_id is not None
    )
    if (
        not media_ids
        or len(media_ids) != len(media_values)
        or len(set(media_ids)) != len(media_ids)
        or len(species_ids) != len(species_values)
        or len(set(species_ids)) != len(species_ids)
    ):
        raise DataSourceError("Invalid Bird Buddy detection history")
    return ArchivedPostcardLink(
        observed_at,
        tuple(sorted(media_ids)),
        tuple(sorted(species_ids)),
    )


def _parse_confirmed_species(value: object) -> ConfirmedSpeciesEvidence:
    if not isinstance(value, dict):
        raise DataSourceError("Invalid Bird Buddy detection history")
    species_id = _nonempty_string(value.get("id"))
    common_name = _nonempty_string(value.get("common_name"))
    scientific_name = _nonempty_string(value.get("scientific_name"))
    observed_at = _nonempty_string(value.get("observed_at"))
    source = _nonempty_string(value.get("source"))
    if (
        species_id is None
        or common_name is None
        or scientific_name is None
        or observed_at is None
        or parse_utc_timestamp(observed_at) is None
        or source not in _CONFIRMED_SOURCES
    ):
        raise DataSourceError("Invalid Bird Buddy detection history")
    return ConfirmedSpeciesEvidence(
        PostcardSpecies(species_id, common_name, scientific_name),
        observed_at,
        source,
    )


@contextmanager
def _history_section(section: str) -> Iterator[None]:
    try:
        yield
    except DataSourceError as exc:
        raise DataSourceError(f"Invalid Bird Buddy detection history in {section}") from exc


def _parse_feeder_history(value: object) -> FeederHistory:
    if not isinstance(value, dict):
        raise DataSourceError("Invalid Bird Buddy detection history")
    history_started_at = _nonempty_string(value.get("history_started_at"))
    earliest = value.get("earliest_initial_feed_at")
    last_sync = value.get("last_successful_sync_at")
    postcard_values = value.get("postcards")
    archived_values = value.get("archived_species")
    archived_postcard_values = value.get("archived_postcards", [])
    archived_unlinked_values = value.get("archived_unlinked_latest")
    confirmed_values = value.get("confirmed_species", [])
    with _history_section("sync dates"):
        if (
            history_started_at is None
            or parse_utc_timestamp(history_started_at) is None
            or (earliest is not None and parse_utc_timestamp(earliest) is None)
            or (last_sync is not None and parse_utc_timestamp(last_sync) is None)
        ):
            raise DataSourceError("Invalid Bird Buddy detection history")
    with _history_section("postcards"):
        if not isinstance(postcard_values, list):
            raise DataSourceError("Invalid Bird Buddy detection history")
        parsed_postcards = [_parse_postcard_state(item) for item in postcard_values]
        postcards = {postcard.postcard_id: postcard for postcard in parsed_postcards}
    with _history_section("archived_species"):
        if not isinstance(archived_values, dict):
            raise DataSourceError("Invalid Bird Buddy detection history")
        archived = {
            species_id: _parse_archived_species(item, species_id)
            for species_id, item in archived_values.items()
            if isinstance(species_id, str)
        }
        if len(archived) != len(archived_values):
            raise DataSourceError("Invalid Bird Buddy detection history")
    with _history_section("archived_postcards"):
        if not isinstance(archived_postcard_values, list):
            raise DataSourceError("Invalid Bird Buddy detection history")
        archived_postcard_items = [
            _parse_archived_postcard(item) for item in archived_postcard_values
        ]
        archived_postcards = {item.media_ids: item for item in archived_postcard_items}
        if len(archived_postcards) != len(archived_postcard_items):
            raise DataSourceError("Invalid Bird Buddy detection history")
        linked_counts: dict[str, int] = {}
        for item in archived_postcards.values():
            for species_id in item.species_ids:
                linked_counts[species_id] = linked_counts.get(species_id, 0) + 1
        if any(
            species_id not in archived or count > archived[species_id].detection_count
            for species_id, count in linked_counts.items()
        ):
            raise DataSourceError("Invalid Bird Buddy detection history")
    with _history_section("archived_unlinked_latest"):
        if archived_unlinked_values is None:
            archived_unlinked_latest = {
                species_id: item.latest_detection_at
                for species_id, item in archived.items()
                if linked_counts.get(species_id, 0) < item.detection_count
            }
        else:
            if not isinstance(archived_unlinked_values, dict):
                raise DataSourceError("Invalid Bird Buddy detection history")
            archived_unlinked_latest = {
                species_id: timestamp
                for species_id, value in archived_unlinked_values.items()
                if isinstance(species_id, str)
                for timestamp in [_nonempty_string(value)]
                if timestamp is not None and parse_utc_timestamp(timestamp) is not None
            }
            expected_unlinked = {
                species_id
                for species_id, item in archived.items()
                if linked_counts.get(species_id, 0) < item.detection_count
            }
            if (
                len(archived_unlinked_latest) != len(archived_unlinked_values)
                or set(archived_unlinked_latest) != expected_unlinked
            ):
                raise DataSourceError("Invalid Bird Buddy detection history")
    with _history_section("confirmed_species"):
        if not isinstance(confirmed_values, list):
            raise DataSourceError("Invalid Bird Buddy detection history")
        confirmed_items = [_parse_confirmed_species(item) for item in confirmed_values]
        confirmed = {(item.source, item.species.species_id): item for item in confirmed_items}
        if len(confirmed) != len(confirmed_items):
            raise DataSourceError("Invalid Bird Buddy detection history")
    # Read cadence only: an unreadable value just means history is read again.
    checked_at = value.get("confirmed_history_checked_at")
    checked_manual = value.get("confirmed_history_manual_sightings")
    checked_complete = value.get("confirmed_history_complete")
    if parse_utc_timestamp(checked_at) is None or not isinstance(checked_manual, bool):
        checked_at = checked_manual = checked_complete = None
    return FeederHistory(
        history_started_at,
        earliest if isinstance(earliest, str) else None,
        last_sync if isinstance(last_sync, str) else None,
        postcards,
        archived,
        confirmed,
        archived_postcards,
        archived_unlinked_latest,
        checked_at if isinstance(checked_at, str) else None,
        checked_manual if isinstance(checked_manual, bool) else None,
        checked_complete if isinstance(checked_complete, bool) else None,
    )


def _read_history(state_dir: Path) -> dict[str, FeederHistory]:
    path = _history_path(state_dir)
    if path.is_symlink():
        raise DataSourceError(f"Refusing symlinked Bird Buddy detection state: {path.name}")
    if not path.exists():
        return {}
    value = _read_json_object(path, "Bird Buddy detection")
    if value.get("schema_version") != HISTORY_SCHEMA_VERSION:
        raise DataSourceError("Unsupported Bird Buddy detection history schema")
    feeders = value.get("feeders")
    if not isinstance(feeders, dict):
        raise DataSourceError("Invalid Bird Buddy detection history")
    histories = {
        feeder_id: _parse_feeder_history(history)
        for feeder_id, history in feeders.items()
        if isinstance(feeder_id, str) and feeder_id
    }
    if len(histories) != len(feeders):
        raise DataSourceError("Invalid Bird Buddy detection history")
    return histories


def _postcard_payload(postcard: BirdBuddyPostcard) -> dict[str, object]:
    return {
        "id": postcard.postcard_id,
        "observed_at": postcard.observed_at,
        "media_ids": list(postcard.media_ids),
        "species": [
            {
                "id": species.species_id,
                "common_name": species.common_name,
                "scientific_name": species.scientific_name,
            }
            for species in postcard.species
        ],
        **({"owner_confirmed": True} if postcard.owner_confirmed else {}),
    }


def _history_content(histories: dict[str, FeederHistory]) -> dict[str, object]:
    return _history_payload(
        {
            feeder_id: replace(
                history,
                last_successful_sync_at=None,
                confirmed_history_checked_at=None,
                confirmed_history_manual_sightings=None,
                confirmed_history_complete=None,
            )
            for feeder_id, history in histories.items()
        }
    )


def _history_payload(histories: dict[str, FeederHistory]) -> dict[str, object]:
    return {
        "schema_version": HISTORY_SCHEMA_VERSION,
        "feeders": {
            feeder_id: {
                "history_started_at": history.history_started_at,
                "earliest_initial_feed_at": history.earliest_initial_feed_at,
                "last_successful_sync_at": history.last_successful_sync_at,
                "postcards": [
                    _postcard_payload(postcard)
                    for postcard in sorted(
                        history.postcards.values(),
                        key=lambda item: (item.observed_at, item.postcard_id),
                    )
                ],
                "archived_species": {
                    species_id: {
                        "common_name": species.common_name,
                        "scientific_name": species.scientific_name,
                        "detection_count": species.detection_count,
                        "latest_detection_at": species.latest_detection_at,
                    }
                    for species_id, species in sorted(history.archived_species.items())
                },
                "archived_postcards": [
                    {
                        "observed_at": item.observed_at,
                        "media_ids": list(item.media_ids),
                        "species_ids": list(item.species_ids),
                    }
                    for item in sorted(
                        history.archived_postcards.values(),
                        key=lambda candidate: (
                            candidate.observed_at,
                            candidate.media_ids,
                        ),
                    )
                ],
                "archived_unlinked_latest": dict(sorted(history.archived_unlinked_latest.items())),
                "confirmed_species": [
                    {
                        "id": item.species.species_id,
                        "common_name": item.species.common_name,
                        "scientific_name": item.species.scientific_name,
                        "observed_at": item.observed_at,
                        "source": item.source,
                    }
                    for _, item in sorted(history.confirmed_species.items())
                ],
                **(
                    {
                        "confirmed_history_checked_at": history.confirmed_history_checked_at,
                        "confirmed_history_manual_sightings": (
                            history.confirmed_history_manual_sightings
                        ),
                        **(
                            {"confirmed_history_complete": history.confirmed_history_complete}
                            if history.confirmed_history_complete is not None
                            else {}
                        ),
                    }
                    if history.confirmed_history_checked_at is not None
                    and history.confirmed_history_manual_sightings is not None
                    else {}
                ),
            }
            for feeder_id, history in sorted(histories.items())
        },
    }


def _newest_timestamp(first: str, second: str) -> str:
    first_at = parse_utc_timestamp(first)
    second_at = parse_utc_timestamp(second)
    if first_at is None or second_at is None:
        raise DataSourceError("Invalid Bird Buddy detection timestamp")
    return first if first_at >= second_at else second


def _archive_postcard(
    history: FeederHistory,
    postcard: BirdBuddyPostcard,
    *,
    linked: bool,
) -> None:
    for species in postcard.species:
        existing = history.archived_species.get(species.species_id)
        history.archived_species[species.species_id] = ArchivedSpecies(
            species.species_id,
            species.common_name,
            species.scientific_name,
            (existing.detection_count if existing is not None else 0) + 1,
            (
                _newest_timestamp(existing.latest_detection_at, postcard.observed_at)
                if existing is not None
                else postcard.observed_at
            ),
        )
        if not linked:
            unlinked_latest = history.archived_unlinked_latest.get(species.species_id)
            history.archived_unlinked_latest[species.species_id] = (
                postcard.observed_at
                if unlinked_latest is None
                else _newest_timestamp(unlinked_latest, postcard.observed_at)
            )


def _window_cutoff(window: ObservationWindow, now: datetime) -> datetime | None:
    days = {
        ObservationWindow.LAST_DAY: 1,
        ObservationWindow.LAST_WEEK: 7,
        ObservationWindow.LAST_30_DAYS: 30,
        ObservationWindow.LAST_YEAR: 365,
    }
    return None if window is ObservationWindow.ALL_TIME else now - timedelta(days=days[window])


def _aggregate_species(
    history: FeederHistory,
    window: ObservationWindow,
    now: datetime,
    limit: int | None,
    *,
    include_manual_sightings: bool,
) -> list[BirdBuddySpecies]:
    counts: dict[str, int] = {}
    identities: dict[str, PostcardSpecies] = {}
    latest: dict[str, str] = {}
    cutoff = _window_cutoff(window, now)
    if cutoff is None:
        for archived in history.archived_species.values():
            counts[archived.species_id] = archived.detection_count
            identities[archived.species_id] = PostcardSpecies(
                archived.species_id, archived.common_name, archived.scientific_name
            )
            latest[archived.species_id] = archived.latest_detection_at
    for postcard in history.postcards.values():
        observed = parse_utc_timestamp(postcard.observed_at)
        if observed is None:
            raise DataSourceError("Invalid Bird Buddy detection timestamp")
        if cutoff is not None and observed < cutoff:
            continue
        for species in postcard.species:
            counts[species.species_id] = counts.get(species.species_id, 0) + 1
            identities[species.species_id] = species
            current_latest = latest.get(species.species_id)
            latest[species.species_id] = (
                postcard.observed_at
                if current_latest is None
                else _newest_timestamp(current_latest, postcard.observed_at)
            )
    for evidence in history.confirmed_species.values():
        if evidence.source == _CONFIRMED_MANUAL_SOURCE and not include_manual_sightings:
            continue
        observed = parse_utc_timestamp(evidence.observed_at)
        if observed is None:
            raise DataSourceError("Invalid Bird Buddy confirmed-history timestamp")
        if cutoff is not None and observed < cutoff:
            continue
        species_id = evidence.species.species_id
        # Confirmed media closes the transient-feed gap, but one postcard can
        # contain several media records. It therefore supplies conservative
        # presence evidence and a newest timestamp, never a fabricated visit
        # count. Exact postcard history remains authoritative when available.
        counts.setdefault(species_id, 1)
        identities[species_id] = evidence.species
        current_latest = latest.get(species_id)
        latest[species_id] = (
            evidence.observed_at
            if current_latest is None
            else _newest_timestamp(current_latest, evidence.observed_at)
        )
    result = [
        BirdBuddySpecies(
            species_id,
            identities[species_id].common_name,
            identities[species_id].scientific_name,
            count,
            latest[species_id],
        )
        for species_id, count in counts.items()
    ]
    result.sort(
        key=lambda item: (-item.detection_count, item.common_name.casefold(), item.species_id)
    )
    return result[:limit]


def _latest_history_detection(
    history: FeederHistory, *, include_manual_sightings: bool
) -> str | None:
    latest: str | None = None
    timestamps = [
        postcard.observed_at for postcard in history.postcards.values() if postcard.species
    ]
    timestamps.extend(species.latest_detection_at for species in history.archived_species.values())
    timestamps.extend(
        item.observed_at
        for item in history.confirmed_species.values()
        if item.source != _CONFIRMED_MANUAL_SOURCE or include_manual_sightings
    )
    for timestamp in timestamps:
        latest = timestamp if latest is None else _newest_timestamp(latest, timestamp)
    return latest


def _confirmed_species_for_media(
    media_ids: tuple[str, ...],
    species_by_media: dict[str, tuple[PostcardSpecies, ...]],
) -> tuple[PostcardSpecies, ...] | None:
    if not media_ids or any(media_id not in species_by_media for media_id in media_ids):
        return None
    species = {
        item.species_id: item for media_id in media_ids for item in species_by_media[media_id]
    }
    return tuple(sorted(species.values(), key=lambda item: item.species_id))


def _archived_latest_timestamp(history: FeederHistory, species_id: str) -> str:
    candidates = [
        item.observed_at
        for item in history.archived_postcards.values()
        if species_id in item.species_ids
    ]
    unlinked_latest = history.archived_unlinked_latest.get(species_id)
    if unlinked_latest is not None:
        candidates.append(unlinked_latest)
    if not candidates:
        raise DataSourceError("Invalid Bird Buddy archived correction history")
    latest = candidates[0]
    for candidate in candidates[1:]:
        latest = _newest_timestamp(latest, candidate)
    return latest


def _reconcile_archived_postcards(
    history: FeederHistory,
    species_by_media: dict[str, tuple[PostcardSpecies, ...]],
    *,
    complete: bool = True,
) -> int:
    reclassified = 0
    for media_ids, archived_postcard in list(history.archived_postcards.items()):
        confirmed_species = _confirmed_species_for_media(media_ids, species_by_media)
        if confirmed_species is None and not complete:
            continue
        if confirmed_species is None:
            for species_id in archived_postcard.species_ids:
                current = history.archived_unlinked_latest.get(species_id)
                history.archived_unlinked_latest[species_id] = (
                    archived_postcard.observed_at
                    if current is None
                    else _newest_timestamp(current, archived_postcard.observed_at)
                )
            del history.archived_postcards[media_ids]
            continue
        confirmed_by_id = {item.species_id: item for item in confirmed_species}
        old_ids = set(archived_postcard.species_ids)
        new_ids = set(confirmed_by_id)
        identity_changed = False
        for species_id in old_ids & new_ids:
            archived = history.archived_species.get(species_id)
            if archived is None:
                raise DataSourceError("Invalid Bird Buddy archived correction history")
            confirmed_identity = confirmed_by_id[species_id]
            identity_changed = identity_changed or (
                archived.common_name != confirmed_identity.common_name
                or archived.scientific_name != confirmed_identity.scientific_name
            )
        if old_ids == new_ids and not identity_changed:
            continue
        history.archived_postcards[media_ids] = ArchivedPostcardLink(
            archived_postcard.observed_at,
            media_ids,
            tuple(sorted(new_ids)),
        )
        for species_id in old_ids - new_ids:
            archived = history.archived_species.get(species_id)
            if archived is None:
                raise DataSourceError("Invalid Bird Buddy archived correction history")
            if archived.detection_count == 1:
                del history.archived_species[species_id]
                history.archived_unlinked_latest.pop(species_id, None)
            else:
                history.archived_species[species_id] = ArchivedSpecies(
                    archived.species_id,
                    archived.common_name,
                    archived.scientific_name,
                    archived.detection_count - 1,
                    _archived_latest_timestamp(history, species_id),
                )
        for species_id in new_ids:
            species = confirmed_by_id[species_id]
            archived = history.archived_species.get(species_id)
            added = species_id not in old_ids
            if not added and archived is None:
                raise DataSourceError("Invalid Bird Buddy archived correction history")
            history.archived_species[species_id] = ArchivedSpecies(
                species_id,
                species.common_name,
                species.scientific_name,
                (archived.detection_count if archived is not None else 0) + (1 if added else 0),
                (
                    _newest_timestamp(
                        archived.latest_detection_at,
                        archived_postcard.observed_at,
                    )
                    if archived is not None
                    else archived_postcard.observed_at
                ),
            )
        reclassified += 1
    return reclassified


def _update_history(
    state_dir: Path,
    feeder_id: str,
    incoming: list[BirdBuddyPostcard],
    confirmed: list[ConfirmedSpeciesEvidence],
    current: datetime,
    *,
    persist: bool,
    replace_manual_evidence: bool,
    confirmed_species_by_media: dict[str, tuple[PostcardSpecies, ...]],
    confirmed_complete: bool = True,
    confirmed_checked: bool = True,
) -> _HistoryUpdate:
    current_iso = current.isoformat()
    lock = _history_lock(state_dir) if persist else nullcontext()
    with lock:
        histories = _read_history(state_dir)
        content_before = _history_content(histories) if persist else None
        history = histories.get(
            feeder_id,
            FeederHistory(current_iso, None, None, {}, {}, {}),
        )
        # History written before media linkage cannot safely reconcile a later
        # confirmation. Migrate only the selected feeder after a complete
        # confirmed snapshot; inactive feeder history must remain untouched.
        if confirmed_complete:
            for postcard_id, postcard in list(history.postcards.items()):
                if not postcard.media_ids:
                    del history.postcards[postcard_id]
        duplicates = 0
        reclassified_postcard_ids: set[str] = set()
        for postcard in incoming:
            existing = history.postcards.get(postcard.postcard_id)
            if (
                existing is not None
                and existing.owner_confirmed
                and not confirmed_checked
                and existing.observed_at == postcard.observed_at
                and existing.media_ids == postcard.media_ids
            ):
                # Keep the owner's correction until the next confirmed read.
                duplicates += 1
                continue
            if (
                existing is not None
                and existing.observed_at == postcard.observed_at
                and existing.species == postcard.species
            ):
                duplicates += 1
            elif existing is not None:
                reclassified_postcard_ids.add(postcard.postcard_id)
            history.postcards[postcard.postcard_id] = postcard
        for postcard_id, postcard in list(history.postcards.items()):
            confirmed_species = _confirmed_species_for_media(
                postcard.media_ids,
                confirmed_species_by_media,
            )
            if confirmed_species is None or (
                confirmed_species == postcard.species and postcard.owner_confirmed
            ):
                continue
            history.postcards[postcard_id] = replace(
                postcard, species=confirmed_species, owner_confirmed=True
            )
            if confirmed_species != postcard.species:
                reclassified_postcard_ids.add(postcard_id)
        archived_reclassifications = _reconcile_archived_postcards(
            history,
            confirmed_species_by_media,
            complete=confirmed_complete,
        )
        replaced_sources: set[str] = set()
        if confirmed_complete:
            replaced_sources.add(_CONFIRMED_FEEDER_SOURCE)
            if replace_manual_evidence:
                replaced_sources.add(_CONFIRMED_MANUAL_SOURCE)
        for key in list(history.confirmed_species):
            if key[0] in replaced_sources:
                del history.confirmed_species[key]
        for evidence in confirmed:
            key = (evidence.source, evidence.species.species_id)
            existing_evidence = history.confirmed_species.get(key)
            if (
                existing_evidence is None
                or _newest_timestamp(existing_evidence.observed_at, evidence.observed_at)
                == evidence.observed_at
            ):
                history.confirmed_species[key] = evidence
        if history.earliest_initial_feed_at is None and incoming:
            history.earliest_initial_feed_at = min(item.observed_at for item in incoming)
        prune_before = current - timedelta(days=BIRDBUDDY_HISTORY_DAYS)
        for postcard_id, postcard in list(history.postcards.items()):
            observed = parse_utc_timestamp(postcard.observed_at)
            if observed is None:
                raise DataSourceError("Invalid Bird Buddy detection timestamp")
            if observed < prune_before:
                confirmed_species = _confirmed_species_for_media(
                    postcard.media_ids,
                    confirmed_species_by_media,
                )
                # A partial snapshot may simply not have seen this media; keep
                # the link so a later complete snapshot reconciles or drops it.
                linked = bool(postcard.media_ids) and (
                    confirmed_species is not None or not confirmed_complete
                )
                _archive_postcard(history, postcard, linked=linked)
                if linked:
                    history.archived_postcards[postcard.media_ids] = ArchivedPostcardLink(
                        postcard.observed_at,
                        postcard.media_ids,
                        tuple(item.species_id for item in postcard.species),
                    )
                del history.postcards[postcard_id]
        history.last_successful_sync_at = current_iso
        if confirmed_checked:
            history.confirmed_history_checked_at = current_iso
            history.confirmed_history_manual_sightings = replace_manual_evidence
            history.confirmed_history_complete = confirmed_complete
        histories[feeder_id] = history
        if persist:
            path = _history_path(state_dir)
            # The feed is short-lived, so archived counts cannot be rebuilt;
            # keep the last readable version beside the new one. A sync that
            # changes only its own time leaves the earlier copy in place.
            previous_path = _previous_history_path(state_dir)
            if path.exists() and (
                not previous_path.exists() or _history_content(histories) != content_before
            ):
                write_bytes_atomic(previous_path, path.read_bytes(), mode=0o600)
            payload = _history_payload(histories)
            write_json_atomic(path, payload, mode=0o600)
            feeders = payload["feeders"]
            # Summarize what was written, in its stored order, so a rebuild from
            # the file gives the same rows. Never fail a sync whose history is
            # saved: the next read rebuilds a missing summary.
            with suppress(DataSourceError):
                if isinstance(feeders, dict):
                    write_summary(
                        path,
                        SUMMARY_SOURCE,
                        _summary_body(
                            {
                                feeder: _parse_feeder_history(stored)
                                for feeder, stored in feeders.items()
                            }
                        ),
                    )
    return _HistoryUpdate(
        history,
        duplicates,
        len(reclassified_postcard_ids) + archived_reclassifications,
    )


def sync_birdbuddy_detections(
    state_dir: Path,
    *,
    window: ObservationWindow,
    limit: int,
    now: datetime | None = None,
    persist_history: bool = True,
    include_manual_sightings: bool = False,
) -> BirdBuddySyncResult:
    if limit <= 0:
        raise ValueError("Bird Buddy species limit must be greater than zero")
    current = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    sync_lock = _sync_lock(state_dir) if persist_history else nullcontext()
    with _state_errors(), sync_lock:
        waiting_until, _ = _backoff_until(state_dir, current)
        if waiting_until is not None and current < waiting_until:
            raise _slow_down(waiting_until)
        try:
            fetched = _fetch_remote(state_dir, current, include_manual_sightings)
        except _ThrottledError as exc:
            raise _slow_down(_record_throttling(state_dir, current, exc.retry_after)) from exc
        # A preview holds no sync lock, so it leaves any wait a sync recorded.
        if persist_history:
            with suppress(OSError):
                _backoff_path(state_dir).unlink(missing_ok=True)
        feeder, incoming, pages, processed, ignored, confirmed, checked = fetched
        current_iso = current.isoformat()
        update = _update_history(
            state_dir,
            feeder.feeder_id,
            incoming,
            confirmed.evidence,
            current,
            persist=persist_history,
            replace_manual_evidence=include_manual_sightings,
            confirmed_species_by_media=confirmed.species_by_media,
            confirmed_complete=confirmed.complete,
            confirmed_checked=checked,
        )
    species = _aggregate_species(
        update.history,
        window,
        current,
        limit,
        include_manual_sightings=include_manual_sightings,
    )
    stats = BirdBuddySyncStats(
        pages=pages,
        postcards_processed=processed,
        accepted_detections=sum(len(item.species) for item in incoming),
        ignored_postcards=ignored,
        duplicate_postcards=update.duplicate_postcards,
        reclassified_postcards=update.reclassified_postcards,
        history_started_at=update.history.history_started_at,
        earliest_initial_feed_at=update.history.earliest_initial_feed_at,
        last_successful_sync_at=current_iso,
        confirmed_pages=confirmed.pages,
        confirmed_records_processed=confirmed.records_processed,
        confirmed_records_accepted=confirmed.records_accepted,
        manual_records_accepted=confirmed.manual_records_accepted,
        confirmed_records_ignored=confirmed.records_ignored,
        confirmed_records_skipped=confirmed.records_skipped,
        # Between full reads, report how complete the last one was.
        confirmed_history_complete=(
            confirmed.complete
            if checked
            else update.history.confirmed_history_complete is not False
        ),
        confirmed_history_checked=checked,
        confirmed_history_checked_at=update.history.confirmed_history_checked_at,
    )
    return BirdBuddySyncResult(species, stats)


_RemoteFetch = tuple[
    BirdBuddyFeeder, list[BirdBuddyPostcard], int, int, int, _ConfirmedHistoryFetch, bool
]


def _fetch_remote(
    state_dir: Path, current: datetime, include_manual_sightings: bool
) -> _RemoteFetch:
    access_token, feeder, saved = _session_access_token(state_dir, current)
    try:
        return _fetch_with(state_dir, access_token, feeder, current, include_manual_sightings)
    except DataSourceError as exc:
        if not saved or isinstance(exc, _ThrottledError) or not _access_refused(exc):
            raise
    # The saved token was refused before its expiry: renew once (unless another
    # sync already saved a newer token) and start over.
    access_token, feeder, _ = _session_access_token(state_dir, current, refused=access_token)
    return _fetch_with(state_dir, access_token, feeder, current, include_manual_sightings)


def _fetch_with(
    state_dir: Path,
    access_token: str,
    feeder: BirdBuddyFeeder,
    current: datetime,
    include_manual_sightings: bool,
) -> _RemoteFetch:
    incoming, pages, processed, ignored = _fetch_postcards(access_token, feeder.feeder_id)
    with _history_lock(state_dir):
        history = _read_history(state_dir).get(feeder.feeder_id)
    checked = _confirmed_history_due(
        history, current, include_manual_sightings=include_manual_sightings
    )
    confirmed = (
        _fetch_confirmed_history(
            access_token,
            feeder.feeder_id,
            include_manual_sightings=include_manual_sightings,
        )
        if checked
        # Not read this cycle: a partial snapshot with no records changes nothing.
        else _ConfirmedHistoryFetch([], 0, 0, 0, 0, 0, complete=False)
    )
    return feeder, incoming, pages, processed, ignored, confirmed, checked


def _noted_on(timestamp: str) -> date:
    observed = parse_utc_timestamp(timestamp)
    if observed is None:
        raise DataSourceError("Invalid Bird Buddy detection timestamp")
    # The controller's local date when the summary is written; a time-zone
    # change shows from the next history write.
    return observed.astimezone().date()


def _summary_rows(
    history: FeederHistory, *, include_manual_sightings: bool
) -> list[dict[str, object]]:
    first: dict[str, date] = {}
    last: dict[str, date] = {}

    def note(species_id: str, timestamp: str) -> None:
        noted = _noted_on(timestamp)
        first[species_id] = min(first.get(species_id, noted), noted)
        last[species_id] = max(last.get(species_id, noted), noted)

    for postcard in history.postcards.values():
        for species in postcard.species:
            note(species.species_id, postcard.observed_at)
    for evidence in history.confirmed_species.values():
        if evidence.source != _CONFIRMED_MANUAL_SOURCE or include_manual_sightings:
            note(evidence.species.species_id, evidence.observed_at)
    for archived in history.archived_species.values():
        note(archived.species_id, archived.latest_detection_at)
    return [
        SpeciesSummary(
            item.common_name,
            item.scientific_name,
            item.detection_count,
            # Archived postcards keep only their newest date, so the first is unknown.
            None
            if item.species_id in history.archived_species
            else first[item.species_id].isoformat(),
            last[item.species_id].isoformat(),
        ).as_dict()
        for item in _aggregate_species(
            history,
            ObservationWindow.ALL_TIME,
            datetime.now(UTC),
            None,
            include_manual_sightings=include_manual_sightings,
        )
    ]


def _summary_body(histories: dict[str, FeederHistory]) -> dict[str, object]:
    return {
        "unit": "postcards or confirmed presence",
        "feeders": {
            feeder_id: {
                "automatic": _summary_rows(history, include_manual_sightings=False),
                "with_manual": _summary_rows(history, include_manual_sightings=True),
            }
            for feeder_id, history in sorted(histories.items())
        },
    }


def _parse_summary_feeders(
    payload: dict[str, object],
) -> dict[str, tuple[list[SpeciesSummary], list[SpeciesSummary]]]:
    feeders = payload.get("feeders")
    if not isinstance(feeders, dict):
        raise DataSourceError("Invalid history summary")
    parsed: dict[str, tuple[list[SpeciesSummary], list[SpeciesSummary]]] = {}
    for feeder_id, rows in feeders.items():
        if (
            not isinstance(feeder_id, str)
            or not feeder_id
            or not isinstance(rows, dict)
            or set(rows) != {"automatic", "with_manual"}
        ):
            raise DataSourceError("Invalid history summary")
        parsed[feeder_id] = (
            parse_species_rows(rows["automatic"]),
            parse_species_rows(rows["with_manual"]),
        )
    return parsed


def read_birdbuddy_history_summary(
    state_dir: Path, *, include_manual_sightings: bool = False
) -> tuple[list[SpeciesSummary], str]:
    """Like read_birdbuddy_history_species, from the small summary; adds dates."""
    path = _history_path(state_dir)
    with _state_errors():
        with _history_lock(state_dir):
            feeders = load_summary(
                path,
                SUMMARY_SOURCE,
                _parse_summary_feeders,
                lambda: _summary_body(_read_history(state_dir)),
            )
        if not feeders:
            return [], "No retained feeder history"
        auth_present = _auth_path(state_dir).exists()
        selected_state = _read_auth_state(state_dir) if auth_present else None
    if selected_state is not None:
        selected = selected_state.feeder.feeder_id
    elif len(feeders) == 1:
        selected = next(iter(feeders))
    else:
        raise DataSourceError("Select a feeder with Bird Buddy login to inspect retained history")
    rows = feeders.get(selected)
    if rows is None:
        return [], "No retained history for the selected feeder"
    return (
        rows[1] if include_manual_sightings else rows[0]
    ), "Since integration began; confirmed presence is not an exact visit count"


def read_birdbuddy_history_species(
    state_dir: Path, *, include_manual_sightings: bool = False
) -> tuple[list[BirdBuddySpecies], str]:
    """Read one selected feeder's retained history; never refresh authentication."""
    with _state_errors():
        with _history_lock(state_dir):
            histories = _read_history(state_dir)
        if not histories:
            return [], "No retained feeder history"
        auth_present = _auth_path(state_dir).exists()
        selected_state = _read_auth_state(state_dir) if auth_present else None
    if selected_state is not None:
        selected = selected_state.feeder.feeder_id
    elif len(histories) == 1:
        selected = next(iter(histories))
    else:
        raise DataSourceError("Select a feeder with Bird Buddy login to inspect retained history")
    history = histories.get(selected)
    if history is None:
        return [], "No retained history for the selected feeder"
    return _aggregate_species(
        history,
        ObservationWindow.ALL_TIME,
        datetime.now(UTC),
        None,
        include_manual_sightings=include_manual_sightings,
    ), "Since integration began; confirmed presence is not an exact visit count"


def birdbuddy_status(
    state_dir: Path, *, include_manual_sightings: bool = False
) -> dict[str, object]:
    with _state_errors():
        return _birdbuddy_status(state_dir, include_manual_sightings=include_manual_sightings)


def _birdbuddy_status(state_dir: Path, *, include_manual_sightings: bool) -> dict[str, object]:
    path = _auth_path(state_dir)
    if path.is_symlink():
        raise DataSourceError(f"Refusing symlinked Bird Buddy authentication state: {path.name}")
    if not path.exists():
        history_present = _history_path(state_dir).exists()
        if history_present:
            _read_history(state_dir)
        return {
            "authenticated": False,
            "authorization_confirmed": False,
            "history_present": history_present,
        }
    state = _read_auth_state(state_dir)
    histories = _read_history(state_dir)
    history = histories.get(state.feeder.feeder_id)
    return {
        "authenticated": True,
        "authorization_confirmed": True,
        "authorization_confirmed_at": state.authorization_confirmed_at,
        "feeder": {
            "id": state.feeder.feeder_id,
            "name": state.feeder.name,
            "role": state.feeder.role,
        },
        "least_privilege_guest": state.feeder.role == "member",
        "history": (
            {
                "history_started_at": history.history_started_at,
                "earliest_initial_feed_at": history.earliest_initial_feed_at,
                "last_successful_sync_at": history.last_successful_sync_at,
                "latest_detection_at": _latest_history_detection(
                    history,
                    include_manual_sightings=include_manual_sightings,
                ),
                "retained_postcards": len(history.postcards),
                "archived_species": len(history.archived_species),
                "confirmed_feeder_species": sum(
                    item.source == _CONFIRMED_FEEDER_SOURCE
                    for item in history.confirmed_species.values()
                ),
                "confirmed_manual_species": sum(
                    item.source == _CONFIRMED_MANUAL_SOURCE
                    for item in history.confirmed_species.values()
                ),
                "manual_sightings_included": include_manual_sightings,
            }
            if history is not None
            else None
        ),
    }
