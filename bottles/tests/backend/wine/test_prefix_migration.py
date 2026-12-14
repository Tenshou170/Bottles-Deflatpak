import logging as py_logging
import os
from pathlib import Path

import pytest

from bottles.backend.managers import manager as manager_module
from bottles.backend.models.config import BottleConfig
from bottles.backend.utils import manager as manager_utils
from bottles.backend.wine import prefix as prefix_module
from bottles.backend.wine.prefix import (
    PrefixError,
    PrefixLayout,
    ensure_layout,
    migration_needed,
)
from bottles.backend.utils.steam import SteamUtils


def _flat_prefix(root: Path) -> Path:
    (root / "drive_c/windows").mkdir(parents=True)
    (root / "system.reg").write_text("registry", encoding="utf-8")
    (root / "user.reg").write_text("user", encoding="utf-8")
    return root


class GSettingsStub:
    def get_boolean(self, _key):
        return False

    def get_strv(self, _key):
        return []


@pytest.fixture
def bottle(monkeypatch, tmp_path):
    bottles = tmp_path / "bottles"
    root = bottles / "Portable"
    _flat_prefix(root)
    BottleConfig(Name="Portable", Path="Portable", Runner="GE-Proton").dump(
        root / "bottle.yml"
    )
    monkeypatch.setattr(manager_module.Paths, "bottles", str(bottles))
    monkeypatch.setattr(manager_module.Paths, "applications", str(tmp_path / "apps"))
    monkeypatch.setattr(
        manager_module.ManagerUtils, "get_runner_path", lambda _runner: "/runners/p"
    )
    monkeypatch.setattr(SteamUtils, "is_proton", staticmethod(lambda _path: True))
    monkeypatch.setattr(manager_utils.Paths, "bottles", str(bottles))
    monkeypatch.setattr(
        manager_utils.ManagerUtils, "get_runner_path", lambda _runner: "/runners/p"
    )
    monkeypatch.setattr(prefix_module.ProcUtils, "get_by_env", lambda _env: [])
    return root


def test_migration_needed_follows_the_runner(tmp_path):
    flat = _flat_prefix(tmp_path / "flat")
    proton = tmp_path / "proton"
    (proton / "pfx/drive_c").mkdir(parents=True)

    assert migration_needed(flat, proton=True) is True
    assert migration_needed(flat, proton=False) is False
    assert migration_needed(proton, proton=True) is False
    assert migration_needed(proton, proton=False) is True


def test_migration_is_refused_while_the_prefix_is_in_use(bottle, monkeypatch):
    monkeypatch.setattr(prefix_module.ProcUtils, "get_by_env", lambda _env: [object()])
    config = BottleConfig(Name="Portable", Path="Portable", Runner="GE-Proton")

    with pytest.raises(PrefixError, match="while it is running"):
        manager_utils.ManagerUtils.ensure_wine_prefix(config)

    assert (bottle / "drive_c").is_dir()
    assert not (bottle / "pfx").exists()


def test_migration_reports_the_move(bottle, caplog):
    config = BottleConfig(Name="Portable", Path="Portable", Runner="GE-Proton")

    with caplog.at_level(py_logging.INFO):
        tree = manager_utils.ManagerUtils.ensure_wine_prefix(config)

    assert tree == bottle / "pfx"
    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "Moving the Wine tree of bottle 'Portable'" in messages
    assert "Moved the Wine tree of bottle 'Portable'" in messages


def test_failed_move_puts_the_files_back(bottle, monkeypatch):
    original_move = prefix_module._move
    calls = {"count": 0}

    def flaky_move(source, destination):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("disk error")
        original_move(source, destination)

    monkeypatch.setattr(prefix_module, "_move", flaky_move)

    with pytest.raises(OSError):
        ensure_layout(bottle, proton=True)

    assert (bottle / "drive_c").is_dir()
    assert (bottle / "system.reg").is_file()
    assert not (bottle / "pfx/drive_c").exists()


def test_failed_move_keeps_the_bottle_usable(bottle, monkeypatch):
    config = BottleConfig(Name="Portable", Path="Portable", Runner="GE-Proton")
    original_move = prefix_module._move
    calls = {"count": 0}

    def flaky_move(source, destination):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("disk error")
        original_move(source, destination)

    monkeypatch.setattr(prefix_module, "_move", flaky_move)

    with pytest.raises(PrefixError):
        manager_utils.ManagerUtils.ensure_wine_prefix(config)

    assert (bottle / "drive_c").is_dir()
    assert not (bottle / "pfx/drive_c").exists()
    # The next load finds the same flat tree, so it can try again.
    assert PrefixLayout.for_runner(bottle, "", proton=True).tree == bottle


def test_check_bottles_keeps_a_bottle_when_the_move_fails(bottle, monkeypatch):
    config = BottleConfig(Name="Portable", Path="Portable", Runner="GE-Proton")
    assert (bottle / "bottle.yml").is_file()

    manager = object.__new__(manager_module.Manager)
    manager.runners_available = ["GE-Proton"]
    manager.settings = GSettingsStub()
    manager.is_cli = True
    monkeypatch.setattr(
        manager_module.ManagerUtils,
        "ensure_wine_prefix",
        lambda _config: (_ for _ in ()).throw(PrefixError("disk error")),
    )

    manager.check_bottles(silent=True)

    assert "Portable" in manager.local_bottles
    assert (bottle / "drive_c").is_dir()
    assert (bottle / "system.reg").is_file()
    assert not (bottle / "pfx").exists()


def test_check_bottles_moves_the_tree_once(bottle, monkeypatch):
    manager = object.__new__(manager_module.Manager)
    manager.runners_available = ["GE-Proton"]
    manager.settings = GSettingsStub()
    manager.is_cli = True

    manager.check_bottles(silent=True)

    assert (bottle / "pfx/drive_c").is_dir()
    assert (bottle / "pfx/system.reg").read_text(encoding="utf-8") == "registry"
    assert not (bottle / "drive_c").exists()
    assert os.path.realpath(bottle / "pfx") != os.path.realpath(bottle)
