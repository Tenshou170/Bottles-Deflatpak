import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from gi.repository import Gio

from bottles.backend.models.config import BottleConfig

resource_path = Path(os.environ.get("BOTTLES_TEST_RESOURCE", "build/bottles.gresource"))
if not resource_path.exists():
    pytest.skip(
        "Task manager tests require gresource to be built",
        allow_module_level=True,
    )
Gio.resources_register(Gio.Resource.load(str(resource_path)))


def _make_view(config):
    appended = []
    view = SimpleNamespace(
        config=config,
        liststore_processes=SimpleNamespace(
            clear=Mock(),
            append=lambda row: appended.append(row),
        ),
    )
    return view, appended


def test_task_manager_skips_winebridge_when_bottle_setting_is_off(monkeypatch):
    from bottles.frontend.views import bottle_taskmanager

    config = BottleConfig(Name="Test", Runner="soda-11.0-3")
    config.Parameters.winebridge = False
    calls = []

    class FakeWineBridge:
        def __init__(self, _config):
            pass

        def is_enabled(self):
            return False

        def is_available(self):
            raise AssertionError("WineBridge must not be probed when disabled")

    class FakeWineDbg:
        def __init__(self, _config):
            calls.append("winedbg")

        def get_processes(self):
            return [{"pid": "42", "name": "game.exe", "threads": "3"}]

    monkeypatch.setattr(bottle_taskmanager, "WineBridge", FakeWineBridge)
    monkeypatch.setattr(bottle_taskmanager, "WineDbg", FakeWineDbg)
    monkeypatch.setattr(
        bottle_taskmanager,
        "RunAsync",
        lambda task_func, callback: callback(task_func(), error=False),
    )

    view, appended = _make_view(config)
    bottle_taskmanager.TaskManagerView.update(view)

    assert calls == ["winedbg"]
    assert appended == [["42", "game.exe", "3"]]


def test_task_manager_uses_winebridge_when_enabled(monkeypatch):
    from bottles.frontend.views import bottle_taskmanager

    config = BottleConfig(Name="Test", Runner="soda-11.0-3")
    config.Parameters.winebridge = True
    calls = []

    class FakeWineBridge:
        def __init__(self, _config):
            pass

        def is_enabled(self):
            return True

        def is_available(self):
            return True

        def get_procs(self):
            calls.append("winebridge")
            return [{"pid": "7", "name": "game.exe", "threads": "1"}]

    class FakeWineDbg:
        def __init__(self, _config):
            raise AssertionError("WineDbg must not be used when WineBridge is on")

    monkeypatch.setattr(bottle_taskmanager, "WineBridge", FakeWineBridge)
    monkeypatch.setattr(bottle_taskmanager, "WineDbg", FakeWineDbg)
    monkeypatch.setattr(
        bottle_taskmanager,
        "RunAsync",
        lambda task_func, callback: callback(task_func(), error=False),
    )

    view, appended = _make_view(config)
    bottle_taskmanager.TaskManagerView.update(view)

    assert calls == ["winebridge"]
    assert appended == [["7", "game.exe", "1"]]
