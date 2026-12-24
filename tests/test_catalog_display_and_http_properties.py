"""Property-based tests for catalog projection, privacy, rotation, display fit, and HTTP guards."""

from __future__ import annotations

import hashlib
import random
import re
from datetime import UTC, datetime, timedelta
from http.client import HTTPMessage
from io import BytesIO
from urllib.request import Request

import hypothesis
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from PIL import Image

from inky_bird_frame.catalog import CatalogEntry, mentions_private_text
from inky_bird_frame.config import RotationMode
from inky_bird_frame.display import _fit_canonical_image
from inky_bird_frame.errors import CatalogError, DataSourceError
from inky_bird_frame.http import _HTTPOnlyRedirectHandler, _SameOriginRedirectHandler
from inky_bird_frame.images import (
    COMPACT_HARDWARE_SIZE,
    HARDWARE_SIZE,
    PAPER_COLOR,
    slugify,
)
from inky_bird_frame.selection import select_catalog_entry, select_shuffle_bag_entry
from inky_bird_frame.server import featured_plate_entry, project_catalog

_ALLOWED_ENTRY_KEYS = frozenset(
    {
        "taxon_id",
        "common_name",
        "scientific_name",
        "slug",
        "portrait_path",
        "portrait_sha256",
        "display_path",
        "display_sha256",
        "approved_at",
        "observation_count",
        "latest_detection_at",
    }
)
_PRIVATE_EXTRA_KEYS = st.sampled_from(
    [
        "location",
        "latitude",
        "longitude",
        "zip_code",
        "postal_code",
        "provider",
        "providers",
        "token",
        "api_key",
        "source_path",
    ]
)
_NAME = st.from_regex(r"[A-Za-z][A-Za-z0-9 ]{1,24}", fullmatch=True).filter(
    lambda value: bool(slugify(value))
)


def _sha256_hex(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _make_catalog_entry(taxon_id: int, common_name: str, obs_count: int = 1) -> CatalogEntry:
    slug = slugify(common_name) or f"bird-{taxon_id}"
    return CatalogEntry(
        taxon_id=taxon_id,
        common_name=common_name,
        scientific_name=f"Avis {slug}",
        slug=slug,
        portrait_path=f"species/{taxon_id}-{slug}/portrait.png",
        portrait_sha256=_sha256_hex(f"p:{taxon_id}:{slug}"),
        display_path=f"species/{taxon_id}-{slug}/display.png",
        display_sha256=_sha256_hex(f"d:{taxon_id}:{slug}"),
        approved_at="2026-07-01T00:00:00+00:00",
        observation_count=obs_count,
    )


@given(
    taxa=st.lists(
        st.tuples(
            st.integers(min_value=1, max_value=100_000),
            _NAME,
            st.integers(min_value=0, max_value=500),
            st.booleans(),
        ),
        min_size=1,
        max_size=6,
        unique_by=lambda row: row[0],
    ),
    extra_root_keys=st.dictionaries(_PRIVATE_EXTRA_KEYS, st.text(max_size=24), max_size=4),
    extra_entry_keys=st.dictionaries(_PRIVATE_EXTRA_KEYS, st.text(max_size=24), max_size=4),
)
@example(
    taxa=[(42, "Northern Cardinal", 3, True)],
    extra_root_keys={"location": "Private Town", "latitude": "35.0"},
    extra_entry_keys={"provider": "birdbuddy", "zip_code": "12345"},
)
def test_project_catalog_strips_all_private_and_unknown_fields(
    taxa: list[tuple[int, str, int, bool]],
    extra_root_keys: dict[str, str],
    extra_entry_keys: dict[str, str],
) -> None:
    raw_species = []
    for taxon_id, common_name, count, has_detection in taxa:
        slug = slugify(common_name)
        entry: dict[str, object] = {
            "taxon_id": taxon_id,
            "common_name": common_name,
            "scientific_name": f"Avis {slug}",
            "slug": slug,
            "portrait_path": f"species/{taxon_id}-{slug}/portrait.png",
            "portrait_sha256": _sha256_hex(f"portrait:{taxon_id}"),
            "display_path": f"species/{taxon_id}-{slug}/display.png",
            "display_sha256": _sha256_hex(f"display:{taxon_id}"),
            "approved_at": "2026-07-01T00:00:00+00:00",
            "observation_count": count,
            **extra_entry_keys,
        }
        if has_detection:
            entry["latest_detection_at"] = "2026-07-02T12:00:00+00:00"
        raw_species.append(entry)

    payload: dict[str, object] = {
        "schema_version": 1,
        "generated_at": "2026-07-02T12:00:00+00:00",
        "species": raw_species,
        **extra_root_keys,
    }
    projected, asset_hashes = project_catalog(payload)
    assert set(projected) == {"schema_version", "generated_at", "species"}
    projected_species = projected["species"]
    assert isinstance(projected_species, list)
    assert len(projected_species) == len(taxa)
    for item in projected_species:
        assert isinstance(item, dict)
        assert set(item) <= _ALLOWED_ENTRY_KEYS
        for private_key in extra_entry_keys:
            assert private_key not in item
    assert len(asset_hashes) == 2 * len(taxa)


@given(
    bad_path=st.sampled_from(
        [
            "../etc/passwd",
            "species/1-cardinal/../2-robin/portrait.png",
            "/species/1-cardinal/portrait.png",
            "species/1-cardinal/portrait.jpg",
            "species/.hidden/portrait.png",
            "species\\1-cardinal\\portrait.png",
            "species/1-cardinal/other.png",
        ]
    )
)
@example(bad_path="../etc/passwd")
def test_project_catalog_rejects_noncanonical_asset_paths(bad_path: str) -> None:
    payload = {
        "schema_version": 1,
        "generated_at": "2026-07-02T12:00:00+00:00",
        "species": [
            {
                "taxon_id": 1,
                "common_name": "Cardinal",
                "scientific_name": "Cardinalis cardinalis",
                "slug": "cardinal",
                "portrait_path": bad_path,
                "portrait_sha256": _sha256_hex("p"),
                "display_path": "species/1-cardinal/display.png",
                "display_sha256": _sha256_hex("d"),
                "approved_at": "2026-07-01T00:00:00+00:00",
            }
        ],
    }
    with pytest.raises(CatalogError):
        project_catalog(payload)


@given(
    specs=st.lists(
        st.tuples(
            st.integers(min_value=1, max_value=10_000),
            st.integers(min_value=0, max_value=3600),
            st.one_of(st.none(), st.integers(min_value=0, max_value=3600)),
        ),
        min_size=1,
        max_size=8,
        unique_by=lambda row: row[0],
    ),
    seed=st.integers(min_value=0, max_value=10_000),
)
@example(specs=[(10, 100, None), (20, 50, 10), (5, 50, 10)], seed=1)
def test_featured_plate_entry_is_permutation_invariant_and_prefers_detections(
    specs: list[tuple[int, int, int | None]], seed: int
) -> None:
    base = datetime(2026, 7, 1, tzinfo=UTC)
    entries: list[dict[str, object]] = []
    for taxon_id, approved_offset, detected_offset in specs:
        entry: dict[str, object] = {
            "taxon_id": taxon_id,
            "approved_at": (base + timedelta(seconds=approved_offset)).isoformat(),
        }
        if detected_offset is not None:
            entry["latest_detection_at"] = (base + timedelta(seconds=detected_offset)).isoformat()
        entries.append(entry)

    winner = featured_plate_entry({"species": entries})
    assert winner is not None
    shuffled = list(entries)
    random.Random(seed).shuffle(shuffled)
    assert featured_plate_entry({"species": shuffled}) == winner

    has_any_detection = any("latest_detection_at" in entry for entry in entries)
    if has_any_detection:
        assert "latest_detection_at" in winner


@given(
    term=st.from_regex(r"[a-z]{4,12}", fullmatch=True),
    prefix=st.text(alphabet="abcdefghijklm ", max_size=10),
    suffix=st.text(alphabet="nopqrstuvwxyz ", max_size=10),
    depth=st.integers(min_value=0, max_value=4),
    upper=st.booleans(),
)
@example(term="hometown", prefix="near ", suffix=" park", depth=3, upper=True)
def test_mentions_private_text_detects_nested_case_insensitive_matches(
    term: str, prefix: str, suffix: str, depth: int, upper: bool
) -> None:
    patterns = (re.compile(re.escape(term.casefold())),)
    embedded = f"{prefix}{term.upper() if upper else term}{suffix}"
    node: object = embedded
    for level in range(depth):
        node = [node] if level % 2 == 0 else {"nested": node}
    assert mentions_private_text(node, patterns) is True
    assert mentions_private_text({"safe": [1, True, None, ""]}, patterns) is False


@given(
    taxon_ids=st.lists(
        st.integers(min_value=1, max_value=5000),
        min_size=2,
        max_size=8,
        unique=True,
    ),
    seed=st.integers(min_value=0, max_value=10_000),
)
@example(taxon_ids=[1, 2, 3, 4], seed=7)
def test_shuffle_bag_visits_every_species_once_per_cycle_and_preserves_partition(
    taxon_ids: list[int], seed: int
) -> None:
    entries = [_make_catalog_entry(tid, f"Bird {tid}") for tid in taxon_ids]
    rng = random.Random(seed)
    remaining: list[int] = []
    seen: list[int] = []
    last_taxon: int | None = None
    visited_cycle_one: list[int] = []

    for _ in range(len(entries)):
        selected, remaining, seen = select_shuffle_bag_entry(
            entries,
            last_taxon_id=last_taxon,
            shuffle_bag_remaining=remaining,
            shuffle_bag_seen=seen,
            rng=rng,
        )
        assert not (set(remaining) & set(seen))
        assert set(remaining) | set(seen) == set(taxon_ids)
        assert len(remaining) == len(set(remaining))
        assert len(seen) == len(set(seen))
        visited_cycle_one.append(selected.taxon_id)
        last_taxon = selected.taxon_id

    assert set(visited_cycle_one) == set(taxon_ids)
    assert remaining == []

    # Reshuffling a fresh cycle never immediately repeats the last displayed taxon.
    next_selected, next_remaining, next_seen = select_shuffle_bag_entry(
        entries,
        last_taxon_id=last_taxon,
        shuffle_bag_remaining=remaining,
        shuffle_bag_seen=seen,
        rng=rng,
    )
    assert next_selected.taxon_id != last_taxon
    assert set(next_remaining) | set(next_seen) == set(taxon_ids)


@given(
    taxon_ids=st.lists(
        st.integers(min_value=1, max_value=5000),
        min_size=2,
        max_size=8,
        unique=True,
    ),
    start_index=st.integers(min_value=0, max_value=50),
)
@example(taxon_ids=[10, 20, 30], start_index=0)
def test_sequential_rotation_cycles_all_entries_in_order(
    taxon_ids: list[int], start_index: int
) -> None:
    entries = [_make_catalog_entry(tid, f"Bird {tid}") for tid in taxon_ids]
    idx = start_index
    picked: list[int] = []
    for _ in range(len(entries)):
        selected, idx, shuffle_remaining = select_catalog_entry(
            entries,
            RotationMode.SEQUENTIAL,
            next_index=idx,
            last_taxon_id=None,
            shuffle_remaining=[],
        )
        assert shuffle_remaining == []
        assert 0 <= idx < len(entries)
        picked.append(selected.taxon_id)
    assert set(picked) == set(taxon_ids)
    assert idx == start_index % len(entries)


@given(
    target_size=st.sampled_from([HARDWARE_SIZE, COMPACT_HARDWARE_SIZE]),
    fill=st.tuples(
        st.integers(min_value=0, max_value=255),
        st.integers(min_value=0, max_value=255),
        st.integers(min_value=0, max_value=255),
    ),
)
@example(target_size=COMPACT_HARDWARE_SIZE, fill=(10, 20, 30))
def test_fit_canonical_image_preserves_target_geometry_and_rgb_mode(
    target_size: tuple[int, int], fill: tuple[int, int, int]
) -> None:
    canonical = Image.new("RGB", HARDWARE_SIZE, fill)
    fitted = _fit_canonical_image(canonical, target_size)
    assert isinstance(fitted, Image.Image)
    assert fitted.size == target_size
    assert fitted.mode == "RGB"
    if target_size == COMPACT_HARDWARE_SIZE:
        # 1600x1200 (4:3) letterboxed into 800x480 (5:3) leaves paper-colored side margins.
        assert fitted.getpixel((0, 0)) == PAPER_COLOR


@given(
    header_name=st.sampled_from(
        [
            "Authorization",
            "authorization",
            "AUTHORIZATION",
            "Cookie",
            "Proxy-Authorization",
            "X-Api-Key",
            "X-eBirdApiToken",
        ]
    ),
    secret=st.from_regex(r"[A-Za-z0-9_-]{8,24}", fullmatch=True),
)
@example(header_name="Authorization", secret="BearerSyntheticSecret123")
def test_cross_origin_redirect_strips_sensitive_headers_and_refuses_downgrade(
    header_name: str, secret: str
) -> None:
    handler = _HTTPOnlyRedirectHandler()
    req = Request(
        "https://source.example.test/v1/data",
        headers={header_name: secret, "Accept": "application/json"},
    )
    redirected = handler.redirect_request(
        req,
        BytesIO(b""),
        302,
        "Found",
        HTTPMessage(),
        "https://other.example.test/v1/data",
    )
    assert redirected is not None
    all_headers = {**redirected.headers, **redirected.unredirected_hdrs}
    assert all(name.lower() != header_name.lower() for name in all_headers)
    assert secret not in str(all_headers)

    with pytest.raises(DataSourceError):
        handler.redirect_request(
            req,
            BytesIO(b""),
            302,
            "Found",
            HTTPMessage(),
            "http://source.example.test/v1/data",
        )
    with pytest.raises(DataSourceError):
        handler.redirect_request(
            req,
            BytesIO(b""),
            302,
            "Found",
            HTTPMessage(),
            "ftp://source.example.test/v1/data",
        )

    post_handler = _SameOriginRedirectHandler()
    post_req = Request(
        "https://source.example.test/v1/post",
        data=b"{}",
        headers={header_name: secret},
        method="POST",
    )
    with pytest.raises(DataSourceError):
        post_handler.redirect_request(
            post_req,
            BytesIO(b""),
            307,
            "Temporary Redirect",
            HTTPMessage(),
            "https://other.example.test/v1/post",
        )
    assert hypothesis.__name__ == "hypothesis"


def test_a_detection_with_a_future_date_does_not_stay_the_featured_plate() -> None:
    def entry(taxon_id: int, detected_at: str) -> dict[str, object]:
        approved_at = "2026-01-01T00:00:00+00:00"
        return {
            "taxon_id": taxon_id,
            "approved_at": approved_at,
            "latest_detection_at": detected_at,
        }

    now = datetime(2026, 5, 1, 12, tzinfo=UTC)
    wrong = entry(1, "2031-05-01T12:00:00+00:00")
    real = entry(2, "2026-05-01T11:00:00+00:00")
    slightly_ahead = entry(3, "2026-05-01T12:04:00+00:00")
    assert featured_plate_entry({"species": [wrong, real]}, now=now) == real
    assert featured_plate_entry({"species": [real, slightly_ahead]}, now=now) == slightly_ahead
    assert featured_plate_entry({"species": [wrong]}, now=now) == wrong
