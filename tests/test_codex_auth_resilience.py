"""Tests for Codex auth/quota errors, generation circuit breaker, alerts, and run pruning."""

from __future__ import annotations

import json
import os
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from inky_bird_frame.birds import BirdSpecies
from inky_bird_frame.cli import generate_command
from inky_bird_frame.codex_runner import (
    CodexRunner,
    clear_codex_auth_failure,
    codex_auth_health_path,
    read_codex_auth_failure,
    record_codex_auth_failure,
)
from inky_bird_frame.config import load_config
from inky_bird_frame.controller import (
    DiscoverySnapshot,
    _prune_old_run_logs,
    run_generation_cycle,
)
from inky_bird_frame.errors import CodexAuthError, CodexQuotaError, GenerationError
from inky_bird_frame.installation import CheckStatus, CommandResult, _codex_auth_check
from inky_bird_frame.models import SpeciesProfileData
from inky_bird_frame.notifications import notification_state_path
from inky_bird_frame.retry import RetryStore

CONFIG_TEMPLATE = """
[discovery]
zip_code = "12345"
radius_km = 8
species_limit = 50
window = "last-30-days"

[controller]
workspace_dir = "workspace"
catalog_dir = "catalog"
state_dir = "controller-state"
codex_path = "{codex}"
bind_host = "0.0.0.0"
port = 8793
references_per_species = 4
generations_per_cycle = 2
max_generation_attempts = 3
max_species_attempts_per_cycle = 5

[display_node]
controller_url = "http://controller.test:8793"
state_dir = "display-state"

[notifications]
enabled = true
degradation_failure_threshold = 3
degradation_window_minutes = 30
cooldown_minutes = 360

[[notifications.destinations]]
name = "synthetic"
url = "json://example.test/hook"
events = ["degraded", "recovered", "terminal_error", "generation_approved"]
"""


def _stub_executable(root: Path, body: str) -> Path:
    stub = root / "codex"
    stub.write_text(f"#!/bin/sh\n{body}\n")
    stub.chmod(0o755)
    return stub


def _species(taxon_id: int = 1, common: str = "Test Bird", sci: str = "Avis test") -> BirdSpecies:
    return BirdSpecies(taxon_id, common, sci, 1, "test")


def _profile() -> SpeciesProfileData:
    return SpeciesProfileData(
        taxon_id=1,
        common_name="Test Bird",
        scientific_name="Avis test",
        family="Testidae",
        measurements={"length": "1 in", "wingspan": "2 in", "weight": "3 oz"},
        field_marks=["one", "two", "three", "four"],
        habitat="Woods",
        behavior="Perches",
        palette=["red", "green", "blue"],
        sources=[
            {"title": "One", "url": "https://birds.example/one"},
            {"title": "Two", "url": "https://field.example/two"},
        ],
    )


def _write_config(tmp_path: Path) -> Path:
    codex = _stub_executable(tmp_path, "exit 0")
    (tmp_path / "workspace").mkdir(exist_ok=True)
    (tmp_path / "catalog").mkdir(exist_ok=True)
    (tmp_path / "controller-state").mkdir(exist_ok=True)
    config_path = tmp_path / "config.toml"
    config_path.write_text(CONFIG_TEMPLATE.format(codex=codex))
    config_path.chmod(0o600)
    return config_path


@pytest.mark.parametrize(
    "stderr_line",
    [
        (
            "ERROR codex_login::auth::manager: Failed to refresh token "
            "status=401 Unauthorized detail=TokenErrorDetail { "
            'error_code: Some("refresh_token_invalidated") }'
        ),
        (
            "ERROR codex_login::auth::manager: Failed to refresh token: "
            "Your access token could not be refreshed because your refresh token "
            "has expired. Please log out and sign in again."
        ),
        (
            "ERROR codex_models_manager::manager: unexpected status 401 Unauthorized: "
            "Could not parse your authentication token."
        ),
        'detail=TokenErrorDetail { error_code: Some("refresh_token_reused") }',
    ],
)
def test_codex_runner_classifies_auth_failures(tmp_path: Path, stderr_line: str) -> None:
    stub = _stub_executable(tmp_path, f"cat <<'EOF' >&2\n{stderr_line}\nEOF\nexit 1")
    runner = CodexRunner(stub, tmp_path)
    with pytest.raises(CodexAuthError, match="codex login --device-auth"):
        runner.generate_plate(
            _species(), _profile(), [], [], tmp_path / "plate.png", tmp_path / "01-profile.log"
        )


def test_codex_runner_classifies_usage_limit(tmp_path: Path) -> None:
    msg = (
        "ERROR: You have hit your usage limit. "
        "Visit https://chatgpt.com/codex/settings/usage to purchase more credits"
    )
    stub = _stub_executable(tmp_path, f'echo "{msg}" >&2\nexit 1')
    runner = CodexRunner(stub, tmp_path)
    with pytest.raises(CodexQuotaError, match="usage limit"):
        runner.generate_plate(
            _species(), _profile(), [], [], tmp_path / "plate.png", tmp_path / "01-profile.log"
        )


def test_codex_runner_keeps_generic_generation_error(tmp_path: Path) -> None:
    stub = _stub_executable(tmp_path, 'echo "ordinary tool crash" >&2\nexit 2')
    runner = CodexRunner(stub, tmp_path)
    with pytest.raises(GenerationError) as exc_info:
        runner.generate_plate(
            _species(), _profile(), [], [], tmp_path / "plate.png", tmp_path / "01-profile.log"
        )
    assert not isinstance(exc_info.value, (CodexAuthError, CodexQuotaError))


def test_codex_auth_health_record_read_and_clear(tmp_path: Path) -> None:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    assert read_codex_auth_failure(tmp_path) is None
    record_codex_auth_failure(tmp_path, "Codex auth 401", now=now)
    assert codex_auth_health_path(tmp_path).is_file()
    recorded = read_codex_auth_failure(tmp_path)
    assert recorded == (now, "Codex auth 401")
    clear_codex_auth_failure(tmp_path)
    assert read_codex_auth_failure(tmp_path) is None


def test_doctor_codex_auth_check_fails_on_recorded_auth_error_until_relogin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex = _stub_executable(tmp_path, "exit 0")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    fake_home = tmp_path / "home"
    auth_file = fake_home / ".codex" / "auth.json"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text('{"auth_mode": "chatgpt"}')
    old_ts = datetime(2026, 11, 1, 12, 0, tzinfo=UTC).timestamp()
    os.utime(auth_file, (old_ts, old_ts))

    failed_at = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    record_codex_auth_failure(state_dir, "Codex authentication failed", now=failed_at)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    status_ok = CommandResult(0, "Logged in using ChatGPT", "")
    with patch("inky_bird_frame.installation._run", return_value=status_ok):
        failed_check = _codex_auth_check(codex, state_dir=state_dir)
    assert failed_check.status is CheckStatus.FAIL
    assert "failed on the last generation run" in failed_check.summary

    # Updating auth.json after failed_at clears the doctor failure immediately.
    new_ts = (failed_at + timedelta(minutes=5)).timestamp()
    os.utime(auth_file, (new_ts, new_ts))
    with patch("inky_bird_frame.installation._run", return_value=status_ok):
        recovered_check = _codex_auth_check(codex, state_dir=state_dir)
    assert recovered_check.status is CheckStatus.PASS


def test_doctor_codex_auth_check_honors_codex_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex = _stub_executable(tmp_path, "exit 0")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    default_home = tmp_path / "default-home"
    default_auth = default_home / ".codex" / "auth.json"
    default_auth.parent.mkdir(parents=True)
    default_auth.write_text('{"auth_mode": "chatgpt"}')
    custom_codex_home = tmp_path / "custom-codex-home"
    custom_auth = custom_codex_home / "auth.json"
    custom_auth.parent.mkdir(parents=True)
    custom_auth.write_text('{"auth_mode": "chatgpt"}')

    failed_at = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    old_ts = (failed_at - timedelta(hours=1)).timestamp()
    new_ts = (failed_at + timedelta(minutes=5)).timestamp()
    os.utime(default_auth, (new_ts, new_ts))
    os.utime(custom_auth, (old_ts, old_ts))

    record_codex_auth_failure(state_dir, "Codex authentication failed", now=failed_at)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: default_home))
    monkeypatch.setenv("CODEX_HOME", str(custom_codex_home))

    status_ok = CommandResult(0, "Logged in using ChatGPT", "")
    # An update to ~/.codex/auth.json must NOT clear a failure when CODEX_HOME points elsewhere.
    with patch("inky_bird_frame.installation._run", return_value=status_ok):
        still_failed = _codex_auth_check(codex, state_dir=state_dir)
    assert still_failed.status is CheckStatus.FAIL

    # Updating $CODEX_HOME/auth.json clears the failure.
    os.utime(custom_auth, (new_ts, new_ts))
    with patch("inky_bird_frame.installation._run", return_value=status_ok):
        recovered = _codex_auth_check(codex, state_dir=state_dir)
    assert recovered.status is CheckStatus.PASS


def test_generation_cycle_circuit_breaks_on_codex_auth_without_burning_retries(
    tmp_path: Path,
) -> None:
    config_path = _write_config(tmp_path)
    config = load_config(config_path)
    bird_a = _species(101, "Dickcissel", "Spiza americana")
    bird_b = _species(202, "Mute Swan", "Cygnus olor")
    snapshot = DiscoverySnapshot(
        refreshed_at=datetime.now(UTC),
        place_name="Test",
        state="VA",
        species=[bird_a, bird_b],
        configuration_revision=config.discovery_revision,
    )

    calls: list[int] = []

    def fake_generate(cfg: object, species: BirdSpecies, *args: object, **kwargs: object) -> None:
        calls.append(species.taxon_id)
        raise CodexAuthError("Codex authentication failed; re-run `codex login --device-auth`")

    with (
        patch("inky_bird_frame.controller._read_discovery_snapshot", return_value=snapshot),
        patch("inky_bird_frame.controller.generate_candidate", side_effect=fake_generate),
    ):
        result = run_generation_cycle(config)

    # Circuit breaker stops after the first bird instead of failing every bird in the queue.
    assert calls == [101]
    assert result["codex_auth_failed"] is True
    assert result["attempted_count"] == 1
    assert read_codex_auth_failure(config.controller.state_dir) is not None

    # The bird's failure was recorded with counts_toward_limit=False and was not parked in failed/.
    retry_store = RetryStore(config.controller.state_dir / "generation-retries.json")
    rec = retry_store.get(101)
    assert rec is not None
    assert rec.attempts == 1
    assert rec.counted_failures == 0
    assert not list((config.controller.state_dir / "failed").glob("*"))


def test_generation_cycle_circuit_breaks_on_codex_quota_without_burning_retries(
    tmp_path: Path,
) -> None:
    config_path = _write_config(tmp_path)
    config = load_config(config_path)
    bird_a = _species(101, "Dickcissel", "Spiza americana")
    bird_b = _species(202, "Mute Swan", "Cygnus olor")
    snapshot = DiscoverySnapshot(
        refreshed_at=datetime.now(UTC),
        place_name="Test",
        state="VA",
        species=[bird_a, bird_b],
        configuration_revision=config.discovery_revision,
    )

    calls: list[int] = []

    def fake_generate(cfg: object, species: BirdSpecies, *args: object, **kwargs: object) -> None:
        calls.append(species.taxon_id)
        raise CodexQuotaError("Codex usage limit reached; see 01-profile.log")

    with (
        patch("inky_bird_frame.controller._read_discovery_snapshot", return_value=snapshot),
        patch("inky_bird_frame.controller.generate_candidate", side_effect=fake_generate),
    ):
        result = run_generation_cycle(config)

    assert calls == [101]
    assert result["codex_quota_limited"] is True
    assert result["codex_auth_failed"] is False
    retry_store = RetryStore(config.controller.state_dir / "generation-retries.json")
    rec = retry_store.get(101)
    assert rec is not None
    assert rec.counted_failures == 0


def test_generate_command_immediately_alerts_and_recovers_on_codex_auth(
    tmp_path: Path,
) -> None:
    config_path = _write_config(tmp_path)
    config = load_config(config_path)
    args = Namespace(config=config_path)

    auth_fail_result = {
        "generated": [],
        "published_pending": [],
        "failures": [
            {
                "taxon_id": 101,
                "common_name": "Dickcissel",
                "error": "Codex authentication failed",
                "terminal": False,
                "auth_error": True,
            }
        ],
        "manual_retry_required_count": 0,
        "outstanding_retry_count": 1,
        "codex_auth_failed": True,
        "codex_quota_limited": False,
    }
    with (
        patch("inky_bird_frame.cli.run_generation_cycle", return_value=auth_fail_result),
        patch("inky_bird_frame.cli.print_result"),
    ):
        assert generate_command(args) == 0

    notif_state = json.loads(notification_state_path(config).read_text())
    titles = [item["title"] for item in notif_state["pending"]]
    assert "Codex authentication required" in titles

    # Once a bird generates, a recovery notification is queued.
    recovered_result = {
        "generated": [
            {
                "taxon_id": 101,
                "common_name": "Dickcissel",
                "published": {"portrait_sha256": "abc123", "approved_at": "2026-12-05T19:00:00Z"},
            }
        ],
        "published_pending": [],
        "failures": [],
        "manual_retry_required_count": 0,
        "outstanding_retry_count": 0,
        "codex_auth_failed": False,
        "codex_quota_limited": False,
    }
    with (
        patch("inky_bird_frame.cli.run_generation_cycle", return_value=recovered_result),
        patch("inky_bird_frame.cli.print_result"),
    ):
        assert generate_command(args) == 0

    notif_state = json.loads(notification_state_path(config).read_text())
    titles = [item["title"] for item in notif_state["pending"]]
    assert "Codex authentication recovered" in titles


def test_prune_old_run_logs_keeps_recent_and_prunes_stale(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)

    # 3 recent dirs (within 30 days) and 3 old dirs (45-50 days old), plus an unrelated folder.
    recent_names = [
        "101-20261205T100000Z",
        "102-20261204T100000Z",
        "103-20261125T100000Z",
    ]
    old_names = [
        "201-20261020T100000Z",
        "202-20261015T100000Z",
        "203-20261010T100000Z",
    ]
    for name in (*recent_names, *old_names, "custom-keep"):
        d = runs / name
        d.mkdir()
        (d / "01-profile.log").write_text("log")

    # keep_latest=2, max_age_days=30:
    # - 101 and 102 are in top 2 (kept)
    # - 103 is index 2 but only 10 days old (kept)
    # - 201, 202, 203 are beyond top 2 AND >30 days old (removed)
    # - custom-keep does not match timestamp format (ignored/kept)
    removed = _prune_old_run_logs(tmp_path, keep_latest=2, max_age_days=30, now=now)
    assert removed == 3
    remaining = sorted(p.name for p in runs.iterdir())
    assert remaining == sorted([*recent_names, "custom-keep"])


def test_codex_runner_disables_mcp_servers_and_routes_per_stage_models(tmp_path: Path) -> None:
    stub = _stub_executable(tmp_path, "exit 0")
    runner = CodexRunner(
        stub,
        tmp_path,
        model="gpt-6.2-sol",
        profile_model="gpt-6.1-terra",
        generation_model="gpt-6.2-sol",
        review_model="gpt-6.1-terra",
    )
    prof_cmd = runner._base_command(writable=False, search=True, model=runner.profile_model)
    gen_cmd = runner._base_command(writable=True, model=runner.generation_model)
    rev_cmd = runner._base_command(writable=False, search=True, model=runner.review_model)
    fallback_cmd = runner._base_command(writable=False)

    for cmd in (prof_cmd, gen_cmd, rev_cmd, fallback_cmd):
        idx = cmd.index("-c")
        assert cmd[idx + 1] == "mcp_servers={}"

    assert prof_cmd[prof_cmd.index("--model") + 1] == "gpt-6.1-terra"
    assert gen_cmd[gen_cmd.index("--model") + 1] == "gpt-6.2-sol"
    assert rev_cmd[rev_cmd.index("--model") + 1] == "gpt-6.1-terra"
    assert fallback_cmd[fallback_cmd.index("--model") + 1] == "gpt-6.2-sol"


def test_config_loads_optional_stage_models(tmp_path: Path) -> None:
    codex = _stub_executable(tmp_path, "exit 0")
    (tmp_path / "workspace").mkdir(exist_ok=True)
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        CONFIG_TEMPLATE.format(codex=codex).replace(
            'bind_host = "0.0.0.0"',
            'codex_model = "gpt-6.2-sol"\n'
            'codex_profile_model = "gpt-6.1-terra"\n'
            'codex_review_model = "gpt-6.1-terra"\n'
            'bind_host = "0.0.0.0"',
        )
    )
    cfg_path.chmod(0o600)
    cfg = load_config(cfg_path)
    assert cfg.controller.codex_model == "gpt-6.2-sol"
    assert cfg.controller.codex_profile_model == "gpt-6.1-terra"
    assert cfg.controller.codex_generation_model is None
    assert cfg.controller.codex_review_model == "gpt-6.1-terra"
    assert not cfg.unknown_keys
