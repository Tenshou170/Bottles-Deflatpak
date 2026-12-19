import shlex

from bottles.backend.models.config import BottleConfig
from bottles.backend.wine.wineboot import WineBoot
from bottles.backend.wine.winecommand import WineCommand


def test_wineboot_disables_unmanaged_mono(monkeypatch):
    launches = []

    class FakeWineCommand:
        def __init__(self, _config, **kwargs):
            launches.append(kwargs)

        def run(self):
            return None

    monkeypatch.setattr(
        "bottles.backend.wine.wineprogram.WineCommand",
        FakeWineCommand,
    )
    monkeypatch.setattr(
        "bottles.backend.wine.wineboot.WineServer.is_alive", lambda _self: True
    )
    monkeypatch.setattr(
        "bottles.backend.wine.wineboot.WineServer.force_kill", lambda _self: None
    )
    monkeypatch.setattr(
        "bottles.backend.wine.prefix.SteamUtils.is_proton", lambda _path: False
    )
    wineboot = WineBoot(BottleConfig())

    wineboot.init()
    wineboot.update()
    wineboot.restart()
    wineboot.shutdown()
    wineboot.send_status(11)
    wineboot.send_status(12)
    wineboot.force()
    wineboot.kill()

    assert [launch["command"] for launch in launches] == [
        "wineboot -i /nogui",
        "wineboot -u /nogui",
        "wineboot -r /nogui",
        "wineboot -s /nogui",
        "wineboot -e -f -k -r /nogui",
        "wineboot -e -f -k -s /nogui",
        "wineboot force /nogui",
        "wineboot -k /nogui",
    ]
    assert [launch.get("forced_dll_overrides") for launch in launches] == [
        "mscoree=d",
        "mscoree=d",
        None,
        None,
        None,
        None,
        None,
        None,
    ]
    assert all(
        launch["environment"]["WINEDLLOVERRIDES"] == "winemenubuilder=d"
        for launch in launches
    )


def test_proton_prefix_init_uses_proton_launch_not_wineboot(monkeypatch):
    launches = []
    expected_result = object()

    class FakeWineCommand:
        def __init__(self, _config, **kwargs):
            launches.append(kwargs)

        def run(self):
            return expected_result

    monkeypatch.setattr(
        "bottles.backend.wine.wineboot.ManagerUtils.get_runner_path",
        lambda _runner: "/runners/proton",
    )
    monkeypatch.setattr(
        "bottles.backend.wine.prefix.SteamUtils.is_proton", lambda _path: True
    )
    monkeypatch.setattr("bottles.backend.wine.wineboot.WineCommand", FakeWineCommand)

    result = WineBoot(BottleConfig(Runner="GE-Proton")).init()

    assert result is expected_result
    assert launches == [
        {
            "command": "cmd.exe /c exit 0",
            "minimal": True,
            "communicate": True,
            "force_proton_script": True,
        }
    ]


def test_proton_script_can_be_forced_for_prefix_initialization(monkeypatch, tmp_path):
    proton_root = tmp_path / "renamed-runner"
    proton_root.mkdir()
    (proton_root / "toolmanifest.vdf").write_text(
        '"manifest"\n{\n    "compatmanager_layer_name" "proton"\n}\n',
        encoding="utf-8",
    )
    (proton_root / "proton").write_text("#!/bin/sh\n", encoding="utf-8")
    (proton_root / "files/bin").mkdir(parents=True)
    (proton_root / "files/bin/wine").touch()
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.ManagerUtils.get_runner_path",
        lambda _runner: str(proton_root),
    )
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.SteamUtils.get_dist_directory",
        lambda _runner: str(proton_root / "files"),
    )

    config = BottleConfig(Runner="renamed-runner", Arch="win64")

    assert WineCommand._resolve_runner(config)[2] is None
    assert WineCommand._resolve_runner(config, force_proton_script=True)[2] == str(
        proton_root / "proton"
    )


def test_proton_helpers_skip_umu_when_launching_tools(monkeypatch, tmp_path):
    proton_root = tmp_path / "DW-Proton"
    (proton_root / "files/bin").mkdir(parents=True)
    (proton_root / "proton").write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.ManagerUtils.get_runner_path",
        lambda _runner: str(proton_root),
    )
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.SteamUtils.is_proton",
        lambda _path: True,
    )
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.SteamUtils.get_associated_runtime",
        lambda _path: "steamrt4",
    )
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.UMUUtils.is_umu_available",
        lambda: True,
    )
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.UMUUtils.get_umu_run_path",
        lambda: "/usr/bin/umu-run",
    )
    config = BottleConfig(Runner="DW-Proton", Arch="win64")
    config.Parameters.use_umu = True
    expected_wine = shlex.quote(str(proton_root / "files/bin/wine"))

    runner, _, script, umu = WineCommand._resolve_runner(config, use_umu=False)
    assert runner == expected_wine
    assert script is None
    assert umu is None

    runner, _, script, umu = WineCommand._resolve_runner(
        config, force_proton_script=True
    )
    assert runner == expected_wine
    assert script == str(proton_root / "proton")
    assert umu is None

    runner, _, script, umu = WineCommand._resolve_runner(config)
    assert runner == "/usr/bin/umu-run"
    assert script is None
    assert umu == str(proton_root)


def test_force_status_uses_native_process_kill(monkeypatch, tmp_path):
    config = BottleConfig(Name="Test", Runner="proton-test")
    boot = WineBoot(config)
    calls = []

    monkeypatch.setattr(
        "bottles.backend.wine.wineboot.WineServer.force_kill",
        lambda self: calls.append("force"),
    )
    monkeypatch.setattr(
        boot,
        "launch",
        lambda **kwargs: calls.append(kwargs["args"]),
    )

    boot.send_status(-1)

    assert calls == ["force", "force /nogui"]


def test_forced_dll_overrides_take_precedence(monkeypatch, tmp_path):
    config = BottleConfig(
        Path=str(tmp_path),
        Runner="sys-wine",
        DLL_Overrides={"mscoree": "n,b"},
    )
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.ManagerUtils.get_bottle_path",
        lambda _config: str(tmp_path),
    )
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.ManagerUtils.get_runner_path",
        lambda _runner: "sys-wine",
    )
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.SteamUtils.is_proton", lambda *_: False
    )
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.DisplayUtils.check_nvidia_device",
        lambda: None,
    )
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.GPUUtils.get_gpu",
        lambda _self: {"prime": {"discrete": None, "integrated": None}, "vendors": {}},
    )
    monkeypatch.setattr(
        "bottles.backend.wine.winecommand.RuntimeManager.get_runtime_env",
        lambda *_: [],
    )

    winecmd = WineCommand.__new__(WineCommand)
    winecmd.config = config
    winecmd.minimal = True
    winecmd.arguments = ""
    winecmd.runner = "/usr/bin/wine"
    winecmd.runner_runtime = ""
    winecmd.proton_script = None
    winecmd.umu_proton_path = None
    winecmd.gamescope_activated = False
    winecmd.terminal = False
    winecmd.forced_dll_overrides = "mscoree=d"

    env = winecmd.get_env()

    assert env["WINEDLLOVERRIDES"].split(";")[-1] == "mscoree=d"
    assert config.DLL_Overrides == {"mscoree": "n,b"}
