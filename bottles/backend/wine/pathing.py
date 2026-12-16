"""Resolve how a program path must be passed to Wine.

A program entry can hold a Linux (Unix) path or a Windows path. The user can
choose a path mode in the launch options:

* automatic: keep the path style the user gave;
* force Unix: convert a Windows path to a Unix path before launch;
* force Windows: convert a Unix path to a Windows path before launch.

All callers and the user interface go through this module so the selected
direction is enforced in one place.
"""

import os
import re
from dataclasses import dataclass

from bottles.backend.utils.manager import ManagerUtils
from bottles.backend.wine.winepath import WinePath

_DRIVE_START = re.compile(r"""^['"]?[A-Za-z]:""")
_UNC_START = re.compile(r"""^['"]?\\\\""")

_PATH_MODE_NAMES = {
    "auto": 0,
    "automatic": 0,
    "unix": 1,
    "linux": 1,
    "windows": 2,
    "win": 2,
}


class PathMode:
    AUTO = 0
    UNIX = 1
    WINDOWS = 2
    LINUX = UNIX

    @classmethod
    def normalize(cls, value) -> int:
        if value in (None, ""):
            return cls.AUTO
        if isinstance(value, bool):
            raise TypeError(f"Invalid path mode: {value!r}")
        if isinstance(value, int):
            if value in (cls.AUTO, cls.UNIX, cls.WINDOWS):
                return value
            raise ValueError(f"Invalid path mode: {value!r}")
        if isinstance(value, str):
            key = value.strip().lower()
            if key in _PATH_MODE_NAMES:
                return _PATH_MODE_NAMES[key]
        raise TypeError(f"Invalid path mode: {value!r}")

    @classmethod
    def name(cls, value) -> str:
        mode = cls.normalize(value)
        if mode == cls.UNIX:
            return "unix"
        if mode == cls.WINDOWS:
            return "windows"
        return "auto"


class PathResolutionError(ValueError):
    """A path cannot be converted to the requested style."""


@dataclass(frozen=True)
class ResolvedPath:
    path: str
    is_windows: bool
    mode: int
    converted: bool = False


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


class ProgramPathResolver:
    @staticmethod
    def source_path(program: dict) -> str:
        """Return the path the user wants to run, before any conversion."""
        if not isinstance(program, dict):
            return ""
        for key in ("path_override", "path", "windows_path"):
            value = program.get(key)
            if isinstance(value, str) and value.strip():
                return _strip_quotes(value)
        return ""

    @staticmethod
    def _has_drive_mapping(config, path: str) -> bool:
        match = _DRIVE_START.match(path)
        if not match:
            return True
        drive = path.lstrip("'\"")[0].lower()
        prefix = str(ManagerUtils.get_wine_prefix_path(config))
        return os.path.lexists(os.path.join(prefix, "dosdevices", f"{drive}:"))

    @staticmethod
    def _is_windows_absolute(path: str) -> bool:
        return bool(
            _DRIVE_START.match(path) or _UNC_START.match(path)
        )

    @classmethod
    def _to_unix(cls, config, path: str, sandbox_override=None) -> str:
        winepath = WinePath(config)
        converted = winepath.to_unix(
            path, native=True, sandbox_override=sandbox_override
        )
        if (
            converted
            and not WinePath.is_windows(converted)
            and cls._has_drive_mapping(config, path)
        ):
            return converted
        converted = winepath.to_unix(path, sandbox_override=sandbox_override)
        if converted and not WinePath.is_windows(converted):
            return converted
        raise PathResolutionError(
            f"Could not convert Windows path to Unix path: {path}"
        )

    @classmethod
    def _to_windows(cls, config, path: str, sandbox_override=None) -> str:
        winepath = WinePath(config)
        converted = winepath.to_windows(
            path, native=True, sandbox_override=sandbox_override
        )
        if converted and cls._is_windows_absolute(converted):
            return converted
        converted = winepath.to_windows(path, sandbox_override=sandbox_override)
        if converted and cls._is_windows_absolute(converted):
            return converted
        raise PathResolutionError(
            f"Could not convert Unix path to Windows path: {path}"
        )

    @classmethod
    def resolve_path(
        cls,
        config,
        path: str,
        path_mode=PathMode.AUTO,
        sandbox_override: str | None = None,
    ) -> ResolvedPath:
        mode = PathMode.normalize(path_mode)
        path = _strip_quotes(path or "")
        if not path:
            return ResolvedPath("", False, mode, False)

        is_windows = WinePath.is_windows(path)
        if mode == PathMode.UNIX and is_windows:
            converted = cls._to_unix(config, path, sandbox_override)
            return ResolvedPath(converted, False, mode, True)
        if mode == PathMode.WINDOWS and not is_windows:
            converted = cls._to_windows(config, path, sandbox_override)
            return ResolvedPath(converted, True, mode, True)
        return ResolvedPath(path, is_windows, mode, False)

    @classmethod
    def resolve(
        cls,
        config,
        program: dict,
        sandbox_override: str | None = None,
    ) -> ResolvedPath:
        path = cls.source_path(program)
        mode = PathMode.normalize((program or {}).get("path_mode", PathMode.AUTO))
        return cls.resolve_path(
            config,
            path,
            path_mode=mode,
            sandbox_override=sandbox_override,
        )

    @staticmethod
    def folder_to_host(
        config,
        folder: str,
        sandbox_override: str | None = None,
    ) -> str:
        folder = _strip_quotes(folder or "")
        if not folder:
            return folder
        if not WinePath.is_windows(folder):
            return folder
        return ProgramPathResolver._to_unix(config, folder, sandbox_override)
