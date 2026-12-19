# runner.py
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
from typing import TYPE_CHECKING

from bottles.backend.logger import Logger
from bottles.backend.managers.runtime import RuntimeManager
from bottles.backend.models.config import BottleConfig
from bottles.backend.models.result import Result
from bottles.backend.utils.manager import ManagerUtils
from bottles.backend.utils.wine import WineUtils
from bottles.backend.wine.wineboot import WineBoot
from bottles.backend.wine.prefix import PrefixLayout

if TYPE_CHECKING:
    from bottles.backend.managers.manager import Manager

logging = Logger()


class Runner:
    """
    This class handle everything related to the runner (e.g. Wine, Proton).
    It should not contain any manager logic (e.g. catalogs, checks, etc.) or
    any bottle related stuff (e.g. config handling, etc.), also DXVK, VKD3D,
    NVAPI handling should not performed from here.
    """

    @staticmethod
    def runner_update(
        config: BottleConfig, manager: "Manager", runner: str
    ) -> Result[dict]:
        """
        This method should be executed after changing the runner
        for a bottle. It does a prefix update and re-initialize the
        active DLLComponents (dxvk, dxvk-nvapi, vkd3d…) to re-create
        the overrides and fix broken registry keys.
        """
        logging.info(f"Doing runner update for bottle: {config.Name}")
        wineboot = WineBoot(config)

        if not runner.startswith("sys-"):
            runner_path = ManagerUtils.get_runner_path(runner)

            if not os.path.exists(runner_path):
                logging.error(f"Runner {runner} not found in {runner_path}")
                return Result(status=False, data={"config": config})

        # kill wineserver after update
        wineboot.kill(force_if_stalled=True)

        bottle_path = str(ManagerUtils.get_wine_prefix_path(config))
        existing_profiles = WineUtils.get_user_profile_ids(bottle_path)
        if existing_profiles is None:
            logging.error("Could not inspect the bottle user profiles.")
            return Result(status=False, data={"config": config})

        runner_path = ManagerUtils.get_runner_path(runner)
        target_is_proton = ManagerUtils.is_proton_runner(runner)
        if config.Environment == "Steam":
            # Steam owns this pfx folder. Do not move its tree into the
            # Bottles metadata folder or flatten it during a runner change.
            prefix_path = ManagerUtils.get_wine_prefix_path(config)
        else:
            bottle_root = ManagerUtils.get_bottle_path(config)
            target_layout = PrefixLayout.for_runner(
                bottle_root, runner_path, proton=target_is_proton
            )
            try:
                # prepare() moves the tree to the layout of the new runner:
                # pfx/ for Proton, the bottle root for plain Wine.
                prefix_path = target_layout.prepare()
            except OSError as error:
                message = f"Failed to prepare prefix for runner {runner}: {error}"
                logging.error(message)
                return Result(False, data={"config": config}, message=message)

        # update bottle config
        up_config = manager.update_config(
            config=config, key="Runner", value=runner
        ).data["config"]

        # perform a prefix update
        wineboot.update()
        if not WineUtils.unlink_user_profile_links(str(prefix_path), existing_profiles):
            logging.error("Could not unlink the new bottle user profile.")
            return Result(status=False, data={"config": up_config})

        # re-initialize DLLComponents
        if config.Parameters.d7vk:
            manager.install_dll_component(config, "d7vk", overrides_only=True)
        if config.Parameters.dxvk:
            manager.install_dll_component(config, "dxvk", overrides_only=True)
        if config.Parameters.dxvk_nvapi:
            manager.install_dll_component(config, "nvapi", overrides_only=True)
        if config.Parameters.vkd3d:
            manager.install_dll_component(config, "vkd3d", overrides_only=True)

        """
        enable Steam runtime if using Proton.

        NOTE: Official Proton runners need to be launched with the Steam Runtime to works
        properly, since it relies on a lot of libraries that should not be present on
        the host system. There are some exceptions, like the Soda and Wine-GE runners,
        which are built to work without the Steam Runtime.
        """
        if target_is_proton and RuntimeManager.get_runtimes("steam"):
            up_config = manager.update_config(
                up_config, "use_steam_runtime", True, "Parameters"
            ).data["config"]
        else:
            # not a Proton runner: make sure the Steam Runtime is not left
            # enabled from a previously selected Proton runner, which would
            # otherwise break launches with non-Proton runners
            up_config = manager.update_config(
                up_config, "use_steam_runtime", False, "Parameters"
            ).data["config"]

        return Result(status=True, data={"config": up_config})
