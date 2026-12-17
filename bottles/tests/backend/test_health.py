import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bottles.backend import health as health_module
from bottles.backend.health import HealthChecker


def test_health_results_report_vulkan_support():
    checker = object.__new__(HealthChecker)
    checker.desktop = "GNOME"
    checker.x11 = False
    checker.x11_port = ""
    checker.wayland = True
    checker.gpus = {"vendors": {"amd": {}}}
    checker.vulkan = True
    checker.kernel = "Linux"
    checker.kernel_version = "6.0"
    checker.disk = {}
    checker.ram = {}
    checker.bottles_envs = {}

    results = checker.get_results()

    assert results["Graphics"]["Vulkan"] is True
    assert results["Graphics"]["vendors"] == {"amd": {}}


def test_check_tools_detects_7zip_variants(monkeypatch):
    def fake_which(tool):
        if tool == "7zz":
            return "/usr/bin/7zz"
        return None

    monkeypatch.setattr("shutil.which", fake_which)
    checker = object.__new__(HealthChecker)
    checker.get_disk_data = lambda: {}
    checker.get_ram_data = lambda: None

    HealthChecker.check_tools(checker)
    assert checker.p7zip is True


def test_check_tools_imports_patoolib(monkeypatch):
    original_import = __import__

    def fake_import(name, *args, **kwargs):
        if name == "patoolib":
            return object()
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)
    monkeypatch.setattr("shutil.which", lambda _tool: None)
    checker = object.__new__(HealthChecker)
    checker.get_disk_data = lambda: {}
    checker.get_ram_data = lambda: None

    HealthChecker.check_tools(checker)

    assert checker.patool is True


def test_sandbox_readiness_reports_missing_bubblewrap(monkeypatch):
    monkeypatch.setattr(health_module.shutil, "which", lambda _tool: None)
    checker = object.__new__(HealthChecker)

    checker.check_sandbox_readiness()

    assert checker.bubblewrap is False
    assert checker.sandbox_usable is False
    assert "not available" in checker.sandbox_detail
    assert "Install bubblewrap" in checker.sandbox_action


@pytest.mark.parametrize(
    ("returncode", "stderr", "expected_available"),
    [(0, "", True), (1, "Operation not permitted", False)],
)
def test_sandbox_readiness_probes_user_namespaces(
    monkeypatch, returncode, stderr, expected_available
):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=returncode, stderr=stderr)

    monkeypatch.setattr(health_module.shutil, "which", lambda _tool: "/usr/bin/bwrap")
    monkeypatch.setattr(health_module.subprocess, "run", run)
    checker = object.__new__(HealthChecker)
    checker.is_apparmor_userns_restricted = staticmethod(lambda: False)

    checker.check_sandbox_readiness()

    assert checker.bubblewrap is True
    assert checker.sandbox_usable is expected_available
    assert calls[0][0][:5] == [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--ro-bind",
        "/",
        "/",
    ]
    assert calls[0][1]["timeout"] == 2
    if expected_available:
        assert checker.sandbox_action == ""
    else:
        assert checker.sandbox_detail == stderr
        assert "user namespaces" in checker.sandbox_action


def test_sandbox_readiness_reports_probe_timeout(monkeypatch):
    monkeypatch.setattr(health_module.shutil, "which", lambda _tool: "/usr/bin/bwrap")
    monkeypatch.setattr(
        health_module.subprocess,
        "run",
        Mock(side_effect=subprocess.TimeoutExpired("bwrap", 2)),
    )
    checker = object.__new__(HealthChecker)

    checker.check_sandbox_readiness()

    assert checker.bubblewrap is True
    assert checker.sandbox_usable is False
    assert "timed out" in checker.sandbox_detail


def test_umu_readiness_reports_usable_launcher(monkeypatch):
    monkeypatch.setattr(
        health_module.UmuProvider,
        "resolve",
        lambda _provider: SimpleNamespace(version="1.4.3", source="system"),
    )
    checker = object.__new__(HealthChecker)

    checker.check_umu_readiness()

    assert checker.umu_available is True
    assert checker.umu_version == "1.4.3"
    assert checker.umu_source == "system"
    assert checker.umu_action == ""


def test_umu_readiness_sanitizes_launcher_error(monkeypatch):
    def fail(_provider):
        raise health_module.UmuProviderError(
            f"No usable launcher at {health_module.Path.home()}/bad-umu"
        )

    monkeypatch.setattr(
        health_module.UmuProvider,
        "resolve",
        fail,
    )
    checker = object.__new__(HealthChecker)

    checker.check_umu_readiness()

    assert checker.umu_available is False
    assert "~" in checker.umu_detail
    assert str(health_module.Path.home()) not in checker.umu_detail
    assert "Install umu-launcher" in checker.umu_action


def test_x_display_uses_the_session_display(monkeypatch):
    from bottles.backend.utils.display import DisplayUtils

    DisplayUtils.get_x_display.cache_clear()
    monkeypatch.setenv("DISPLAY", ":7")
    try:
        assert DisplayUtils.get_x_display() == ":7"
    finally:
        DisplayUtils.get_x_display.cache_clear()


def test_x_display_probe_skips_stalled_displays(monkeypatch):
    import subprocess
    from types import SimpleNamespace
    from bottles.backend.utils import display

    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[-1] == ":0":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return SimpleNamespace(stdout=b"vendor string: The X.Org Foundation")

    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(display.subprocess, "run", run)
    display.DisplayUtils.get_x_display.cache_clear()
    try:
        assert display.DisplayUtils.get_x_display() == ":1"
        assert [argv[-1] for argv, kwargs in calls] == [":0", ":1"]
        assert all(kwargs["timeout"] == 1 for argv, kwargs in calls)
        assert all(not kwargs.get("shell") for argv, kwargs in calls)
    finally:
        display.DisplayUtils.get_x_display.cache_clear()


def test_x_display_probe_handles_missing_xdpyinfo(monkeypatch):
    from bottles.backend.utils import display

    def run(*args, **kwargs):
        raise FileNotFoundError("xdpyinfo")

    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(display.subprocess, "run", run)
    display.DisplayUtils.get_x_display.cache_clear()
    try:
        assert display.DisplayUtils.get_x_display() is False
    finally:
        display.DisplayUtils.get_x_display.cache_clear()


def test_x_display_probe_terminates_a_stalled_helper(monkeypatch, tmp_path):
    import os
    import sys
    import time
    import pytest
    from bottles.backend.utils.display import DisplayUtils

    pids = tmp_path / "helper-pids"
    helper = tmp_path / "xdpyinfo"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import os, time\n"
        f"with open({str(pids)!r}, 'a') as f: f.write(str(os.getpid()) + '\\n')\n"
        "time.sleep(60)\n"
    )
    helper.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("DISPLAY", raising=False)
    DisplayUtils.get_x_display.cache_clear()
    try:
        started = time.monotonic()
        assert DisplayUtils.get_x_display() is False
        assert time.monotonic() - started < 6
        helper_pids = pids.read_text().splitlines()
        assert len(helper_pids) == 3
        for pid in helper_pids:
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid), 0)
    finally:
        DisplayUtils.get_x_display.cache_clear()


def test_wine32_readiness_reports_missing_loader(monkeypatch):
    monkeypatch.setattr(health_module.os.path, "exists", lambda _path: False)
    assert HealthChecker.check_wine32() is False

    monkeypatch.setattr(
        health_module.os.path,
        "exists",
        lambda path: path == "/usr/lib32/ld-linux.so.2",
    )
    assert HealthChecker.check_wine32() is True


def test_sandbox_readiness_mentions_apparmor_userns_limit(monkeypatch):
    monkeypatch.setattr(health_module.shutil, "which", lambda _tool: "/usr/bin/bwrap")
    monkeypatch.setattr(
        health_module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stderr="bwrap: setting up uid map: Permission denied"
        ),
    )
    checker = object.__new__(HealthChecker)
    checker.is_apparmor_userns_restricted = staticmethod(lambda: True)

    checker.check_sandbox_readiness()

    assert checker.sandbox_usable is False
    assert "apparmor_restrict_unprivileged_userns=0" in checker.sandbox_action


def test_disk_readiness_warns_when_space_is_low():
    checker = object.__new__(HealthChecker)
    checker.disk = {"Free": 1024}
    checker.check_disk_readiness()
    assert checker.disk_sufficient is False
    assert "Extra" not in checker.disk_action
    assert "Free disk space" in checker.disk_action

    checker.disk = {"Free": 10 * 1024 * 1024 * 1024}
    checker.check_disk_readiness()
    assert checker.disk_sufficient is True
    assert checker.disk_action == ""


def test_health_results_include_native_readiness_sections():
    checker = object.__new__(HealthChecker)
    checker.desktop = "GNOME"
    checker.x11 = False
    checker.x11_port = ""
    checker.wayland = True
    checker.gpus = {}
    checker.vulkan = False
    checker.kernel = "Linux"
    checker.kernel_version = "6.0"
    checker.disk = {}
    checker.ram = {}
    checker.bottles_envs = {}
    checker.bubblewrap = True
    checker.sandbox_usable = True
    checker.sandbox_detail = "ok"
    checker.sandbox_action = ""
    checker.dbus_proxy = True
    checker.wine32 = True
    checker.disk_sufficient = True
    checker.disk_detail = "ok"
    checker.disk_action = ""
    checker.umu_available = False
    checker.umu_version = None
    checker.umu_source = None
    checker.umu_detail = "missing"
    checker.umu_action = "Install umu-launcher"

    readiness = checker.get_results()["Readiness"]

    assert readiness["D-Bus filtering"]["available"] is True
    assert readiness["Wine 32-bit support"]["available"] is True
    assert readiness["Disk space"]["severity"] == "ok"
