from __future__ import annotations

import hashlib
import json
import random
import signal
import unittest
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from inky_bird_frame.config import DisplayNodeConfig, RotationMode
from inky_bird_frame.display_node import (
    _defer_termination,
    _read_state,
    parse_catalog_entries,
    run_display_cycle,
)
from inky_bird_frame.errors import BusyError, CatalogError, DataSourceError


def catalog_payload(images: dict[int, bytes]) -> dict[str, object]:
    species: list[dict[str, object]] = []
    for taxon_id, image in images.items():
        species.append(
            {
                "taxon_id": taxon_id,
                "common_name": f"Bird {taxon_id}",
                "scientific_name": f"Species {taxon_id}",
                "slug": f"bird-{taxon_id}",
                "portrait_path": f"species/{taxon_id}/portrait.png",
                "portrait_sha256": "b" * 64,
                "display_path": f"{taxon_id}.png",
                "display_sha256": hashlib.sha256(image).hexdigest(),
                "approved_at": "2026-07-09T00:00:00+00:00",
            }
        )
    return {"schema_version": 1, "species": species}


def asset_response(images: dict[int, bytes]) -> Callable[[str, float], bytes]:
    def get_asset(url: str, timeout: float) -> bytes:
        del timeout
        taxon_id = int(urlsplit(url).path.rsplit("/", maxsplit=1)[-1].removesuffix(".png"))
        return images[taxon_id]

    return get_asset


class DeferredTerminationTests(unittest.TestCase):
    def test_replay_on_inner_failure(self) -> None:
        delivered: list[int] = []

        def record(number: int, frame: object) -> None:
            delivered.append(number)

        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                delivered.clear()
                previous = signal.signal(signum, record)
                try:
                    error = RuntimeError("draw failed")
                    with self.assertRaises(RuntimeError) as raised, _defer_termination():
                        signal.raise_signal(signum)
                        self.assertEqual(delivered, [])
                        raise error
                    self.assertIs(raised.exception, error)
                    self.assertIs(signal.getsignal(signum), record)
                    self.assertEqual(delivered, [signum])
                finally:
                    signal.signal(signum, previous)


class DisplayNodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.display = SimpleNamespace(width=1600, height=1200)
        display_patcher = patch(
            "inky_bird_frame.display_node.detect_inky_display", return_value=self.display
        )
        display_patcher.start()
        self.addCleanup(display_patcher.stop)
        telemetry_patcher = patch(
            "inky_bird_frame.display_node.post_json",
            return_value={"ok": True, "schema_version": 1},
        )
        self.post_json = telemetry_patcher.start()
        self.addCleanup(telemetry_patcher.stop)

    def test_downloads_verifies_displays_then_skips_unchanged_single_plate(self) -> None:
        image = b"display-image"
        digest = hashlib.sha256(image).hexdigest()
        payload = {
            "schema_version": 1,
            "species": [
                {
                    "taxon_id": 12942,
                    "common_name": "Eastern Bluebird",
                    "scientific_name": "Sialia sialis",
                    "slug": "eastern-bluebird",
                    "portrait_path": "species/12942-eastern-bluebird/portrait.png",
                    "portrait_sha256": "b" * 64,
                    "display_path": "species/12942-eastern-bluebird/display.png",
                    "display_sha256": digest,
                    "approved_at": "2026-07-09T00:00:00+00:00",
                }
            ],
        }
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", return_value=image) as get_bytes,
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                first = run_display_cycle(config)
                second = run_display_cycle(config)

        self.assertEqual(first["display_update"], "sent")
        self.assertEqual(second["display_update"], "unchanged")
        get_bytes.assert_called_once()

    def test_unchanged_plate_advances_to_a_new_catalog_entry(self) -> None:
        first_image = b"first"
        second_image = b"second"
        first_digest = hashlib.sha256(first_image).hexdigest()
        second_digest = hashlib.sha256(second_image).hexdigest()
        entry = {
            "scientific_name": "Example bird",
            "portrait_path": "portrait.png",
            "portrait_sha256": "b" * 64,
            "approved_at": "2026-07-09T00:00:00+00:00",
        }
        payload = {
            "schema_version": 1,
            "species": [
                {
                    **entry,
                    "taxon_id": 1,
                    "common_name": "First bird",
                    "slug": "first-bird",
                    "display_path": "first.png",
                    "display_sha256": first_digest,
                },
                {
                    **entry,
                    "taxon_id": 2,
                    "common_name": "Second bird",
                    "slug": "second-bird",
                    "display_path": "second.png",
                    "display_sha256": second_digest,
                },
            ],
        }
        with TemporaryDirectory() as temporary:
            state_dir = Path(temporary)
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "state.json").write_text(
                json.dumps(
                    {
                        "next_index": 0,
                        "last_sha256": first_digest,
                        "last_display_size": [1600, 1200],
                    }
                )
            )
            config = DisplayNodeConfig("http://controller.test", state_dir)
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch(
                    "inky_bird_frame.display_node.get_bytes", return_value=second_image
                ) as get_bytes,
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                unchanged = run_display_cycle(config)
                updated = run_display_cycle(config)
                state = json.loads((state_dir / "state.json").read_text())

        self.assertEqual(unchanged["display_update"], "unchanged")
        self.assertEqual(updated["taxon_id"], 2)
        self.assertEqual(state["schema_version"], 3)
        get_bytes.assert_called_once()

    def test_checksum_mismatch_fails_without_display_or_state_advance(self) -> None:
        payload = catalog_payload({1: b"one"})
        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", return_value=b"tampered"),
                patch("inky_bird_frame.display_node.show_on_inky") as show_on_inky,
                self.assertRaisesRegex(CatalogError, "checksum mismatch"),
            ):
                run_display_cycle(config)

            self.assertFalse(state_path.exists())
        show_on_inky.assert_not_called()

    def test_successful_cycle_reports_display_success(self) -> None:
        payload = catalog_payload({1: b"one"})

        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload) as get_json,
                patch("inky_bird_frame.display_node.get_bytes", return_value=b"one"),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                run_display_cycle(config)

        get_json.assert_called_once_with("http://controller.test/v1/catalog", 20.0)
        self.assertEqual(
            [call.args for call in self.post_json.call_args_list],
            [
                (
                    "http://controller.test/v1/display-fetch",
                    {"schema_version": 1},
                    10.0,
                ),
                (
                    "http://controller.test/v1/display-success",
                    {"schema_version": 1},
                    10.0,
                ),
            ],
        )

    def test_failed_cycle_does_not_report_display_success(self) -> None:
        payload = catalog_payload({1: b"one"})

        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", return_value=b"tampered"),
                patch("inky_bird_frame.display_node.show_on_inky"),
                self.assertRaisesRegex(CatalogError, "checksum mismatch"),
            ):
                run_display_cycle(config)

        self.assertEqual(
            [call.args[0] for call in self.post_json.call_args_list],
            ["http://controller.test/v1/display-fetch"],
        )

    def test_invalid_catalog_does_not_report_display_fetch(self) -> None:
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch(
                    "inky_bird_frame.display_node.get_json",
                    return_value={"schema_version": 1, "species": "invalid"},
                ),
                self.assertRaisesRegex(CatalogError, "no species list"),
            ):
                run_display_cycle(config)

        self.post_json.assert_not_called()

    def test_empty_selected_wall_pauses_without_success_or_state_change_then_resumes(self) -> None:
        empty = {"schema_version": 1, "species": [], "empty_selection": True}
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test/wall", Path(temporary))
            with (
                patch(
                    "inky_bird_frame.display_node.get_json",
                    side_effect=[empty, catalog_payload({1: b"one"})],
                ),
                patch("inky_bird_frame.display_node.get_bytes", return_value=b"one") as download,
                patch(
                    "inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)
                ) as show,
            ):
                paused = run_display_cycle(config, force=True)
                self.assertEqual(paused["display_update"], "paused")
                self.assertEqual(paused["selection_reason"], "empty_wall_view")
                self.assertFalse((config.state_dir / "state.json").exists())
                download.assert_not_called()
                show.assert_not_called()
                self.assertEqual(
                    [call.args[0] for call in self.post_json.call_args_list],
                    ["http://controller.test/wall/v1/display-fetch"],
                )
                self.assertEqual(run_display_cycle(config)["display_update"], "sent")
                show.assert_called_once()

    def test_empty_catalog_requires_exact_marker_and_selected_wall_opt_in(self) -> None:
        for marker in (False, 1, "true", None):
            with self.subTest(marker=marker), self.assertRaises(CatalogError):
                parse_catalog_entries(
                    {"schema_version": 1, "species": [], "empty_selection": marker},
                    allow_empty_selection=True,
                )
        with self.assertRaises(CatalogError):
            parse_catalog_entries({"schema_version": 1, "species": [], "empty_selection": True})

    def test_controller_without_post_telemetry_does_not_block_display(self) -> None:
        payload = catalog_payload({1: b"one"})
        self.post_json.side_effect = DataSourceError("HTTP 501 from controller")
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload) as get_json,
                patch("inky_bird_frame.display_node.get_bytes", return_value=b"one"),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                result = run_display_cycle(config)

        self.assertEqual(result["display_update"], "sent")
        self.assertEqual(self.post_json.call_count, 2)
        get_json.assert_called_once_with("http://controller.test/v1/catalog", 20.0)

    def test_unsupported_hardware_fails_before_controller_fetch(self) -> None:
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch(
                    "inky_bird_frame.display_node.detect_inky_display",
                    side_effect=ValueError("unsupported Inky display size"),
                ),
                patch("inky_bird_frame.display_node.get_json") as get_json,
                self.assertRaisesRegex(ValueError, "unsupported Inky display size"),
            ):
                run_display_cycle(config)

        get_json.assert_not_called()

    def test_successful_cycle_evicts_stale_and_departed_cache_entries(self) -> None:
        images = {1: b"one", 2: b"two"}
        payload = catalog_payload(images)
        digest = hashlib.sha256(images[1]).hexdigest()
        with TemporaryDirectory() as temporary:
            cache_dir = Path(temporary) / "cache"
            cache_dir.mkdir(parents=True)
            stale = cache_dir / "1-oldhash00000.png"
            stale.write_bytes(b"stale")
            other_active_taxon = cache_dir / "2-otherhash00.png"
            other_active_taxon.write_bytes(b"other")
            departed_taxon = cache_dir / "13-otherhash00.png"
            departed_taxon.write_bytes(b"departed")
            unrelated = cache_dir / "notes.png"
            unrelated.write_bytes(b"unrelated")
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                result = run_display_cycle(config)

            self.assertEqual(result["display_update"], "sent")
            self.assertFalse(stale.exists())
            self.assertFalse(departed_taxon.exists())
            self.assertTrue(other_active_taxon.exists())
            self.assertTrue(unrelated.exists())
            self.assertTrue((cache_dir / f"1-{digest[:12]}.png").exists())

    def test_verified_cached_plate_is_shown_without_downloading_again(self) -> None:
        images = {1: b"one", 2: b"two"}
        payload = catalog_payload(images)
        shown: list[bytes] = []

        def record_panel(path: Path, *, display: SimpleNamespace) -> tuple[int, int]:
            del display
            shown.append(path.read_bytes())
            return 1600, 1200

        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch(
                    "inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)
                ) as get_bytes,
                patch("inky_bird_frame.display_node.show_on_inky", side_effect=record_panel),
            ):
                results = [run_display_cycle(config) for _ in range(3)]

        self.assertEqual([result["taxon_id"] for result in results], [1, 2, 1])
        self.assertEqual([result["display_update"] for result in results], ["sent"] * 3)
        self.assertEqual(get_bytes.call_count, 2)
        self.assertEqual(shown, [b"one", b"two", b"one"])

    def test_corrupt_cached_plate_is_downloaded_again_before_display(self) -> None:
        images = {1: b"one"}
        payload = catalog_payload(images)
        digest = hashlib.sha256(images[1]).hexdigest()
        with TemporaryDirectory() as temporary:
            cached = Path(temporary) / "cache" / f"1-{digest[:12]}.png"
            cached.parent.mkdir(parents=True)
            cached.write_bytes(b"corrupt")
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch(
                    "inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)
                ) as get_bytes,
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                result = run_display_cycle(config)
            repaired = cached.read_bytes()

        self.assertEqual(result["display_update"], "sent")
        get_bytes.assert_called_once()
        self.assertEqual(repaired, b"one")

    def test_non_hex_catalog_hash_never_reads_a_cache_path(self) -> None:
        payload = catalog_payload({1: b"one"})
        species = payload["species"]
        assert isinstance(species, list)
        species[0]["display_sha256"] = "../../outside"
        with TemporaryDirectory() as temporary:
            outside = Path(temporary) / "outside"
            outside.mkdir()
            config = DisplayNodeConfig("http://controller.test", Path(temporary) / "state")
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", return_value=b"one") as get_bytes,
                patch(
                    "inky_bird_frame.display_node._cached_image", return_value=None
                ) as cached_image,
                patch("inky_bird_frame.display_node.show_on_inky") as show_on_inky,
                self.assertRaisesRegex(CatalogError, "checksum mismatch"),
            ):
                run_display_cycle(config)

        cached_image.assert_not_called()
        get_bytes.assert_called_once()
        show_on_inky.assert_not_called()

    def test_unicode_display_path_is_percent_encoded_in_asset_url(self) -> None:
        image = b"unicode-plate"
        payload = {
            "schema_version": 1,
            "species": [
                {
                    "taxon_id": 4711,
                    "common_name": "Piopío",
                    "scientific_name": "Turnagra capensis",
                    "slug": "piopío",
                    "portrait_path": "species/4711-piopío/portrait.png",
                    "portrait_sha256": "b" * 64,
                    "display_path": "species/4711-piopío/display.png",
                    "display_sha256": hashlib.sha256(image).hexdigest(),
                    "approved_at": "2026-07-09T00:00:00+00:00",
                }
            ],
        }
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", return_value=image) as get_bytes,
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                result = run_display_cycle(config)

        self.assertEqual(result["display_update"], "sent")
        self.assertEqual(
            get_bytes.call_args.args[0],
            "http://controller.test/v1/assets/species/4711-piop%C3%ADo/display.png"
            f"?sha256={hashlib.sha256(image).hexdigest()}",
        )

    def test_shuffle_bag_persists_across_cycles_without_replacement(self) -> None:
        images = {1: b"one", 2: b"two", 3: b"three"}
        payload = catalog_payload(images)
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig(
                "http://controller.test",
                Path(temporary),
                RotationMode.SHUFFLE_BAG,
            )
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                first = run_display_cycle(config, rng=random.Random(7))
                second = run_display_cycle(config, rng=random.Random(99))
                state = json.loads((Path(temporary) / "state.json").read_text())

        self.assertNotEqual(first["taxon_id"], second["taxon_id"])
        self.assertEqual(state["schema_version"], 3)
        self.assertEqual(len(state["shuffle_bag_seen"]), 2)
        self.assertEqual(len(state["shuffle_bag_remaining"]), 1)

    def test_shuffle_bag_state_is_independent_from_shuffle_on_mode_switch(self) -> None:
        images = {1: b"one", 2: b"two", 3: b"three"}
        payload = catalog_payload(images)
        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "next_index": 0,
                        "last_sha256": "",
                        "last_taxon_id": 1,
                        "shuffle_remaining": [2],
                        "shuffle_bag_remaining": [3],
                        "shuffle_bag_seen": [1, 2],
                    }
                )
            )
            shuffle_bag_config = DisplayNodeConfig(
                "http://controller.test", Path(temporary), RotationMode.SHUFFLE_BAG
            )
            shuffle_config = DisplayNodeConfig(
                "http://controller.test", Path(temporary), RotationMode.SHUFFLE
            )
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                bag_result = run_display_cycle(shuffle_bag_config, rng=random.Random(1))
                after_bag = json.loads(state_path.read_text())
                shuffle_result = run_display_cycle(shuffle_config, rng=random.Random(1))

        self.assertEqual(bag_result["taxon_id"], 3)
        self.assertEqual(after_bag["shuffle_remaining"], [2])
        self.assertEqual(shuffle_result["taxon_id"], 2)

    def test_display_failure_does_not_advance_shuffle_bag_state(self) -> None:
        images = {1: b"one", 2: b"two"}
        payload = catalog_payload(images)
        original_state = {
            "schema_version": 2,
            "next_index": 0,
            "last_sha256": "",
            "last_taxon_id": 1,
            "shuffle_remaining": [],
            "shuffle_bag_remaining": [2],
            "shuffle_bag_seen": [1],
        }
        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            state_path.write_text(json.dumps(original_state))
            config = DisplayNodeConfig(
                "http://controller.test", Path(temporary), RotationMode.SHUFFLE_BAG
            )
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch(
                    "inky_bird_frame.display_node.show_on_inky", side_effect=OSError("panel failed")
                ),
                self.assertRaisesRegex(OSError, "panel failed"),
            ):
                run_display_cycle(config)
            state_after_failure = json.loads(state_path.read_text())

        self.assertEqual(state_after_failure, original_state)

    def test_a_plate_replaced_by_a_draw_that_never_finished_is_drawn_again(self) -> None:
        """A power loss or a panel error in the middle of a draw leaves the
        panel without the plate the state still names."""
        images = {1: b"one", 2: b"two"}
        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            config = DisplayNodeConfig("http://controller.test", Path(temporary))

            def cycle(taxon_id: int, show: Callable[..., object]) -> dict[str, object]:
                payload = catalog_payload({taxon_id: images[taxon_id]})
                with (
                    patch("inky_bird_frame.display_node.get_json", return_value=payload),
                    patch(
                        "inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)
                    ),
                    patch("inky_bird_frame.display_node.show_on_inky", side_effect=show),
                ):
                    return run_display_cycle(config)

            def cut_off(*_args: object, **_kwargs: object) -> None:
                # What a frame that loses its power now starts from.
                before_the_draw.update(json.loads(state_path.read_text()))
                raise OSError("panel failed")

            before_the_draw: dict[str, object] = {}
            cycle(1, show=lambda *_args, **_kwargs: (1600, 1200))
            drawn = json.loads(state_path.read_text())
            with self.assertRaisesRegex(OSError, "panel failed"):
                cycle(2, show=cut_off)
            self.assertEqual(before_the_draw, drawn | {"last_sha256": ""})
            self.assertEqual(json.loads(state_path.read_text()), before_the_draw)
            self.post_json.reset_mock()
            with self.assertRaisesRegex(OSError, "panel failed"):
                cycle(1, show=cut_off)
            events = [call.args[0].rsplit("/", 1)[-1] for call in self.post_json.call_args_list]
            self.assertEqual(events, ["display-fetch"])
            again = cycle(1, show=lambda *_args, **_kwargs: (1600, 1200))
            self.assertEqual((again["display_update"], again["taxon_id"]), ("sent", 1))
            settled = cycle(1, show=lambda *_args, **_kwargs: (1600, 1200))
            self.assertEqual(settled["display_update"], "unchanged")

    def test_rejects_malformed_state_and_accepts_legacy_state(self) -> None:
        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            state_path.write_text(json.dumps({"next_index": 1, "shuffle_remaining": [2]}))
            legacy = _read_state(state_path)

            state_path.write_text(json.dumps({"schema_version": 4}))
            with self.assertRaises(CatalogError):
                _read_state(state_path)
            state_path.write_text(json.dumps({"schema_version": 3}))
            with self.assertRaises(CatalogError):
                _read_state(state_path)
            state_path.write_text(
                json.dumps(
                    {
                        "schema_version": 3,
                        "next_index": 0,
                        "last_sha256": "",
                        "last_taxon_id": None,
                        "shuffle_remaining": [],
                        "shuffle_bag_remaining": [],
                        "shuffle_bag_seen": [],
                        "last_prioritized_detection_at": None,
                        "prioritized_detection_taxa": [],
                        "last_display_size": [800, True],
                    }
                )
            )
            with self.assertRaises(CatalogError):
                _read_state(state_path)
            state_path.write_text(json.dumps({"shuffle_bag_remaining": [1, 1]}))
            with self.assertRaises(CatalogError):
                _read_state(state_path)
            state_path.write_text(json.dumps({"shuffle_bag_remaining": [0]}))
            with self.assertRaises(CatalogError):
                _read_state(state_path)
            state_path.write_bytes(b"\xff")
            with self.assertRaises(CatalogError):
                _read_state(state_path)

        self.assertEqual(legacy.next_index, 1)
        self.assertEqual(legacy.shuffle_remaining, (2,))
        self.assertIsNone(legacy.last_display_size)

    def test_panel_geometry_change_forces_refresh_then_persists_new_size(self) -> None:
        images = {1: b"one"}
        payload = catalog_payload(images)

        def displayed_size(_path: Path, *, display: SimpleNamespace) -> tuple[int, int]:
            return display.width, display.height

        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch(
                    "inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)
                ) as get_bytes,
                patch(
                    "inky_bird_frame.display_node.show_on_inky", side_effect=displayed_size
                ) as show_on_inky,
            ):
                first = run_display_cycle(config)
                self.display.width = 800
                self.display.height = 480
                second = run_display_cycle(config)
                third = run_display_cycle(config)
                state = json.loads(state_path.read_text())

        self.assertEqual(first["display_update"], "sent")
        self.assertEqual(second["display_update"], "sent")
        self.assertEqual(third["display_update"], "unchanged")
        get_bytes.assert_called_once()
        self.assertEqual(show_on_inky.call_count, 2)
        self.assertEqual(state["last_display_size"], [800, 480])

    def test_latest_detection_preempts_rotation_once_then_newer_detection_preempts(self) -> None:
        images = {1: b"one", 2: b"two", 3: b"three"}
        payload = catalog_payload(images)
        species = payload["species"]
        assert isinstance(species, list)
        species[1]["latest_detection_at"] = "2026-07-13T08:00:00-04:00"
        species[2]["latest_detection_at"] = "2026-07-13T08:05:00-04:00"
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                first = run_display_cycle(config)
                second = run_display_cycle(config)
                species[1]["latest_detection_at"] = "2026-07-13T08:10:00-04:00"
                third = run_display_cycle(config)
                state = json.loads((Path(temporary) / "state.json").read_text())

        self.assertEqual((first["taxon_id"], first["selection_reason"]), (3, "latest_detection"))
        self.assertEqual((second["taxon_id"], second["selection_reason"]), (1, "rotation"))
        self.assertEqual((third["taxon_id"], third["selection_reason"]), (2, "latest_detection"))
        self.assertEqual(state["last_prioritized_detection_at"], "2026-07-13T08:10:00-04:00")

    def run_with_detections(
        self,
        state_dir: Path,
        detections: dict[int, str],
        *,
        now: datetime,
        generated_at: str | None = None,
    ) -> tuple[dict[str, object], dict[str, object]]:
        images = {taxon_id: f"plate-{taxon_id}".encode() for taxon_id in range(1, 5)}
        payload = catalog_payload(images)
        if generated_at is not None:
            payload["generated_at"] = generated_at
        species = payload["species"]
        assert isinstance(species, list)
        for taxon_id, detected_at in detections.items():
            species[taxon_id - 1]["latest_detection_at"] = detected_at
        with (
            patch("inky_bird_frame.display_node.get_json", return_value=payload),
            patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
            patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
        ):
            result = run_display_cycle(
                DisplayNodeConfig("http://controller.test", state_dir), now=now
            )
        return result, json.loads((state_dir / "state.json").read_text())

    def test_future_dated_detection_does_not_switch_off_latest_first(self) -> None:
        wrong = "2027-07-13T08:00:00+00:00"
        now = datetime(2026, 7, 13, 9, 0, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            state_dir = Path(temporary)
            first, saved = self.run_with_detections(
                state_dir, {4: wrong, 3: "2026-07-13T08:00:00+00:00"}, now=now
            )
            later, _ = self.run_with_detections(
                state_dir,
                {4: wrong, 2: "2026-07-14T08:00:00+00:00"},
                now=now + timedelta(days=1),
            )
            only_wrong, kept = self.run_with_detections(
                state_dir, {4: wrong}, now=now + timedelta(days=2)
            )

        self.assertEqual((first["taxon_id"], first["selection_reason"]), (3, "latest_detection"))
        self.assertEqual(saved["last_prioritized_detection_at"], "2026-07-13T08:00:00+00:00")
        self.assertEqual((later["taxon_id"], later["selection_reason"]), (2, "latest_detection"))
        self.assertEqual(only_wrong["selection_reason"], "rotation")
        self.assertEqual(kept["last_prioritized_detection_at"], "2026-07-14T08:00:00+00:00")

    def test_saved_mark_in_the_future_recovers_with_the_next_detection(self) -> None:
        wrong = "2027-07-13T08:00:00+00:00"
        with TemporaryDirectory() as temporary:
            state_dir = Path(temporary)
            # The frame's clock was a year ahead too, so it showed and saved the wrong date.
            _, stuck = self.run_with_detections(
                state_dir, {4: wrong}, now=datetime(2027, 7, 13, 9, 0, tzinfo=UTC)
            )
            result, state = self.run_with_detections(
                state_dir,
                {4: wrong, 2: "2026-07-13T08:00:00+00:00"},
                now=datetime(2026, 7, 13, 9, 0, tzinfo=UTC),
            )

        self.assertEqual(stuck["last_prioritized_detection_at"], wrong)
        self.assertEqual((result["taxon_id"], result["selection_reason"]), (2, "latest_detection"))
        self.assertEqual(state["last_prioritized_detection_at"], "2026-07-13T08:00:00+00:00")
        self.assertEqual(state["prioritized_detection_taxa"], [2])

    def test_frame_with_a_slow_clock_follows_the_time_of_the_catalog(self) -> None:
        behind = datetime(2026, 1, 1, tzinfo=UTC)
        generated_at = "2026-07-13T08:15:00+00:00"
        with TemporaryDirectory() as temporary:
            state_dir = Path(temporary)
            first, _ = self.run_with_detections(
                state_dir,
                {3: "2026-07-13T08:10:00+00:00"},
                now=behind,
                generated_at=generated_at,
            )
            # The saved mark is ahead of this clock, yet it still counts.
            second, state = self.run_with_detections(
                state_dir,
                {3: "2026-07-13T08:10:00+00:00", 2: "2026-07-13T08:05:00+00:00"},
                now=behind,
                generated_at=generated_at,
            )

        self.assertEqual((first["taxon_id"], first["selection_reason"]), (3, "latest_detection"))
        self.assertEqual(second["selection_reason"], "rotation")
        self.assertEqual(state["last_prioritized_detection_at"], "2026-07-13T08:10:00+00:00")

    def test_detection_may_be_a_few_minutes_ahead_of_the_newest_clock(self) -> None:
        now = datetime(2026, 7, 13, 9, 0, tzinfo=UTC)
        for detected_at, generated_at, reason in (
            ("2026-07-13T09:05:00+00:00", None, "latest_detection"),
            ("2026-07-13T09:05:01+00:00", None, "rotation"),
            ("2026-07-13T09:05:00+00:00", "2026-07-13T08:00:00+00:00", "latest_detection"),
            ("2026-07-13T10:05:00+00:00", "2026-07-13T10:00:00+00:00", "latest_detection"),
            ("2026-07-13T10:05:01+00:00", "2026-07-13T10:00:00+00:00", "rotation"),
        ):
            with (
                self.subTest(detected_at=detected_at, generated_at=generated_at),
                TemporaryDirectory() as temporary,
            ):
                result, _ = self.run_with_detections(
                    Path(temporary), {3: detected_at}, now=now, generated_at=generated_at
                )
                self.assertEqual(result["selection_reason"], reason)

    def test_saved_mark_counts_up_to_the_same_few_minutes(self) -> None:
        now = datetime(2026, 7, 13, 9, 0, tzinfo=UTC)
        detections = {3: "2026-07-13T09:05:00+00:00"}
        with TemporaryDirectory() as temporary:
            self.run_with_detections(Path(temporary), detections, now=now)
            detections[2] = "2026-07-13T08:00:00+00:00"
            result, _ = self.run_with_detections(Path(temporary), detections, now=now)

        self.assertEqual(result["selection_reason"], "rotation")

    def test_latest_detection_does_not_repeat_when_it_is_next_in_sequence(self) -> None:
        images = {1: b"one", 2: b"two"}
        payload = catalog_payload(images)
        species = payload["species"]
        assert isinstance(species, list)
        species[0]["latest_detection_at"] = "2026-07-13T08:10:00-04:00"
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                first = run_display_cycle(config)
                second = run_display_cycle(config)

        self.assertEqual((first["taxon_id"], first["selection_reason"]), (1, "latest_detection"))
        self.assertEqual((second["taxon_id"], second["selection_reason"]), (2, "rotation"))

    def test_equal_latest_detection_timestamps_are_each_prioritized(self) -> None:
        images = {1: b"one", 2: b"two", 3: b"three"}
        payload = catalog_payload(images)
        species = payload["species"]
        assert isinstance(species, list)
        species[0]["latest_detection_at"] = "2026-07-13T08:10:00-04:00"
        species[1]["latest_detection_at"] = "2026-07-13T12:10:00+00:00"
        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                first = run_display_cycle(config)
                second = run_display_cycle(config)
                third = run_display_cycle(config)
                state = json.loads(state_path.read_text())

        self.assertEqual((first["taxon_id"], first["selection_reason"]), (1, "latest_detection"))
        self.assertEqual((second["taxon_id"], second["selection_reason"]), (2, "latest_detection"))
        self.assertEqual(third["selection_reason"], "rotation")
        self.assertEqual(state["prioritized_detection_taxa"], [1, 2])

    def test_continuously_redetected_bird_does_not_freeze_rotation(self) -> None:
        images = {taxon_id: f"plate-{taxon_id}".encode() for taxon_id in range(1, 6)}
        payload = catalog_payload(images)
        species = payload["species"]
        assert isinstance(species, list)
        shown: list[object] = []
        reasons: list[object] = []
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                for minute in range(8):
                    species[4]["latest_detection_at"] = f"2026-07-13T08:{minute:02d}:00+00:00"
                    result = run_display_cycle(config)
                    shown.append(result["taxon_id"])
                    reasons.append(result["selection_reason"])

        self.assertEqual(shown, [5, 1, 2, 3, 4, 5, 1, 2])
        self.assertEqual(reasons[0], "latest_detection")
        self.assertEqual(reasons[1:5], ["rotation"] * 4)

    def test_many_redetected_birds_cannot_crowd_out_rotation(self) -> None:
        images = {taxon_id: f"plate-{taxon_id}".encode() for taxon_id in range(1, 9)}
        payload = catalog_payload(images)
        species = payload["species"]
        assert isinstance(species, list)
        reasons: list[object] = []
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                for cycle in range(12):
                    for offset, entry in enumerate(species):
                        entry["latest_detection_at"] = (
                            f"2026-07-13T{8 + cycle:02d}:{offset:02d}:00+00:00"
                        )
                    reasons.append(run_display_cycle(config)["selection_reason"])

        self.assertEqual(reasons[:2], ["latest_detection"] * 2)
        for start in range(len(reasons) - 2):
            self.assertIn("rotation", reasons[start : start + 3])

    def test_recent_display_history_is_optional_and_validated(self) -> None:
        version_three_state = {
            "schema_version": 3,
            "next_index": 2,
            "last_sha256": "",
            "last_taxon_id": 4,
            "shuffle_remaining": [],
            "shuffle_bag_remaining": [],
            "shuffle_bag_seen": [],
            "last_prioritized_detection_at": None,
            "prioritized_detection_taxa": [],
        }
        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            state_path.write_text(json.dumps(version_three_state))
            old = _read_state(state_path)
            state_path.write_text(json.dumps({"next_index": 0}))
            legacy = _read_state(state_path)
            for invalid in (
                {"recent_taxon_ids": [1, 1]},
                {"recent_taxon_ids": [0]},
                {"recent_taxon_ids": "1"},
                {"consecutive_detection_displays": -1},
                {"consecutive_detection_displays": True},
                {"consecutive_detection_displays": "1"},
            ):
                state_path.write_text(json.dumps({**version_three_state, **invalid}))
                with self.assertRaises(CatalogError):
                    _read_state(state_path)

        self.assertEqual(old.next_index, 2)
        self.assertEqual(old.recent_taxon_ids, ())
        self.assertEqual(old.consecutive_detection_displays, 0)
        self.assertEqual(legacy.recent_taxon_ids, ())
        self.assertEqual(legacy.consecutive_detection_displays, 0)

    def test_state_without_display_history_treats_the_current_plate_as_recent(self) -> None:
        images = {1: b"one", 2: b"two", 3: b"three"}
        payload = catalog_payload(images)
        species = payload["species"]
        assert isinstance(species, list)
        species[2]["latest_detection_at"] = "2026-07-13T08:10:00+00:00"
        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "schema_version": 3,
                        "next_index": 0,
                        "last_sha256": hashlib.sha256(images[3]).hexdigest(),
                        "last_taxon_id": 3,
                        "shuffle_remaining": [],
                        "shuffle_bag_remaining": [],
                        "shuffle_bag_seen": [],
                        "last_prioritized_detection_at": None,
                        "prioritized_detection_taxa": [],
                        "last_display_size": [1600, 1200],
                    }
                )
            )
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                result = run_display_cycle(config)
                state = json.loads(state_path.read_text())

        self.assertEqual((result["taxon_id"], result["selection_reason"]), (1, "rotation"))
        self.assertEqual(state["recent_taxon_ids"], [3, 1])
        self.assertEqual(state["consecutive_detection_displays"], 0)

    def test_latest_detection_seeds_empty_shuffle_without_selected_taxon(self) -> None:
        images = {1: b"one", 2: b"two", 3: b"three"}
        payload = catalog_payload(images)
        species = payload["species"]
        assert isinstance(species, list)
        species[1]["latest_detection_at"] = "2026-07-13T08:10:00-04:00"
        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            config = DisplayNodeConfig(
                "http://controller.test", Path(temporary), RotationMode.SHUFFLE
            )
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                first = run_display_cycle(config, rng=random.Random(3))
                state = json.loads(state_path.read_text())
                second = run_display_cycle(config, rng=random.Random(3))
                third = run_display_cycle(config, rng=random.Random(3))

        self.assertEqual((first["taxon_id"], first["selection_reason"]), (2, "latest_detection"))
        self.assertCountEqual(state["shuffle_remaining"], [1, 3])
        self.assertNotIn(2, {second["taxon_id"], third["taxon_id"]})

    def test_latest_detection_failure_does_not_consume_watermark(self) -> None:
        images = {1: b"one", 2: b"two"}
        payload = catalog_payload(images)
        species = payload["species"]
        assert isinstance(species, list)
        species[1]["latest_detection_at"] = "2026-07-13T08:10:00-04:00"
        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch(
                    "inky_bird_frame.display_node.show_on_inky", side_effect=OSError("panel failed")
                ),
                self.assertRaisesRegex(OSError, "panel failed"),
            ):
                run_display_cycle(config)

            self.assertFalse(state_path.exists())

    def test_latest_detection_counts_as_shown_in_shuffle_bag(self) -> None:
        images = {1: b"one", 2: b"two", 3: b"three"}
        payload = catalog_payload(images)
        species = payload["species"]
        assert isinstance(species, list)
        species[2]["latest_detection_at"] = "2026-07-13T08:10:00-04:00"
        initial_state = {
            "schema_version": 2,
            "next_index": 0,
            "last_sha256": hashlib.sha256(images[1]).hexdigest(),
            "last_taxon_id": 1,
            "shuffle_remaining": [],
            "shuffle_bag_remaining": [2, 3],
            "shuffle_bag_seen": [1],
        }
        with TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            state_path.write_text(json.dumps(initial_state))
            config = DisplayNodeConfig(
                "http://controller.test", Path(temporary), RotationMode.SHUFFLE_BAG
            )
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                result = run_display_cycle(config, rng=random.Random(1))
                state = json.loads(state_path.read_text())

        self.assertEqual((result["taxon_id"], result["selection_reason"]), (3, "latest_detection"))
        self.assertEqual(state["shuffle_bag_remaining"], [2])
        self.assertEqual(state["shuffle_bag_seen"], [1, 3])

    def test_latest_detection_priority_can_be_disabled(self) -> None:
        images = {1: b"one", 2: b"two"}
        payload = catalog_payload(images)
        species = payload["species"]
        assert isinstance(species, list)
        species[1]["latest_detection_at"] = "2026-07-13T08:10:00-04:00"
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig(
                "http://controller.test",
                Path(temporary),
                prioritize_latest_detection=False,
            )
            with (
                patch("inky_bird_frame.display_node.get_json", return_value=payload),
                patch("inky_bird_frame.display_node.get_bytes", side_effect=asset_response(images)),
                patch("inky_bird_frame.display_node.show_on_inky", return_value=(1600, 1200)),
            ):
                result = run_display_cycle(config)

        self.assertEqual((result["taxon_id"], result["selection_reason"]), (1, "rotation"))

    def test_rejects_invalid_or_timezone_free_detection_timestamps(self) -> None:
        payload = catalog_payload({1: b"one"})
        species = payload["species"]
        assert isinstance(species, list)
        species[0]["latest_detection_at"] = "not-a-timestamp"
        with self.assertRaisesRegex(CatalogError, "latest detection timestamp"):
            parse_catalog_entries(payload)

        species[0]["latest_detection_at"] = "2026-07-13T08:10:00"
        with self.assertRaisesRegex(CatalogError, "latest detection timestamp"):
            parse_catalog_entries(payload)

    def test_rejects_duplicate_or_empty_catalogs(self) -> None:
        payload = catalog_payload({1: b"one"})
        cast_species = payload["species"]
        assert isinstance(cast_species, list)
        duplicate = dict(cast_species[0])
        cast_species.append(duplicate)

        with self.assertRaises(CatalogError):
            parse_catalog_entries(payload)
        invalid_taxon = catalog_payload({1: b"one"})
        invalid_species = invalid_taxon["species"]
        assert isinstance(invalid_species, list)
        invalid_species[0]["taxon_id"] = True
        with self.assertRaises(CatalogError):
            parse_catalog_entries(invalid_taxon)
        with self.assertRaises(CatalogError):
            parse_catalog_entries({"schema_version": 1, "species": []})

    def test_rejects_overlapping_display_cycles_before_fetching_catalog(self) -> None:
        with TemporaryDirectory() as temporary:
            config = DisplayNodeConfig("http://controller.test", Path(temporary))
            with (
                patch("inky_bird_frame.display_node.fcntl.flock", side_effect=BlockingIOError),
                patch("inky_bird_frame.display_node.get_json") as get_json,
                self.assertRaisesRegex(CatalogError, "already running") as raised,
            ):
                run_display_cycle(config)

        get_json.assert_not_called()
        # Callers tell "try again later" apart from a damaged catalog by type.
        self.assertIsInstance(raised.exception, BusyError)

    def test_sigterm_during_panel_draw_is_deferred_until_state_is_written(self) -> None:
        images = {1: b"plate-one"}
        payload = catalog_payload(images)
        delivered: list[int] = []

        def outer_handler(signum: int, _frame: object) -> None:
            delivered.append(signum)

        def draw_and_signal(_path: Path, **_kwargs: object) -> tuple[int, int]:
            signal.raise_signal(signal.SIGTERM)
            # The outer handler must not run until draw and state commit finish.
            self.assertEqual(delivered, [])
            return (1600, 1200)

        with TemporaryDirectory() as temporary:
            state_dir = Path(temporary)
            config = DisplayNodeConfig("http://controller.test", state_dir)
            previous = signal.signal(signal.SIGTERM, outer_handler)
            try:
                with (
                    patch("inky_bird_frame.display_node.get_json", return_value=payload),
                    patch(
                        "inky_bird_frame.display_node.get_bytes",
                        side_effect=asset_response(images),
                    ),
                    patch("inky_bird_frame.display_node.show_on_inky", side_effect=draw_and_signal),
                ):
                    run_display_cycle(config)
            finally:
                signal.signal(signal.SIGTERM, previous)

            self.assertEqual(delivered, [signal.SIGTERM])
            state = _read_state(state_dir / "state.json")
            self.assertEqual(state.last_sha256, hashlib.sha256(images[1]).hexdigest())


if __name__ == "__main__":
    unittest.main()
