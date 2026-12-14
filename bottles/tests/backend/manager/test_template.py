import os
import shutil
from pathlib import Path
from threading import Event

import pytest

from bottles.backend.managers import manager as manager_module
from bottles.backend.managers import template as template_module
from bottles.backend.managers.manager import Manager
from bottles.backend.managers.template import (
    LAYOUT_PROTON,
    LAYOUT_WINE,
    TemplateManager,
)
from bottles.backend.models.config import BottleConfig
from bottles.backend.models.result import Result
from bottles.backend.utils import yaml
from bottles.backend.utils.steam import SteamUtils


def test_unpack_missing_template_returns_false(monkeypatch, tmp_path):
    templates = tmp_path / "templates"
    bottles = tmp_path / "bottles"
    templates.mkdir()
    (bottles / "Test" / "drive_c").mkdir(parents=True)
    monkeypatch.setattr(template_module.Paths, "templates", str(templates))
    monkeypatch.setattr(template_module.Paths, "bottles", str(bottles))
    config = BottleConfig(Name="Test", Path="Test", Custom_Path=False)

    result = TemplateManager.unpack_template({"uuid": "missing"}, config)

    assert result is False


def test_unpack_template_returns_true(monkeypatch, tmp_path):
    templates = tmp_path / "templates"
    bottles = tmp_path / "bottles"
    source = templates / "template-id" / "drive_c" / "windows"
    source.mkdir(parents=True)
    (source / "system.ini").write_text("template")
    (bottles / "Test" / "drive_c").mkdir(parents=True)
    monkeypatch.setattr(template_module.Paths, "templates", str(templates))
    monkeypatch.setattr(template_module.Paths, "bottles", str(bottles))
    config = BottleConfig(Name="Test", Path="Test", Custom_Path=False)

    result = TemplateManager.unpack_template({"uuid": "template-id"}, config)

    assert result is True
    assert (bottles / "Test" / "drive_c" / "windows" / "system.ini").read_text() == (
        "template"
    )


def test_unpack_partial_template_returns_false(monkeypatch, tmp_path):
    def fail_copy(*_args, **_kwargs):
        raise shutil.Error([])

    templates = tmp_path / "templates"
    bottles = tmp_path / "bottles"
    templates.mkdir()
    (bottles / "Test" / "drive_c").mkdir(parents=True)
    monkeypatch.setattr(template_module.Paths, "templates", str(templates))
    monkeypatch.setattr(template_module.Paths, "bottles", str(bottles))
    monkeypatch.setattr(
        template_module.shutil,
        "copytree",
        fail_copy,
    )
    config = BottleConfig(Name="Test", Path="Test", Custom_Path=False)

    result = TemplateManager.unpack_template({"uuid": "partial"}, config)

    assert result is False


def test_create_bottle_recovers_from_failed_template(monkeypatch, tmp_path):
    cancel_event = Event()
    captured = {}

    class WineBoot:
        def __init__(self, config):
            captured["config"] = config

        def init(self):
            cancel_event.set()
            return Result(True)

            return Result(True)

    manager = object.__new__(Manager)
    manager.runners_available = ["soda-11.0"]
    manager.dxvk_available = ["dxvk-2.7"]
    manager.vkd3d_available = ["vkd3d-3.0"]
    manager.nvapi_available = ["nvapi-1.0"]
    manager.latencyflex_available = ["latencyflex-1.0"]

    template = {
        "uuid": "missing",
        "config": {
            "Installed_Dependencies": ["template-dependency"],
            "Uninstallers": {"template": {}},
        },
    }

    def unpack_template(_template, _config):
        (tmp_path / "Fresh" / "partial-template-file").write_text("partial")
        return False

    monkeypatch.setattr(manager_module.Paths, "bottles", str(tmp_path))
    monkeypatch.setattr(manager_module.FileUtils, "chattr_f", lambda _path: None)
    monkeypatch.setattr(
        manager_module.TemplateManager,
        "get_env_template",
        lambda _environment: template,
    )
    monkeypatch.setattr(
        manager_module.TemplateManager,
        "unpack_template",
        unpack_template,
    )
    monkeypatch.setattr(manager_module, "Reg", lambda _config: object())
    monkeypatch.setattr(manager_module, "RegKeys", lambda _config: object())
    monkeypatch.setattr(manager_module, "WineBoot", WineBoot)
    monkeypatch.setattr(manager_module, "WineServer", lambda _config: object())

    result = Manager.create_bottle(
        manager,
        name="Fresh",
        environment="custom",
        runner="soda-11.0",
        dxvk="dxvk-2.7",
        vkd3d="vkd3d-3.0",
        nvapi="nvapi-1.0",
        latencyflex="latencyflex-1.0",
        cancel_event=cancel_event,
    )

    assert result.ok is False
    assert captured["config"].Installed_Dependencies == []
    assert captured["config"].Uninstallers == {}
    assert not (tmp_path / "Fresh" / "partial-template-file").exists()
    assert (tmp_path / "Fresh" / "drive_c").is_dir()


@pytest.mark.parametrize("prefix_dir", ["", "pfx"])
def test_validate_template_does_not_follow_symlinks(monkeypatch, tmp_path, prefix_dir):
    template_uuid = "test-template"
    template_path = tmp_path / template_uuid
    prefix_path = template_path / prefix_dir
    (prefix_path / "drive_c/ProgramData").mkdir(parents=True)
    windows_path = prefix_path / "drive_c/windows"
    windows_path.mkdir()

    large_file = windows_path / "system.dat"
    large_file.touch()

    mono_path = windows_path / "mono/mono-2.0/lib/mono/4.0"
    mono_path.mkdir(parents=True)
    (mono_path / "Mono.Posix.dll").symlink_to("missing-target.dll")

    with (template_path / "template.yml").open("w") as file:
        yaml.dump({"uuid": template_uuid}, file)

    monkeypatch.setattr(template_module.Paths, "templates", str(tmp_path))

    assert TemplateManager._TemplateManager__validate_template(template_uuid) is False

    with large_file.open("wb") as file:
        file.truncate(300_000_000)

    assert TemplateManager._TemplateManager__validate_template(template_uuid) is True


def test_new_template_does_not_modify_bottle_config(monkeypatch, tmp_path):
    bottle = tmp_path / "Bottle"
    (bottle / "drive_c/windows").mkdir(parents=True)
    templates = tmp_path / "templates"
    templates.mkdir()
    config = BottleConfig(Name="Bottle", Path=str(bottle))

    monkeypatch.setattr(template_module.Paths, "templates", str(templates))
    monkeypatch.setattr(TemplateManager, "get_templates", lambda: [])
    monkeypatch.setattr(
        TemplateManager,
        "_TemplateManager__validate_template",
        lambda _uuid: True,
    )
    monkeypatch.setattr(
        template_module.ManagerUtils,
        "get_bottle_path",
        lambda _config: str(bottle),
    )

    TemplateManager.new("Custom", config)

    assert config.Name == "Bottle"
    assert config.Path == str(bottle)
    assert hasattr(config, "Creation_Date")
    assert hasattr(config, "Update_Date")


def _flat_tree(root: Path, marker: str = "marker") -> Path:
    (root / "drive_c/windows").mkdir(parents=True)
    (root / "system.reg").write_text("registry", encoding="utf-8")
    (root / "drive_c/windows" / marker).write_text(marker, encoding="utf-8")
    return root


@pytest.fixture
def paths(monkeypatch, tmp_path):
    templates = tmp_path / "templates"
    bottles = tmp_path / "bottles"
    templates.mkdir()
    bottles.mkdir()
    monkeypatch.setattr(template_module.Paths, "templates", str(templates))
    monkeypatch.setattr(template_module.Paths, "bottles", str(bottles))
    monkeypatch.setattr(
        template_module.ManagerUtils,
        "get_runner_path",
        lambda runner: str(tmp_path / "runners" / runner),
    )
    return templates, bottles


def _force_proton(monkeypatch, proton: bool):
    monkeypatch.setattr(SteamUtils, "is_proton", staticmethod(lambda _path: proton))


def _make_template(templates: Path, uuid: str, *, pfx: bool) -> Path:
    root = templates / uuid
    if pfx:
        _flat_tree(root / "pfx")
    else:
        _flat_tree(root)
    (root / "template.yml").write_text(
        f"uuid: {uuid}\nenv: custom\nconfig: {{}}\n", encoding="utf-8"
    )
    return root


def _config(runner: str = "runner") -> BottleConfig:
    return BottleConfig(Name="Test", Path="Test", Runner=runner)


def test_flat_template_is_moved_into_pfx_for_proton(paths, monkeypatch, tmp_path):
    templates, _ = paths
    _force_proton(monkeypatch, True)
    template = {"uuid": "flat"}
    _make_template(templates, "flat", pfx=False)
    config = _config()
    bottle = Path(template_module.ManagerUtils.get_bottle_path(config))
    bottle.mkdir(parents=True)

    assert TemplateManager.unpack_template(template, config) is True

    assert (bottle / "pfx/drive_c/windows/marker").is_file()
    assert not (bottle / "drive_c").exists()
    assert not (bottle / "system.reg").exists()
    assert not (bottle / "pfx").is_symlink()
    assert not (bottle / "template.yml").exists()


def test_pfx_template_is_flattened_for_wine(paths, monkeypatch, tmp_path):
    templates, _ = paths
    _force_proton(monkeypatch, False)
    template = {"uuid": "proton"}
    _make_template(templates, "proton", pfx=True)
    config = _config()
    bottle = Path(template_module.ManagerUtils.get_bottle_path(config))
    bottle.mkdir(parents=True)

    assert TemplateManager.unpack_template(template, config) is True

    assert (bottle / "drive_c/windows/marker").is_file()
    assert (bottle / "system.reg").is_file()
    assert not (bottle / "pfx").exists()


def test_pfx_template_keeps_pfx_for_proton(paths, monkeypatch, tmp_path):
    templates, _ = paths
    _force_proton(monkeypatch, True)
    template = {"uuid": "proton"}
    _make_template(templates, "proton", pfx=True)
    config = _config()
    bottle = Path(template_module.ManagerUtils.get_bottle_path(config))
    bottle.mkdir(parents=True)

    assert TemplateManager.unpack_template(template, config) is True

    assert (bottle / "pfx/drive_c/windows/marker").is_file()


def test_template_self_link_does_not_survive_the_unpack(paths, monkeypatch, tmp_path):
    templates, _ = paths
    _force_proton(monkeypatch, True)
    template = {"uuid": "looped"}
    root = _make_template(templates, "looped", pfx=False)
    os.symlink(".", root / "pfx")
    config = _config()
    bottle = Path(template_module.ManagerUtils.get_bottle_path(config))
    bottle.mkdir(parents=True)

    assert TemplateManager.unpack_template(template, config) is True

    assert (bottle / "pfx").is_dir()
    assert not (bottle / "pfx").is_symlink()
    assert (bottle / "pfx/drive_c/windows/marker").is_file()
    assert not (bottle / "drive_c").exists()


def test_template_layout_is_read_from_disk(paths):
    templates, _ = paths
    _make_template(templates, "flat", pfx=False)
    _make_template(templates, "proton", pfx=True)
    (templates / "empty").mkdir()

    assert TemplateManager.template_tree("flat") == templates / "flat"
    assert TemplateManager.template_tree("proton") == templates / "proton/pfx"
    assert TemplateManager.template_layout("flat") == LAYOUT_WINE
    assert TemplateManager.template_layout("proton") == LAYOUT_PROTON
    assert TemplateManager.template_layout("empty") is None


def test_new_records_the_layout_and_drops_a_self_link(paths, monkeypatch, tmp_path):
    templates, _ = paths
    config = _config()
    bottle = Path(template_module.ManagerUtils.get_bottle_path(config))
    _flat_tree(bottle)
    os.symlink(".", bottle / "pfx")
    monkeypatch.setattr(
        TemplateManager, "_TemplateManager__validate_template", lambda _uuid: True
    )

    TemplateManager.new("custom", config)

    manifests = list(templates.glob("*/template.yml"))
    assert len(manifests) == 1
    root = manifests[0].parent
    assert not (root / "pfx").exists() or not (root / "pfx").is_symlink()
    template = TemplateManager.get_template_manifest(root.name)
    assert template["layout"] == LAYOUT_WINE
    assert template["runner"] == "runner"
