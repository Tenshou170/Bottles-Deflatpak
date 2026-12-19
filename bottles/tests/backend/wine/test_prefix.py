import os
from pathlib import Path

import pytest

from bottles.backend.globals import Paths
from bottles.backend.models.config import BottleConfig
from bottles.backend.utils.manager import ManagerUtils
from bottles.backend.wine.prefix import (
    PrefixError,
    PrefixLayout,
    ensure_layout,
    has_wine_tree,
    wine_tree,
)


def _flat_prefix(root: Path) -> Path:
    (root / "drive_c/windows").mkdir(parents=True)
    (root / "system.reg").write_text("registry", encoding="utf-8")
    (root / "dosdevices").mkdir()
    os.symlink("../drive_c", root / "dosdevices/c:")
    os.symlink("/", root / "dosdevices/z:")
    return root


def test_wine_tree_finds_the_flat_tree(tmp_path: Path) -> None:
    root = _flat_prefix(tmp_path / "bottle")

    assert has_wine_tree(root)
    assert wine_tree(root) == root


def test_wine_tree_prefers_pfx_when_it_holds_the_tree(tmp_path: Path) -> None:
    root = tmp_path / "bottle"
    pfx = root / "pfx"
    (pfx / "drive_c").mkdir(parents=True)
    (pfx / "system.reg").write_text("registry", encoding="utf-8")

    assert wine_tree(root) == pfx


def test_wine_tree_is_none_for_an_empty_bottle(tmp_path: Path) -> None:
    root = tmp_path / "bottle"
    root.mkdir()

    assert wine_tree(root) is None


def test_layout_tree_follows_the_disk_not_the_runner(tmp_path: Path) -> None:
    root = _flat_prefix(tmp_path / "bottle")

    proton_layout = PrefixLayout.for_runner(root, "", proton=True)
    wine_layout = PrefixLayout.for_runner(root, "", proton=False)

    assert proton_layout.tree == root
    assert wine_layout.tree == root
    assert proton_layout.expected_tree == root / "pfx"
    assert wine_layout.expected_tree == root


def test_layout_detect_reports_what_exists(tmp_path: Path) -> None:
    flat = _flat_prefix(tmp_path / "flat")
    proton = tmp_path / "proton"
    (proton / "pfx/drive_c").mkdir(parents=True)

    assert PrefixLayout.detect(flat).is_proton is False
    assert PrefixLayout.detect(proton).is_proton is True


def test_prepare_proton_moves_the_flat_tree_without_links(tmp_path: Path) -> None:
    root = _flat_prefix(tmp_path / "bottle")

    tree = PrefixLayout.for_runner(root, "", proton=True).prepare()

    assert tree == root / "pfx"
    assert tree.is_dir() and not tree.is_symlink()
    assert not (root / "drive_c").exists()
    assert not (root / "system.reg").exists()
    assert (root / "pfx/drive_c/windows").is_dir()
    # The drive link follows the tree it was moved with, not the old place.
    assert (root / "pfx/dosdevices/c:").resolve() == (root / "pfx/drive_c").resolve()
    # No loop: the pfx folder is a real folder inside the bottle.
    assert os.path.realpath(root / "pfx") != os.path.realpath(root)
    assert tree not in Path(tree).resolve().parents[1:]


def test_prepare_proton_is_idempotent(tmp_path: Path) -> None:
    root = _flat_prefix(tmp_path / "bottle")
    layout = PrefixLayout.for_runner(root, "", proton=True)

    first = layout.prepare()
    second = layout.prepare()

    assert first == second == root / "pfx"
    assert (root / "pfx/drive_c/windows").is_dir()


def test_prepare_wine_flattens_the_pfx_tree(tmp_path: Path) -> None:
    root = tmp_path / "bottle"
    pfx = root / "pfx"
    (pfx / "drive_c").mkdir(parents=True)
    (pfx / "system.reg").write_text("registry", encoding="utf-8")

    tree = PrefixLayout.for_runner(root, "", proton=False).prepare()

    assert tree == root
    assert (root / "drive_c").is_dir()
    assert (root / "system.reg").read_text(encoding="utf-8") == "registry"
    assert not pfx.exists()


def test_prepare_proton_flattens_a_nested_pfx(tmp_path: Path) -> None:
    root = tmp_path / "bottle"
    nested = root / "pfx/pfx"
    (nested / "drive_c").mkdir(parents=True)
    (nested / "system.reg").write_text("registry", encoding="utf-8")

    tree = ensure_layout(root, proton=True)

    assert tree == root / "pfx"
    assert (root / "pfx/drive_c").is_dir()
    assert (root / "pfx/system.reg").read_text(encoding="utf-8") == "registry"
    assert not (root / "pfx/pfx").exists()


def test_prepare_proton_removes_a_pfx_link_to_its_own_bottle(tmp_path: Path) -> None:
    root = _flat_prefix(tmp_path / "bottle")
    (root / "pfx").symlink_to(".")

    tree = ensure_layout(root, proton=True)

    assert tree == root / "pfx"
    assert tree.is_dir() and not tree.is_symlink()
    assert (root / "pfx/drive_c").is_dir()
    assert not (root / "drive_c").exists()


def test_prepare_proton_refuses_a_link_outside_the_bottle(tmp_path: Path) -> None:
    root = tmp_path / "bottle"
    outside = tmp_path / "other-prefix"
    root.mkdir()
    outside.mkdir()
    (root / "pfx").symlink_to(outside)

    with pytest.raises(PrefixError, match="non-self Proton pfx link"):
        ensure_layout(root, proton=True)

    assert (root / "pfx").is_symlink()
    assert list(outside.iterdir()) == []


def test_prepare_wine_removes_a_pfx_link_to_its_own_bottle(tmp_path: Path) -> None:
    root = _flat_prefix(tmp_path / "bottle")
    (root / "pfx").symlink_to(".")

    tree = ensure_layout(root, proton=False)

    assert tree == root
    assert not (root / "pfx").exists()
    assert (root / "drive_c").is_dir()


def test_migrating_keeps_the_newest_side_when_both_trees_exist(tmp_path: Path) -> None:
    root = _flat_prefix(tmp_path / "bottle")
    stale = root / "drive_c/windows/version.txt"
    fresh = root / "pfx/drive_c/windows/version.txt"
    fresh.parent.mkdir(parents=True)
    stale.write_text("stale", encoding="utf-8")
    fresh.write_text("proton", encoding="utf-8")
    (root / "pfx/system.reg").write_text("registry", encoding="utf-8")

    ensure_layout(root, proton=True)

    assert (root / "pfx/drive_c/windows/version.txt").read_text(
        encoding="utf-8"
    ) == "proton"
    assert not (root / "drive_c").exists()


def test_manager_utils_resolves_steam_runner_and_prefix_root(
    tmp_path: Path, monkeypatch
) -> None:
    runner = tmp_path / "Custom Proton"
    runner.mkdir()
    (runner / "toolmanifest.vdf").write_text(
        '"manifest"\n{\n    "compatmanager_layer_name" "proton"\n}\n',
        encoding="utf-8",
    )
    steam_metadata = tmp_path / "bottles-steam"
    monkeypatch.setattr(Paths, "steam", str(steam_metadata))
    compat = tmp_path / "SteamLibrary/steamapps/compatdata/123"
    (compat / "pfx").mkdir(parents=True)
    config = BottleConfig(
        Name="Game",
        Environment="Steam",
        CompatData="123",
        Path=str(compat / "pfx"),
        Runner="custom-name",
        RunnerPath=str(runner),
    )

    layout = ManagerUtils.get_prefix_layout(config)

    assert ManagerUtils.get_config_runner_path(config) == str(runner)
    assert ManagerUtils.is_proton_bottle(config) is True
    assert layout.is_proton is True
    assert layout.root == compat
    assert layout.expected_tree == compat / "pfx"
    assert layout.tree == compat / "pfx"
    assert ManagerUtils.get_wine_prefix_path(config) == compat / "pfx"
    assert ManagerUtils.get_bottle_path(config) == str(steam_metadata / "123")


def test_manager_utils_resolves_wine_prefix_root(tmp_path: Path, monkeypatch) -> None:
    bottles = tmp_path / "bottles"
    root = bottles / "Bottle"
    (root / "drive_c").mkdir(parents=True)
    monkeypatch.setattr(Paths, "bottles", str(bottles))
    config = BottleConfig(Name="Bottle", Path="Bottle", Runner="sys-wine-11.0")

    layout = ManagerUtils.get_prefix_layout(config)

    assert ManagerUtils.is_proton_bottle(config) is False
    assert layout.is_proton is False
    assert layout.root == root
    assert layout.expected_tree == root
    assert ManagerUtils.get_wine_prefix_path(config) == root
