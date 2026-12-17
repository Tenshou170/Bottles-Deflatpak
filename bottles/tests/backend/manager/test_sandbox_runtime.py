"""Runtime sandbox tests. They skip when the host blocks user namespaces."""

import shutil
import subprocess


import pytest

from bottles.backend.health import HealthChecker
from bottles.backend.managers.sandbox import SandboxManager


def _bwrap_probe():
    bwrap = shutil.which("bwrap")
    if not bwrap:
        pytest.skip("bubblewrap is not installed")
    try:
        result = subprocess.run(
            [bwrap, "--unshare-all", "--ro-bind", "/", "/", "--", "true"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        pytest.skip(f"bubblewrap probe could not run: {error}")
    if result.returncode != 0:
        pytest.skip(f"host does not permit user namespaces: {result.stderr.strip()}")
    return bwrap


def test_health_readiness_matches_real_bubblewrap_probe():
    _bwrap_probe()
    checker = object.__new__(HealthChecker)

    checker.check_sandbox_readiness()

    assert checker.bubblewrap is True
    assert checker.sandbox_usable is True
    assert checker.sandbox_action == ""


def test_native_sandbox_runs_a_command_when_supported():
    _bwrap_probe()
    sandbox = SandboxManager(
        share_display=False,
        share_sound=False,
        share_gpu=False,
        share_host_ro=False,
        require_bwrap=True,
    )

    process = subprocess.run(
        sandbox.get_cmd_list("true"),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert process.returncode == 0, process.stderr
