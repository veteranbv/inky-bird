from __future__ import annotations

import inspect
import json
import os
import plistlib
import signal
import stat
import subprocess
import sys
import tomllib
import unittest
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from xml.parsers.expat import ExpatError

import pytest

from inky_bird_frame.config import AppConfig, OIDCConfig, load_config
from inky_bird_frame.errors import InstallationError
from inky_bird_frame.installation import (
    CheckStatus,
    CommandResult,
    DiagnosticCheck,
    InstallationRole,
    _birdbuddy_auth_check,
    _codex_auth_check,
    _display_hardware_check,
    _launchd_checks,
    _launchd_target,
    controller_executable_path,
    controller_systemd_units,
    display_systemd_units,
    doctor,
    health_url,
    native_oidc_environment,
    native_tls_environment,
    setup,
)
from inky_bird_frame.native_names import NativeLayout


@pytest.fixture(autouse=True)
def isolated_native_identity(tmp_path: Path) -> Iterator[None]:
    """Doctor unit tests must never inspect the developer's installed jobs."""
    layout = NativeLayout("inky-bird-frame", tmp_path, tmp_path, tmp_path / "config.toml")
    with patch("inky_bird_frame.installation.resolve_native_layout", return_value=layout):
        yield


def write_config(directory: Path, codex_path: Path) -> Path:
    path = directory / "config.toml"
    path.write_text(
        f"""
[discovery]
zip_code = "12345"
radius_km = 8
species_limit = 50
window = "last-30-days"

[controller]
workspace_dir = "workspace"
catalog_dir = "catalog"
state_dir = "controller-state"
codex_path = "{codex_path}"
bind_host = "0.0.0.0"
port = 8793
references_per_species = 4
generations_per_cycle = 1
max_generation_attempts = 3

[display_node]
controller_url = "http://controller.test:8793"
state_dir = "display-state"
rotation_mode = "shuffle_bag"
"""
    )
    path.chmod(0o600)
    return path


def native_oidc_config(directory: Path) -> tuple[AppConfig, Path]:
    path = write_config(directory, Path("/usr/local/bin/codex"))
    config = load_config(path)
    return replace(
        config,
        controller=replace(
            config.controller,
            generation_enabled=False,
            configuration_ownership="app",
            oidc=OIDCConfig(
                "https://id.example.test/",
                "client",
                "https://inky.example.test/v1/owner/oidc/callback",
                "NATIVE_TEST_SECRET",
            ),
        ),
    ), path


@pytest.mark.parametrize(
    "case",
    [
        "absent",
        "system",
        "owner",
        "writable",
        "symlink",
        "hardlink",
        "label",
        "user",
        "missing-user",
    ],
)
def test_launchd_domain_is_bound_to_protected_system_plist_and_account(
    tmp_path: Path, case: str
) -> None:
    label = "com.inky-bird-frame.serve"
    job = {"Label": label, "UserName": "controller-test"}
    if case == "label":
        job["Label"] = "unrelated"
    if case == "missing-user":
        del job["UserName"]
    (tmp_path / f"{label}.plist").write_bytes(plistlib.dumps(job))
    info = SimpleNamespace(
        st_mode=(stat.S_IFLNK if case == "symlink" else stat.S_IFREG)
        | (0o664 if case == "writable" else 0o644),
        st_uid=1002 if case == "owner" else 0,
        st_nlink=2 if case == "hardlink" else 1,
    )
    with (
        patch("inky_bird_frame.installation.LAUNCH_DAEMON_DIRECTORY", tmp_path),
        patch.object(
            Path,
            "lstat",
            side_effect=FileNotFoundError if case == "absent" else None,
            return_value=info,
        ),
        patch(
            "pwd.getpwnam", return_value=SimpleNamespace(pw_uid=1003 if case == "user" else 1002)
        ),
    ):
        if case == "absent":
            assert _launchd_target(label, 1002) == (f"gui/1002/{label}", "LaunchAgent")
        elif case == "system":
            assert _launchd_target(label, 1002) == (f"system/{label}", "LaunchDaemon")
        else:
            with pytest.raises(ValueError):
                _launchd_target(label, 1002)


@pytest.mark.parametrize("loaded", [True, False])
@pytest.mark.parametrize("family", ["inky-bird", "inky-bird-frame"])
def test_launchd_doctor_checks_operator_system_domain(
    tmp_path: Path, loaded: bool, family: str
) -> None:
    config, _ = native_oidc_config(tmp_path)
    with (
        patch(
            "inky_bird_frame.installation.resolve_native_layout",
            return_value=NativeLayout(family, tmp_path, tmp_path, tmp_path / "config.toml"),
        ),
        patch(
            "inky_bird_frame.installation._launchd_target",
            side_effect=lambda label, uid: (f"system/{label}", "LaunchDaemon"),
        ),
        patch(
            "inky_bird_frame.installation._run",
            return_value=CommandResult(0 if loaded else 1, "", ""),
        ) as run,
    ):
        checks = list(_launchd_checks(config))
    assert len(checks) == 2
    assert all(
        check.status == (CheckStatus.PASS if loaded else CheckStatus.FAIL) for check in checks
    )
    assert all("LaunchDaemon" in check.summary for check in checks)
    assert [call.args[0] for call in run.call_args_list] == [
        ["launchctl", "print", f"system/com.{family}.serve"],
        ["launchctl", "print", f"system/com.{family}.scheduler"],
    ]


@pytest.mark.parametrize(
    "error",
    [PermissionError(), ValueError(), KeyError(), plistlib.InvalidFileException(), ExpatError()],
)
def test_launchd_doctor_never_falls_back_from_invalid_system_job(
    tmp_path: Path, error: Exception
) -> None:
    config, _ = native_oidc_config(tmp_path)
    with (
        patch("inky_bird_frame.installation._launchd_target", side_effect=error),
        patch("inky_bird_frame.installation._run") as run,
    ):
        checks = list(_launchd_checks(config))
    assert all(check.status == CheckStatus.FAIL for check in checks)
    run.assert_not_called()


def test_native_tls_environment_is_explicit_and_survives_rerendering(tmp_path: Path) -> None:
    config, path = native_oidc_config(tmp_path)
    bundle = tmp_path / "roots with spaces.pem"
    bundle.write_text("synthetic PEM for parser tests")
    bundle.chmod(0o644)
    with patch.dict(os.environ, {"SSL_CERT_FILE": "/unrelated/roots.pem"}):
        assert native_tls_environment(path) == {}
    trust = tmp_path / "native-tls.env"
    original = f"SSL_CERT_FILE={json.dumps(str(bundle))}\n".encode()
    trust.write_bytes(original)
    trust.chmod(0o644)
    with patch("inky_bird_frame.installation.ssl.create_default_context") as context:
        assert native_tls_environment(path) == {"SSL_CERT_FILE": str(bundle)}
        assert context.call_args.kwargs == {"cadata": bundle.read_text()}
        for _ in range(2):
            units = controller_systemd_units(
                config,
                executable=tmp_path / "inky",
                app_dir=tmp_path,
                config_path=path,
                home=tmp_path,
                user="synthetic",
            )
            assert all("SSL_CERT_FILE=" in unit for unit in units.values())
            display = display_systemd_units(
                config,
                executable=tmp_path / "inky",
                app_dir=tmp_path,
                config_path=path,
                user="synthetic",
            )
            assert "SSL_CERT_FILE=" in display["inky-bird-frame-display.service"]
    assert trust.read_bytes() == original


def test_absent_native_tls_file_keeps_existing_trust_with_shared_ancestors(tmp_path: Path) -> None:
    shared = tmp_path / "shared-home"
    shared.mkdir(mode=0o775)
    shared.chmod(0o775)
    private = shared / "private-config"
    private.mkdir(mode=0o700)
    config = private / "config.toml"
    config.write_text("# existing configuration, no native TLS trust opt-in\n")
    config.chmod(0o600)
    assert native_tls_environment(config) == {}


@pytest.mark.parametrize(
    "case",
    [
        "writable",
        "symlink",
        "hardlink",
        "fifo",
        "oversized",
        "wrong-key",
        "two-keys",
        "relative",
        "newline",
        "nul",
        "non-string",
        "missing-bundle",
        "empty-bundle",
        "invalid-pem",
        "bundle-writable",
        "bundle-symlink",
        "bundle-fifo",
        "bundle-oversized",
    ],
)
def test_native_tls_environment_rejects_invalid_state(tmp_path: Path, case: str) -> None:
    path = tmp_path / "config.toml"
    bundle = tmp_path / "roots.pem"
    bundle.write_text("not a certificate")
    bundle.chmod(0o644)
    trust = tmp_path / "native-tls.env"
    trust.write_text(f"SSL_CERT_FILE={json.dumps(str(bundle))}\n")
    trust.chmod(0o644)
    if case in {"writable", "bundle-writable"}:
        (bundle if case.startswith("bundle-") else trust).chmod(0o666)
    elif case in {"symlink", "hardlink", "fifo", "bundle-symlink", "bundle-fifo"}:
        source = bundle if case.startswith("bundle-") else trust
        target = tmp_path / "linked-original"
        source.rename(target)
        if case.endswith("symlink"):
            source.symlink_to(target)
        elif case == "hardlink":
            os.link(target, source)
        else:
            os.mkfifo(source)
    elif case in {"oversized", "bundle-oversized"}:
        (bundle if case.startswith("bundle-") else trust).write_bytes(b"x" * (4 * 1024 * 1024 + 1))
    elif case == "wrong-key":
        trust.write_text('UNRELATED_SECRET="sensitive-test-value"\n')
    elif case == "two-keys":
        trust.write_text(trust.read_text() + 'OTHER="sensitive-test-value"\n')
    elif case in {"relative", "newline", "nul", "non-string"}:
        value = {
            "relative": "roots.pem",
            "newline": str(bundle) + "\n",
            "nul": str(bundle) + "\0",
            "non-string": 42,
        }[case]
        trust.write_text(f"SSL_CERT_FILE={json.dumps(value)}\n")
    elif case == "missing-bundle":
        bundle.unlink()
    elif case == "empty-bundle":
        bundle.write_bytes(b"")
    with pytest.raises(InstallationError) as error:
        native_tls_environment(path)
    assert "sensitive-test-value" not in str(error.value)
    assert str(bundle) not in str(error.value)


@pytest.mark.parametrize("kind", ["environment", "bundle"])
def test_native_tls_rejects_writable_parent_directories(tmp_path: Path, kind: str) -> None:
    bundle_dir = tmp_path / "ca"
    bundle_dir.mkdir()
    bundle = bundle_dir / "roots.pem"
    bundle.write_text("synthetic certificate")
    bundle.chmod(0o644)
    trust = tmp_path / "native-tls.env"
    trust.write_text(f"SSL_CERT_FILE={json.dumps(str(bundle))}\n")
    trust.chmod(0o644)
    (tmp_path if kind == "environment" else bundle_dir).chmod(0o777)
    with pytest.raises(InstallationError):
        native_tls_environment(tmp_path / "config.toml")


def test_native_tls_canonical_bundle_cannot_follow_a_changed_directory_alias(
    tmp_path: Path,
) -> None:
    protected = tmp_path / "protected"
    protected.mkdir(mode=0o700)
    bundle = protected / "roots.pem"
    bundle.write_text("synthetic valid certificate")
    bundle.chmod(0o644)
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o777)
    shared.chmod(0o777)
    alias = shared / "alias"
    alias.symlink_to(protected, target_is_directory=True)
    trust = tmp_path / "native-tls.env"
    trust.write_text(f"SSL_CERT_FILE={json.dumps(str(alias / 'roots.pem'))}\n")
    trust.chmod(0o644)
    with patch("inky_bird_frame.installation.ssl.create_default_context"):
        environment = native_tls_environment(tmp_path / "config.toml")
    assert environment == {"SSL_CERT_FILE": str(bundle.resolve())}
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    (replacement / "roots.pem").write_text("untrusted replacement")
    alias.unlink()
    alias.symlink_to(replacement, target_is_directory=True)
    assert Path(environment["SSL_CERT_FILE"]).read_bytes() == bundle.read_bytes()


@pytest.mark.parametrize(
    "installer",
    ["install-controller.sh", "install-controller-systemd.sh", "install-display-local.sh"],
)
def test_native_managed_copy_preserves_required_package_inputs(
    tmp_path: Path, installer: str
) -> None:
    """Both as a user and as a system service, the staged copy carries every
    required package input; a system service's copy is readable by everyone
    whatever modes the checkout has, as share_copy sets them."""
    import re

    project = Path(__file__).resolve().parents[1]
    settings = tomllib.loads((project / "pyproject.toml").read_text())
    required = settings["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    source = tmp_path / "source checkout"
    for name in ("src", "catalog", "deploy"):
        (source / name).mkdir(parents=True)
    for name in ("pyproject.toml", "uv.lock", "README.md", "LICENSE", *required):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic package input\n")
    (source / "deploy" / installer).write_text("# synthetic staging input\n")
    (source / "src/inky_bird_frame").mkdir(exist_ok=True)
    (source / "src/inky_bird_frame/private.py").write_text("x = 1\n")
    (source / "src/inky_bird_frame/private.py").chmod(0o600)
    (source / "src/inky_bird_frame").chmod(0o700)
    script = (project / "deploy" / installer).read_text()
    start = script.index("stage_runtime_source() {\n")
    staging = script[start : script.index("\n}\n", start) + 3]
    share = re.search(r"^share_copy\(\) \{\n.*?^\}\n", script, re.MULTILINE | re.DOTALL)
    # A system service's copy options, as the script sets them on one line.
    options = re.search(r"^  copy_options=\((--[a-z-]+(?: --[a-z-]+)*)\)$", script, re.MULTILINE)
    modes = [("user", "")]
    if share is not None:
        assert options is not None
        modes.append(("system", f"service_account=inky-bird\ncopy_options=({options.group(1)})\n"))
    for mode, settings_text in modes:
        managed = tmp_path / f"managed app {mode}"
        for name in ("src", "catalog", "deploy"):
            (managed / name).mkdir(parents=True)
        # Execute only real file staging, not an installer, service or package manager.
        subprocess.run(
            [
                "bash",
                "-e",
                "-c",
                f'root=$1\nservice_account=""\n{settings_text}'
                f"{share.group(0) if share else ''}{staging}"
                'stage_runtime_source "$2"\n',
                "stage",
                str(source),
                str(managed),
            ],
            check=True,
            capture_output=True,
        )
        for name in required:
            assert (managed / name).read_bytes() == (source / name).read_bytes(), (mode, name)
        if mode == "system":
            for path in [managed / "src", *(managed / "src").rglob("*")]:
                expected = 0o755 if path.is_dir() else 0o644
                assert stat.S_IMODE(path.lstat().st_mode) == expected, path


def test_remote_display_copy_includes_the_required_bundled_guide() -> None:
    script = (Path(__file__).resolve().parents[1] / "deploy/install-display-node.sh").read_text()
    assert '"${remote_stage}/docs"' in script
    assert (
        "for file in pyproject.toml uv.lock README.md LICENSE docs/browser-access.md; do" in script
    )


def test_native_oidc_secret_persists_privately_and_rotates_without_other_environment(
    tmp_path: Path,
) -> None:
    config, path = native_oidc_config(tmp_path)
    secret = "synthetic with spaces, \\ \" and $ % ` apostrophe' ☃"
    with patch.dict(os.environ, {"NATIVE_TEST_SECRET": secret, "UNRELATED": "do-not-copy"}):
        assert native_oidc_environment(config, path) == {"NATIVE_TEST_SECRET": secret}
    cache = tmp_path / "native-access.env"
    assert cache.stat().st_mode & 0o777 == 0o600
    assert json.loads(cache.read_text().partition("=")[2]) == secret
    assert "UNRELATED" not in cache.read_text()
    with patch.dict(os.environ, {}, clear=True):
        assert native_oidc_environment(config, path) == {"NATIVE_TEST_SECRET": secret}
    with patch.dict(os.environ, {"NATIVE_TEST_SECRET": "replacement-synthetic"}):
        assert native_oidc_environment(config, path) == {
            "NATIVE_TEST_SECRET": "replacement-synthetic"
        }


@pytest.mark.parametrize("kind", ["public", "symlink", "invalid", "oversize"])
def test_native_oidc_cache_rejects_unsafe_or_invalid_state(tmp_path: Path, kind: str) -> None:
    config, path = native_oidc_config(tmp_path)
    cache = tmp_path / "native-access.env"
    cache.write_text('NATIVE_TEST_SECRET="private-synthetic"\n')
    cache.chmod(0o600)
    if kind == "public":
        cache.chmod(0o644)
    elif kind == "symlink":
        target = tmp_path / "private-original"
        cache.rename(target)
        cache.symlink_to(target)
    elif kind == "invalid":
        cache.write_text("NATIVE_TEST_SECRET=not-json-private-detail")
    else:
        cache.write_bytes(b"x" * (64 * 1024 + 1))
    with patch.dict(os.environ, {}, clear=True), pytest.raises(InstallationError) as error:
        native_oidc_environment(config, path)
    assert "private-synthetic" not in str(error.value)
    assert "not-json-private-detail" not in str(error.value)
    if kind == "invalid":
        # Nothing is written while the cache is read, so the message must not say so.
        assert str(error.value) == "Native access cache is invalid or cannot be read"


def test_native_oidc_missing_secret_and_failed_replacement_are_safe(tmp_path: Path) -> None:
    config, path = native_oidc_config(tmp_path)
    with patch.dict(os.environ, {}, clear=True), pytest.raises(InstallationError):
        native_oidc_environment(config, path)
    with patch.dict(os.environ, {"NATIVE_TEST_SECRET": "original-synthetic"}):
        native_oidc_environment(config, path)
    cache = tmp_path / "native-access.env"
    original = cache.read_bytes()
    with (
        patch.dict(os.environ, {"NATIVE_TEST_SECRET": "replacement-synthetic"}),
        patch(
            "inky_bird_frame.http.Path.replace", side_effect=OSError("private replacement detail")
        ),
        pytest.raises(InstallationError) as error,
    ):
        native_oidc_environment(config, path)
    assert "private replacement detail" not in str(error.value)
    assert cache.read_bytes() == original
    assert not list(tmp_path.glob(".native-access.env.*.tmp"))


def test_native_oidc_secret_is_serving_only_in_systemd_and_private_launchd(tmp_path: Path) -> None:
    config, config_path = native_oidc_config(tmp_path)
    units = controller_systemd_units(
        config,
        executable=tmp_path / "inky",
        app_dir=tmp_path,
        config_path=config_path,
        home=tmp_path,
        user="synthetic",
    )
    expected_env_file = f"EnvironmentFile={config_path.resolve().parent / 'native-access.env'}\n"
    assert expected_env_file in units["inky-bird-frame-controller.service"]
    assert 'EnvironmentFile="' not in units["inky-bird-frame-controller.service"]
    assert "native-access.env" not in units["inky-bird-frame-scheduler.service"]
    spaced_dir = tmp_path / "dir with space"
    spaced_dir.mkdir()
    spaced_config, spaced_config_path = native_oidc_config(spaced_dir)
    with pytest.raises(InstallationError, match="whitespace"):
        controller_systemd_units(
            spaced_config,
            executable=tmp_path / "inky",
            app_dir=tmp_path,
            config_path=spaced_config_path,
            home=tmp_path,
            user="synthetic",
        )
    script = (Path(__file__).resolve().parents[1] / "deploy/install-controller.sh").read_text()
    code = script.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    paths = [
        tmp_path / (name + ".plist")
        for name in (
            "serve",
            "refresh",
            "generate",
            "catalog-publish",
            "notifications",
            "scheduler",
        )
    ]
    arguments = [
        "installer",
        *map(str, paths),
        str(tmp_path),
        str(tmp_path),
        str(config_path),
        str(tmp_path),
        # Whether the installer holds the writer locks.
        "false",
    ]
    bundle = tmp_path / "roots.pem"
    bundle.write_text("synthetic certificate")
    bundle.chmod(0o644)
    (tmp_path / "native-tls.env").write_text(f"SSL_CERT_FILE={json.dumps(str(bundle))}\n")
    with (
        patch("sys.argv", arguments),
        patch("inky_bird_frame.config.load_config", return_value=config),
        patch("inky_bird_frame.publisher.sync_public_catalog"),
        patch.dict(
            os.environ,
            {
                "NATIVE_TEST_SECRET": "synthetic-serving-only",
                "INKY_BIRD_SERVICE_PREFIX": "inky-bird-frame",
            },
        ),
        patch("inky_bird_frame.installation.ssl.create_default_context"),
    ):
        exec(compile(code, "native-installer-fixture", "exec"), {})
    serving = plistlib.loads(paths[0].read_bytes())
    assert serving["EnvironmentVariables"]["NATIVE_TEST_SECRET"] == "synthetic-serving-only"
    assert paths[0].stat().st_mode & 0o777 == 0o600
    scheduler = plistlib.loads(paths[-1].read_bytes())
    assert "NATIVE_TEST_SECRET" not in scheduler["EnvironmentVariables"]
    assert serving["EnvironmentVariables"]["SSL_CERT_FILE"] == str(bundle)
    assert scheduler["EnvironmentVariables"]["SSL_CERT_FILE"] == str(bundle)


def _exec_start(unit: str) -> str:
    return next(line for line in unit.splitlines() if line.startswith("ExecStart="))


def test_dollar_signs_in_service_commands_stay_literal(tmp_path: Path) -> None:
    codex = tmp_path / "codex"
    codex.touch(mode=0o700)
    config = load_config(write_config(tmp_path, codex))
    executable = Path("/opt/a$HOME/${USER}/inky-bird")
    app_dir = Path("/opt/app$dir")
    config_path = Path("/etc/inky/$config.toml")
    units = controller_systemd_units(
        config,
        executable=executable,
        app_dir=app_dir,
        config_path=config_path,
        home=tmp_path,
        user="frame",
    )
    units.update(
        display_systemd_units(
            config, executable=executable, app_dir=app_dir, config_path=config_path, user="frame"
        )
    )
    commands = [_exec_start(unit) for name, unit in units.items() if name.endswith(".service")]
    assert len(commands) == 4
    executable_token = 'ExecStart="/opt/a$HOME/${USER}/inky-bird" '
    for command in commands:
        # systemd runs the first ExecStart token as written, but expands $NAME
        # and ${NAME} in later arguments, where $$ is one literal dollar.
        assert command.startswith(executable_token)
        arguments = command.removeprefix(executable_token)
        assert '"/etc/inky/$$config.toml"' in arguments
        assert arguments.replace("$$", "").count("$") == 0
    # Other directives do not expand variables, so they keep the path unchanged.
    assert "WorkingDirectory=/opt/app$dir\n" in units["inky-bird-frame-controller.service"]


@pytest.mark.parametrize(
    ("controller", "expected_seconds"),
    [
        # Five species x (three attempts x generate+review, plus profile and refresh).
        ("", 5 * (3 * 2 + 2) * 1200 + 900),
        ("max_species_attempts_per_cycle = 1\nmax_generation_attempts = 1\n", 4 * 1200 + 900),
        ("max_species_attempts_per_cycle = 2\nmax_generation_attempts = 5\n", 2 * 12 * 1200 + 900),
    ],
)
def test_generate_unit_timeout_covers_the_configured_cycle(
    tmp_path: Path, controller: str, expected_seconds: int
) -> None:
    codex = tmp_path / "codex"
    codex.touch(mode=0o700)
    path = write_config(tmp_path, codex)
    text = path.read_text().replace("max_generation_attempts = 3\n", "")
    if "max_generation_attempts" not in controller:
        controller += "max_generation_attempts = 3\n"
    path.write_text(text.replace("[controller]\n", f"[controller]\n{controller}"))
    units = controller_systemd_units(
        load_config(path),
        executable=Path("/opt/inky-bird"),
        app_dir=tmp_path,
        config_path=path,
        home=tmp_path,
        user="frame",
    )
    assert f"TimeoutStartSec={expected_seconds}s\n" in units["inky-bird-frame-generate.service"]
    assert "TimeoutStartSec=30min\n" in units["inky-bird-frame-refresh.service"]
    assert expected_seconds > 30 * 60


def test_generate_unit_budget_matches_the_agent_call_limit() -> None:
    from inky_bird_frame.codex_runner import CodexRunner
    from inky_bird_frame.installation import CODEX_CALL_TIMEOUT_SECONDS

    default = inspect.signature(CodexRunner).parameters["timeout_seconds"].default
    assert default == CODEX_CALL_TIMEOUT_SECONDS


NOTIFICATIONS_ENABLED = """
[notifications]
enabled = true

[[notifications.destinations]]
name = "synthetic"
url = "json://example.test/hook"
events = ["terminal_error"]
"""


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory permissions")
@pytest.mark.parametrize("content", [b"\xff", b"{not json", b"[]"])
def test_doctor_reports_corrupt_notification_state(tmp_path: Path, content: bytes) -> None:
    codex = tmp_path / "codex"
    codex.touch(mode=0o700)
    config = write_config(tmp_path, codex)
    config.write_text(config.read_text() + NOTIFICATIONS_ENABLED)
    (tmp_path / "workspace").mkdir()
    state = tmp_path / "controller-state"
    state.mkdir()
    (state / "notifications.json").write_bytes(content)
    passing = DiagnosticCheck("mock", CheckStatus.PASS, "ready")
    with (
        patch("inky_bird_frame.installation.platform.system", return_value="Darwin"),
        patch("inky_bird_frame.installation._codex_auth_check", return_value=passing),
        patch("inky_bird_frame.installation._launchd_checks", return_value=[passing]),
        patch("inky_bird_frame.installation._controller_health_check", return_value=passing),
    ):
        report = doctor(InstallationRole.CONTROLLER, config)
    check = {item.check_id: item for item in report.checks}["notification_dead_letters"]
    assert check.status is CheckStatus.WARN
    assert check.summary == "Notification delivery state could not be read"


def test_doctor_reports_inaccessible_notification_state(tmp_path: Path) -> None:
    codex = tmp_path / "codex"
    codex.touch(mode=0o700)
    config = write_config(tmp_path, codex)
    config.write_text(config.read_text() + NOTIFICATIONS_ENABLED)
    (tmp_path / "workspace").mkdir()
    state = tmp_path / "controller-state"
    state.mkdir()
    (state / "notifications.json").write_text("{}")
    passing = DiagnosticCheck("mock", CheckStatus.PASS, "ready")
    state.chmod(0)
    try:
        with (
            patch("inky_bird_frame.installation.platform.system", return_value="Darwin"),
            patch("inky_bird_frame.installation._codex_auth_check", return_value=passing),
            patch("inky_bird_frame.installation._launchd_checks", return_value=[passing]),
            patch("inky_bird_frame.installation._controller_health_check", return_value=passing),
        ):
            report = doctor(InstallationRole.CONTROLLER, config)
    finally:
        state.chmod(0o700)
    checks = {check.check_id: check for check in report.checks}
    assert checks["controller_state"].status is CheckStatus.FAIL
    assert checks["notification_dead_letters"].status is CheckStatus.WARN
    assert checks["notification_dead_letters"].summary == (
        "Notification delivery state could not be read"
    )


@pytest.mark.parametrize(
    ("role", "system"),
    [
        (InstallationRole.CONTROLLER, "Darwin"),
        (InstallationRole.CONTROLLER, "Linux"),
        (InstallationRole.DISPLAY, "Linux"),
    ],
)
def test_doctor_reports_uninspectable_native_identity(
    tmp_path: Path, role: InstallationRole, system: str
) -> None:
    codex = tmp_path / "codex"
    codex.touch(mode=0o700)
    config = write_config(tmp_path, codex)
    passing = DiagnosticCheck("mock", CheckStatus.PASS, "ready")
    denied = PermissionError(13, "Permission denied", "synthetic-service-folder")
    with (
        patch("inky_bird_frame.installation.resolve_native_layout", side_effect=denied),
        patch("inky_bird_frame.installation.platform.system", return_value=system),
        patch("inky_bird_frame.installation.shutil.which", return_value="/bin/systemctl"),
        patch("inky_bird_frame.installation._codex_auth_check", return_value=passing),
        patch("inky_bird_frame.installation._display_boot_config_check", return_value=passing),
        patch("inky_bird_frame.installation._display_hardware_check", return_value=passing),
        patch("inky_bird_frame.installation._controller_health_check", return_value=passing),
    ):
        report = doctor(role, config)
    check = next(item for item in report.checks if item.check_id == "native_identity")
    assert check.status is CheckStatus.FAIL
    assert check.summary == "The installed services could not be identified"
    assert report.checks[-1] == passing


class InstallationTests(unittest.TestCase):
    def test_controller_executable_path_prepends_and_deduplicates_codex_directory(
        self,
    ) -> None:
        executable_path = controller_executable_path(Path("/opt/homebrew/bin/codex"))

        paths = executable_path.split(":")
        self.assertEqual(paths[0], "/opt/homebrew/bin")
        self.assertEqual(paths.count("/opt/homebrew/bin"), 1)
        self.assertIn("/usr/bin", paths)
        self.assertIn("/bin", paths)
        self.assertEqual(
            controller_executable_path(Path("/usr/local/bin/codex"))
            .split(":")
            .count("/usr/local/bin"),
            1,
        )

    def test_controller_executable_path_rejects_relative_codex_path(self) -> None:
        with self.assertRaisesRegex(InstallationError, "absolute path"):
            controller_executable_path(Path("bin/codex"))

    def test_controller_executable_path_runs_env_wrapper_with_sibling_runtime(self) -> None:
        with TemporaryDirectory() as temporary:
            binary_dir = Path(temporary) / "bin"
            binary_dir.mkdir()
            node = binary_dir / "node"
            node.write_text("#!/bin/sh\nprintf 'node-runtime-ok\\n'\n")
            node.chmod(0o700)
            codex = binary_dir / "codex"
            codex.write_text("#!/usr/bin/env node\n")
            codex.chmod(0o700)

            completed = subprocess.run(
                [codex],
                check=False,
                capture_output=True,
                env={"PATH": controller_executable_path(codex)},
                text=True,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout, "node-runtime-ok\n")

    def test_codex_auth_check_uses_configured_runtime_path(self) -> None:
        with TemporaryDirectory() as temporary:
            binary_dir = Path(temporary) / "bin"
            binary_dir.mkdir()
            node = binary_dir / "node"
            node.write_text("#!/bin/sh\nprintf 'Logged in using ChatGPT\n'\n")
            node.chmod(0o700)
            codex = binary_dir / "codex"
            codex.write_text("#!/usr/bin/env node\n")
            codex.chmod(0o700)

            with patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
                check = _codex_auth_check(codex)

        self.assertEqual(check.status, CheckStatus.PASS)
        self.assertEqual(check.summary, "Codex CLI is authenticated with ChatGPT")

    def test_birdbuddy_doctor_check_warns_when_login_is_missing(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            config_path = write_config(root, Path("/usr/bin/false"))
            config_path.write_text(
                config_path.read_text().replace(
                    "[discovery]\n",
                    '[discovery]\nsources = ["birdbuddy"]\n',
                )
            )
            config = load_config(config_path)
            with patch(
                "inky_bird_frame.installation.birdbuddy_status",
                return_value={"authenticated": False},
            ):
                check = _birdbuddy_auth_check(config)

        self.assertEqual(check.status, CheckStatus.WARN)
        self.assertIn("not authenticated", check.summary)

    def test_birdbuddy_doctor_check_reports_redacted_selected_feeder(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = load_config(write_config(root, Path("/usr/bin/false")))
            with patch(
                "inky_bird_frame.installation.birdbuddy_status",
                return_value={
                    "authenticated": True,
                    "feeder": {"name": "Garden feeder", "role": "member"},
                },
            ):
                check = _birdbuddy_auth_check(config)

        self.assertEqual(check.status, CheckStatus.PASS)
        self.assertEqual(check.detail, "Selected feeder: Garden feeder (member)")

    def test_display_hardware_check_accepts_both_supported_geometries(self) -> None:
        for geometry in ("1600x1200", "800x480"):
            with (
                self.subTest(geometry=geometry),
                patch(
                    "inky_bird_frame.installation._run",
                    return_value=CommandResult(0, geometry, ""),
                ),
            ):
                check = _display_hardware_check()

            self.assertEqual(check.status, CheckStatus.PASS)
            self.assertIn(geometry, check.summary)

    def test_display_hardware_check_rejects_unknown_geometry(self) -> None:
        with patch(
            "inky_bird_frame.installation._run",
            return_value=CommandResult(0, "600x400", ""),
        ):
            check = _display_hardware_check()

        self.assertEqual(check.status, CheckStatus.FAIL)
        self.assertIn("PIM773", check.remediation or "")
        self.assertIn("PIM774", check.remediation or "")

    def test_controller_systemd_units_quote_paths_and_use_configured_schedules(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = load_config(write_config(root, codex))
            units = controller_systemd_units(
                config,
                executable=Path("/opt/inky bird/$bin/inky-bird-frame"),
                app_dir=Path("/opt/inky bird/100% cache"),
                config_path=Path("/etc/inky bird/100% config.toml"),
                home=Path("/home/frame user"),
                user="frame",
            )

        self.assertEqual(len(units), 5)
        self.assertIn(
            "WorkingDirectory=/opt/inky bird/100%% cache",
            units["inky-bird-frame-controller.service"],
        )
        self.assertIn(
            '"/opt/inky bird/$bin/inky-bird-frame"',
            units["inky-bird-frame-controller.service"],
        )
        self.assertIn(
            '"/etc/inky bird/100%% config.toml"', units["inky-bird-frame-refresh.service"]
        )
        self.assertIn(
            f'Environment="PATH={codex.parent}:', units["inky-bird-frame-generate.service"]
        )
        self.assertIn("OnUnitActiveSec=15min", units["inky-bird-frame-refresh.timer"])
        self.assertIn("OnUnitActiveSec=360min", units["inky-bird-frame-generate.timer"])
        self.assertIn("OnActiveSec=2min", units["inky-bird-frame-generate.timer"])
        self.assertNotIn("OnBootSec=", units["inky-bird-frame-generate.timer"])
        self.assertIn(
            "After=network-online.target inky-bird-frame-refresh.service",
            units["inky-bird-frame-generate.service"],
        )
        self.assertIn(
            "Requires=inky-bird-frame-refresh.service",
            units["inky-bird-frame-generate.service"],
        )
        self.assertNotIn(
            "Requires=inky-bird-frame-refresh.service",
            units["inky-bird-frame-refresh.service"],
        )
        self.assertNotIn("inky-bird-frame-notifications.timer", units)
        self.assertNotIn("inky-bird-frame-catalog-publish.timer", units)
        serve_unit = units["inky-bird-frame-controller.service"]
        self.assertIn("NoNewPrivileges=true", serve_unit)
        self.assertIn("PrivateTmp=true", serve_unit)
        self.assertIn("ProtectKernelTunables=true", serve_unit)
        self.assertIn("ProtectKernelModules=true", serve_unit)
        self.assertIn("ProtectControlGroups=true", serve_unit)
        self.assertIn("RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX", serve_unit)
        self.assertNotIn("ProtectSystem=", serve_unit)
        self.assertNotIn("ProtectHome=", serve_unit)
        for codex_unit in ("inky-bird-frame-refresh.service", "inky-bird-frame-generate.service"):
            self.assertNotIn("NoNewPrivileges=", units[codex_unit])
            self.assertNotIn("PrivateTmp=", units[codex_unit])
            self.assertNotIn("ProtectKernel", units[codex_unit])
            self.assertNotIn("ProtectControlGroups=", units[codex_unit])
            self.assertNotIn("RestrictAddressFamilies=", units[codex_unit])

    def test_display_systemd_units_use_startup_rotation_and_jitter_values(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            path = write_config(root, codex)
            path.write_text(
                path.read_text()
                + """
[schedule]
rotation_minutes = 3
rotation_jitter_seconds = 7
display_startup_delay_seconds = 30
"""
            )
            config = load_config(path)
            units = display_systemd_units(
                config,
                executable=Path("/home/frame/Pimoroni $Env/bin/inky-bird-frame"),
                app_dir=Path("/home/frame/Inky Bird Frame"),
                config_path=Path("/home/frame/$config.toml"),
                user="frame",
            )

        service = units["inky-bird-frame-display.service"]
        timer = units["inky-bird-frame-display.timer"]
        self.assertEqual(len(units), 2)
        self.assertIn("WorkingDirectory=/home/frame/Inky Bird Frame", service)
        self.assertIn('"/home/frame/Pimoroni $Env/bin/inky-bird-frame"', service)
        self.assertIn('"/home/frame/$$config.toml"', service)
        self.assertIn("OnActiveSec=30s", timer)
        self.assertIn("OnUnitActiveSec=180s", timer)
        self.assertIn("RandomizedDelaySec=7s", timer)
        self.assertIn("NoNewPrivileges=true", service)
        self.assertIn("PrivateTmp=true", service)
        self.assertIn("ProtectKernelTunables=true", service)
        self.assertIn("ProtectKernelModules=true", service)
        self.assertIn("ProtectControlGroups=true", service)
        self.assertIn("RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX", service)
        self.assertNotIn("ProtectSystem=", service)
        self.assertNotIn("ProtectHome=", service)
        self.assertNotIn("DevicePolicy=", service)
        self.assertNotIn("PrivateDevices=", service)

    def test_display_health_url_preserves_controller_path_prefix(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            path = write_config(root, codex)
            path.write_text(
                path.read_text().replace(
                    'controller_url = "http://controller.test:8793"',
                    'controller_url = "https://frame.example/inky/"',
                )
            )
            config = load_config(path)

        self.assertEqual(
            health_url(config, InstallationRole.DISPLAY),
            "https://frame.example/inky/health",
        )

    def test_controller_health_uses_direct_tls_origin_and_ipv6_loopback(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            path = write_config(root, codex)
            tls_settings = (
                '\ntls_certificate = "cert.pem"\ntls_private_key = "key.pem"\n'
                'owner_allowed_origins = ["https://inky.example.test:8793"]'
            )
            path.write_text(
                path.read_text().replace(
                    'bind_host = "0.0.0.0"',
                    'bind_host = "::"' + tls_settings,
                )
            )
            config = load_config(path)
            self.assertEqual(
                health_url(config, InstallationRole.CONTROLLER),
                "https://inky.example.test:8793/health",
            )
            path.write_text(
                path.read_text().replace(
                    tls_settings,
                    "",
                )
            )
            self.assertEqual(
                health_url(load_config(path), InstallationRole.CONTROLLER),
                "http://[::1]:8793/health",
            )

    def test_controller_health_origin_is_separate_from_owner_and_display_origins(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            path = write_config(root, codex)
            path.write_text(
                path.read_text().replace(
                    'bind_host = "0.0.0.0"',
                    'bind_host = "0.0.0.0"\n'
                    'tls_certificate = "cert.pem"\ntls_private_key = "key.pem"\n'
                    'healthcheck_origin = "https://backend.example.test:8793"\n'
                    'owner_allowed_origins = ["https://inky.example.test"]',
                )
            )
            config = load_config(path)
            self.assertEqual(
                health_url(config, InstallationRole.CONTROLLER),
                "https://backend.example.test:8793/health",
            )
            self.assertEqual(
                config.controller.owner_allowed_origins, ("https://inky.example.test",)
            )
            self.assertEqual(
                health_url(config, InstallationRole.DISPLAY),
                config.display_node.controller_url + "/health",
            )

    def test_setup_preview_does_not_run_installer(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            with (
                patch("inky_bird_frame.installation.platform.system", return_value="Darwin"),
                patch("inky_bird_frame.installation.subprocess.Popen") as run,
            ):
                result = setup(InstallationRole.CONTROLLER, config, apply=False)

        self.assertFalse(result["applied"])
        self.assertIn("--yes", str(result["confirmation"]))
        run.assert_not_called()

    def test_managed_controller_rejects_environment_provider_credentials(self) -> None:
        cases = (
            (
                'source = "ebird"\nebird_api_key_env = "TEST_PROVIDER_TOKEN"\n',
                "ebird_api_key_env",
            ),
            (
                'source = "birdweather"\nbirdweather_token_env = "TEST_PROVIDER_TOKEN"\n',
                "birdweather_token_env",
            ),
        )
        for configuration, expected in cases:
            with self.subTest(expected=expected), TemporaryDirectory() as temporary:
                root = Path(temporary)
                codex = root / "codex"
                codex.touch(mode=0o700)
                config = write_config(root, codex)
                config.write_text(
                    config.read_text().replace("[discovery]\n", f"[discovery]\n{configuration}")
                )
                with (
                    patch.dict("os.environ", {"TEST_PROVIDER_TOKEN": "secret"}),
                    self.assertRaisesRegex(InstallationError, expected),
                ):
                    setup(InstallationRole.CONTROLLER, config, apply=False)

    def test_managed_controller_rejects_geoapify_environment_credential(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            config.write_text(
                config.read_text().replace(
                    'zip_code = "12345"',
                    'postal_code = "SW1A 1AA"\n'
                    'country_code = "gb"\n'
                    'geoapify_api_key_env = "TEST_PROVIDER_TOKEN"',
                )
            )
            with (
                patch.dict("os.environ", {"TEST_PROVIDER_TOKEN": "secret"}),
                self.assertRaisesRegex(InstallationError, "geoapify_api_key_env"),
            ):
                setup(InstallationRole.CONTROLLER, config, apply=False)

    def test_setup_uses_explicit_source_checkout(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            source = root / "source"
            script = source / "deploy/install-controller.sh"
            script.parent.mkdir(parents=True)
            script.touch(mode=0o700)
            resolved_source = source.resolve()
            resolved_script = script.resolve()
            with (
                patch("inky_bird_frame.installation.platform.system", return_value="Darwin"),
                patch("inky_bird_frame.installation.subprocess.Popen") as run,
            ):
                run.return_value.wait.return_value = 0
                result = setup(
                    InstallationRole.CONTROLLER,
                    config,
                    apply=True,
                    source_dir=source,
                )

        self.assertEqual(run.call_args.args[0], [str(resolved_script)])
        self.assertEqual(result["source"], str(resolved_source))

    def test_setup_apply_passes_only_explicit_overrides(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            app_dir = root / "managed app"
            with (
                patch.dict(
                    os.environ,
                    {
                        "UV_BIN": "/untrusted/uv",
                        "INKY_BIRD_SUPPORT_DIR": "/untrusted/support",
                        "INKY_BIRD_DISPLAY_VENV": "/untrusted/venv",
                        "INKY_BIRD_RUN_INITIAL_DISPLAY": "true",
                    },
                ),
                patch("inky_bird_frame.installation.platform.system", return_value="Darwin"),
                patch("inky_bird_frame.installation.subprocess.Popen") as run,
            ):
                run.return_value.wait.return_value = 0
                result = setup(
                    InstallationRole.CONTROLLER,
                    config,
                    apply=True,
                    app_dir=app_dir,
                    python_version="3.12",
                )

        environment = run.call_args.kwargs["env"]
        self.assertTrue(result["applied"])
        self.assertEqual(environment["INKY_BIRD_CONFIG_PATH"], str(config.resolve()))
        self.assertEqual(environment["INKY_BIRD_APP_DIR"], str(app_dir.resolve()))
        self.assertEqual(environment["INKY_BIRD_PYTHON_VERSION"], "3.12")
        self.assertNotIn("UV_BIN", environment)
        self.assertNotIn("INKY_BIRD_SUPPORT_DIR", environment)
        self.assertNotIn("INKY_BIRD_DISPLAY_VENV", environment)
        self.assertNotIn("INKY_BIRD_RUN_INITIAL_DISPLAY", environment)

    def test_linux_setup_authorizes_sudo_before_streamed_installer(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            source = root / "source"
            script = source / "deploy/install-display-local.sh"
            script.parent.mkdir(parents=True)
            script.touch(mode=0o700)
            calls = Mock()
            calls.run.return_value = subprocess.CompletedProcess(["sudo", "-v"], 0)
            calls.Popen.return_value.wait.return_value = 0
            with (
                patch("inky_bird_frame.installation.platform.system", return_value="Linux"),
                patch("inky_bird_frame.installation.subprocess.run", calls.run),
                patch("inky_bird_frame.installation.subprocess.Popen", calls.Popen),
            ):
                result = setup(
                    InstallationRole.DISPLAY,
                    config,
                    apply=True,
                    source_dir=source,
                )

        self.assertEqual([call[0] for call in calls.mock_calls], ["run", "Popen", "Popen().wait"])
        authorization, installer = calls.run.call_args, calls.Popen.call_args
        self.assertEqual(authorization.args[0], ["sudo", "-v"])
        self.assertNotIn("capture_output", authorization.kwargs)
        self.assertEqual(installer.args[0], [str(script.resolve())])
        self.assertNotIn("capture_output", installer.kwargs)
        self.assertIs(installer.kwargs["stdout"], sys.stderr)
        self.assertNotIn("stderr", installer.kwargs)
        self.assertTrue(result["applied"])
        self.assertEqual(result["summary"], "Installer completed successfully.")

    def test_linux_setup_stops_when_sudo_authorization_fails(self) -> None:
        def ctrl_c_at_the_prompt(
            command: list[str], **_: object
        ) -> subprocess.CompletedProcess[str]:
            os.kill(os.getpid(), signal.SIGINT)
            return subprocess.CompletedProcess(command, 1)

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            source = root / "source"
            script = source / "deploy/install-controller-systemd.sh"
            script.parent.mkdir(parents=True)
            script.touch(mode=0o700)
            with (
                patch("inky_bird_frame.installation.platform.system", return_value="Linux"),
                patch(
                    "inky_bird_frame.installation.subprocess.run",
                    side_effect=ctrl_c_at_the_prompt,
                ) as run,
                self.assertRaisesRegex(InstallationError, "Administrator authorization failed"),
            ):
                setup(
                    InstallationRole.CONTROLLER,
                    config,
                    apply=True,
                    source_dir=source,
                )

        run.assert_called_once()

    def test_doctor_reports_invalid_config_without_dependent_checks(self) -> None:
        with TemporaryDirectory() as temporary:
            missing = Path(temporary) / "missing.toml"
            with patch("inky_bird_frame.installation.platform.system", return_value="Darwin"):
                report = doctor(InstallationRole.CONTROLLER, missing)

        self.assertFalse(report.ready)
        self.assertEqual(report.checks[-1].check_id, "config")
        self.assertEqual(report.checks[-1].status, CheckStatus.FAIL)

    def test_controller_doctor_accepts_ready_dependencies_and_services(self) -> None:
        passing = DiagnosticCheck("mock", CheckStatus.PASS, "ready")
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            (root / "workspace").mkdir()
            with (
                patch("inky_bird_frame.installation.platform.system", return_value="Darwin"),
                patch("inky_bird_frame.installation._codex_auth_check", return_value=passing),
                patch("inky_bird_frame.installation._launchd_checks", return_value=[passing]),
                patch(
                    "inky_bird_frame.installation._controller_health_check", return_value=passing
                ),
            ):
                report = doctor(InstallationRole.CONTROLLER, config)

        self.assertTrue(report.ready)
        self.assertTrue(all(check.status is not CheckStatus.FAIL for check in report.checks))

    def test_controller_doctor_fails_when_workspace_is_missing(self) -> None:
        passing = DiagnosticCheck("mock", CheckStatus.PASS, "ready")
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            with (
                patch("inky_bird_frame.installation.platform.system", return_value="Darwin"),
                patch("inky_bird_frame.installation._codex_auth_check", return_value=passing),
                patch("inky_bird_frame.installation._launchd_checks", return_value=[passing]),
                patch(
                    "inky_bird_frame.installation._controller_health_check", return_value=passing
                ),
            ):
                report = doctor(InstallationRole.CONTROLLER, config)

        check = next(item for item in report.checks if item.check_id == "workspace")
        self.assertEqual(check.status, CheckStatus.FAIL)
        self.assertIn("does not exist", check.summary)
        self.assertFalse(report.ready)

    def test_controller_doctor_reports_failed_scheduled_job(self) -> None:
        passing = DiagnosticCheck("mock", CheckStatus.PASS, "ready")

        def job_state(command: list[str], *, timeout_seconds: int = 15) -> CommandResult:
            del timeout_seconds
            if command[-1] == "inky-bird-frame-generate.service":
                return CommandResult(0, "failed", "")
            return CommandResult(1, "inactive", "")

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            with (
                patch("inky_bird_frame.installation.platform.system", return_value="Linux"),
                patch("inky_bird_frame.installation.shutil.which", return_value="/bin/systemctl"),
                patch("inky_bird_frame.installation._codex_auth_check", return_value=passing),
                patch("inky_bird_frame.installation._systemd_unit_check", return_value=passing),
                patch("inky_bird_frame.installation._run", side_effect=job_state),
                patch(
                    "inky_bird_frame.installation._controller_health_check", return_value=passing
                ),
            ):
                report = doctor(InstallationRole.CONTROLLER, config)

        check = next(item for item in report.checks if item.check_id == "job_generate")
        self.assertEqual(check.status, CheckStatus.FAIL)
        self.assertFalse(report.ready)

    def test_display_doctor_keeps_collecting_after_hardware_failure(self) -> None:
        passing = DiagnosticCheck("mock", CheckStatus.PASS, "ready")
        failing = DiagnosticCheck("inky_hardware", CheckStatus.FAIL, "not detected")
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            with (
                patch("inky_bird_frame.installation.platform.system", return_value="Linux"),
                patch("inky_bird_frame.installation.shutil.which", return_value="/bin/systemctl"),
                patch(
                    "inky_bird_frame.installation._display_boot_config_check", return_value=passing
                ),
                patch("inky_bird_frame.installation._display_hardware_check", return_value=failing),
                patch("inky_bird_frame.installation._systemd_unit_check", return_value=passing),
                patch(
                    "inky_bird_frame.installation._run",
                    return_value=CommandResult(1, "inactive", ""),
                ),
                patch(
                    "inky_bird_frame.installation._controller_health_check", return_value=passing
                ),
            ):
                report = doctor(InstallationRole.DISPLAY, config)

        self.assertFalse(report.ready)
        self.assertEqual(report.checks[-1], passing)

    def test_display_doctor_fails_when_last_run_state_is_unavailable(self) -> None:
        passing = DiagnosticCheck("mock", CheckStatus.PASS, "ready")
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            with (
                patch("inky_bird_frame.installation.platform.system", return_value="Linux"),
                patch("inky_bird_frame.installation.shutil.which", return_value="/bin/systemctl"),
                patch(
                    "inky_bird_frame.installation._display_boot_config_check", return_value=passing
                ),
                patch("inky_bird_frame.installation._display_hardware_check", return_value=passing),
                patch("inky_bird_frame.installation._systemd_unit_check", return_value=passing),
                patch(
                    "inky_bird_frame.installation._run",
                    return_value=CommandResult(4, "unknown", "Unit not found"),
                ),
                patch(
                    "inky_bird_frame.installation._controller_health_check", return_value=passing
                ),
            ):
                report = doctor(InstallationRole.DISPLAY, config)

        check = next(item for item in report.checks if item.check_id == "display_last_run")
        self.assertEqual(check.status, CheckStatus.FAIL)
        self.assertFalse(report.ready)

    def test_setup_environment_does_not_modify_process_environment(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            codex.touch(mode=0o700)
            config = write_config(root, codex)
            before = os.environ.copy()
            with (
                patch("inky_bird_frame.installation.platform.system", return_value="Darwin"),
                patch("inky_bird_frame.installation.subprocess.Popen") as run,
            ):
                run.return_value.wait.return_value = 0
                setup(InstallationRole.CONTROLLER, config, apply=True)

        self.assertEqual(os.environ, before)


def run_installer_script(root: Path, body: str) -> dict[str, object]:
    """Run ``body`` as the installer of a controller setup, in ``root``."""
    codex = root / "codex"
    codex.touch(mode=0o700)
    script = root / "source/deploy/install-controller.sh"
    script.parent.mkdir(parents=True)
    script.write_text(f"#!/bin/sh\ncd '{root}'\n{body}")
    script.chmod(0o700)
    with patch("inky_bird_frame.installation.platform.system", return_value="Darwin"):
        return setup(
            InstallationRole.CONTROLLER,
            write_config(root, codex),
            apply=True,
            source_dir=root / "source",
        )


WORK = "for second in 1 2 3 4 5 6 7 8 9 10; do sleep 1; done\n"


def test_setup_waits_for_the_installer_after_every_ctrl_c(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    before = signal.getsignal(signal.SIGINT)
    with pytest.raises(
        InstallationError, match=r"^Setup was stopped\. Installer exited with .* 130;"
    ):
        # The signals go to setup alone, so it also has to pass the stop on.
        run_installer_script(
            tmp_path,
            "stop() { sleep 1; kill -INT $PPID; sleep 1; touch restored; exit 130; }\n"
            f"trap stop INT\nkill -INT $PPID\n{WORK}",
        )
    assert (tmp_path / "restored").exists()
    assert capfd.readouterr().err.count("first puts back what it changed") == 2
    assert signal.getsignal(signal.SIGINT) == before


def test_setup_reports_an_installer_that_cannot_start(tmp_path: Path) -> None:
    with (
        patch("inky_bird_frame.installation.subprocess.Popen", side_effect=OSError("synthetic")),
        pytest.raises(InstallationError, match="Installer could not run: synthetic"),
    ):
        run_installer_script(tmp_path, "")


def test_an_installer_that_ends_at_once_still_reports_the_ctrl_c(tmp_path: Path) -> None:
    with pytest.raises(InstallationError, match=r"^Setup was stopped\. Installer exited"):
        run_installer_script(tmp_path, "kill -INT $PPID\nexit 130\n")


def test_an_installer_that_finishes_despite_ctrl_c_is_a_success(tmp_path: Path) -> None:
    result = run_installer_script(tmp_path, "trap '' INT\nkill -INT $PPID\nsleep 1\n")
    assert result["applied"] is True


def test_setup_past_its_time_limit_lets_the_installer_clean_up(tmp_path: Path) -> None:
    with (
        patch("inky_bird_frame.installation.INSTALLER_TIMEOUT_SECONDS", 2),
        pytest.raises(InstallationError, match=r"reached its limit .* exited with status 143;"),
    ):
        run_installer_script(tmp_path, f"trap 'sleep 1; touch restored; exit 143' TERM\n{WORK}")
    assert (tmp_path / "restored").exists()


def test_setup_ends_an_installer_whose_cleanup_hangs(tmp_path: Path) -> None:
    with (
        patch("inky_bird_frame.installation.INSTALLER_TIMEOUT_SECONDS", 2),
        patch("inky_bird_frame.installation.INSTALLER_CLEANUP_SECONDS", 1),
        pytest.raises(InstallationError, match="Run the same command again to repair"),
    ):
        run_installer_script(tmp_path, f"trap '' TERM\n{WORK}touch ended\n")
    assert not (tmp_path / "ended").exists()


if __name__ == "__main__":
    unittest.main()
