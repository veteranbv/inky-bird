"""Property-based tests for retry backoff, staleness thresholds, throttling, and timestamps."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import hypothesis
from hypothesis import example, given
from hypothesis import strategies as st

from inky_bird_frame.birdbuddy import (
    THROTTLE_HINT_LIMIT,
    _backoff_until,
    _record_throttling,
    _retry_after,
)
from inky_bird_frame.birds import ObservationWindow
from inky_bird_frame.config import (
    AppConfig,
    ControllerConfig,
    DiscoveryConfig,
    DisplayNodeConfig,
    NotificationsConfig,
    PublicCatalogConfig,
    ResearchConfig,
    ScheduleConfig,
)
from inky_bird_frame.notifications import (
    MAX_RETRY_DELAY_MINUTES,
    display_stale_threshold,
    retry_delay,
    retry_policy,
)
from inky_bird_frame.timeutil import parse_utc_timestamp

_UTC_DATETIMES = st.datetimes(
    min_value=datetime(2020, 1, 1),
    max_value=datetime(2035, 12, 31),
    timezones=st.just(UTC),
)
_OFFSET_DATETIMES = st.datetimes(
    min_value=datetime(2020, 1, 1),
    max_value=datetime(2035, 12, 31),
    timezones=st.integers(min_value=-12 * 60, max_value=14 * 60).map(
        lambda mins: timezone(timedelta(minutes=mins))
    ),
)


@given(
    base=st.integers(min_value=1, max_value=1440),
    attempts=st.integers(min_value=1, max_value=10_000),
    max_attempts=st.integers(min_value=1, max_value=30),
)
@example(base=5, attempts=500, max_attempts=20)
def test_notification_retry_delay_is_monotone_and_bounded(
    base: int, attempts: int, max_attempts: int
) -> None:
    cfg = NotificationsConfig(
        delivery_retry_minutes=base,
        max_delivery_attempts=max_attempts,
    )
    cap = max(base, MAX_RETRY_DELAY_MINUTES)
    current = retry_delay(cfg, attempts)
    following = retry_delay(cfg, attempts + 1)
    assert timedelta(minutes=base) <= current <= timedelta(minutes=cap)
    assert current <= following <= timedelta(minutes=cap)

    policy = retry_policy(cfg)
    assert policy["first_delay_minutes"] == base
    assert policy["max_delay_minutes"] == cap
    assert policy["max_delivery_attempts"] == max_attempts
    expected_minutes = sum(
        int(retry_delay(cfg, step).total_seconds() // 60) for step in range(1, max_attempts)
    )
    assert policy["dead_letter_after_minutes"] == expected_minutes


@given(
    rotation_a=st.integers(min_value=1, max_value=1440),
    rotation_b=st.integers(min_value=1, max_value=1440),
)
@example(rotation_a=5, rotation_b=30)
def test_display_stale_threshold_respects_floor_and_monotonicity(
    rotation_a: int, rotation_b: int
) -> None:
    def _config(minutes: int) -> AppConfig:
        root = Path("/tmp/synthetic-inky-threshold")
        return AppConfig(
            discovery=DiscoveryConfig(
                zip_code="12345",
                postal_code=None,
                country_code=None,
                latitude=None,
                longitude=None,
                radius_km=8,
                species_limit=12,
                observation_window=ObservationWindow.LAST_WEEK,
            ),
            controller=ControllerConfig(
                workspace_dir=root,
                catalog_dir=root / "catalog",
                state_dir=root / "state",
                codex_path=Path("/usr/bin/false"),
                codex_model=None,
                bind_host="127.0.0.1",
                port=8793,
                references_per_species=4,
                generations_per_cycle=1,
                max_generation_attempts=3,
            ),
            display_node=DisplayNodeConfig(
                controller_url="http://127.0.0.1:8793",
                state_dir=root / "display",
            ),
            schedule=ScheduleConfig(rotation_minutes=minutes),
            public_catalog=PublicCatalogConfig(),
            research=ResearchConfig(),
            notifications=NotificationsConfig(),
        )

    low, high = sorted((rotation_a, rotation_b))
    t_low = display_stale_threshold(_config(low))
    t_high = display_stale_threshold(_config(high))
    assert t_low >= timedelta(minutes=60)
    assert t_low >= timedelta(minutes=3 * low)
    assert t_high >= t_low


@given(raw=st.one_of(st.none(), st.integers(), st.text(max_size=64)))
@example(raw="999999999999999999999999999")
def test_birdbuddy_retry_after_never_crashes_and_bounds_seconds(raw: object) -> None:
    parsed = _retry_after(raw)
    if isinstance(parsed, timedelta):
        assert timedelta(0) <= parsed <= THROTTLE_HINT_LIMIT
    elif isinstance(parsed, datetime):
        assert parsed.tzinfo == UTC


@given(when=_UTC_DATETIMES)
@example(when=datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC))
def test_birdbuddy_retry_after_round_trips_rfc2822_dates(when: datetime) -> None:
    rounded = when.replace(microsecond=0)
    parsed = _retry_after(format_datetime(rounded, usegmt=True))
    assert parsed == rounded


@given(
    current=_UTC_DATETIMES,
    hint=st.one_of(
        st.none(),
        st.integers(min_value=-3600, max_value=200_000).map(lambda s: timedelta(seconds=s)),
        st.integers(min_value=-3600, max_value=200_000).map(lambda s: ("dt", s)),
    ),
)
@example(current=datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC), hint=timedelta(days=2))
def test_birdbuddy_record_throttling_always_persists_readable_bounded_wait(
    current: datetime, hint: timedelta | tuple[str, int] | None
) -> None:
    now = current.replace(microsecond=0)
    resolved_hint: datetime | timedelta | None = (
        now + timedelta(seconds=hint[1]) if isinstance(hint, tuple) else hint
    )

    with TemporaryDirectory() as tmp:
        state_dir = Path(tmp)
        until = _record_throttling(state_dir, now, resolved_hint)
        assert now + timedelta(minutes=1) <= until <= now + THROTTLE_HINT_LIMIT
        read_until, failures = _backoff_until(state_dir, now)
        assert read_until == until
        assert failures == 1


@given(dt=_OFFSET_DATETIMES)
@example(dt=datetime(2026, 7, 10, 12, 30, 0, tzinfo=timezone(timedelta(hours=-5))))
def test_parse_utc_timestamp_round_trips_aware_and_rejects_naive(dt: datetime) -> None:
    parsed = parse_utc_timestamp(dt.isoformat())
    assert parsed == dt.astimezone(UTC)
    assert parsed is not None and parsed.tzinfo == UTC
    assert parse_utc_timestamp(dt.replace(tzinfo=None).isoformat()) is None


@given(raw=st.one_of(st.none(), st.integers(), st.booleans(), st.text(max_size=48)))
@example(raw="2026-07-10T12:00:00")
def test_parse_utc_timestamp_never_crashes_on_arbitrary_input(raw: object) -> None:
    parsed = parse_utc_timestamp(raw)
    if parsed is not None:
        assert parsed.tzinfo == UTC
    assert hypothesis.__name__ == "hypothesis"
