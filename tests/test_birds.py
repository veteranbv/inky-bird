from __future__ import annotations

import json
import unittest
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from inky_bird_frame.birds import (
    TAXONOMY_MATCH_STRATEGY,
    BirdBuddySpecies,
    BirdNetGoSpecies,
    BirdSpecies,
    BirdWeatherSpecies,
    DateRange,
    EbirdArchiveSpecies,
    EbirdSpecies,
    ObservationWindow,
    date_range_for_window,
    fetch_birdnet_go_species,
    fetch_birdweather_species,
    fetch_ebird_observations,
    fetch_inaturalist_birds,
    fetch_inaturalist_taxon_match,
    fetch_taxon_context,
    parse_birdnet_go_species,
    parse_birdnet_taxon,
    parse_birdweather_species,
    parse_ebird_observations,
    parse_inaturalist_species_counts,
    parse_inaturalist_taxon,
    parse_inaturalist_taxon_match,
    parse_observation_window,
    resolve_birdbuddy_species,
    resolve_birdnet_go_species,
    resolve_birdweather_species,
    resolve_ebird_archive_species,
    resolve_ebird_species,
)
from inky_bird_frame.errors import DataSourceError, TaxonomyMatchError


def _winter_wren_taxon() -> dict[str, object]:
    return {
        "id": 1720022,
        "preferred_common_name": "Winter Wren",
        "name": "Nannus hiemalis",
        "matched_term": "Troglodytes troglodytes hiemalis",
        "rank": "species",
        "is_active": True,
        "iconic_taxon_name": "Aves",
    }


class InaturalistParsingTests(unittest.TestCase):
    def test_parse_species_counts_keeps_usable_species(self) -> None:
        payload = {
            "results": [
                {
                    "count": 26,
                    "taxon": {
                        "id": 12942,
                        "preferred_common_name": "Eastern Bluebird",
                        "name": "Sialia sialis",
                        "rank": "species",
                    },
                },
                {
                    "count": 4,
                    "taxon": {
                        "id": 7846,
                        "preferred_common_name": "Flycatcher-shrikes",
                        "name": "Malaconotidae",
                        "rank": "family",
                    },
                },
                {"count": 2, "taxon": {"name": "No common name"}},
                {"count": "bad", "taxon": {"preferred_common_name": "Bad", "name": "Bad bad"}},
            ]
        }

        species = parse_inaturalist_species_counts(payload)

        self.assertEqual(len(species), 1)
        self.assertEqual(species[0].taxon_id, 12942)
        self.assertEqual(species[0].common_name, "Eastern Bluebird")
        self.assertEqual(species[0].scientific_name, "Sialia sialis")
        self.assertEqual(species[0].observation_count, 26)
        self.assertEqual(species[0].source, "iNaturalist")

    def test_parse_species_counts_skips_negative_and_boolean_counts(self) -> None:
        def row(count: object, taxon_id: int, name: str) -> dict[str, object]:
            return {
                "count": count,
                "taxon": {
                    "id": taxon_id,
                    "preferred_common_name": name,
                    "name": f"Fixture {name.lower()}",
                    "rank": "species",
                },
            }

        species = parse_inaturalist_species_counts(
            {"results": [row(-1, 1, "Negative"), row(True, 2, "Boolean"), row(0, 3, "Zero")]}
        )

        self.assertEqual([(item.taxon_id, item.observation_count) for item in species], [(3, 0)])
        with self.assertRaises(DataSourceError):
            parse_inaturalist_species_counts({"results": [row(-1, 1, "Negative")]})

    def test_parse_species_counts_skips_blank_names(self) -> None:
        def row(taxon_id: int, common: str, scientific: str) -> dict[str, object]:
            return {
                "count": 1,
                "taxon": {
                    "id": taxon_id,
                    "preferred_common_name": common,
                    "name": scientific,
                    "rank": "species",
                },
            }

        rows = [row(1, "", "Avis prima"), row(2, " ", "Avis secunda"), row(3, "Third Bird", "")]
        species = parse_inaturalist_species_counts(
            {"results": [*rows, row(4, "Fourth Bird", "Avis quarta")]}
        )

        self.assertEqual([item.taxon_id for item in species], [4])
        with self.assertRaises(DataSourceError):
            parse_inaturalist_species_counts({"results": rows})

    def test_parse_species_counts_rejects_empty_usable_results(self) -> None:
        with self.assertRaises(DataSourceError):
            parse_inaturalist_species_counts({"results": [{"taxon": {}}]})

    def test_parse_species_counts_accepts_an_empty_result_set(self) -> None:
        self.assertEqual(parse_inaturalist_species_counts({"results": []}), [])

    @patch("inky_bird_frame.birds.get_json", return_value={"results": []})
    def test_fetch_species_counts_requests_species_rank(self, get_json: MagicMock) -> None:
        species = fetch_inaturalist_birds(
            latitude=38.0,
            longitude=-77.0,
            radius_km=8,
            limit=50,
            window=ObservationWindow.LAST_30_DAYS,
            today=date(2026, 7, 9),
        )

        self.assertEqual(species, [])
        url = get_json.call_args.args[0]
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["rank"], ["species"])
        self.assertEqual(params["per_page"], ["50"])
        self.assertEqual(params["d1"], ["2026-06-09"])
        # One day past today, for a place that is already in tomorrow.
        self.assertEqual(params["d2"], ["2026-07-10"])

    @patch("inky_bird_frame.birds.get_json", return_value={"results": []})
    def test_fetch_species_counts_sends_no_dates_for_all_time(self, get_json: MagicMock) -> None:
        fetch_inaturalist_birds(
            latitude=38.0,
            longitude=-77.0,
            radius_km=8,
            limit=50,
            window=ObservationWindow.ALL_TIME,
            today=date(2026, 7, 9),
        )

        params = parse_qs(urlsplit(get_json.call_args.args[0]).query)
        self.assertNotIn("d1", params)
        self.assertNotIn("d2", params)

    @patch("inky_bird_frame.birds.get_json", return_value={"results": []})
    def test_fetch_species_counts_uses_explicit_inclusive_dates(self, get_json: MagicMock) -> None:
        fetch_inaturalist_birds(
            latitude=33.6407,
            longitude=-84.4277,
            radius_km=11,
            limit=500,
            date_range=DateRange(date(2026, 7, 13), date(2026, 7, 16)),
        )

        params = parse_qs(urlsplit(get_json.call_args.args[0]).query)
        self.assertEqual(params["d1"], ["2026-07-13"])
        self.assertEqual(params["d2"], ["2026-07-16"])
        self.assertEqual(params["radius"], ["11"])
        self.assertEqual(get_json.call_args.kwargs["error_label"], "iNaturalist API")

    def test_date_range_rejects_partial_or_reversed_dates(self) -> None:
        with self.assertRaisesRegex(ValueError, "both start and end"):
            DateRange(date(2026, 7, 13), None)
        with self.assertRaisesRegex(ValueError, "on or before"):
            DateRange(date(2026, 7, 16), date(2026, 7, 13))

    def test_date_range_for_window(self) -> None:
        today = date(2026, 7, 9)

        self.assertEqual(
            date_range_for_window(ObservationWindow.LAST_DAY, today).as_query_params(),
            {"d1": "2026-07-08", "d2": "2026-07-09"},
        )
        self.assertEqual(
            date_range_for_window(ObservationWindow.LAST_WEEK, today).as_query_params(),
            {"d1": "2026-07-02", "d2": "2026-07-09"},
        )
        self.assertEqual(
            date_range_for_window(ObservationWindow.LAST_30_DAYS, today).as_query_params(),
            {"d1": "2026-06-09", "d2": "2026-07-09"},
        )
        self.assertEqual(
            date_range_for_window(ObservationWindow.LAST_YEAR, today).as_query_params(),
            {"d1": "2025-07-09", "d2": "2026-07-09"},
        )
        self.assertEqual(
            date_range_for_window(ObservationWindow.ALL_TIME, today).as_query_params(),
            {},
        )

    def test_parse_observation_window(self) -> None:
        self.assertIs(parse_observation_window("last-week"), ObservationWindow.LAST_WEEK)
        with self.assertRaises(ValueError):
            parse_observation_window("yesterday-ish")

    def test_parse_taxon_context_extracts_family(self) -> None:
        context = parse_inaturalist_taxon(
            {
                "results": [
                    {
                        "id": 12942,
                        "preferred_common_name": "Eastern Bluebird",
                        "name": "Sialia sialis",
                        "wikipedia_summary": "A small thrush.",
                        "wikipedia_url": "https://example.test/eastern-bluebird",
                        "ancestors": [
                            {"rank": "family", "name": "Turdidae"},
                        ],
                    }
                ]
            }
        )

        self.assertEqual(context.family, "Turdidae")
        self.assertEqual(context.taxon_id, 12942)

    def test_missing_inaturalist_summary_uses_validated_birdnet_context(self) -> None:
        inaturalist = {
            "results": [
                {
                    "id": 5020,
                    "preferred_common_name": "Green Heron",
                    "name": "Butorides virescens",
                    "wikipedia_summary": None,
                    "wikipedia_url": None,
                    "ancestors": [{"rank": "family", "name": "Ardeidae"}],
                }
            ]
        }
        birdnet = {
            "inat_id": 5020,
            "scientific_name": "Butorides virescens",
            "common_name": "Green Heron",
            "descriptions": {"en": "A small North American heron."},
            "wikipedia_urls": {"en": "https://en.wikipedia.org/wiki/Green_heron"},
        }
        with patch(
            "inky_bird_frame.birds.get_json", side_effect=[inaturalist, birdnet]
        ) as get_json:
            context = fetch_taxon_context(5020)

        self.assertEqual(context.family, "Ardeidae")
        self.assertEqual(context.summary, "A small North American heron.")
        self.assertEqual(
            get_json.call_args_list[1].args[0],
            "https://birdnet.cornell.edu/taxonomy/api/species/Butorides%20virescens",
        )

    def test_birdnet_fallback_rejects_identity_mismatch(self) -> None:
        expected = parse_inaturalist_taxon(
            {
                "results": [
                    {
                        "id": 5020,
                        "preferred_common_name": "Green Heron",
                        "name": "Butorides virescens",
                        "ancestors": [{"rank": "family", "name": "Ardeidae"}],
                    }
                ]
            }
        )
        with self.assertRaisesRegex(DataSourceError, "identity"):
            parse_birdnet_taxon(
                {
                    "inat_id": 5020,
                    "scientific_name": "Different species",
                    "common_name": "Green Heron",
                    "descriptions": {"en": "Wrong"},
                    "wikipedia_urls": {"en": "https://example.test"},
                },
                expected,
            )


class EbirdTests(unittest.TestCase):
    def test_parse_observations_keeps_complete_unique_species(self) -> None:
        payload = [
            {
                "speciesCode": "easblu",
                "comName": "Eastern Bluebird",
                "sciName": "Sialia sialis",
                "obsDt": "2026-07-12 08:15",
            },
            {
                "speciesCode": "easblu",
                "comName": "Eastern Bluebird",
                "sciName": "Sialia sialis",
                "obsDt": "2026-07-11 10:00",
            },
            {"speciesCode": "bad"},
        ]

        species = parse_ebird_observations(payload)

        self.assertEqual(len(species), 1)
        self.assertEqual(species[0].species_code, "easblu")

    @patch("inky_bird_frame.birds.get_json", return_value=[])
    def test_fetch_observations_uses_bounded_query_and_secret_header(
        self, get_json: MagicMock
    ) -> None:
        fetch_ebird_observations(
            latitude=38.12345,
            longitude=-77.98765,
            radius_km=11,
            limit=50,
            window=ObservationWindow.LAST_30_DAYS,
            api_key="secret-token",
        )

        url = get_json.call_args.args[0]
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["lat"], ["38.123450"])
        self.assertEqual(params["lng"], ["-77.987650"])
        self.assertEqual(params["dist"], ["11"])
        self.assertEqual(params["back"], ["30"])
        self.assertEqual(params["cat"], ["species"])
        self.assertEqual(get_json.call_args.kwargs["headers"], {"X-eBirdApiToken": "secret-token"})
        self.assertEqual(get_json.call_args.args[1], 90.0)
        self.assertNotIn("secret-token", url)

    def test_taxon_match_requires_one_exact_active_bird_species(self) -> None:
        payload = {
            "results": [
                {
                    "id": 12942,
                    "preferred_common_name": "Eastern Bluebird",
                    "name": "Sialia sialis",
                    "rank": "species",
                    "is_active": True,
                    "iconic_taxon_name": "Aves",
                },
                {
                    "id": 1,
                    "preferred_common_name": "Other bird",
                    "name": "Sialia currucoides",
                    "rank": "species",
                    "is_active": True,
                    "iconic_taxon_name": "Aves",
                },
            ]
        }

        species = parse_inaturalist_taxon_match(payload, "Sialia sialis")

        self.assertEqual(species.taxon_id, 12942)
        self.assertEqual(species.sources, ("eBird",))

    @patch("inky_bird_frame.birds.sleep")
    @patch("inky_bird_frame.birds.get_json")
    def test_taxon_match_paces_inaturalist_requests(
        self, get_json: MagicMock, sleep: MagicMock
    ) -> None:
        get_json.return_value = {
            "results": [
                {
                    "id": 12942,
                    "preferred_common_name": "Eastern Bluebird",
                    "name": "Sialia sialis",
                    "rank": "species",
                    "is_active": True,
                    "iconic_taxon_name": "Aves",
                }
            ]
        }

        species = fetch_inaturalist_taxon_match("Sialia sialis")

        self.assertEqual(species.taxon_id, 12942)
        sleep.assert_called_once_with(1.0)
        self.assertIn("/v1/taxa?", get_json.call_args.args[0])

    def test_taxon_match_accepts_one_exact_scientific_synonym(self) -> None:
        payload = {
            "results": [
                {
                    "id": 1579017,
                    "preferred_common_name": "Cooper's Hawk",
                    "name": "Astur cooperii",
                    "matched_term": "Accipiter cooperii",
                    "rank": "species",
                    "is_active": True,
                    "iconic_taxon_name": "Aves",
                }
            ]
        }

        species = parse_inaturalist_taxon_match(payload, "Accipiter cooperii")

        self.assertEqual(species.taxon_id, 1579017)
        self.assertEqual(species.scientific_name, "Astur cooperii")

    def test_taxon_match_accepts_verified_winter_wren_alias(self) -> None:
        species = parse_inaturalist_taxon_match(
            {"results": [_winter_wren_taxon()]}, "Troglodytes hiemalis"
        )

        self.assertEqual(species.taxon_id, 1720022)
        self.assertEqual(species.scientific_name, "Nannus hiemalis")

    def test_winter_wren_alias_still_requires_the_exact_active_bird_species(self) -> None:
        for changes in (
            {"id": 12345},
            {"name": "Nannus pacificus"},
            {"rank": "subspecies"},
            {"is_active": False},
            {"is_active": None},
            {"iconic_taxon_name": "Mammalia"},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(TaxonomyMatchError, "found 0"),
            ):
                parse_inaturalist_taxon_match(
                    {"results": [_winter_wren_taxon() | changes]}, "Troglodytes hiemalis"
                )

        exact = _winter_wren_taxon() | {"id": 12345, "name": "Troglodytes hiemalis"}
        with self.assertRaisesRegex(TaxonomyMatchError, "found 2"):
            parse_inaturalist_taxon_match(
                {"results": [_winter_wren_taxon(), exact]}, "Troglodytes hiemalis"
            )

    def test_taxon_match_rejects_a_nonexact_search_result(self) -> None:
        payload = {
            "results": [
                {
                    "id": 1579017,
                    "preferred_common_name": "Cooper's Hawk",
                    "name": "Astur cooperii",
                    "matched_term": "Cooper's Hawk",
                    "rank": "species",
                    "is_active": True,
                    "iconic_taxon_name": "Aves",
                }
            ]
        }

        with self.assertRaisesRegex(TaxonomyMatchError, "found 0"):
            parse_inaturalist_taxon_match(payload, "Accipiter cooperii")

    def test_resolution_uses_cached_exact_mapping(self) -> None:
        observation = EbirdSpecies(
            "easblu", "Eastern Bluebird", "Sialia sialis", "2026-07-12 08:15"
        )
        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "crosswalk.json"
            cache.write_text(
                '{"schema_version":1,"entries":{"easblu":'
                '{"scientific_name":"Sialia sialis","common_name":"Eastern Bluebird",'
                '"taxon_id":12942}}}'
            )
            with patch("inky_bird_frame.birds.fetch_inaturalist_taxon_match") as fetch:
                result = resolve_ebird_species([observation], cache)

        fetch.assert_not_called()
        self.assertEqual(result.species[0].taxon_id, 12942)
        self.assertEqual(result.unresolved, [])

    def test_unresolved_mapping_is_deferred_and_cached(self) -> None:
        observation = EbirdSpecies("split", "Split Bird", "Avis split", "2026-07-12")
        now = datetime(2026, 7, 12, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "crosswalk.json"
            with patch(
                "inky_bird_frame.birds.fetch_inaturalist_taxon_match",
                side_effect=TaxonomyMatchError("no exact match"),
            ) as fetch:
                first = resolve_ebird_species([observation], cache, now=now)
                second = resolve_ebird_species([observation], cache, now=now)

        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(first.unresolved, [observation])
        self.assertEqual(second.unresolved, [observation])

    def test_legacy_unresolved_mapping_is_retried_after_match_strategy_upgrade(self) -> None:
        observation = EbirdSpecies("coohaw", "Cooper's Hawk", "Accipiter cooperii", "2026-08-07")
        species = BirdSpecies(1579017, "Cooper's Hawk", "Astur cooperii", 1, "eBird")
        now = datetime(2026, 8, 7, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "crosswalk.json"
            cache.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "entries": {
                            "coohaw": {
                                "scientific_name": "Accipiter cooperii",
                                "retry_at": "2026-08-12T00:00:00+00:00",
                            }
                        },
                    }
                )
            )
            with patch(
                "inky_bird_frame.birds.fetch_inaturalist_taxon_match",
                return_value=species,
            ) as fetch:
                result = resolve_ebird_species([observation], cache, now=now)

        fetch.assert_called_once_with("Accipiter cooperii", timeout_seconds=10.0)
        self.assertEqual(result.unresolved, [])
        self.assertEqual(result.species[0].taxon_id, 1579017)
        self.assertEqual(result.species[0].scientific_name, "Astur cooperii")

    @patch("inky_bird_frame.birds.sleep")
    @patch("inky_bird_frame.birds.get_json")
    def test_winter_wren_alias_rechecks_only_its_existing_deferral(
        self, get_json: MagicMock, sleep: MagicMock
    ) -> None:
        old_name = "Troglodytes hiemalis"
        other_name = "Nannus pacificus"
        now = datetime(2026, 11, 12, tzinfo=UTC)
        observed_at = "2026-11-12T00:00:00Z"
        birdnet_wren = BirdNetGoSpecies("Winter Wren", old_name, 2, observed_at)
        other = BirdNetGoSpecies("Pacific Wren", other_name, 3, observed_at)
        weather_wren = BirdWeatherSpecies(42, "Winter Wren", old_name, 4, observed_at)
        old_miss = {
            "match_strategy": TAXONOMY_MATCH_STRATEGY,
            "scientific_name": old_name,
            "retry_at": "2026-11-18T00:00:00+00:00",
        }
        get_json.return_value = {"results": [_winter_wren_taxon()]}

        with TemporaryDirectory() as temporary:
            birdnet_cache = Path(temporary) / "birdnet.json"
            weather_cache = Path(temporary) / "birdweather.json"
            other_miss = old_miss | {"scientific_name": other_name}
            birdnet_cache.write_text(
                json.dumps(
                    {"schema_version": 1, "entries": {old_name: old_miss, other_name: other_miss}}
                )
            )
            weather_cache.write_text(json.dumps({"schema_version": 1, "entries": {"42": old_miss}}))

            birdnet, birdnet_unresolved = resolve_birdnet_go_species(
                [birdnet_wren, other], birdnet_cache, now=now
            )
            weather, weather_unresolved = resolve_birdweather_species(
                [weather_wren], weather_cache, now=now
            )
            cached, cached_unresolved = resolve_birdnet_go_species(
                [birdnet_wren, other], birdnet_cache, now=now
            )
            stored = json.loads(birdnet_cache.read_text())["entries"]

        self.assertEqual(get_json.call_count, 2)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(birdnet_unresolved, [other])
        self.assertEqual(weather_unresolved, [])
        self.assertEqual(cached_unresolved, [other])
        self.assertEqual(cached, birdnet)
        self.assertEqual(stored[other_name], other_miss)
        self.assertEqual(stored[old_name]["source_scientific_name"], old_name)
        for result, source, count in ((birdnet, "BirdNET-Go", 2), (weather, "BirdWeather", 4)):
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0].taxon_id, 1720022)
            self.assertEqual(result[0].scientific_name, "Nannus hiemalis")
            self.assertEqual(result[0].source, source)
            self.assertEqual(result[0].observation_count, count)

    @patch("inky_bird_frame.birds.sleep")
    @patch("inky_bird_frame.birds.get_json", return_value={"results": []})
    def test_winter_wren_alias_still_caches_a_new_miss(
        self, get_json: MagicMock, sleep: MagicMock
    ) -> None:
        observation = EbirdSpecies("winwre", "Winter Wren", "Troglodytes hiemalis", "2026-11-12")
        now = datetime(2026, 11, 12, tzinfo=UTC)
        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "crosswalk.json"
            first = resolve_ebird_species([observation], cache, now=now)
            second = resolve_ebird_species([observation], cache, now=now)

        self.assertEqual(first.unresolved, [observation])
        self.assertEqual(second, first)
        get_json.assert_called_once()
        sleep.assert_called_once_with(1.0)

    def test_non_persistent_resolution_does_not_create_cache_state(self) -> None:
        observation = EbirdSpecies("easblu", "Eastern Bluebird", "Sialia sialis", "2026-07-12")
        species = BirdSpecies(12942, "Eastern Bluebird", "Sialia sialis", 1, "eBird")
        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "state/crosswalk.json"
            with patch(
                "inky_bird_frame.birds.fetch_inaturalist_taxon_match",
                return_value=species,
            ):
                result = resolve_ebird_species([observation], cache, persist_cache=False)

            state_exists = cache.parent.exists()

        self.assertEqual(result.species, [species])
        self.assertFalse(state_exists)

    def test_resolution_preserves_progress_before_transient_failure(self) -> None:
        observations = [
            EbirdSpecies("easblu", "Eastern Bluebird", "Sialia sialis", "2026-07-12"),
            EbirdSpecies("norcar", "Northern Cardinal", "Cardinalis cardinalis", "2026-07-12"),
        ]
        bluebird = BirdSpecies(12942, "Eastern Bluebird", "Sialia sialis", 1, "eBird")
        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "crosswalk.json"
            with (
                patch(
                    "inky_bird_frame.birds.fetch_inaturalist_taxon_match",
                    side_effect=[bluebird, DataSourceError("temporary outage")],
                ),
                self.assertRaisesRegex(DataSourceError, "temporary outage"),
            ):
                resolve_ebird_species(observations, cache)
            with (
                patch(
                    "inky_bird_frame.birds.fetch_inaturalist_taxon_match",
                    side_effect=DataSourceError("still unavailable"),
                ) as fetch,
                self.assertRaisesRegex(DataSourceError, "still unavailable"),
            ):
                resolve_ebird_species(observations, cache)

        fetch.assert_called_once_with("Cardinalis cardinalis", timeout_seconds=10.0)


class BirdWeatherTests(unittest.TestCase):
    def test_parse_species_keeps_complete_unique_avian_detections(self) -> None:
        payload = {
            "success": True,
            "species": [
                {
                    "id": 42,
                    "commonName": "Eastern Bluebird",
                    "scientificName": "Sialia sialis",
                    "classification": "avian",
                    "detections": {"total": 7},
                    "latestDetectionAt": "2026-07-12T08:15:00-04:00",
                },
                {
                    "id": 42,
                    "commonName": "Eastern Bluebird",
                    "scientificName": "Sialia sialis",
                    "classification": "avian",
                    "detections": {"total": 6},
                    "latestDetectionAt": "2026-07-11T08:15:00-04:00",
                },
                {
                    "id": 9,
                    "commonName": "Little Brown Bat",
                    "scientificName": "Myotis lucifugus",
                    "classification": "bat",
                    "detections": {"total": 2},
                    "latestDetectionAt": "2026-07-12T01:00:00-04:00",
                },
            ],
        }

        species = parse_birdweather_species(payload)

        self.assertEqual(
            species,
            [
                BirdWeatherSpecies(
                    42,
                    "Eastern Bluebird",
                    "Sialia sialis",
                    7,
                    "2026-07-12T08:15:00-04:00",
                )
            ],
        )

    def test_parse_species_rejects_unsuccessful_response(self) -> None:
        with self.assertRaisesRegex(DataSourceError, "not successful"):
            parse_birdweather_species({"success": False})

    def test_parse_species_rejects_invalid_detection_timestamp(self) -> None:
        payload = {
            "success": True,
            "species": [
                {
                    "id": 42,
                    "commonName": "Eastern Bluebird",
                    "scientificName": "Sialia sialis",
                    "classification": "avian",
                    "detections": {"total": 7},
                    "latestDetectionAt": "not-a-timestamp",
                }
            ],
        }

        with self.assertRaisesRegex(DataSourceError, "usable avian species"):
            parse_birdweather_species(payload)

    @patch("inky_bird_frame.birds.get_json", return_value={"success": True, "species": []})
    def test_fetch_species_bounds_window_and_redacts_token(self, get_json: MagicMock) -> None:
        fetch_birdweather_species(
            token="station/token",
            limit=50,
            window=ObservationWindow.LAST_YEAR,
            today=date(2026, 7, 12),
        )

        url = get_json.call_args.args[0]
        params = parse_qs(urlsplit(url).query)
        self.assertIn("station%2Ftoken", url)
        self.assertEqual(params["from"], ["2025-07-12"])
        self.assertEqual(params["to"], ["2026-07-12"])
        self.assertEqual(params["classification"], ["avian"])
        self.assertEqual(get_json.call_args.kwargs["error_label"], "BirdWeather API")

    def test_resolution_preserves_detection_count_and_source(self) -> None:
        detection = BirdWeatherSpecies(
            42,
            "Eastern Bluebird",
            "Sialia sialis",
            7,
            "2026-07-12T08:15:00-04:00",
        )
        match = BirdSpecies(12942, "Eastern Bluebird", "Sialia canonicalis", 1, "eBird")
        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "crosswalk.json"
            with patch("inky_bird_frame.birds.fetch_inaturalist_taxon_match", return_value=match):
                species, unresolved = resolve_birdweather_species([detection], cache)

        self.assertEqual(unresolved, [])
        self.assertEqual(species[0].taxon_id, 12942)
        self.assertEqual(species[0].scientific_name, "Sialia canonicalis")
        self.assertEqual(species[0].observation_count, 7)
        self.assertEqual(species[0].sources, ("BirdWeather",))
        self.assertEqual(species[0].latest_detection_at, detection.latest_detection_at)

    def test_resolution_caches_source_and_canonical_scientific_names(self) -> None:
        detection = BirdWeatherSpecies(
            344,
            "Cooper's Hawk",
            "Accipiter cooperii",
            7,
            "2026-08-07T08:15:00-04:00",
        )
        match = BirdSpecies(1579017, "Cooper's Hawk", "Astur cooperii", 1, "eBird")
        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "crosswalk.json"
            with patch(
                "inky_bird_frame.birds.fetch_inaturalist_taxon_match", return_value=match
            ) as fetch:
                first, first_unresolved = resolve_birdweather_species([detection], cache)
                second, second_unresolved = resolve_birdweather_species([detection], cache)
            cached = json.loads(cache.read_text())

        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(first_unresolved, [])
        self.assertEqual(second_unresolved, [])
        self.assertEqual(first[0].scientific_name, "Astur cooperii")
        self.assertEqual(second[0].scientific_name, "Astur cooperii")
        self.assertEqual(
            cached["entries"]["344"],
            {
                "common_name": "Cooper's Hawk",
                "resolved_at": cached["entries"]["344"]["resolved_at"],
                "scientific_name": "Astur cooperii",
                "source_scientific_name": "Accipiter cooperii",
                "taxon_id": 1579017,
            },
        )


class BirdNetGoTests(unittest.TestCase):
    def test_parse_species_keeps_complete_unique_summaries(self) -> None:
        payload = [
            {
                "common_name": "Eastern Bluebird",
                "scientific_name": "Sialia sialis",
                "count": 7,
                "last_heard": "2026-08-09T08:15:00-04:00",
            },
            {
                "common_name": "Eastern Bluebird",
                "scientific_name": "Sialia sialis",
                "count": 6,
                "last_heard": "2026-08-08T08:15:00-04:00",
            },
            {
                "common_name": "Invalid timestamp",
                "scientific_name": "Avis invalida",
                "count": 2,
                "last_heard": "yesterday",
            },
        ]

        self.assertEqual(
            parse_birdnet_go_species(payload),
            [
                BirdNetGoSpecies(
                    "Eastern Bluebird",
                    "Sialia sialis",
                    7,
                    "2026-08-09T08:15:00-04:00",
                )
            ],
        )

    def test_parse_species_rejects_nonempty_unusable_response(self) -> None:
        with self.assertRaisesRegex(DataSourceError, "usable species summaries"):
            parse_birdnet_go_species([{"scientific_name": "Sialia sialis"}])

    @patch("inky_bird_frame.birds.get_json", return_value=[])
    def test_fetch_species_uses_summary_api_and_window(self, get_json: MagicMock) -> None:
        fetch_birdnet_go_species(
            base_url="http://birdnet-go.local/",
            limit=50,
            window=ObservationWindow.LAST_WEEK,
            today=date(2026, 8, 9),
        )

        url = get_json.call_args.args[0]
        self.assertEqual(urlsplit(url).path, "/api/v2/analytics/species/summary")
        self.assertEqual(
            parse_qs(urlsplit(url).query),
            {"limit": ["50"], "start_date": ["2026-08-02"], "end_date": ["2026-08-10"]},
        )
        self.assertEqual(get_json.call_args.kwargs["error_label"], "BirdNET-Go API")

    def test_station_ahead_of_the_controller_time_zone_keeps_todays_birds(self) -> None:
        # 09:00 on 2 June at the station; the controller's UTC clock reads 1 June.
        station = timezone(timedelta(hours=12))
        now = datetime(2026, 6, 2, 9, 0, tzinfo=station)
        heard = {
            "Prosthemadera novaeseelandiae": now - timedelta(hours=2),
            "Turdus merula": now - timedelta(days=1),
            "Gerygone igata": now - timedelta(days=3),
        }

        def summary(url: str, *_args: object, **_kwargs: object) -> object:
            # BirdNET-Go compares the station's own dates, both ends inclusive.
            query = parse_qs(urlsplit(url).query)
            start, end = query["start_date"][0], query["end_date"][0]
            return [
                {
                    "common_name": name,
                    "scientific_name": name,
                    "count": 1,
                    "last_heard": at.isoformat(),
                }
                for name, at in heard.items()
                if start <= at.date().isoformat() <= end
            ]

        with patch("inky_bird_frame.birds.get_json", side_effect=summary):
            species = fetch_birdnet_go_species(
                base_url="http://birdnet-go.local",
                limit=50,
                window=ObservationWindow.LAST_DAY,
                today=now.astimezone(UTC).date(),
            )

        self.assertEqual(
            [item.scientific_name for item in species],
            ["Prosthemadera novaeseelandiae", "Turdus merula"],
        )

    def test_resolution_preserves_count_source_and_timestamp(self) -> None:
        detection = BirdNetGoSpecies(
            "Eastern Bluebird",
            "Sialia sialis",
            7,
            "2026-08-09T08:15:00-04:00",
        )
        match = BirdSpecies(12942, "Eastern Bluebird", "Sialia sialis", 1, "eBird")
        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "crosswalk.json"
            with patch("inky_bird_frame.birds.fetch_inaturalist_taxon_match", return_value=match):
                species, unresolved = resolve_birdnet_go_species([detection], cache)

        self.assertEqual(unresolved, [])
        self.assertEqual(species[0].observation_count, 7)
        self.assertEqual(species[0].sources, ("BirdNET-Go",))
        self.assertEqual(species[0].latest_detection_at, detection.latest_detection_at)


class EbirdArchiveTaxonomyTests(unittest.TestCase):
    def test_resolution_preserves_occurrence_count_without_inventing_timestamp(self) -> None:
        observation = EbirdArchiveSpecies("Eastern Bluebird", "Sialia sialis", 7)
        match = BirdSpecies(12942, "Eastern Bluebird", "Sialia sialis", 1, "eBird")
        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "crosswalk.json"
            with patch("inky_bird_frame.birds.fetch_inaturalist_taxon_match", return_value=match):
                species, unresolved = resolve_ebird_archive_species([observation], cache)

        self.assertEqual(unresolved, [])
        self.assertEqual(species[0].observation_count, 7)
        self.assertEqual(species[0].sources, ("eBird Archive",))
        self.assertIsNone(species[0].latest_detection_at)


class BirdBuddyTaxonomyTests(unittest.TestCase):
    def test_resolution_preserves_detection_count_source_and_timestamp(self) -> None:
        detection = BirdBuddySpecies(
            "species-bluebird",
            "Eastern Bluebird",
            "Sialia sialis",
            3,
            "2026-08-03T12:30:00+00:00",
        )
        match = BirdSpecies(12942, "Eastern Bluebird", "Sialia sialis", 1, "eBird")
        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "crosswalk.json"
            with patch("inky_bird_frame.birds.fetch_inaturalist_taxon_match", return_value=match):
                species, unresolved = resolve_birdbuddy_species([detection], cache)

        self.assertEqual(unresolved, [])
        self.assertEqual(species[0].taxon_id, 12942)
        self.assertEqual(species[0].observation_count, 3)
        self.assertEqual(species[0].sources, ("Bird Buddy",))
        self.assertEqual(species[0].latest_detection_at, detection.latest_detection_at)


if __name__ == "__main__":
    unittest.main()
