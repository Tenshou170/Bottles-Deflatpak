import os
import re
import shlex
from functools import lru_cache

from bottles.backend.logger import Logger
from bottles.backend.utils.manager import ManagerUtils
from bottles.backend.wine.wineprogram import WineProgram

logging = Logger()

# A drive letter ("C:") at the start of the path, optionally preceded by the
# quote added by shlex.quote(). A colon anywhere else is not enough: Unix paths
# going through a drive symlink (e.g. ".../dosdevices/a:/Game.exe") contain one.
_DRIVE_PREFIX = re.compile(r"""^['"]?[A-Za-z]:""")
_UNC_PREFIX = re.compile(r"""^['"]?\\\\""")


class WinePath(WineProgram):
    program = "Wine path converter"
    command = "winepath"

    @staticmethod
    @lru_cache
    def is_windows(path: str):
        return (
            "\\" in path
            or _DRIVE_PREFIX.match(path) is not None
            or _UNC_PREFIX.match(path) is not None
        )

    @staticmethod
    @lru_cache
    def is_unix(path: str):
        return not WinePath.is_windows(path)

    @staticmethod
    @lru_cache
    def __clean_path(path):
        return path.replace("\n", " ").replace("\r", " ").replace("\t", " ").strip()

    @lru_cache
    def to_unix(
        self,
        path: str,
        native: bool = False,
        sandbox_override: str | None = None,
    ):
        if native:
            bottle_path = os.path.realpath(
                ManagerUtils.get_wine_prefix_path(self.config)
            )
            path = path.replace("\\", "/")
            path = path.replace(
                path[0:2], f"{bottle_path}/dosdevices/{path[0:2].lower()}"
            )
            return self.__clean_path(path)
        args = f"--unix {shlex.quote(path)}"
        res = self.launch(
            args=args,
            communicate=True,
            action_name="--unix",
            sandbox_override=sandbox_override,
        )
        return self.__clean_path(res.data or "")

    @lru_cache
    def to_windows(
        self,
        path: str,
        native: bool = False,
        sandbox_override: str | None = None,
    ):
        path = self.__clean_path(path)

        if native:
            if self.is_windows(path):
                return self.__clean_path(path)
            prefix_path = str(ManagerUtils.get_wine_prefix_path(self.config))
            bottle_path = os.path.realpath(prefix_path)
            real_path = os.path.realpath(path)

            # Prefer an explicit dosdevices mapping. It handles Proton and
            # Wine layouts, drive_c and extra drives, and external Z: paths.
            mapping = self.__native_drive_mapping(bottle_path, real_path)
            if mapping is not None:
                drive, remainder = mapping
                remainder = remainder.replace("/", "\\")
                if remainder and not remainder.startswith("\\"):
                    remainder = "\\" + remainder
                return self.__clean_path(f"{drive}:{remainder}")

            # Fall back to the standard drive_<letter> folders.
            lowered = real_path.lower()
            match = re.search(
                rf"^{re.escape(bottle_path.lower())}/drive_([a-z])/?",
                lowered,
            )
            if match:
                drive = match.group(1)
                remainder = real_path[match.end() :].replace("/", "\\")
                if remainder:
                    remainder = "\\" + remainder
                return self.__clean_path(f"{drive.upper()}:{remainder}")

            path = real_path.replace("/", "\\")
            return self.__clean_path(path)

        args = f"--windows {shlex.quote(path)}"
        res = self.launch(
            args=args,
            communicate=True,
            action_name="--windows",
            sandbox_override=sandbox_override,
        )
        return self.__clean_path(res.data or "")

    @staticmethod
    def __native_drive_mapping(
        prefix_path: str, real_path: str
    ) -> tuple[str, str] | None:
        drives_dir = os.path.join(prefix_path, "dosdevices")
        try:
            entries = os.listdir(drives_dir)
        except OSError:
            return None
        best = None
        for entry in entries:
            if len(entry) != 2 or entry[1] != ":" or not entry[0].isalpha():
                continue
            target = os.path.realpath(os.path.join(drives_dir, entry))
            if real_path == target:
                remainder = ""
            elif real_path.startswith(target.rstrip("/") + "/"):
                remainder = real_path[len(target.rstrip("/")) :]
            else:
                continue
            candidate = (len(target), entry[0].upper(), remainder)
            if best is None or candidate[0] > best[0]:
                best = candidate
        if best is None:
            return None
        return best[1], best[2]

    @lru_cache
    def to_long(self, path: str):
        args = f"--long {shlex.quote(path)}"
        res = self.launch(args=args, communicate=True, action_name="--long")
        return self.__clean_path(res.data or "")

    @lru_cache
    def to_short(self, path: str):
        args = f"--short {shlex.quote(path)}"
        res = self.launch(args=args, communicate=True, action_name="--short")
        return self.__clean_path(res.data or "")
