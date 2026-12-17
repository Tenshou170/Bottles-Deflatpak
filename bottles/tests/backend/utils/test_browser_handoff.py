import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

from bottles.backend.globals import Paths
from bottles.backend.utils import handoff

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="POSIX sh required")


@pytest.fixture
def helpers_dir(tmp_path, monkeypatch):
    """Point Paths.helpers at a temp dir for the duration of a test."""
    helpers = tmp_path / "helpers"
    monkeypatch.setattr(Paths, "helpers", str(helpers))
    return helpers


# --------------------------------------------------------------- generation


def test_wrapper_has_safe_sh_shebang():
    # /bin/sh on purpose: the wrapper must run even with a broken/stripped
    # PATH where /usr/bin/env would fail to locate sh.
    content = handoff.build_browser_handoff_wrapper()
    assert content.startswith("#!/bin/sh\n")


def test_wrapper_unsets_wine_and_proton_environment():
    content = handoff.build_browser_handoff_wrapper()
    # unset lines group multiple variables: collect every name that follows
    unset_names = set()
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("unset ") and "=" not in stripped:
            unset_names.update(stripped.removeprefix("unset ").split())
    for var in (
        "LD_LIBRARY_PATH",
        "LD_PRELOAD",
        "WINEDLLOVERRIDES",
        "WINEPREFIX",
        "WINEARCH",
        "MANGOHUD",
        "PROTON_USE_SECCOMP",
        "LSFG_DLL_PATH",
        "DXVK_CONFIG",
        "SteamAppId",
        "STEAM_COMPAT_DATA_PATH",
    ):
        assert var in unset_names, f"wrapper must unset {var}"


def test_wrapper_respects_bottles_sandbox_flag():
    content = handoff.build_browser_handoff_wrapper()
    assert "BOTTLES_SANDBOX" in content


def test_wrapper_includes_nixos_host_fallbacks():
    content = handoff.build_browser_handoff_wrapper()
    assert "/run/current-system/sw/bin/xdg-open" in content
    assert "/run/wrappers/bin" in content
    assert ".nix-profile/bin" in content


def test_desktop_file_registers_every_callback_scheme():
    desktop = (
        Path(__file__).resolve().parents[4]
        / "data"
        / ("com.usebottles.bottles.desktop.in.in")
    )
    mime_line = next(
        line
        for line in desktop.read_text().splitlines()
        if line.startswith("MimeType=")
    )
    for scheme in handoff.CALLBACK_SCHEMES:
        assert f"x-scheme-handler/{scheme};" in mime_line


# --------------------------------------------------------------- deployment


def test_deploy_creates_wrapper_and_aliases(helpers_dir):
    handoff.ensure_browser_helpers()
    wrapper = helpers_dir / "xdg-open"
    assert wrapper.is_file()
    assert os.access(wrapper, os.X_OK)
    # a sample of opener and browser aliases
    for name in ("gio", "kde-open", "brave-browser", "vivaldi", "firefox"):
        alias = helpers_dir / name
        assert alias.is_symlink(), name
        assert os.readlink(alias) == str(wrapper)


def test_deploy_does_not_touch_user_local_bin(helpers_dir, tmp_path, monkeypatch):
    user_bin = tmp_path / "home" / ".local" / "bin"
    user_bin.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    handoff.ensure_browser_helpers()
    assert not (user_bin / "xdg-open").exists()


def test_deploy_removes_only_legacy_bottles_wrapper(helpers_dir, tmp_path, monkeypatch):
    home = tmp_path / "home"
    user_bin = home / ".local" / "bin"
    user_bin.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))

    legacy = user_bin / "xdg-open"
    legacy.write_text(
        "#!/usr/bin/env sh\n# Clean Wine/Proton runner environment\nexit 1\n"
    )
    foreign = user_bin / "foreign-open"
    foreign.write_text("#!/bin/sh\necho user script\n")

    handoff.ensure_browser_helpers()

    assert not legacy.exists(), "legacy Bottles wrapper should be removed"
    assert foreign.exists(), "user's own script must never be touched"


def test_deploy_leaves_non_bottles_xdg_open_alone(helpers_dir, tmp_path, monkeypatch):
    home = tmp_path / "home"
    user_bin = home / ".local" / "bin"
    user_bin.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))

    custom = user_bin / "xdg-open"
    custom.write_text('#!/bin/sh\nexec my-real-opener "$@"\n')

    handoff.ensure_browser_helpers()

    assert custom.exists(), "user's own xdg-open must not be removed"


def test_deploy_is_idempotent(helpers_dir):
    handoff.ensure_browser_helpers()
    first = (helpers_dir / "xdg-open").read_text()
    handoff.ensure_browser_helpers()
    assert (helpers_dir / "xdg-open").read_text() == first
    assert os.access(helpers_dir / "xdg-open", os.X_OK)


def test_deploy_into_runner_dirs(helpers_dir, tmp_path):
    runner_bin = tmp_path / "runner" / "bin"
    runner_bin.mkdir(parents=True)
    handoff.ensure_browser_helpers(runner_path=str(tmp_path / "runner"))

    link = runner_bin / "xdg-open"
    assert link.is_symlink()
    assert os.readlink(link) == str(helpers_dir / "xdg-open")


# -------------------------------------------------------------- runtime


def _make_probe(bin_dir: Path, name: str = "xdg-open", fail: bool = False) -> Path:
    """Create a fake host binary that records its argv into $PROBE_OUT."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    probe = bin_dir / name
    body = (
        "exit 1\n"
        if fail
        else """printf "%s\\n" "$@" > "$PROBE_OUT"
if [ -n "${PROBE_ENV_OUT:-}" ]; then
    printf '%s\\n' \\
        "HOME=$HOME" \\
        "USER=$USER" \\
        "USERNAME=$USERNAME" \\
        "LOGNAME=$LOGNAME" \\
        "XDG_CONFIG_HOME=$XDG_CONFIG_HOME" \\
        "XDG_DATA_HOME=$XDG_DATA_HOME" \\
        "XDG_STATE_HOME=$XDG_STATE_HOME" \\
        "XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR" \\
        "DBUS_SESSION_BUS_ADDRESS=$DBUS_SESSION_BUS_ADDRESS" \\
        "BOTTLES_HOST_ENV_VALID=${BOTTLES_HOST_ENV_VALID:-}" > "$PROBE_ENV_OUT"
fi
"""
    )
    probe.write_text(f"#!/bin/sh\n{body}")
    probe.chmod(probe.stat().st_mode | stat.S_IEXEC)
    return probe


def _run_wrapper(helpers_dir, tmp_path, args, extra_env=None, with_probe=True):
    """
    Execute the deployed wrapper in a hermetic environment.

    PATH only contains a fake bin dir (probe recorder) and the helpers dir,
    so no real host browser can be launched from the test run. Returns
    (returncode, log lines, probe argv or None).
    """
    handoff.ensure_browser_helpers()
    wrapper = helpers_dir / "xdg-open"

    fake_bin = tmp_path / "fakebin"
    probe = None
    if with_probe:
        probe = _make_probe(fake_bin)

    state_dir = tmp_path / "state"
    env = {
        "PATH": f"{fake_bin}:{helpers_dir}",
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(state_dir),
        # a runtime dir with no bus socket: portal/systemd strategies bail out
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime-empty"),
        "WINEPREFIX": str(tmp_path / "prefix"),
        "PROBE_OUT": str(tmp_path / "probe.txt"),
        "PROBE_ENV_OUT": str(tmp_path / "probe-env.txt"),
    }
    if extra_env:
        env.update(extra_env)

    proc = subprocess.run(
        [str(wrapper), *args],
        env=env,
        capture_output=True,
        timeout=20,
    )
    if probe is not None:
        # the wrapper spawns the target detached (setsid ... &) and exits
        # immediately: poll briefly for the probe to record its argv
        probe_out = tmp_path / "probe.txt"
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not probe_out.exists():
            time.sleep(0.05)
    # read the log after waiting: the final 'detached' entry is written by
    # the detached child, which may lag the wrapper's exit
    log = state_dir / "bottles" / "browser-handoff.log"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not log.exists():
        time.sleep(0.05)
    lines = log.read_text().splitlines() if log.exists() else []
    received = None
    if probe is not None and (tmp_path / "probe.txt").exists():
        received = (tmp_path / "probe.txt").read_text().splitlines()
    return proc.returncode, lines, received


def test_runtime_restores_host_profile_and_secret_service_environment(
    helpers_dir, tmp_path
):
    host_state = tmp_path / "state"
    host_values = {
        "HOME": str(tmp_path / "wine-home"),
        "USER": "steamuser",
        "USERNAME": "steamuser",
        "LOGNAME": "steamuser",
        "XDG_CONFIG_HOME": "/wine/config",
        "XDG_DATA_HOME": "/wine/data",
        "XDG_STATE_HOME": str(host_state),
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "BOTTLES_HOST_ENV_VALID": "1",
        "BOTTLES_HOST_HOME": str(tmp_path / "host-home"),
        "BOTTLES_HOST_USER": "hostuser",
        "BOTTLES_HOST_USERNAME": "hostuser",
        "BOTTLES_HOST_LOGNAME": "hostuser",
        "BOTTLES_HOST_XDG_CONFIG_HOME": str(tmp_path / "host-config"),
        "BOTTLES_HOST_XDG_DATA_HOME": str(tmp_path / "host-data"),
        "BOTTLES_HOST_XDG_STATE_HOME": str(host_state),
        "BOTTLES_HOST_XDG_RUNTIME_DIR": str(tmp_path / "host-runtime"),
        "BOTTLES_HOST_DBUS_SESSION_BUS_ADDRESS": "unix:path=/host/session/bus",
    }

    code, lines, received = _run_wrapper(
        helpers_dir,
        tmp_path,
        ["https://example.com/page"],
        extra_env=host_values,
    )

    assert code == 0
    assert received == ["https://example.com/page"]
    assert any("strategy=detached status=success" in line for line in lines)
    observed = dict(
        line.split("=", 1)
        for line in (tmp_path / "probe-env.txt").read_text().splitlines()
    )
    assert observed == {
        "HOME": str(tmp_path / "host-home"),
        "USER": "hostuser",
        "USERNAME": "hostuser",
        "LOGNAME": "hostuser",
        "XDG_CONFIG_HOME": str(tmp_path / "host-config"),
        "XDG_DATA_HOME": str(tmp_path / "host-data"),
        "XDG_STATE_HOME": str(host_state),
        "XDG_RUNTIME_DIR": str(tmp_path / "host-runtime"),
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/host/session/bus",
        "BOTTLES_HOST_ENV_VALID": "",
    }


def test_systemd_handoff_preserves_host_xdg_directories(helpers_dir, tmp_path):
    handoff.ensure_browser_helpers()
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    systemd_run = fake_bin / "systemd-run"
    systemd_run.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$SYSTEMD_ARGS_OUT"\n')
    systemd_run.chmod(systemd_run.stat().st_mode | stat.S_IEXEC)
    gdbus = fake_bin / "gdbus"
    gdbus.write_text("#!/bin/sh\nexit 1\n")
    gdbus.chmod(gdbus.stat().st_mode | stat.S_IEXEC)

    host_config = str(tmp_path / "host config")
    host_data = str(tmp_path / "host data")
    host_cache = str(tmp_path / "host cache")
    host_state = str(tmp_path / "host state")
    host_home = str(tmp_path / "host home")
    env = {
        "PATH": f"{fake_bin}:{helpers_dir}",
        "HOME": str(tmp_path / "wine home"),
        "XDG_STATE_HOME": str(tmp_path / "wine state"),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/missing/bus",
        "BOTTLES_HOST_ENV_VALID": "1",
        "BOTTLES_HOST_HOME": host_home,
        "BOTTLES_HOST_USER": "hostuser",
        "BOTTLES_HOST_USERNAME": "hostuser",
        "BOTTLES_HOST_LOGNAME": "hostuser",
        "BOTTLES_HOST_XDG_CONFIG_HOME": host_config,
        "BOTTLES_HOST_XDG_DATA_HOME": host_data,
        "BOTTLES_HOST_XDG_CACHE_HOME": host_cache,
        "BOTTLES_HOST_XDG_STATE_HOME": host_state,
        "BOTTLES_HOST_XDG_RUNTIME_DIR": str(tmp_path / "host runtime"),
        "BOTTLES_HOST_DBUS_SESSION_BUS_ADDRESS": "unix:path=/host/session/bus",
        "SYSTEMD_ARGS_OUT": str(tmp_path / "systemd-args.txt"),
    }

    proc = subprocess.run(
        [str(helpers_dir / "xdg-open"), "https://example.com/page"],
        env=env,
        capture_output=True,
        timeout=20,
    )

    assert proc.returncode == 0
    arguments = (tmp_path / "systemd-args.txt").read_text().splitlines()
    assert f"--setenv=XDG_CONFIG_HOME={host_config}" in arguments
    assert f"--setenv=XDG_DATA_HOME={host_data}" in arguments
    assert f"--setenv=XDG_CACHE_HOME={host_cache}" in arguments
    assert f"--setenv=XDG_STATE_HOME={host_state}" in arguments
    assert f"--setenv=HOME={host_home}" in arguments


def test_runtime_detached_fallback_without_host_session(helpers_dir, tmp_path):
    """No bus, no portal: strategy 4 must fire and report success."""
    code, lines, received = _run_wrapper(
        helpers_dir, tmp_path, ["https://example.com/page"]
    )
    assert code == 0
    joined = "\n".join(lines)
    assert "strategy=detached" in joined
    assert "status=success" in joined
    assert received == ["https://example.com/page"]


def test_runtime_logs_portal_failure_before_fallback(helpers_dir, tmp_path):
    code, lines, received = _run_wrapper(
        helpers_dir, tmp_path, ["https://example.com/page"]
    )
    assert code == 0
    joined = "\n".join(lines)
    # strategy 1 attempted (or skipped) and strategy 4 completed
    assert "strategy=portal" in joined
    assert "strategy=detached" in joined
    assert received == ["https://example.com/page"]


def test_runtime_sandbox_flag_skips_portal_strategy(helpers_dir, tmp_path):
    code, lines, received = _run_wrapper(
        helpers_dir,
        tmp_path,
        ["https://example.com/page"],
        extra_env={"BOTTLES_SANDBOX": "1"},
    )
    assert code != 0
    joined = "\n".join(lines)
    assert "strategy=portal" in joined
    assert "strategy=none" in joined
    assert "status=failure" in joined
    assert received is None


def test_runtime_no_target_fails_cleanly(helpers_dir, tmp_path):
    """No URI and no reachable host target anywhere -> exit 1, logged."""
    code, lines, _received = _run_wrapper(
        helpers_dir, tmp_path, ["--help"], with_probe=False
    )
    joined = "\n".join(lines)
    if code == 0:
        # the test host exposes a real /usr/bin/xdg-open, which the wrapper's
        # absolute fallbacks intentionally reach: the success path is valid,
        # just verify the decision was logged
        assert "status=success" in joined
        return
    assert "strategy=none" in joined
    assert "status=failure" in joined


def test_runtime_quotes_args_with_spaces(helpers_dir, tmp_path):
    """A browser alias + quoted args must reach the host target intact."""
    code, lines, received = _run_wrapper(
        helpers_dir, tmp_path, ["path with spaces.txt"]
    )
    assert code == 0
    assert received == ["path with spaces.txt"]
    joined = "\n".join(lines)
    assert "status=success" in joined


def test_runtime_dos_path_rewrites_through_dosdevices(helpers_dir, tmp_path):
    """C:\\path must be converted via the prefix's dosdevices mapping."""
    prefix = tmp_path / "prefix"
    drive_c = tmp_path / "drive-target"
    drive_c.mkdir()
    (prefix / "dosdevices").mkdir(parents=True)
    os.symlink(drive_c, prefix / "dosdevices" / "c:")

    code, lines, received = _run_wrapper(
        helpers_dir, tmp_path, ["C:\\Users\\steamuser\\doc.txt"]
    )
    assert code == 0
    assert received == [f"{drive_c}/Users/steamuser/doc.txt"]
    joined = "\n".join(lines)
    assert "status=success" in joined


def test_runtime_callback_uri_uses_the_host_desktop_handler(helpers_dir, tmp_path):
    """A callback scheme must go to host xdg-open, not a browser binary."""
    handoff.ensure_browser_helpers()
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    xdg_probe = fake_bin / "xdg-open"
    xdg_probe.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$PROBE_OUT"\n')
    xdg_probe.chmod(xdg_probe.stat().st_mode | stat.S_IEXEC)
    browser_probe = fake_bin / "firefox"
    browser_probe.write_text("#!/bin/sh\nexit 42\n")
    browser_probe.chmod(browser_probe.stat().st_mode | stat.S_IEXEC)

    # The browser name is only an alias for the wrapper, so CALLER=firefox.
    caller = tmp_path / "firefox"
    os.symlink(helpers_dir / "xdg-open", caller)
    env = {
        "PATH": f"{fake_bin}:{helpers_dir}",
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime-empty"),
        "PROBE_OUT": str(tmp_path / "probe.txt"),
    }
    callback = (
        "ms-appx-web://microsoft.aad.brokerplugin/"
        "d3590ed6-52b3-4102-aeff-aad2292ab01c?code=abc&state=xyz"
    )

    proc = subprocess.run(
        [str(caller), callback],
        env=env,
        capture_output=True,
        timeout=20,
    )

    probe_out = tmp_path / "probe.txt"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not probe_out.exists():
        time.sleep(0.05)
    assert proc.returncode == 0
    assert probe_out.read_text().splitlines() == [callback]


def test_runtime_unsets_host_bridge_markers_before_launch(helpers_dir, tmp_path):
    handoff.ensure_browser_helpers()
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    probe = fake_bin / "xdg-open"
    probe.write_text(
        '#!/bin/sh\nprintf "sandbox=%s host=%s python=%s\\n" '
        '"${BOTTLES_SANDBOX-unset}" "${BOTTLES_HOST_ENV_VALID-unset}" '
        '"${PYTHONPATH-unset}" > "$PROBE_OUT"\n'
    )
    probe.chmod(probe.stat().st_mode | stat.S_IEXEC)
    env = {
        "PATH": f"{fake_bin}:{helpers_dir}",
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime-empty"),
        "WINEPREFIX": str(tmp_path / "prefix"),
        "BOTTLES_SANDBOX": "1",
        "BOTTLES_HOST_ENV_VALID": "1",
        "BOTTLES_HOST_HOME": str(tmp_path / "host-home"),
        "BOTTLES_HOST_USER": "hostuser",
        "PYTHONPATH": "/wine/site-packages",
        "PROBE_OUT": str(tmp_path / "probe.txt"),
    }
    # Not sandboxed for this check: detached launch is allowed.
    env["BOTTLES_SANDBOX"] = "0"

    proc = subprocess.run(
        [str(helpers_dir / "xdg-open"), "https://example.com/page"],
        env=env,
        capture_output=True,
        timeout=20,
    )

    probe_out = tmp_path / "probe.txt"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not probe_out.exists():
        time.sleep(0.05)
    assert proc.returncode == 0
    assert probe_out.read_text().strip() == ("sandbox=unset host=unset python=unset")
