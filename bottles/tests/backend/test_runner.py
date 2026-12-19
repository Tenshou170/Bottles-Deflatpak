from bottles.backend import runner as runner_module
from bottles.backend.models.config import BottleConfig
from bottles.backend.models.result import Result
from bottles.backend.runner import Runner


def test_runner_update_unlinks_only_new_user_profile(monkeypatch, tmp_path):
    prefix = tmp_path / "prefix"
    users = prefix / "drive_c" / "users"
    existing = users / "mirko"
    existing.mkdir(parents=True)
    existing_target = tmp_path / "existing-target"
    existing_target.mkdir()
    (existing / "Custom").symlink_to(existing_target)
    host_documents = tmp_path / "host-documents"
    host_documents.mkdir()
    keep_link = host_documents / "keep-link"
    keep_link.symlink_to(existing_target)

    wineboot_configs = []

    class WineBoot:
        def __init__(self, _config):
            wineboot_configs.append(_config)

        def kill(self, force_if_stalled=False):
            late_profile = users / "late-profile"
            late_profile.mkdir()
            (late_profile / "Custom").symlink_to(existing_target)

        def update(self):
            assert wineboot_configs[-1].Runner == "sys-wine"
            created = users / "steamuser"
            created.mkdir()
            (created / "Documents").symlink_to(host_documents)
            windows = created / "AppData" / "Roaming" / "Microsoft" / "Windows"
            windows.mkdir(parents=True)
            (windows / "Templates").symlink_to(existing_target)

    class Manager:
        @staticmethod
        def update_config(config, key, value, scope=""):
            if scope:
                setattr(config[scope], key, value)
            else:
                setattr(config, key, value)
            return Result(True, data={"config": config})

        @staticmethod
        def install_dll_component(*_args, **_kwargs):
            raise AssertionError("DLL components are disabled in this fixture")

    config = BottleConfig(
        Name="Test",
        Path=str(prefix),
        Custom_Path=True,
        Environment="Custom",
        Runner="soda-9.0",
    )
    config.Parameters.use_umu = True
    config.Parameters.use_proton_scripts = True
    config.Parameters.use_steam_runtime = True
    monkeypatch.setattr(runner_module, "WineBoot", WineBoot)
    monkeypatch.setattr(
        runner_module.ManagerUtils,
        "is_proton_bottle",
        lambda _config: True,
    )
    monkeypatch.setattr(
        runner_module.RuntimeManager, "get_runtimes", lambda _runtime: []
    )
    result = Runner.runner_update(config, Manager(), "sys-wine")

    created = users / "steamuser"
    assert result.ok is True
    assert config.Parameters.use_umu is False
    assert config.Parameters.use_proton_scripts is False
    assert config.Parameters.use_steam_runtime is False
    assert (existing / "Custom").is_symlink()
    assert (users / "late-profile" / "Custom").is_symlink()
    assert (created / "Documents").is_dir()
    assert not (created / "Documents").is_symlink()
    assert (created / "AppData/Roaming/Microsoft/Windows/Templates").is_dir()
    assert keep_link.is_symlink()


def test_runner_update_migrates_prefix_into_proton_pfx(monkeypatch, tmp_path):
    root = tmp_path / "prefix"
    proton_path = tmp_path / "GE-Proton"
    proton_path.mkdir()
    (proton_path / "toolmanifest.vdf").write_text(
        '"manifest"\n{\n    "compatmanager_layer_name" "proton"\n}\n',
        encoding="utf-8",
    )
    users = root / "drive_c" / "users"
    (users / "hostuser").mkdir(parents=True)

    class WineBoot:
        def __init__(self, _config):
            pass

        def kill(self, force_if_stalled=False):
            pass

        def update(self):
            assert (root / "pfx/drive_c/users/hostuser").is_dir()
            assert not (root / "drive_c").exists()

    class BottleManager:
        @staticmethod
        def update_config(config, key, value, scope=""):
            setattr(config[scope] if scope else config, key, value)
            return Result(True, data={"config": config})

        @staticmethod
        def install_dll_component(*_args, **_kwargs):
            raise AssertionError("DLL components are disabled in this fixture")

    config = BottleConfig(
        Name="Test",
        Path=str(root),
        Custom_Path=True,
        Environment="Custom",
        Runner="sys-wine",
    )
    monkeypatch.setattr(runner_module, "WineBoot", WineBoot)
    monkeypatch.setattr(
        runner_module.RuntimeManager, "get_runtimes", lambda _runtime: []
    )
    monkeypatch.setattr(
        runner_module.ManagerUtils,
        "get_runner_path",
        lambda runner: str(proton_path) if runner == "GE-Proton" else runner,
    )
    result = Runner.runner_update(config, BottleManager(), "GE-Proton")

    assert result.ok is True
    assert config.Runner == "GE-Proton"
    assert config.Parameters.use_umu is True
    assert config.Parameters.use_proton_scripts is True
    assert config.Parameters.use_steam_runtime is False
    assert (root / "pfx/drive_c/users/hostuser").is_dir()
    assert not (root / "drive_c").exists()
