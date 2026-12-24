"""Shared timestamp parsing for schema-versioned state files."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

# A station's clock may run a little ahead of the frame's and the controller's.
DETECTION_CLOCK_TOLERANCE = timedelta(minutes=5)


def parse_utc_timestamp(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp, requiring a timezone; None when invalid."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def latest_believable_time(catalog_payload: dict[str, object], now: datetime) -> datetime:
    """Return the time after which a detection cannot have happened yet.

    The frame's own clock can be behind, as after a power loss without a time
    server. The controller stamps the catalog after the detections in it, so
    the later of the two clocks counts and a slow frame loses no detection.
    """
    generated_at = parse_utc_timestamp(catalog_payload.get("generated_at"))
    return max(now, generated_at or now) + DETECTION_CLOCK_TOLERANCE
