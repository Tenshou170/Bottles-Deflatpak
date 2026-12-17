# manager.py
#
# Copyright 2025 mirkobrombin <brombin94@gmail.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, in version 3 of the License.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
import os
import re
from gettext import gettext as _
from pathlib import Path
from typing import Optional

from bottles.backend.params import APP_ID
from bottles.backend.globals import Paths
from bottles.backend.logger import Logger
from bottles.backend.models.config import BottleConfig
from bottles.backend.models.result import Result
from bottles.backend.state import SignalManager, Signals
from bottles.backend.wine.prefix import PrefixError, PrefixLayout

from gi.repository import GLib, Gio


logging = Logger()


class ManagerUtils:
    """
    This class contains methods (tools, utilities) that are not
    directly related to the Manager.
    """

    external_runner_paths: dict[str, str] = {}

    @staticmethod
    def open_filemanager(
        config: Optional[BottleConfig] = None,
        path_type: str = "bottle",
        component: str = "",
        custom_path: str = "",
    ):
        logging.info("Opening the file manager in the path …")
        path = ""

        if path_type == "bottle" and config is None:
            raise NotImplementedError("bottle type need a valid Config")

        if path_type == "bottle":
            bottle_path = ManagerUtils.get_bottle_path(config)
            if config.Environment == "Steam":
                bottle_path = config.Path
            else:
                bottle_path = str(ManagerUtils.get_wine_prefix_path(config))
            path = f"{bottle_path}/drive_c"
        elif component != "":
            if path_type in ["runner", "runner:proton"]:
                path = ManagerUtils.get_runner_path(component)
            elif path_type == "d7vk":
                path = ManagerUtils.get_d7vk_path(component)
            elif path_type == "dxvk":
                path = ManagerUtils.get_dxvk_path(component)
            elif path_type == "vkd3d":
                path = ManagerUtils.get_vkd3d_path(component)
            elif path_type == "nvapi":
                path = ManagerUtils.get_nvapi_path(component)
            elif path_type == "latencyflex":
                path = ManagerUtils.get_latencyflex_path(component)
            elif path_type == "runtime":
                path = Paths.runtimes
            elif path_type == "winebridge":
                path = Paths.winebridge

        if path_type == "custom" and custom_path != "":
            path = custom_path

        uri = Gio.File.new_for_path(path).get_uri()
        SignalManager.send(Signals.GShowUri, Result(data=uri))

    @staticmethod
    def get_bottle_path(config: BottleConfig) -> str:
        if config.Environment == "Steam":
            return os.path.join(Paths.steam, config.CompatData)

        if config.Custom_Path:
            return config.Path

        return os.path.join(Paths.bottles, config.Path)

    @staticmethod
    def get_wine_prefix_path(config: BottleConfig) -> Path:
        """Return the folder that holds the bottle's Wine tree, if any."""
        if getattr(config, "Environment", None) == "Steam":
            return Path(config.Path)

        bottle_path = Path(ManagerUtils.get_bottle_path(config))
        runner_path = ManagerUtils.get_runner_path(getattr(config, "Runner", ""))
        return PrefixLayout.for_runner(bottle_path, runner_path).tree

    @staticmethod
    def get_drive_c_path(config: BottleConfig) -> Path:
        """Return the ``drive_c`` folder of the bottle's Wine tree."""
        return ManagerUtils.get_wine_prefix_path(config) / "drive_c"

    @staticmethod
    def ensure_wine_prefix(config: BottleConfig) -> Path:
        """Move the tree to the layout of the runner and return it.

        Use this before a bottle is opened or changed, so a bottle that was
        created by the other kind of runner does not run against an empty
        folder. A running bottle is never moved, and a failed move puts the
        files back. It raises ``PrefixError`` when the move is not safe.
        """
        if getattr(config, "Environment", None) == "Steam":
            return Path(config.Path)

        bottle_path = Path(ManagerUtils.get_bottle_path(config))
        runner_path = ManagerUtils.get_runner_path(getattr(config, "Runner", ""))
        layout = PrefixLayout.for_runner(bottle_path, runner_path)

        if not layout.needs_migration:
            return layout.prepare()

        if layout.is_in_use():
            raise PrefixError(
                f"Refusing to move the prefix of bottle '{config.Name}' while "
                f"it is running: {layout.tree}"
            )

        logging.info(
            f"Moving the Wine tree of bottle '{config.Name}' from {layout.tree} "
            f"to {layout.expected_tree}…"
        )
        try:
            tree = layout.prepare()
        except OSError as error:
            logging.error(
                f"Could not move the Wine tree of bottle '{config.Name}', "
                f"it stays in {layout.tree}: {error}"
            )
            raise PrefixError(str(error)) from error
        logging.info(f"Moved the Wine tree of bottle '{config.Name}' to {tree}.")
        return tree

    @staticmethod
    def get_runner_path(runner: str) -> str:
        if runner.startswith("sys-") or runner.startswith("/"):
            return runner
        if runner in ManagerUtils.external_runner_paths:
            return ManagerUtils.external_runner_paths[runner]
        return f"{Paths.runners}/{runner}"

    @staticmethod
    def set_external_runner_paths(runners: dict[str, str]) -> None:
        ManagerUtils.external_runner_paths = runners.copy()

    @staticmethod
    def get_dxvk_path(dxvk: str) -> str:
        return f"{Paths.dxvk}/{dxvk}"

    @staticmethod
    def get_d7vk_path(d7vk: str) -> str:
        return f"{Paths.d7vk}/{d7vk}"

    @staticmethod
    def get_vkd3d_path(vkd3d: str) -> str:
        return f"{Paths.vkd3d}/{vkd3d}"

    @staticmethod
    def get_nvapi_path(nvapi: str) -> str:
        return f"{Paths.nvapi}/{nvapi}"

    @staticmethod
    def get_latencyflex_path(latencyflex: str) -> str:
        return f"{Paths.latencyflex}/{latencyflex}"

    @staticmethod
    def get_temp_path(dest: str) -> str:
        return f"{Paths.temp}/{dest}"

    @staticmethod
    def get_template_path(template: str) -> str:
        return f"{Paths.templates}/{template}"

    @staticmethod
    def move_file_to_bottle(
        file_path: str, config: BottleConfig, fn_update: callable = None
    ) -> str | bool:
        logging.info(f"Adding file {file_path} to the bottle …")
        bottle_path = ManagerUtils.get_bottle_path(config)

        if not os.path.exists(f"{bottle_path}/storage"):
            """
            If the storage folder does not exist for the bottle,
            create it before moving the file.
            """
            os.makedirs(f"{bottle_path}/storage")

        file_name = os.path.basename(file_path)
        file_size = os.path.getsize(file_path)
        file_new_path = f"{bottle_path}/storage/{file_name}"

        logging.info(f"Copying file {file_path} to the bottle …")
        try:
            if file_size == 0:
                with open(file_new_path, "wb"):
                    pass
                if fn_update:
                    fn_update(1)
                return file_new_path

            chunk_size = 64 * 1024
            bytes_copied = 0
            with open(file_path, "rb") as f_in:
                with open(file_new_path, "wb") as f_out:
                    while True:
                        chunk = f_in.read(chunk_size)
                        if not chunk:
                            break
                        f_out.write(chunk)
                        bytes_copied += len(chunk)

                        if fn_update:
                            fn_update(bytes_copied / file_size)

                    if fn_update:
                        fn_update(1)
            return file_new_path
        except (OSError, IOError):
            logging.error(f"Could not copy file {file_path} to the bottle.")
            return False

    @staticmethod
    def get_exe_parent_dir(config, executable_path):
        """Get parent directory of the executable."""
        from bottles.backend.wine.winepath import WinePath

        normalized = executable_path.replace("/", "\\")
        if not WinePath.is_windows(normalized):
            return os.path.dirname(executable_path)
        drive = re.match(r"^([A-Za-z]):", normalized.lstrip("'\""))
        if drive and drive.group(1).lower() == "c":
            p = "\\".join(normalized.split("\\")[:-1])
            p = p.replace("C:\\", "\\drive_c\\").replace("\\", "/")
            return str(ManagerUtils.get_wine_prefix_path(config)) + p
        if drive:
            parent = "\\".join(normalized.split("\\")[:-1])
            return WinePath(config).to_unix(parent, native=True)
        return os.path.dirname(executable_path)

    @staticmethod
    def program_exists(config: BottleConfig, path: str) -> Optional[bool]:
        if not isinstance(path, str) or not path or "%" in path:
            return None
        if re.match(r"^[a-zA-Z]:[\\/]", path):
            from bottles.backend.wine.winepath import WinePath

            path = WinePath(config).to_unix(path, native=True)
            if os.path.isfile(path):
                return True
            # Wine paths are case insensitive, including on case-sensitive drives.
            current = os.sep
            for part in os.path.normpath(path).split(os.sep)[1:]:
                candidate = os.path.join(current, part)
                if not os.path.exists(candidate):
                    try:
                        with os.scandir(current) as entries:
                            match = next(
                                (
                                    entry.name
                                    for entry in entries
                                    if entry.name.casefold() == part.casefold()
                                ),
                                None,
                            )
                    except OSError:
                        return False
                    if match is None:
                        return False
                    candidate = os.path.join(current, match)
                current = candidate
            return os.path.isfile(current)
        if os.path.isabs(path):
            return os.path.isfile(path)
        return None

    @staticmethod
    def get_autostart_programs(configs):
        programs = []
        for config in configs:
            for program in getattr(config, "External_Programs", {}).values():
                if (
                    program.get("autostart")
                    and program.get("id")
                    and not program.get("removed")
                ):
                    programs.append((config, program))
        return programs

    @staticmethod
    def set_autostart_entry(enabled: bool) -> bool:
        autostart_dir = os.path.join(GLib.get_user_config_dir(), "autostart")
        entry_path = os.path.join(autostart_dir, f"{APP_ID}.autostart.desktop")

        try:
            if not enabled:
                if os.path.exists(entry_path):
                    os.remove(entry_path)
                return True

            os.makedirs(autostart_dir, exist_ok=True)
            with open(entry_path, "w", encoding="utf-8") as entry:
                entry.write(
                    "[Desktop Entry]\n"
                    "Type=Application\n"
                    "Name=Bottles\n"
                    "Comment=Launch selected Bottles programs\n"
                    "Exec=bottles-cli autostart\n"
                    "Terminal=false\n"
                    "NoDisplay=true\n"
                )
            return True
        except OSError as error:
            logging.error(f"Failed to update the autostart entry: {error}")
            return False

    @staticmethod
    def browse_wineprefix(wineprefix: dict):
        """Presents a dialog to browse the wineprefix."""
        ManagerUtils.open_filemanager(
            path_type="custom", custom_path=wineprefix.get("Path")
        )

    @staticmethod
    def get_languages(
        from_name=None,
        from_locale=None,
        from_index=None,
        get_index=False,
        get_locales=False,
    ):
        locales = [
            "sys",
            "ar_SA",
            "bg_BG",
            "cs_CZ",
            "da_DK",
            "de_DE",
            "el_GR",
            "en_US",
            "es_ES",
            "et_EE",
            "fi_FI",
            "fr_FR",
            "hr_HR",
            "hu_HU",
            "it_IT",
            "lt_LT",
            "lv_LV",
            "nl_NL",
            "no_NO",
            "pl_PL",
            "pt_PT",
            "ro_RO",
            "ru_RU",
            "sk_SK",
            "sl_SI",
            "sv_SE",
            "tr_TR",
            "zh_CN",
            "ja_JP",
            "zh_TW",
            "ko_KR",
        ]
        names = [
            _("System"),
            _("Arabic"),
            _("Bulgarian"),
            _("Czech"),
            _("Danish"),
            _("German"),
            _("Greek"),
            _("English"),
            _("Spanish"),
            _("Estonian"),
            _("Finnish"),
            _("French"),
            _("Croatian"),
            _("Hungarian"),
            _("Italian"),
            _("Lithuanian"),
            _("Latvian"),
            _("Dutch"),
            _("Norwegian"),
            _("Polish"),
            _("Portuguese"),
            _("Romanian"),
            _("Russian"),
            _("Slovak"),
            _("Slovenian"),
            _("Swedish"),
            _("Turkish"),
            _("Chinese (Simplified)"),
            _("Japanese"),
            _("Chinese (Traditional)"),
            _("Korean"),
        ]

        if from_name and from_locale:
            raise ValueError("Cannot pass both from_name, from_locale and from_index.")

        if from_name:
            if from_name not in names:
                raise ValueError("Given name not in list.")
            i = names.index(from_name)
            if get_index:
                return i
            return from_name, locales[i]

        if from_locale:
            if from_locale not in locales:
                raise ValueError("Given locale not in list.")
            i = locales.index(from_locale)
            if get_index:
                return i
            return from_locale, names[i]

        if isinstance(from_index, int):
            if from_index not in range(0, len(locales)):
                raise ValueError("Given index not in range.")
            return locales[from_index], names[from_index]

        if get_locales:
            return locales

        return names
