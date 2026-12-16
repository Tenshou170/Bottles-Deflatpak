import os

import pytest

from bottles.backend.models.config import BottleConfig
from bottles.backend.models.result import Result
from bottles.backend.wine.executor import WineExecutor
from bottles.backend.wine.pathing import (
    PathMode,
    PathResolutionError,
    ProgramPathResolver,
)
from bottles.backend.wine.winepath import WinePath


def _make_bottle(tmp_path, with_drives=("c", "z")):
    bottle = tmp_path / "bottle"
    drives = bottle / "drive_c"
    drives.mkdir(parents=True)
    dosdevices = bottle / "dosdevices"
    dosdevices.mkdir()
    if "c" in with_drives:
        os.symlink(drives, dosdevices / "c:")
    if "z" in with_drives:
        os.symlink("/", dosdevices / "z:")
    config = BottleConfig(
        Name="Test",
        Path=str(bottle),
        Custom_Path=str(bottle),
        Runner="sys-wine",
    )
    return bottle, config


@pytest.mark.parametrize(
    ("path", "expected_windows"),
    [
        ("/games/Game.exe", False),
        (r"C:\Games\Game.exe", True),
        ("C:/Games/Game.exe", True),
        (r"'C:\Games\Game.exe'", True),
    ],
)
def test_automatic_mode_preserves_the_given_path_style(path, expected_windows):
    result = ProgramPathResolver.resolve_path(
        BottleConfig(), path, PathMode.AUTO
    )

    assert WinePath.is_windows(result.path) is expected_windows
    assert result.path == path.strip("'")
    assert result.converted is False


def test_force_unix_converts_a_windows_path(tmp_path):
    bottle, config = _make_bottle(tmp_path)

    result = ProgramPathResolver.resolve_path(
        config, r"C:\Program Files\Game.exe", PathMode.UNIX
    )

    assert result.path == str(
        bottle / "dosdevices/c:/Program Files/Game.exe"
    )
    assert result.is_windows is False
    assert result.converted is True


def test_force_windows_converts_a_unix_path_in_the_bottle(tmp_path):
    bottle, config = _make_bottle(tmp_path)
    executable = bottle / "drive_c/Program Files/Game.exe"

    result = ProgramPathResolver.resolve_path(
        config, str(executable), PathMode.WINDOWS
    )

    assert result.path == r"C:\Program Files\Game.exe"
    assert result.is_windows is True
    assert result.converted is True


def test_force_windows_uses_an_external_drive_mapping(tmp_path):
    _bottle, config = _make_bottle(tmp_path)
    external = tmp_path / "external" / "Game.exe"

    result = ProgramPathResolver.resolve_path(
        config, str(external), PathMode.WINDOWS
    )

    expected = r"Z:" + str(external).replace("/", "\\")
    assert result.path == expected
    assert result.is_windows is True
    assert result.converted is True


def test_force_unix_without_a_drive_mapping_fails(tmp_path):
    _bottle, config = _make_bottle(tmp_path, with_drives=())

    with pytest.raises(PathResolutionError):
        ProgramPathResolver.resolve_path(
            config, r"C:\Games\Game.exe", PathMode.UNIX
        )


def test_path_override_wins_over_the_stored_path(tmp_path):
    bottle, config = _make_bottle(tmp_path)
    program = {
        "path": "/old/Game.exe",
        "path_override": str(bottle / "drive_c/New/Game.exe"),
        "path_mode": PathMode.WINDOWS,
    }

    result = ProgramPathResolver.resolve(config, program)

    assert result.path == r"C:\New\Game.exe"
    assert result.is_windows is True


def test_path_mode_accepts_names_and_rejects_invalid_values():
    assert PathMode.normalize("auto") == PathMode.AUTO
    assert PathMode.normalize("Linux") == PathMode.UNIX
    assert PathMode.normalize("windows") == PathMode.WINDOWS
    with pytest.raises(ValueError):
        PathMode.normalize(9)


def test_run_program_delivers_the_resolved_path_and_mode(tmp_path, monkeypatch):
    bottle, config = _make_bottle(tmp_path)
    captured = {}

    def fake_init(self, **kwargs):
        captured.update(kwargs)
        self.use_winebridge = False

    def fake_run(self):
        return Result(True)

    monkeypatch.setattr(WineExecutor, "__init__", fake_init, raising=False)
    monkeypatch.setattr(WineExecutor, "run", fake_run, raising=False)

    program = {
        "name": "Game",
        "path": str(bottle / "drive_c/Games/Game.exe"),
        "path_mode": PathMode.WINDOWS,
    }
    result = WineExecutor.run_program(config, program)

    assert result.status is True
    assert captured["exec_path"] == r"C:\Games\Game.exe"


def test_working_directory_converts_a_windows_folder(tmp_path):
    bottle, config = _make_bottle(tmp_path)

    cwd = ProgramPathResolver.folder_to_host(config, r"C:\Games\Game")

    assert cwd == str(bottle / "dosdevices/c:/Games/Game")
