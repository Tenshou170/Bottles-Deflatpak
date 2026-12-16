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


@pytest.mark.parametrize(
    ("proton", "expected_conflict"),
    [(True, "destination"), (False, "source")],
)
def test_migration_merges_directories_with_the_configured_winner(
    tmp_path, proton, expected_conflict
):
    root = tmp_path / "bottle"
    source_tree = root / ("drive_c" if proton else "pfx/drive_c")
    destination_tree = root / ("pfx/drive_c" if proton else "drive_c")
    (source_tree / "common").mkdir(parents=True)
    (source_tree / "common/marker").write_text("source", encoding="utf-8")
    (source_tree / "source-only").write_text("source", encoding="utf-8")
    (destination_tree / "common").mkdir(parents=True)
    (destination_tree / "common/marker").write_text("destination", encoding="utf-8")
    (destination_tree / "destination-only").write_text("destination", encoding="utf-8")

    tree = ensure_layout(root, proton=proton)

    assert tree == (root / "pfx" if proton else root)
    assert (tree / "drive_c/common/marker").read_text(encoding="utf-8") == (
        expected_conflict
    )
    assert (tree / "drive_c/source-only").read_text(encoding="utf-8") == "source"
    assert (tree / "drive_c/destination-only").read_text(encoding="utf-8") == (
        "destination"
    )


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

    def flaky_move(source, destination, temporary=None):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("disk error")
        original_move(source, destination, temporary)

    monkeypatch.setattr(prefix_module, "_move", flaky_move)

    with pytest.raises(OSError):
        ensure_layout(bottle, proton=True)

    assert (bottle / "drive_c").is_dir()
    assert (bottle / "system.reg").is_file()
    assert not (bottle / "pfx/drive_c").exists()


def test_failed_cross_filesystem_copy_removes_partial_destination(
    monkeypatch, tmp_path
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "prefix-file").write_text("data", encoding="utf-8")
    destination = tmp_path / "destination"

    def fail_rename(_source, _destination):
        raise OSError("cross-device")

    def partial_copy(_source, target, **_kwargs):
        target.mkdir()
        (target / "partial-file").write_text("partial", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(prefix_module.os, "rename", fail_rename)
    monkeypatch.setattr(prefix_module.shutil, "copytree", partial_copy)

    with pytest.raises(OSError, match="disk full"):
        prefix_module._move(source, destination)

    assert (source / "prefix-file").read_text(encoding="utf-8") == "data"
    assert not destination.exists()


def test_failed_move_preserves_preexisting_destination(monkeypatch, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "prefix-file").write_text("data", encoding="utf-8")
    destination = tmp_path / "destination"
    destination.mkdir()
    (destination / "existing-file").write_text("preserve", encoding="utf-8")

    def fail_rename(_source, _destination):
        raise OSError("cross-device")

    def fail_copy(_source, _destination, **_kwargs):
        raise OSError("copy failed")

    monkeypatch.setattr(prefix_module.os, "rename", fail_rename)
    monkeypatch.setattr(prefix_module.shutil, "copytree", fail_copy)

    with pytest.raises(OSError, match="copy failed"):
        prefix_module._move(source, destination)

    assert (destination / "existing-file").read_text(encoding="utf-8") == "preserve"


def test_failed_rollback_is_reported(bottle, monkeypatch):
    original_move = prefix_module._move
    calls = {"count": 0}

    def flaky_move(source, destination, temporary=None):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("move failed")
        original_move(source, destination, temporary)

    monkeypatch.setattr(prefix_module, "_move", flaky_move)
    monkeypatch.setattr(
        prefix_module,
        "_restore_move",
        lambda *_args: (_ for _ in ()).throw(OSError("rollback denied")),
    )

    with pytest.raises(PrefixError, match="recovery is incomplete"):
        ensure_layout(bottle, proton=True)

    assert (bottle / "pfx/drive_c").is_dir()


def test_restart_recovery_rolls_back_moved_entries_and_backups(tmp_path):
    root = tmp_path / "bottle"
    source_tree = root / "drive_c"
    source_tree.mkdir(parents=True)
    (source_tree / "marker").write_text("source", encoding="utf-8")
    (root / "system.reg").write_text("source registry", encoding="utf-8")
    destination = root / "pfx"
    destination.mkdir()
    (destination / "system.reg").write_text("destination registry", encoding="utf-8")

    move = prefix_module._new_move(root, source_tree, destination / "drive_c")
    backup_path = root / ".system.reg.migration-test.bak"
    plan = {
        "version": 1,
        "phase": "moving",
        "source_root": ".",
        "source_entries": ["drive_c", "system.reg"],
        "moves": [move],
        "backups": [{"original": "system.reg", "backup": backup_path.name}],
    }
    prefix_module._write_journal(root, plan)

    os.rename(source_tree, destination / "drive_c")
    os.rename(root / "system.reg", backup_path)

    prefix_module._recover_migration(root)

    assert (source_tree / "marker").read_text(encoding="utf-8") == "source"
    assert (destination / "system.reg").read_text(encoding="utf-8") == (
        "destination registry"
    )
    assert (root / "system.reg").read_text(encoding="utf-8") == "source registry"
    assert not (destination / "drive_c").exists()
    assert not backup_path.exists()
    assert not (root / prefix_module._MIGRATION_JOURNAL).exists()


@pytest.mark.parametrize("copy_state", ["copying", "copied"])
def test_restart_recovery_discards_uncommitted_cross_filesystem_copy(
    tmp_path, copy_state
):
    root = tmp_path / "bottle"
    source_tree = root / "drive_c"
    source_tree.mkdir(parents=True)
    (source_tree / "marker").write_text("source", encoding="utf-8")
    destination_tree = root / "pfx/drive_c"
    destination_tree.parent.mkdir()
    move = prefix_module._new_move(root, source_tree, destination_tree)
    plan = {
        "version": 1,
        "phase": "moving",
        "source_root": ".",
        "source_entries": ["drive_c"],
        "moves": [move],
        "backups": [],
    }
    if copy_state == "copying":
        temporary = root / move["temporary"]
        temporary.mkdir()
        (temporary / "partial").write_text("partial", encoding="utf-8")
    else:
        destination_tree.mkdir()
        (destination_tree / "marker").write_text("source", encoding="utf-8")
    prefix_module._write_journal(root, plan)

    prefix_module._recover_migration(root)

    assert (source_tree / "marker").read_text(encoding="utf-8") == "source"
    assert not destination_tree.exists()
    assert not (root / move["temporary"]).exists()
    assert not (root / prefix_module._MIGRATION_JOURNAL).exists()


def test_restart_recovery_finishes_committed_cross_filesystem_copy(tmp_path):
    root = tmp_path / "bottle"
    source_tree = root / "drive_c"
    source_tree.mkdir(parents=True)
    (source_tree / "marker").write_text("data", encoding="utf-8")
    destination_tree = root / "pfx/drive_c"
    destination_tree.mkdir(parents=True)
    (destination_tree / "marker").write_text("data", encoding="utf-8")
    move = prefix_module._new_move(root, source_tree, destination_tree)
    plan = {
        "version": 1,
        "phase": "committed",
        "source_root": ".",
        "source_entries": ["drive_c"],
        "moves": [move],
        "copies": [move["source"]],
        "backups": [],
    }
    prefix_module._write_journal(root, plan)

    prefix_module._recover_migration(root)

    assert not source_tree.exists()
    assert (destination_tree / "marker").read_text(encoding="utf-8") == "data"
    assert not (root / prefix_module._MIGRATION_JOURNAL).exists()


def test_failed_move_keeps_the_bottle_usable(bottle, monkeypatch):
    config = BottleConfig(Name="Portable", Path="Portable", Runner="GE-Proton")
    original_move = prefix_module._move
    calls = {"count": 0}

    def flaky_move(source, destination, temporary=None):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("disk error")
        original_move(source, destination, temporary)

    monkeypatch.setattr(prefix_module, "_move", flaky_move)

    with pytest.raises(PrefixError):
        manager_utils.ManagerUtils.ensure_wine_prefix(config)

    assert (bottle / "drive_c").is_dir()
    assert not (bottle / "pfx/drive_c").exists()
    # The next load finds the same flat tree, so it can try again.
    assert PrefixLayout.for_runner(bottle, "", proton=True).tree == bottle


def test_check_bottles_keeps_a_bottle_when_the_move_fails(bottle, monkeypatch):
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
