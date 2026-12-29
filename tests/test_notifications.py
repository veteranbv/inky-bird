from __future__ import annotations

import errno
import hashlib
import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import pytest

from inky_bird_frame.config import (
    AppConfig,
    NotificationDestination,
    NotificationEvent,
    NotificationsConfig,
    load_config,
)
from inky_bird_frame.errors import ConfigurationError
from inky_bird_frame.notifications import (
    NotificationItem,
    _deliver,
    check_display_heartbeat,
    controller_started_path,
    dispatch_notifications,
    enqueue_notification,
    notification_status,
    record_controller_start,
    record_degradation,
    record_recovery,
    requeue_dead_letters,
    safe_notify,
    send_notification_test,
    validate_notification_destinations,
)

CONFIG = """
[discovery]
zip_code = "12345"
radius_km = 8
species_limit = 12
window = "last-week"

[controller]
workspace_dir = "."
catalog_dir = "catalog"
state_dir = "state"
codex_path = "/usr/bin/false"
bind_host = "127.0.0.1"
port = 8793
references_per_species = 4
generations_per_cycle = 1
max_generation_attempts = 3

[display_node]
controller_url = "http://controller.test:8793"
state_dir = "display"

[notifications]
enabled = true
degradation_failure_threshold = 2
degradation_window_minutes = 30
cooldown_minutes = 360
delivery_retry_minutes = 5
max_delivery_attempts = 3

[[notifications.destinations]]
name = "first"
url = "pover://user@token"
events = ["terminal_error", "degraded", "recovered"]

[[notifications.destinations]]
name = "second"
url = "ntfy://example-topic"
events = ["terminal_error"]
"""

DISPLAY_CONFIG = """
[discovery]
zip_code = "12345"
radius_km = 8
species_limit = 12
window = "last-week"

[controller]
workspace_dir = "."
catalog_dir = "catalog"
state_dir = "state"
codex_path = "/usr/bin/false"
bind_host = "127.0.0.1"
port = 8793
references_per_species = 4
generations_per_cycle = 1
max_generation_attempts = 3

[display_node]
controller_url = "http://controller.test:8793"
state_dir = "display"

[schedule]
rotation_minutes = {rotation_minutes}

[notifications]
enabled = true
degradation_failure_threshold = 1
degradation_window_minutes = 30
cooldown_minutes = 360
delivery_retry_minutes = 5
max_delivery_attempts = 3

[[notifications.destinations]]
name = "first"
url = "pover://user@token"
events = ["display_stale", "display_recovered"]
"""


class _Stopped(BaseException):
    """A stop signal: nothing in the dispatcher may catch it."""


def _two_destinations(tmp_path: Path) -> AppConfig:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    return load_config(path)


def _outbox(config: AppConfig) -> dict[str, list[dict[str, object]]]:
    raw = json.loads((config.controller.state_dir / "notifications.json").read_text())
    return {key: raw[key] for key in ("pending", "dead_letters", "delivered_ids")}


def test_a_stop_repeats_only_the_send_in_progress(tmp_path: Path) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    config = _two_destinations(tmp_path)
    for title in ("One", "Two"):
        enqueue_notification(
            config,
            NotificationEvent.TERMINAL_ERROR,
            dedupe_key=title,
            title=title,
            body="Body",
            now=now,
        )
    sent: list[tuple[str, str]] = []
    stop_at = ("second", "Two")

    def deliver(destination: NotificationDestination, item: NotificationItem) -> None:
        sent.append((destination.name, item.title))
        if sent.count(stop_at) == 1 and sent[-1] == stop_at:
            raise _Stopped

    with patch("inky_bird_frame.notifications._deliver", deliver):
        with pytest.raises(_Stopped):
            dispatch_notifications(config, now=now)
        after_stop = _outbox(config)
        early = dispatch_notifications(config, now=now)
        last = dispatch_notifications(config, now=now + timedelta(minutes=5))

    (waiting,) = after_stop["pending"]
    assert (waiting["title"], waiting["attempts"], waiting["delivered_to"]) == ("Two", 1, ["first"])
    assert len(after_stop["delivered_ids"]) == 1
    assert early["attempted"] == 0
    assert (last["delivered"], last["pending"]) == (1, 0)
    assert sent == [("first", "One"), ("second", "One"), ("first", "Two"), stop_at, stop_at]


def test_nothing_is_sent_when_the_outbox_cannot_be_written(tmp_path: Path) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    config = _two_destinations(tmp_path)
    enqueue_notification(
        config, NotificationEvent.DEGRADED, dedupe_key="one", title="One", body="Body", now=now
    )
    with (
        patch("inky_bird_frame.notifications._deliver") as deliver,
        patch(
            "inky_bird_frame.notifications.write_json_atomic",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        ),
        pytest.raises(OSError, match="No space left"),
    ):
        dispatch_notifications(config, now=now)

    deliver.assert_not_called()


def test_a_send_that_cannot_be_recorded_still_counts_toward_the_limit(tmp_path: Path) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    config = _two_destinations(tmp_path)
    enqueue_notification(
        config, NotificationEvent.DEGRADED, dedupe_key="one", title="One", body="Body", now=now
    )
    with (
        patch("inky_bird_frame.notifications._deliver", side_effect=_Stopped),
        pytest.raises(_Stopped),
    ):
        dispatch_notifications(config, now=now)
    with patch("inky_bird_frame.notifications._deliver", side_effect=RuntimeError("down")):
        dispatch_notifications(config, now=now + timedelta(minutes=5))
        assert _outbox(config)["dead_letters"] == []
        dispatch_notifications(config, now=now + timedelta(hours=1))

    (dead,) = _outbox(config)["dead_letters"]
    assert (dead["attempts"], dead["last_error"]) == (3, "first: RuntimeError")


def test_a_message_whose_every_attempt_was_stopped_is_not_sent_again(tmp_path: Path) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    config = _two_destinations(tmp_path)
    enqueue_notification(
        config, NotificationEvent.DEGRADED, dedupe_key="one", title="One", body="Body", now=now
    )
    with patch("inky_bird_frame.notifications._deliver", side_effect=_Stopped) as deliver:
        for day in range(3):
            with pytest.raises(_Stopped):
                dispatch_notifications(config, now=now + timedelta(days=day))
        with patch("inky_bird_frame.notifications._LOG") as log:
            result = dispatch_notifications(config, now=now + timedelta(days=3))

    assert deliver.call_count == 3
    assert (result["attempted"], result["pending"], result["dead_letters"]) == (0, 0, 1)
    (dead,) = _outbox(config)["dead_letters"]
    assert (dead["attempts"], dead["last_error"]) == (3, "Stopped during the last attempt")
    log.error.assert_called_once()

    requeue_dead_letters(config, now=now + timedelta(days=4))
    with patch("inky_bird_frame.notifications._deliver"):
        assert dispatch_notifications(config, now=now + timedelta(days=4))["delivered"] == 1


def test_a_message_every_remaining_destination_has_is_finished_without_a_send(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    config = _two_destinations(tmp_path)
    enqueue_notification(
        config,
        NotificationEvent.TERMINAL_ERROR,
        dedupe_key="one",
        title="One",
        body="Body",
        now=now,
    )
    with patch("inky_bird_frame.notifications._deliver", side_effect=[None, RuntimeError("down")]):
        dispatch_notifications(config, now=now)
    only_first = replace(
        config,
        notifications=replace(
            config.notifications, destinations=config.notifications.destinations[:1]
        ),
    )
    with patch("inky_bird_frame.notifications._deliver") as deliver:
        result = dispatch_notifications(only_first, now=now + timedelta(minutes=5))

    deliver.assert_not_called()
    assert (result["attempted"], result["pending"], result["dead_letters"]) == (0, 0, 0)
    assert len(_outbox(config)["delivered_ids"]) == 1


def test_a_destination_that_failed_before_one_that_worked_is_tried_again(tmp_path: Path) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    config = _two_destinations(tmp_path)
    enqueue_notification(
        config,
        NotificationEvent.TERMINAL_ERROR,
        dedupe_key="one",
        title="One",
        body="Body",
        now=now,
    )
    with patch("inky_bird_frame.notifications._deliver", side_effect=[RuntimeError("down"), None]):
        dispatch_notifications(config, now=now)
    (waiting,) = _outbox(config)["pending"]
    with patch("inky_bird_frame.notifications._deliver") as retry:
        result = dispatch_notifications(config, now=now + timedelta(minutes=5))

    assert (waiting["delivered_to"], waiting["last_error"]) == (["second"], "first: RuntimeError")
    assert [call.args[0].name for call in retry.call_args_list] == ["first"]
    assert result["pending"] == 0


def test_nothing_is_sent_while_notifications_are_off(tmp_path: Path) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    config = _two_destinations(tmp_path)
    enqueue_notification(
        config, NotificationEvent.DEGRADED, dedupe_key="one", title="One", body="Body", now=now
    )
    off = replace(config, notifications=replace(config.notifications, enabled=False))
    with patch("inky_bird_frame.notifications._deliver") as deliver:
        result = dispatch_notifications(off, now=now)

    deliver.assert_not_called()
    assert (result["attempted"], result["pending"]) == (0, 1)
    assert _outbox(config)["pending"][0]["attempts"] == 0


def _retry_config(temporary: str, retry_settings: str) -> AppConfig:
    path = Path(temporary) / "config.toml"
    path.write_text(
        CONFIG.replace("delivery_retry_minutes = 5\nmax_delivery_attempts = 3\n", retry_settings)
    )
    return load_config(path)


def _delays_until_dead_letter(config: AppConfig, now: datetime) -> list[int]:
    """Attempt each delivery exactly when due and return the waits in minutes."""

    enqueue_notification(
        config, NotificationEvent.DEGRADED, dedupe_key="outage", title="Down", body="Down", now=now
    )
    delays: list[int] = []
    current = now
    with patch("inky_bird_frame.notifications._deliver", side_effect=RuntimeError("down")):
        while True:
            dispatch_notifications(config, now=current)
            state = json.loads((config.controller.state_dir / "notifications.json").read_text())
            if state["dead_letters"]:
                assert state["pending"] == []
                return delays
            following = datetime.fromisoformat(state["pending"][0]["next_attempt_at"])
            delays.append(int((following - current).total_seconds() // 60))
            current = following


def test_delivery_retries_double_up_to_a_six_hour_cap() -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    with TemporaryDirectory() as temporary:
        config = _retry_config(
            temporary, "delivery_retry_minutes = 5\nmax_delivery_attempts = 12\n"
        )
        delays = _delays_until_dead_letter(config, now)

    assert delays == [5, 10, 20, 40, 80, 160, 320, 360, 360, 360, 360]


def test_default_retries_last_at_least_seventy_two_hours_before_dead_letter() -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    with TemporaryDirectory() as temporary:
        config = _retry_config(temporary, "")
        delays = _delays_until_dead_letter(config, now)
        status = notification_status(config)

    assert config.notifications.delivery_retry_minutes == 5
    assert config.notifications.max_delivery_attempts == 20
    assert delays == [5, 10, 20, 40, 80, 160, 320, *([360] * 12)]
    assert sum(delays) >= 72 * 60
    assert status["dead_letters"] == 1
    assert status["retry"] == {
        "first_delay_minutes": 5,
        "max_delay_minutes": 360,
        "max_delivery_attempts": 20,
        "dead_letter_after_minutes": sum(delays),
    }


def test_a_retry_interval_above_the_cap_stays_constant() -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    with TemporaryDirectory() as temporary:
        config = _retry_config(
            temporary, "delivery_retry_minutes = 400\nmax_delivery_attempts = 4\n"
        )
        delays = _delays_until_dead_letter(config, now)

    assert delays == [400, 400, 400]


def test_status_reports_the_next_retry_and_dead_letters() -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    with TemporaryDirectory() as temporary:
        config = _retry_config(temporary, "delivery_retry_minutes = 5\nmax_delivery_attempts = 2\n")
        empty = notification_status(config)
        for key in ("first", "second"):
            enqueue_notification(
                config,
                NotificationEvent.DEGRADED,
                dedupe_key=key,
                title="Down",
                body="Down",
                now=now,
            )
        with patch("inky_bird_frame.notifications._deliver", side_effect=RuntimeError("down")):
            dispatch_notifications(config, now=now)
        retrying = notification_status(config)
        with patch("inky_bird_frame.notifications._deliver", side_effect=RuntimeError("down")):
            dispatch_notifications(config, now=now + timedelta(minutes=5))
        dead = notification_status(config)

    assert empty["next_attempt_at"] is None
    assert retrying["pending"] == 2
    assert retrying["dead_letters"] == 0
    assert retrying["next_attempt_at"] == (now + timedelta(minutes=5)).isoformat()
    assert dead["pending"] == 0
    assert dead["dead_letters"] == 2
    assert dead["next_attempt_at"] is None
    assert dead["retry"] == {
        "first_delay_minutes": 5,
        "max_delay_minutes": 360,
        "max_delivery_attempts": 2,
        "dead_letter_after_minutes": 5,
    }


class NotificationTests(unittest.TestCase):
    def _config(self, temporary: str) -> AppConfig:
        path = Path(temporary) / "config.toml"
        path.write_text(CONFIG)
        return load_config(path)

    def test_validation_and_status_redact_service_urls(self) -> None:
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            validated = validate_notification_destinations(config)
            status = notification_status(config)

        serialized = json.dumps(status)
        self.assertEqual([item["scheme"] for item in validated], ["pover", "ntfy"])
        self.assertNotIn("user", serialized)
        self.assertNotIn("token", serialized)
        self.assertNotIn("example-topic", serialized)

    def test_manual_delivery_rejects_disabled_notifications(self) -> None:
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            config = AppConfig(
                discovery=config.discovery,
                controller=config.controller,
                display_node=config.display_node,
                schedule=config.schedule,
                public_catalog=config.public_catalog,
                research=config.research,
                notifications=NotificationsConfig(),
            )

            with self.assertRaisesRegex(ConfigurationError, "disabled"):
                send_notification_test(config)

    def test_safe_notify_enqueues_without_provider_delivery(self) -> None:
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            with patch("inky_bird_frame.notifications._deliver") as deliver:
                result = safe_notify(
                    config,
                    NotificationEvent.TERMINAL_ERROR,
                    dedupe_key="queued-only",
                    title="Failure",
                    body="Something failed",
                )
            status = notification_status(config)

        deliver.assert_not_called()
        self.assertTrue(result["queued"])
        self.assertEqual(result["attempted"], 0)
        self.assertEqual(status["pending"], 1)

    def test_reject_notification_url_before_delivery(self) -> None:
        with patch("inky_bird_frame.notifications._new_notifier") as factory:
            for url in (
                "macosx://device",
                "jsons://example.test?verify=no",
                "json://localhost",
                "ntfys://169.254.169.254/topic",
            ):
                with self.subTest(url=url), self.assertRaises(ConfigurationError):
                    _deliver(
                        NotificationDestination(
                            name="phone", url=url, events=(NotificationEvent.TERMINAL_ERROR,)
                        ),
                        MagicMock(),
                    )
            factory.assert_not_called()

    def test_delivery_uses_provider_result_truthiness(self) -> None:
        class ProviderResult:
            def __init__(self, confirmed: bool) -> None:
                self.confirmed = confirmed

            def __bool__(self) -> bool:
                return self.confirmed

        notifier = MagicMock()
        notifier.add.return_value = True
        notifier.__len__.return_value = 1
        destination = NotificationDestination(
            name="test",
            url="json://notify.example.test",
            events=(NotificationEvent.TERMINAL_ERROR,),
        )
        item = NotificationItem(
            item_id="test",
            event=NotificationEvent.TERMINAL_ERROR,
            title="Failure",
            body="Something failed",
            created_at=datetime(2026, 7, 10, tzinfo=UTC),
            attempts=0,
            next_attempt_at=datetime(2026, 7, 10, tzinfo=UTC),
            delivered_to=(),
        )

        with patch("inky_bird_frame.notifications._new_notifier", return_value=notifier):
            notifier.notify.return_value = ProviderResult(confirmed=True)
            _deliver(destination, item)
            notifier.notify.return_value = ProviderResult(confirmed=False)
            with self.assertRaisesRegex(RuntimeError, "did not confirm delivery"):
                _deliver(destination, item)

    def test_enqueue_ignores_events_without_a_subscribed_destination(self) -> None:
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            queued = enqueue_notification(
                config,
                NotificationEvent.DISCOVERY,
                dedupe_key="unsubscribed",
                title="Discovery",
                body="A bird was discovered",
            )
            status = notification_status(config)

        self.assertFalse(queued)
        self.assertEqual(status["pending"], 0)

    def test_partial_delivery_retries_only_failed_destination(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            enqueue_notification(
                config,
                NotificationEvent.TERMINAL_ERROR,
                dedupe_key="one",
                title="Failure",
                body="Something failed",
                now=now,
            )
            with patch(
                "inky_bird_frame.notifications._deliver",
                side_effect=[None, RuntimeError("down")],
            ) as deliver:
                first = dispatch_notifications(config, now=now)
            with patch("inky_bird_frame.notifications._deliver") as retry:
                second = dispatch_notifications(config, now=now + timedelta(minutes=5))
            duplicate = enqueue_notification(
                config,
                NotificationEvent.TERMINAL_ERROR,
                dedupe_key="one",
                title="Failure",
                body="Something failed",
                now=now,
            )

        self.assertEqual(deliver.call_count, 2)
        self.assertEqual(first["pending"], 1)
        self.assertEqual(retry.call_count, 1)
        self.assertEqual(retry.call_args.args[0].name, "second")
        self.assertEqual(second["pending"], 0)
        self.assertFalse(duplicate)

    def test_enqueue_during_delivery_is_preserved_for_next_dispatch(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            enqueue_notification(
                config,
                NotificationEvent.DEGRADED,
                dedupe_key="first",
                title="First",
                body="First",
                now=now,
            )

            def enqueue_another(*_args: object) -> None:
                enqueue_notification(
                    config,
                    NotificationEvent.DEGRADED,
                    dedupe_key="second",
                    title="Second",
                    body="Second",
                    now=now,
                )

            with patch("inky_bird_frame.notifications._deliver", side_effect=enqueue_another):
                result = dispatch_notifications(config, now=now)
            status = notification_status(config)

        self.assertEqual(result["delivered"], 1)
        self.assertEqual(status["pending"], 1)

    def test_dead_letters_can_be_requeued_after_provider_recovery(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            enqueue_notification(
                config,
                NotificationEvent.DEGRADED,
                dedupe_key="dead-letter",
                title="Down",
                body="Down",
                now=now,
            )
            with patch("inky_bird_frame.notifications._deliver", side_effect=RuntimeError("down")):
                for offset in (0, 5, 15):
                    dispatch_notifications(config, now=now + timedelta(minutes=offset))
            before = notification_status(config)
            requeued = requeue_dead_letters(config, now=now + timedelta(minutes=20))
            with patch("inky_bird_frame.notifications._deliver"):
                dispatch_notifications(config, now=now + timedelta(minutes=20))
            after = notification_status(config)

        self.assertEqual(before["dead_letters"], 1)
        self.assertEqual(requeued, 1)
        self.assertEqual(after["dead_letters"], 0)
        self.assertEqual(after["pending"], 0)

    def test_degradation_threshold_and_recovery_are_deduplicated(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                first = record_degradation(
                    config, key="refresh", title="down", body="down", now=now
                )
                second = record_degradation(
                    config,
                    key="refresh",
                    title="down",
                    body="down",
                    now=now + timedelta(minutes=5),
                )
                record_recovery(config, key="refresh", title="up", body="up")
                repeated = record_recovery(config, key="refresh", title="up", body="up")

        self.assertFalse(first["queued"])
        self.assertEqual(second, notify.return_value)
        self.assertEqual(notify.call_count, 2)
        self.assertFalse(repeated["queued"])

    def test_failed_degradation_enqueue_remains_eligible_for_notice(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": False, "failed": 1},
            ) as notify:
                record_degradation(config, key="refresh", title="down", body="down", now=now)
                record_degradation(
                    config,
                    key="refresh",
                    title="down",
                    body="down",
                    now=now + timedelta(minutes=5),
                )
                record_degradation(
                    config,
                    key="refresh",
                    title="down",
                    body="down",
                    now=now + timedelta(minutes=10),
                )
            health = json.loads(
                (config.controller.state_dir / "notification-health.json").read_text()
            )["services"]["refresh"]

        self.assertEqual(notify.call_count, 2)
        self.assertFalse(health["notified"])
        self.assertIsNone(health["last_notice"])

    def test_failed_recovery_enqueue_preserves_health_for_retry(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True, "failed": 0},
            ):
                record_degradation(config, key="refresh", title="down", body="down", now=now)
                record_degradation(
                    config,
                    key="refresh",
                    title="down",
                    body="down",
                    now=now + timedelta(minutes=5),
                )
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": False, "failed": 1},
            ):
                failed = record_recovery(config, key="refresh", title="up", body="up")
            retained = json.loads(
                (config.controller.state_dir / "notification-health.json").read_text()
            )["services"]
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True, "failed": 0},
            ):
                retried = record_recovery(config, key="refresh", title="up", body="up")
            cleared = json.loads(
                (config.controller.state_dir / "notification-health.json").read_text()
            )["services"]

        self.assertEqual(failed["failed"], 1)
        self.assertIn("refresh", retained)
        self.assertTrue(retried["queued"])
        self.assertNotIn("refresh", cleared)

    def test_distinct_incidents_send_distinct_recovery_notifications(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                for incident in range(2):
                    record_degradation(
                        config,
                        key="refresh",
                        title="down",
                        body="down",
                        now=now + timedelta(hours=incident, minutes=1),
                    )
                    record_degradation(
                        config,
                        key="refresh",
                        title="down",
                        body="down",
                        now=now + timedelta(hours=incident, minutes=2),
                    )
                    record_recovery(config, key="refresh", title="up", body="up")

        recovery_keys = [
            call.kwargs["dedupe_key"]
            for call in notify.call_args_list
            if call.args[1] is NotificationEvent.RECOVERED
        ]
        self.assertEqual(len(recovery_keys), 2)
        self.assertEqual(len(set(recovery_keys)), 2)


class DisplayHeartbeatTests(unittest.TestCase):
    def _config(self, temporary: str, *, rotation_minutes: int = 30) -> AppConfig:
        path = Path(temporary) / "config.toml"
        path.write_text(DISPLAY_CONFIG.format(rotation_minutes=rotation_minutes))
        return load_config(path)

    def _write_heartbeat(
        self, config: AppConfig, fetched_at: datetime, *, route: str | None = None
    ) -> None:
        """Write a fetch record; ``route=None`` is the format older controllers wrote."""

        record: dict[str, object] = {"schema_version": 1, "fetched_at": fetched_at.isoformat()}
        if route is not None:
            record["route"] = route
        config.controller.state_dir.mkdir(parents=True, exist_ok=True)
        (config.controller.state_dir / "display-last-fetch.json").write_text(json.dumps(record))

    def _write_wall(self, config: AppConfig, *, members: bool) -> None:
        """Approve one synthetic plate; ``members`` puts it in the default wall view."""

        image = b"synthetic plate"
        species = config.controller.catalog_dir / "species/1-example-bird"
        species.mkdir(parents=True, exist_ok=True)
        for kind in ("portrait", "display"):
            (species / f"{kind}.png").write_bytes(image)
        entry = {
            "taxon_id": 1,
            "common_name": "Example Bird",
            "scientific_name": "Avis exemplum",
            "slug": "example-bird",
            "portrait_path": "species/1-example-bird/portrait.png",
            "display_path": "species/1-example-bird/display.png",
            "portrait_sha256": hashlib.sha256(image).hexdigest(),
            "display_sha256": hashlib.sha256(image).hexdigest(),
            "approved_at": "2026-07-01T00:00:00+00:00",
        }
        catalog = {"schema_version": 1, "generated_at": "2026-07-01T00:00:00+00:00"}
        config.controller.state_dir.mkdir(parents=True, exist_ok=True)
        (config.controller.catalog_dir / "index.json").write_text(
            json.dumps({**catalog, "species": [entry]})
        )
        (config.controller.state_dir / "active-catalog.json").write_text(
            json.dumps({**catalog, "species": [entry] if members else []})
        )

    def _write_success(self, config: AppConfig, succeeded_at: datetime) -> None:
        config.controller.state_dir.mkdir(parents=True, exist_ok=True)
        (config.controller.state_dir / "display-last-success.json").write_text(
            json.dumps({"schema_version": 1, "succeeded_at": succeeded_at.isoformat()})
        )

    def test_stale_display_updates_alert_despite_fresh_fetches(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=True)
            self._write_heartbeat(config, now - timedelta(minutes=5))
            self._write_success(config, now - timedelta(minutes=200))
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                result = check_display_heartbeat(config, now=now)

        self.assertTrue(result["stale"])
        self.assertEqual(result["signal"], "display-update")
        self.assertIs(notify.call_args.args[1], NotificationEvent.DISPLAY_STALE)

    def test_fresh_display_update_overrides_stale_fetch_signal(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_heartbeat(config, now - timedelta(minutes=200))
            self._write_success(config, now - timedelta(minutes=10))
            with patch("inky_bird_frame.notifications.safe_notify") as notify:
                result = check_display_heartbeat(config, now=now)

        self.assertFalse(result["stale"])
        self.assertEqual(result["signal"], "display-update")
        notify.assert_not_called()

    def test_corrupt_success_file_treats_display_as_never_succeeded(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=True)
            self._write_heartbeat(config, now - timedelta(minutes=10))
            config.controller.state_dir.mkdir(parents=True, exist_ok=True)
            (config.controller.state_dir / "display-last-success.json").write_bytes(
                b'{"schema_version": 1, "succeeded_at": "2026-07-10T\xff'
            )
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                result = check_display_heartbeat(config, now=now)

        self.assertTrue(result["stale"])
        self.assertEqual(result["signal"], "catalog-fetch")
        self.assertIn("warning", result)
        self.assertIs(notify.call_args.args[1], NotificationEvent.DISPLAY_STALE)

    def test_non_utf8_heartbeat_is_reported_not_fatal(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            config.controller.state_dir.mkdir(parents=True, exist_ok=True)
            (config.controller.state_dir / "display-last-fetch.json").write_bytes(
                b'{"schema_version": 1, "fetched_at": "2026-\xff\xfe'
            )
            result = check_display_heartbeat(config, now=now)

        self.assertFalse(result["checked"])
        self.assertIn("warning", result)

    def test_fresh_heartbeat_does_not_alert(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_heartbeat(config, now - timedelta(minutes=10))
            self._write_success(config, now - timedelta(minutes=10))
            with patch("inky_bird_frame.notifications.safe_notify") as notify:
                result = check_display_heartbeat(config, now=now)

        self.assertTrue(result["checked"])
        self.assertFalse(result["stale"])
        notify.assert_not_called()

    def test_fetching_without_any_completed_update_alerts(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=True)
            self._write_heartbeat(config, now - timedelta(minutes=5))
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                result = check_display_heartbeat(config, now=now)

        self.assertTrue(result["stale"])
        self.assertEqual(result["signal"], "catalog-fetch")
        self.assertIs(notify.call_args.args[1], NotificationEvent.DISPLAY_STALE)
        self.assertIn("never completed an update", notify.call_args.kwargs["body"])

    def test_stale_heartbeat_alerts_once_across_dispatch_runs(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_heartbeat(config, now - timedelta(minutes=200))
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                first = check_display_heartbeat(config, now=now)
                second = check_display_heartbeat(config, now=now + timedelta(minutes=5))

        self.assertTrue(first["stale"])
        self.assertTrue(second["stale"])
        self.assertEqual(notify.call_count, 1)
        self.assertIs(notify.call_args.args[1], NotificationEvent.DISPLAY_STALE)

    def test_stale_alert_enqueues_display_stale_event(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_heartbeat(config, now - timedelta(minutes=200))
            check_display_heartbeat(config, now=now)
            check_display_heartbeat(config, now=now + timedelta(minutes=5))
            status = notification_status(config)
            state = json.loads((config.controller.state_dir / "notifications.json").read_text())

        self.assertEqual(status["pending"], 1)
        self.assertEqual(state["pending"][0]["event"], "display_stale")

    def test_recovery_after_stale_alert_notifies_once(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_heartbeat(config, now - timedelta(minutes=200))
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                check_display_heartbeat(config, now=now)
                self._write_success(config, now + timedelta(minutes=10))
                recovered = check_display_heartbeat(config, now=now + timedelta(minutes=15))
                repeated = check_display_heartbeat(config, now=now + timedelta(minutes=20))

        self.assertFalse(recovered["stale"])
        self.assertFalse(repeated["stale"])
        events = [call.args[1] for call in notify.call_args_list]
        self.assertEqual(
            events, [NotificationEvent.DISPLAY_STALE, NotificationEvent.DISPLAY_RECOVERED]
        )

    def test_fresh_fetch_of_an_empty_wall_view_is_paused_not_stale(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=False)
            self._write_heartbeat(config, now - timedelta(minutes=5), route="wall")
            self._write_success(config, now - timedelta(minutes=200))
            with patch("inky_bird_frame.notifications.safe_notify") as notify:
                result = check_display_heartbeat(config, now=now)
            health = config.controller.state_dir / "notification-health.json"
            recorded = health.exists()

        self.assertTrue(result["checked"])
        self.assertFalse(result["stale"])
        self.assertTrue(result["paused"])
        self.assertEqual(result["signal"], "catalog-fetch")
        self.assertEqual(result["seen_at"], (now - timedelta(minutes=5)).isoformat())
        self.assertFalse(recorded)
        notify.assert_not_called()

    def test_empty_wall_view_with_a_display_that_stopped_fetching_is_stale(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=False)
            self._write_heartbeat(config, now - timedelta(minutes=200), route="wall")
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                result = check_display_heartbeat(config, now=now)

        self.assertTrue(result["stale"])
        self.assertFalse(result["paused"])
        self.assertIs(notify.call_args.args[1], NotificationEvent.DISPLAY_STALE)

    def test_paused_wall_then_resumed_updates_recover_once(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=False)
            self._write_heartbeat(config, now - timedelta(minutes=200))
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                dead = check_display_heartbeat(config, now=now)
                self._write_heartbeat(config, now + timedelta(minutes=5), route="wall")
                paused = check_display_heartbeat(config, now=now + timedelta(minutes=10))
                self._write_wall(config, members=True)
                self._write_success(config, now + timedelta(minutes=15))
                recovered = check_display_heartbeat(config, now=now + timedelta(minutes=20))

        self.assertTrue(dead["stale"])
        self.assertTrue(paused["paused"])
        self.assertFalse(paused["stale"])
        self.assertFalse(recovered["stale"])
        self.assertFalse(recovered["paused"])
        events = [call.args[1] for call in notify.call_args_list]
        self.assertEqual(
            events, [NotificationEvent.DISPLAY_STALE, NotificationEvent.DISPLAY_RECOVERED]
        )

    def test_unreadable_wall_selection_keeps_the_stale_alert(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=False)
            (config.controller.state_dir / "presentation-access.json").write_text("not json")
            self._write_heartbeat(config, now - timedelta(minutes=5), route="wall")
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                result = check_display_heartbeat(config, now=now)

        self.assertTrue(result["stale"])
        self.assertFalse(result["paused"])
        self.assertIs(notify.call_args.args[1], NotificationEvent.DISPLAY_STALE)

    def test_empty_wall_view_does_not_pause_a_display_on_the_catalog_route(self) -> None:
        # Displays on /v1/catalog never pause for the wall view, so a fresh
        # fetch with a stale panel is still a failed update there.
        for route in ("catalog", None, "unexpected"):
            with self.subTest(route=route):
                now = datetime(2026, 7, 10, tzinfo=UTC)
                with TemporaryDirectory() as temporary:
                    config = self._config(temporary)
                    self._write_wall(config, members=False)
                    self._write_heartbeat(config, now - timedelta(minutes=5), route=route)
                    self._write_success(config, now - timedelta(minutes=200))
                    with patch(
                        "inky_bird_frame.notifications.safe_notify",
                        return_value={"queued": True},
                    ) as notify:
                        result = check_display_heartbeat(config, now=now)

                self.assertTrue(result["stale"])
                self.assertFalse(result["paused"])
                self.assertEqual(result["signal"], "display-update")
                self.assertIs(notify.call_args.args[1], NotificationEvent.DISPLAY_STALE)

    def test_wall_route_fetch_with_a_populated_wall_view_is_stale(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=True)
            self._write_heartbeat(config, now - timedelta(minutes=5), route="wall")
            self._write_success(config, now - timedelta(minutes=200))
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                result = check_display_heartbeat(config, now=now)

        self.assertTrue(result["stale"])
        self.assertFalse(result["paused"])
        self.assertIs(notify.call_args.args[1], NotificationEvent.DISPLAY_STALE)

    def test_missing_heartbeat_stays_silent(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            with patch("inky_bird_frame.notifications.safe_notify") as notify:
                result = check_display_heartbeat(config, now=now)

        self.assertEqual(result, {"checked": False, "stale": None})
        notify.assert_not_called()

    def test_corrupt_heartbeat_is_no_signal_with_warning(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            config.controller.state_dir.mkdir(parents=True, exist_ok=True)
            (config.controller.state_dir / "display-last-fetch.json").write_text("not json")
            with patch("inky_bird_frame.notifications.safe_notify") as notify:
                result = check_display_heartbeat(config, now=now)

        self.assertFalse(result["checked"])
        self.assertIn("Invalid display heartbeat", str(result["warning"]))
        notify.assert_not_called()

    def test_threshold_respects_sixty_minute_floor(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary, rotation_minutes=5)
            self._write_success(config, now - timedelta(minutes=50))
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                within_floor = check_display_heartbeat(config, now=now)
                self._write_success(config, now - timedelta(minutes=61))
                past_floor = check_display_heartbeat(config, now=now)

        self.assertEqual(within_floor["threshold_minutes"], 60)
        self.assertFalse(within_floor["stale"])
        self.assertTrue(past_floor["stale"])
        self.assertEqual(notify.call_count, 1)

    def test_old_update_right_after_the_controller_starts_is_not_stale(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=True)
            self._write_success(config, now - timedelta(minutes=10))
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                before = check_display_heartbeat(config, now=now)
                # The controller is off for four hours, so the display cannot report.
                back = now + timedelta(hours=4)
                record_controller_start(config, now=back)
                checks = [
                    check_display_heartbeat(config, now=back + timedelta(minutes=minutes))
                    for minutes in (0, 5, 10, 15, 20, 25)
                ]
                stale_alerts = notify.call_count
                # The display reports again within a rotation.
                self._write_success(config, back + timedelta(minutes=27))
                resumed = check_display_heartbeat(config, now=back + timedelta(minutes=30))

        self.assertFalse(before["stale"])
        self.assertEqual([check["stale"] for check in checks], [False] * 6)
        self.assertTrue(all(check["resuming"] for check in checks))
        self.assertEqual(stale_alerts, 0)
        self.assertFalse(resumed["stale"])
        self.assertEqual(notify.call_count, 0)

    def test_display_still_silent_after_the_grace_is_stale(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=True)
            self._write_success(config, now - timedelta(minutes=10))
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                check_display_heartbeat(config, now=now)
                back = now + timedelta(hours=4)
                record_controller_start(config, now=back)
                check_display_heartbeat(config, now=back)
                check_display_heartbeat(config, now=back + timedelta(minutes=20))
                late = check_display_heartbeat(config, now=back + timedelta(minutes=40))

        self.assertTrue(late["stale"])
        self.assertFalse(late["resuming"])
        self.assertIs(notify.call_args.args[1], NotificationEvent.DISPLAY_STALE)

    def test_a_long_gap_between_checks_alone_gives_no_grace(self) -> None:
        # A long job can hold up the checks while the controller keeps serving.
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=True)
            record_controller_start(config, now=now - timedelta(days=1))
            self._write_success(config, now - timedelta(minutes=10))
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                check_display_heartbeat(config, now=now)
                late = check_display_heartbeat(config, now=now + timedelta(hours=4))

        self.assertTrue(late["stale"])
        self.assertFalse(late["resuming"])
        self.assertIs(notify.call_args.args[1], NotificationEvent.DISPLAY_STALE)

    def _refilled_wall_run(
        self, *, refill: int, updates_resume: bool = True, end: int = 200
    ) -> tuple[list[dict[str, object]], list[NotificationEvent]]:
        """Check every 5 minutes; rotate every 30; empty the wall from minute 1 to refill."""
        start = datetime(2026, 7, 10, 8, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=True)
            with patch(
                "inky_bird_frame.notifications.safe_notify",
                return_value={"queued": True},
            ) as notify:
                results = []
                for minute in range(end + 1):
                    now = start + timedelta(minutes=minute)
                    if minute in (1, refill):
                        self._write_wall(config, members=minute == refill)
                    if minute % 30 == 0:
                        self._write_heartbeat(config, now, route="wall")
                        if minute == 0 or (minute >= refill and updates_resume):
                            self._write_success(config, now)
                    if minute % 5 == 2:
                        results.append(check_display_heartbeat(config, now=now))
        return results, [call.args[1] for call in notify.call_args_list]

    def test_refilled_wall_view_is_not_stale_before_the_next_rotation(self) -> None:
        # 91 is refilled before any check could call the display stale.
        for refill in (61, 91, 93, 121, 136, 149):
            with self.subTest(refill=refill):
                results, events = self._refilled_wall_run(refill=refill)
                self.assertEqual(events, [])
                self.assertFalse(any(result["stale"] for result in results))
                self.assertFalse(results[-1]["resuming"])
                # Minute 32: one missed rotation is noted but is not a pause yet.
                self.assertFalse(results[6]["paused"])

    def test_display_that_stays_silent_after_a_refill_is_stale(self) -> None:
        results, events = self._refilled_wall_run(refill=121, updates_resume=False)

        self.assertIn(NotificationEvent.DISPLAY_STALE, events)
        self.assertTrue(results[-1]["stale"])
        self.assertFalse(results[-1]["resuming"])

    def test_unreadable_start_record_gives_no_grace(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=True)
            self._write_success(config, now - timedelta(hours=5))
            controller_started_path(config).write_text("{not json")
            result = check_display_heartbeat(config, now=now)

        self.assertTrue(result["stale"])
        self.assertFalse(result["resuming"])

    def test_regular_checks_keep_reporting_a_stale_display(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self._write_wall(config, members=True)
            self._write_success(config, now - timedelta(hours=5))
            results = [
                check_display_heartbeat(config, now=now + timedelta(minutes=minutes))
                for minutes in (0, 5, 10)
            ]

        self.assertEqual([result["stale"] for result in results], [True, True, True])


class NotificationFailureLogTests(unittest.TestCase):
    def test_failed_queueing_is_logged_without_details(self) -> None:
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(CONFIG)
            config = load_config(path)
            with (
                patch(
                    "inky_bird_frame.notifications.enqueue_notification",
                    side_effect=OSError("/private/state/notifications.json"),
                ),
                self.assertLogs("inky_bird_frame.notifications", "WARNING") as logs,
            ):
                result = safe_notify(
                    config,
                    NotificationEvent.TERMINAL_ERROR,
                    dedupe_key="example",
                    title="Example",
                    body="Example",
                )

        self.assertEqual(result["failed"], 1)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("terminal_error", logs.output[0])
        self.assertIn("OSError", logs.output[0])
        self.assertNotIn("/private", logs.output[0])

    def test_failed_health_records_are_logged(self) -> None:
        from inky_bird_frame.notifications import safe_record_degradation, safe_record_recovery

        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(CONFIG)
            config = load_config(path)
            failure = OSError("disk full")
            with (
                patch("inky_bird_frame.notifications.record_degradation", side_effect=failure),
                patch("inky_bird_frame.notifications.record_recovery", side_effect=failure),
                self.assertLogs("inky_bird_frame.notifications", "WARNING") as logs,
            ):
                safe_record_degradation(config, key="refresh", title="Down", body="Down")
                safe_record_recovery(config, key="refresh", title="Up", body="Up")

        self.assertEqual(len(logs.output), 2)
        self.assertTrue(all("refresh" in line and "OSError" in line for line in logs.output))


class NotificationConcurrencyAndTargetTests(unittest.TestCase):
    def _config(self, temporary: str, *, threshold: int = 1) -> AppConfig:
        path = Path(temporary) / "config.toml"
        path.write_text(
            CONFIG.replace(
                "degradation_failure_threshold = 2",
                f"degradation_failure_threshold = {threshold}",
            )
        )
        return load_config(path)

    def test_concurrent_degradation_and_recovery_never_loses_recovery_alert(self) -> None:
        import threading

        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary, threshold=1)
            entered_notify = threading.Event()
            release_notify = threading.Event()
            real_enqueue = enqueue_notification
            first_call = True

            def slowed_enqueue(*args: object, **kwargs: object) -> bool:
                nonlocal first_call
                if first_call:
                    first_call = False
                    entered_notify.set()
                    release_notify.wait(timeout=2.0)
                return real_enqueue(*args, **kwargs)  # type: ignore[arg-type]

            degrade_result: dict[str, object] = {}
            recover_result: dict[str, object] = {}

            def run_degrade() -> None:
                degrade_result.update(
                    record_degradation(config, key="refresh", title="down", body="down", now=now)
                )

            def run_recover() -> None:
                entered_notify.wait(timeout=2.0)
                recover_result.update(record_recovery(config, key="refresh", title="up", body="up"))

            with patch(
                "inky_bird_frame.notifications.enqueue_notification", side_effect=slowed_enqueue
            ):
                t_degrade = threading.Thread(target=run_degrade)
                t_recover = threading.Thread(target=run_recover)
                t_degrade.start()
                t_recover.start()
                self.assertTrue(entered_notify.wait(timeout=2.0))
                # Give recover a moment to attempt acquiring the notification lock.
                t_recover.join(timeout=0.05)
                self.assertTrue(t_recover.is_alive())
                release_notify.set()
                t_degrade.join(timeout=5.0)
                t_recover.join(timeout=5.0)

            state = json.loads((config.controller.state_dir / "notifications.json").read_text())
            events = [item["event"] for item in state["pending"]]

        self.assertTrue(degrade_result.get("queued"))
        self.assertTrue(recover_result.get("queued"))
        self.assertEqual(events, ["degraded", "recovered"])

    def test_concurrent_degradations_within_cooldown_send_only_one_alert(self) -> None:
        import threading

        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary, threshold=1)
            entered_notify = threading.Event()
            release_notify = threading.Event()
            real_enqueue = enqueue_notification
            first_call = True

            def slowed_enqueue(*args: object, **kwargs: object) -> bool:
                nonlocal first_call
                if first_call:
                    first_call = False
                    entered_notify.set()
                    release_notify.wait(timeout=2.0)
                return real_enqueue(*args, **kwargs)  # type: ignore[arg-type]

            results: list[dict[str, object]] = [{}, {}]

            def run_first() -> None:
                results[0] = record_degradation(
                    config, key="refresh", title="down", body="down", now=now
                )

            def run_second() -> None:
                entered_notify.wait(timeout=2.0)
                results[1] = record_degradation(
                    config,
                    key="refresh",
                    title="down",
                    body="down",
                    now=now + timedelta(seconds=1),
                )

            with patch(
                "inky_bird_frame.notifications.enqueue_notification", side_effect=slowed_enqueue
            ):
                t1 = threading.Thread(target=run_first)
                t2 = threading.Thread(target=run_second)
                t1.start()
                t2.start()
                self.assertTrue(entered_notify.wait(timeout=2.0))
                t2.join(timeout=0.05)
                self.assertTrue(t2.is_alive())
                release_notify.set()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)

            state = json.loads((config.controller.state_dir / "notifications.json").read_text())

        self.assertTrue(results[0].get("queued"))
        self.assertFalse(results[1].get("queued"))
        self.assertEqual(len(state["pending"]), 1)

    def test_concurrent_recovery_and_redegradation_creates_fresh_incident_id(self) -> None:
        import threading

        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary, threshold=1)
            record_degradation(config, key="refresh", title="down", body="down", now=now)
            entered_recovery_notify = threading.Event()
            release_recovery_notify = threading.Event()
            real_enqueue = enqueue_notification
            gated = True

            def slowed_enqueue(*args: object, **kwargs: object) -> bool:
                nonlocal gated
                if gated:
                    gated = False
                    entered_recovery_notify.set()
                    release_recovery_notify.wait(timeout=2.0)
                return real_enqueue(*args, **kwargs)  # type: ignore[arg-type]

            def run_recover() -> None:
                record_recovery(config, key="refresh", title="up", body="up")

            def run_redegrade() -> None:
                entered_recovery_notify.wait(timeout=2.0)
                record_degradation(
                    config,
                    key="refresh",
                    title="down again",
                    body="down again",
                    now=now + timedelta(minutes=1),
                )

            with patch(
                "inky_bird_frame.notifications.enqueue_notification", side_effect=slowed_enqueue
            ):
                t_recover = threading.Thread(target=run_recover)
                t_degrade = threading.Thread(target=run_redegrade)
                t_recover.start()
                t_degrade.start()
                self.assertTrue(entered_recovery_notify.wait(timeout=2.0))
                t_degrade.join(timeout=0.05)
                self.assertTrue(t_degrade.is_alive())
                release_recovery_notify.set()
                t_recover.join(timeout=5.0)
                t_degrade.join(timeout=5.0)

            second_recovery = record_recovery(config, key="refresh", title="up2", body="up2")
            state = json.loads((config.controller.state_dir / "notifications.json").read_text())
            events = [item["event"] for item in state["pending"]]

        self.assertTrue(second_recovery.get("queued"))
        self.assertEqual(events, ["degraded", "recovered", "degraded", "recovered"])

    def test_pending_notification_without_subscribed_destination_dead_letters(self) -> None:
        now = datetime(2026, 7, 10, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            config = self._config(temporary)
            self.assertTrue(
                enqueue_notification(
                    config,
                    NotificationEvent.DEGRADED,
                    dedupe_key="orphaned",
                    title="Down",
                    body="Down",
                    now=now,
                )
            )
            unsubscribed = AppConfig(
                discovery=config.discovery,
                controller=config.controller,
                display_node=config.display_node,
                schedule=config.schedule,
                public_catalog=config.public_catalog,
                research=config.research,
                notifications=NotificationsConfig(
                    enabled=True,
                    destinations=(
                        NotificationDestination(
                            name="second",
                            url="ntfy://example-topic",
                            events=(NotificationEvent.TERMINAL_ERROR,),
                        ),
                    ),
                    delivery_retry_minutes=5,
                    max_delivery_attempts=2,
                ),
            )
            dispatch_notifications(unsubscribed, now=now)
            after_first = json.loads(
                (config.controller.state_dir / "notifications.json").read_text()
            )
            dispatch_notifications(unsubscribed, now=now + timedelta(minutes=5))
            after_second = json.loads(
                (config.controller.state_dir / "notifications.json").read_text()
            )

        self.assertEqual(len(after_first["pending"]), 1)
        self.assertEqual(
            after_first["pending"][0]["last_error"], "No configured destination accepts event"
        )
        self.assertEqual(after_first["delivered_ids"], [])
        self.assertEqual(after_second["pending"], [])
        self.assertEqual(len(after_second["dead_letters"]), 1)
        self.assertEqual(after_second["delivered_ids"], [])


if __name__ == "__main__":
    unittest.main()
