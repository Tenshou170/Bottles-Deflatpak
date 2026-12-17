"""Dedicated sandbox tests."""

import os

import pytest
import subprocess

from bottles.backend.managers import sandbox as sandbox_module
from bottles.backend.managers.sandbox import (
    SandboxManager,
    SandboxUnavailableError,
)
from bottles.backend.models.config import BottleConfig
from bottles.backend.utils.manager import ManagerUtils
from bottles.backend.wine.winecommand import WineCommand


def _has_call(args, *call):
    return any(
        args[index : index + len(call)] == list(call)
        for index in range(len(args) - len(call) + 1)
    )


def test_bwrap_input_devices_are_opt_in(monkeypatch):
    monkeypatch.setattr(
        "bottles.backend.managers.sandbox.os.path.isdir", lambda _: True
    )

    restricted = SandboxManager(share_input=False).get_cmd("true")
    shared = SandboxManager(share_input=True).get_cmd("true")

    assert "--tmpfs /dev/input" in restricted
    assert "--tmpfs /dev/input" not in shared
    assert "--dev-bind /dev/input /dev/input" in shared


def test_bwrap_usb_devices_are_opt_in(monkeypatch):
    monkeypatch.setattr(
        "bottles.backend.managers.sandbox.os.path.isdir", lambda _: True
    )

    restricted = SandboxManager(share_usb=False).get_cmd("true")
    shared = SandboxManager(share_usb=True).get_cmd("true")

    assert "--tmpfs /dev/bus/usb" in restricted
    assert "--tmpfs /dev/bus/usb" not in shared
    assert "--dev-bind /dev/bus/usb /dev/bus/usb" in shared


def test_bwrap_includes_dev_shm_and_pts(monkeypatch):
    monkeypatch.setattr(
        "bottles.backend.managers.sandbox.os.path.exists",
        lambda p: p in ("/dev/shm", "/dev/pts"),
    )

    command = SandboxManager().get_cmd("true")

    assert "--dev-bind-try /dev/shm /dev/shm" in command
    assert "--dev-bind-try /dev/pts /dev/pts" in command


def test_required_sandbox_fails_closed_without_bubblewrap(monkeypatch):
    monkeypatch.setattr(sandbox_module, "sandbox_available", False)
    sandbox = SandboxManager(require_bwrap=True)

    with pytest.raises(SandboxUnavailableError, match="Install bubblewrap"):
        sandbox.get_cmd_list("true")


def test_optional_sandbox_keeps_host_fallback_without_bubblewrap(monkeypatch):
    monkeypatch.setattr(sandbox_module, "sandbox_available", False)

    assert SandboxManager().get_cmd_list("true") == ["/bin/sh", "-c", "true"]


def test_sandboxed_wine_command_reports_missing_bubblewrap(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox_module, "sandbox_available", False)
    command = object.__new__(WineCommand)
    command.config = BottleConfig(Name="Test", Path=str(tmp_path), Runner="sys-wine")
    command.config.Parameters.sandbox = True
    command.runner = "wine"
    command.env = {}
    command.command = "wine true"
    command.terminal = False
    command.sandbox_override = None
    command._get_sandbox_manager = lambda: SandboxManager(require_bwrap=True)

    result = command.run()

    assert result.status is False
    assert "Install bubblewrap" in result.message


def test_bwrap_forwards_desktop_environment(monkeypatch):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    monkeypatch.setenv("DESKTOP_SESSION", "gnome")
    monkeypatch.setenv("XDG_DATA_DIRS", "/usr/share")

    command = SandboxManager(share_display=True).get_cmd("true")

    assert "--setenv XDG_CURRENT_DESKTOP GNOME" in command
    assert "--setenv DESKTOP_SESSION gnome" in command
    assert "--setenv XDG_DATA_DIRS /usr/share" in command


def test_bwrap_shared_user_namespace_omits_user_flag(monkeypatch):

    command = SandboxManager(share_user=True).get_cmd("true")

    assert "--unshare-user" not in command


def test_network_permission_controls_namespace_and_resolver(monkeypatch):
    monkeypatch.setattr(
        sandbox_module.os.path,
        "exists",
        lambda path: path == "/etc/resolv.conf",
    )
    monkeypatch.setattr(sandbox_module.os.path, "isdir", lambda _path: False)

    for share_net in (False, True):
        args = SandboxManager(
            share_net=share_net,
            share_host_ro=False,
        ).get_cmd_list("true")

        assert ("--share-net" if share_net else "--unshare-net") in args
        assert (
            _has_call(args, "--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf")
            is share_net
        )


def test_host_and_custom_path_binds_follow_permissions(monkeypatch, tmp_path):
    home = tmp_path / "home"
    read_only = tmp_path / "read-only"
    read_write = tmp_path / "read-write"
    missing = tmp_path / "missing"
    existing = {"/etc", str(home), str(read_only), str(read_write)}
    monkeypatch.setattr(sandbox_module.os.path, "exists", lambda path: path in existing)
    monkeypatch.setattr(sandbox_module.os.path, "isdir", lambda _path: False)
    monkeypatch.setattr(
        sandbox_module.os.path,
        "expanduser",
        lambda path: str(home) if path == "~" else path,
    )

    args = SandboxManager(
        share_user=True,
        share_host_ro=False,
        share_paths_ro=[str(read_only), str(missing)],
        share_paths_rw=[str(read_write)],
        share_display=False,
        share_sound=False,
        share_gpu=False,
    ).get_cmd_list("true")

    assert _has_call(args, "--bind", str(home), str(home))
    assert not _has_call(args, "--ro-bind-try", "/etc", "/etc")
    assert _has_call(args, "--ro-bind", str(read_only), str(read_only))
    assert _has_call(args, "--bind", str(read_write), str(read_write))
    assert str(missing) not in args


def test_display_and_audio_mounts_follow_permissions(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "bus").touch()
    (runtime / "doc").mkdir()
    (runtime / "wayland-test").touch()
    (runtime / "pulse").mkdir()
    (runtime / "pipewire-0").touch()
    xauthority = tmp_path / "Xauthority"
    xauthority.touch()

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("DISPLAY", ":88.0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    monkeypatch.setenv("XAUTHORITY", str(xauthority))
    monkeypatch.setenv("PULSE_SERVER", f"unix:{runtime / 'pulse'}")
    monkeypatch.setattr(
        sandbox_module.os.path, "isdir", lambda path: path == str(runtime)
    )

    display_args = SandboxManager(
        share_display=True,
        share_sound=False,
        share_gpu=False,
        use_dbus_proxy=False,
    ).get_cmd_list("true")
    sound_args = SandboxManager(
        share_display=False,
        share_sound=True,
        share_gpu=False,
        use_dbus_proxy=False,
    ).get_cmd_list("true")

    assert _has_call(display_args, "--setenv", "DISPLAY", ":88.0")
    assert _has_call(
        display_args,
        "--bind",
        str(runtime / "wayland-test"),
        str(runtime / "wayland-test"),
    )
    assert _has_call(
        display_args,
        "--ro-bind",
        str(xauthority),
        str(xauthority),
    )
    assert not _has_call(
        display_args,
        "--bind",
        str(runtime / "pulse"),
        str(runtime / "pulse"),
    )
    assert not _has_call(
        display_args,
        "--bind",
        str(runtime / "pipewire-0"),
        str(runtime / "pipewire-0"),
    )

    assert not _has_call(sound_args, "--setenv", "DISPLAY", ":88.0")
    assert _has_call(
        sound_args,
        "--bind",
        str(runtime / "pulse"),
        str(runtime / "pulse"),
    )
    assert _has_call(
        sound_args,
        "--bind",
        str(runtime / "pipewire-0"),
        str(runtime / "pipewire-0"),
    )


def test_gpu_mounts_are_opt_in(monkeypatch):
    gpu_paths = {"/dev/dri", "/usr/share/vulkan"}
    monkeypatch.setattr(
        sandbox_module.os.path,
        "exists",
        lambda path: path in gpu_paths,
    )
    monkeypatch.setattr(sandbox_module.os.path, "isdir", lambda _path: False)

    shared = SandboxManager(share_gpu=True).get_cmd_list("true")
    restricted = SandboxManager(share_gpu=False).get_cmd_list("true")

    assert _has_call(shared, "--dev-bind", "/dev/dri", "/dev/dri")
    assert _has_call(shared, "--ro-bind", "/usr/share/vulkan", "/usr/share/vulkan")
    assert not _has_call(restricted, "--dev-bind", "/dev/dri", "/dev/dri")
    assert not _has_call(
        restricted, "--ro-bind", "/usr/share/vulkan", "/usr/share/vulkan"
    )


def test_input_devices_are_opt_in():
    assert BottleConfig().Sandbox.share_input is False

    result = BottleConfig._fill_with({"Sandbox": {"share_input": True}})

    assert result.status is True
    assert result.data.Sandbox.share_input is True


def test_usb_devices_are_opt_in():
    assert BottleConfig().Sandbox.share_usb is False

    legacy = BottleConfig._fill_with({"Sandbox": {"share_input": True}})
    result = BottleConfig._fill_with({"Sandbox": {"share_usb": True}})

    assert legacy.status is True
    assert legacy.data.Sandbox.share_usb is False
    assert result.status is True
    assert result.data.Sandbox.share_usb is True


def test_wine_command_passes_input_permission(monkeypatch, tmp_path):
    command = object.__new__(WineCommand)
    command.config = BottleConfig(Name="Test", Path=str(tmp_path), Runner="sys-wine")
    command.config.Sandbox.share_input = True
    command.env = {}
    command.cwd = str(tmp_path)
    command.runner_runtime = None
    command.proton_script = None
    command.steam_runtime_root = None

    monkeypatch.setattr(ManagerUtils, "get_bottle_path", lambda _config: str(tmp_path))
    monkeypatch.setattr(ManagerUtils, "get_runner_path", lambda _runner: "sys-wine")

    sandbox = WineCommand._get_sandbox_manager(command)

    assert sandbox.share_input is True


def test_wine_command_shares_the_identity_bridge_socket(monkeypatch, tmp_path):
    command = object.__new__(WineCommand)
    command.config = BottleConfig(Name="Test", Path=str(tmp_path), Runner="sys-wine")
    socket_dir = tmp_path / "bottles-identity"
    socket_dir.mkdir()
    command.env = {"SODA_IDENTITY_BRIDGE_SOCKET": str(socket_dir / "id.sock")}
    command.cwd = str(tmp_path)
    command.runner_runtime = None
    command.proton_script = None
    command.steam_runtime_root = None

    monkeypatch.setattr(ManagerUtils, "get_bottle_path", lambda _config: str(tmp_path))
    monkeypatch.setattr(ManagerUtils, "get_runner_path", lambda _runner: "sys-wine")

    sandbox = WineCommand._get_sandbox_manager(command)

    assert str(socket_dir) in sandbox.share_paths_rw


def test_wine_command_passes_usb_permission(monkeypatch, tmp_path):
    command = object.__new__(WineCommand)
    command.config = BottleConfig(Name="Test", Path=str(tmp_path), Runner="sys-wine")
    command.config.Sandbox.share_usb = True
    command.env = {}
    command.cwd = str(tmp_path)
    command.runner_runtime = None
    command.proton_script = None
    command.steam_runtime_root = None

    monkeypatch.setattr(ManagerUtils, "get_bottle_path", lambda _config: str(tmp_path))
    monkeypatch.setattr(ManagerUtils, "get_runner_path", lambda _runner: "sys-wine")

    sandbox = WineCommand._get_sandbox_manager(command)

    assert sandbox.share_usb is True


def test_wine_command_coordinates_hidraw_sandbox_permissions(monkeypatch, tmp_path):
    command = object.__new__(WineCommand)
    command.config = BottleConfig(Name="Test", Path=str(tmp_path), Runner="sys-wine")
    command.config.Parameters.hidraw_devices = ["0x044F/0xB10A"]
    command.env = {}
    command.cwd = str(tmp_path)
    command.runner_runtime = None
    command.proton_script = None
    command.steam_runtime_root = None

    monkeypatch.setattr(ManagerUtils, "get_bottle_path", lambda _config: str(tmp_path))
    monkeypatch.setattr(ManagerUtils, "get_runner_path", lambda _runner: "sys-wine")

    sandbox = WineCommand._get_sandbox_manager(command)

    assert sandbox.share_input is True
    assert sandbox.share_usb is True
    assert sandbox.share_hidraw is True


def test_wine_command_rejects_invalid_hidraw_sandbox_permissions(monkeypatch, tmp_path):
    command = object.__new__(WineCommand)
    command.config = BottleConfig(Name="Test", Path=str(tmp_path), Runner="sys-wine")
    command.config.Parameters.hidraw_devices = ["1"]
    command.env = {}
    command.cwd = str(tmp_path)
    command.runner_runtime = None
    command.proton_script = None
    command.steam_runtime_root = None

    monkeypatch.setattr(ManagerUtils, "get_bottle_path", lambda _config: str(tmp_path))
    monkeypatch.setattr(ManagerUtils, "get_runner_path", lambda _runner: "sys-wine")

    sandbox = WineCommand._get_sandbox_manager(command)

    assert sandbox.share_input is False
    assert sandbox.share_usb is False
    assert sandbox.share_hidraw is False


def test_terminate_prefix_waits_without_stopping_other_bottles(monkeypatch):
    first = subprocess.Popen(["sleep", "30"], start_new_session=True)
    second = subprocess.Popen(["sleep", "30"], start_new_session=True)
    monkeypatch.setattr(
        SandboxManager, "_running", {"first": [first], "second": [second]}
    )
    try:
        assert SandboxManager.terminate_prefix("first", timeout=2) == 1
        assert first.poll() is not None
        assert second.poll() is None
        assert SandboxManager._running["first"] == []
        assert SandboxManager._running["second"] == [second]
    finally:
        for process in (first, second):
            if process.poll() is None:
                process.kill()
            process.wait()


@pytest.mark.parametrize(
    "failure",
    [PermissionError("not allowed"), subprocess.TimeoutExpired("launcher", 2)],
)
def test_terminate_prefix_reports_cleanup_failure(monkeypatch, mocker, failure):
    process = mocker.Mock(pid=12345)
    process.poll.return_value = None
    monkeypatch.setattr(SandboxManager, "_running", {"prefix": [process]})
    mocker.patch.object(sandbox_module.os, "getpgid", return_value=12345)
    kill = mocker.patch.object(sandbox_module.os, "killpg")
    if isinstance(failure, PermissionError):
        kill.side_effect = failure
    else:
        process.wait.side_effect = failure

    with pytest.raises(type(failure)):
        SandboxManager.terminate_prefix("prefix", timeout=2)

    assert SandboxManager._running["prefix"] == [process]


def test_bwrap_webcam_is_opt_in(monkeypatch):
    existing = {"/dev/video0"}
    monkeypatch.setattr(sandbox_module.os.path, "exists", lambda path: path in existing)
    monkeypatch.setattr(sandbox_module.os.path, "isdir", lambda _path: False)

    restricted = SandboxManager(share_webcam=False).get_cmd_list("true")
    shared = SandboxManager(share_webcam=True).get_cmd_list("true")

    assert not _has_call(restricted, "--dev-bind", "/dev/video0", "/dev/video0")
    assert _has_call(shared, "--dev-bind", "/dev/video0", "/dev/video0")


def test_webcam_permission_defaults_to_off():
    assert BottleConfig().Sandbox.share_webcam is False
    result = BottleConfig._fill_with({"Sandbox": {"share_webcam": True}})
    assert result.status is True
    assert result.data.Sandbox.share_webcam is True


def test_x11_socket_creates_parent_directory(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":7")
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(
        sandbox_module.os.path,
        "exists",
        lambda path: path in {"/tmp/.X11-unix/X7"},
    )
    monkeypatch.setattr(sandbox_module.os.path, "isdir", lambda _path: False)

    args = SandboxManager(
        share_display=True,
        share_sound=False,
        share_gpu=False,
    ).get_cmd_list("true")

    assert _has_call(
        args,
        "--dir",
        "/tmp/.X11-unix",
        "--bind",
        "/tmp/.X11-unix/X7",
        "/tmp/.X11-unix/X7",
    )


def test_dbus_uses_filtered_proxy_when_available(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    bus = runtime / "bus"
    bus.touch()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path={bus}")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(sandbox_module.os.path, "isdir", lambda _path: False)
    monkeypatch.setattr(
        sandbox_module.shutil,
        "which",
        lambda tool: "/usr/bin/xdg-dbus-proxy" if tool == "xdg-dbus-proxy" else None,
    )

    calls = []

    class FakeProcess:
        def __init__(self):
            self.pid = 4321
            self.returncode = None

        def poll(self):
            return None

        def terminate(self):
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.returncode = -9

    def fake_popen(argv, **kwargs):
        calls.append((argv, kwargs))
        socket_path = argv[2]
        with open(socket_path, "w", encoding="utf-8") as target:
            target.write("")
        return FakeProcess()

    monkeypatch.setattr(sandbox_module.subprocess, "Popen", fake_popen)

    sandbox = SandboxManager(
        share_display=True,
        share_sound=False,
        share_gpu=False,
    )
    args = sandbox.get_cmd_list("true")
    try:
        assert "--filter" in calls[0][0]
        assert "--talk=org.freedesktop.portal.*" in calls[0][0]
        assert calls[0][0][1] == f"unix:path={bus}"
        bus_env = args[args.index("DBUS_SESSION_BUS_ADDRESS") + 1]
        proxy_socket = bus_env.removeprefix("unix:path=")
        proxy_dir = os.path.dirname(proxy_socket)
        assert proxy_socket.startswith(str(runtime / ".bottles-dbus-"))
        assert _has_call(args, "--dir", proxy_dir, "--bind", proxy_dir, proxy_dir)
        assert not _has_call(args, "--bind", str(bus), str(bus))
    finally:
        sandbox.close_dbus_proxy()

    assert not list(runtime.glob(".bottles-dbus-*"))


def test_dbus_falls_back_to_host_bus_without_proxy(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    bus = runtime / "bus"
    bus.touch()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path={bus}")
    monkeypatch.setattr(sandbox_module.os.path, "isdir", lambda _path: False)
    monkeypatch.setattr(sandbox_module.shutil, "which", lambda _tool: None)

    args = SandboxManager(
        share_display=True,
        share_sound=False,
        share_gpu=False,
    ).get_cmd_list("true")

    assert _has_call(args, "--bind", str(bus), str(bus))
    assert _has_call(args, "--setenv", "DBUS_SESSION_BUS_ADDRESS", f"unix:path={bus}")
