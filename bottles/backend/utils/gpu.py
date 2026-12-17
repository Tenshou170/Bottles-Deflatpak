# gpu.py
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
import shutil
import subprocess
from enum import Enum
from functools import lru_cache

from bottles.backend.logger import Logger
from bottles.backend.utils.nvidia import get_nvidia_dll_path
from bottles.backend.utils.vulkan import VulkanUtils

logging = Logger()


class GPUVendors(Enum):
    AMD = "amd"
    NVIDIA = "nvidia"
    INTEL = "intel"


# noinspection PyTypeChecker
class GPUUtils:
    __vendors = {
        "nvidia": "NVIDIA Corporation",
        "amd": "Advanced Micro Devices, Inc.",
        "intel": "Intel Corporation",
    }

    def __init__(self):
        self.vk = VulkanUtils()

    @staticmethod
    def _lspci_output() -> str:
        if not shutil.which("lspci"):
            return ""
        try:
            return subprocess.check_output(["lspci"], text=True)
        except (subprocess.CalledProcessError, OSError):
            return ""

    def list_all(self):
        found = []
        if not shutil.which("lspci"):
            logging.warning("lspci not found, cannot detect GPUs natively via lspci.")
            return found
        stdout = self._lspci_output()
        for _vendor in self.__vendors:
            if self.__vendors[_vendor] in stdout:
                found.append(_vendor)
        return found

    @staticmethod
    def assume_discrete(vendors: list):
        if "nvidia" in vendors and "amd" in vendors:
            return {"integrated": "amd", "discrete": "nvidia"}
        if "nvidia" in vendors and "intel" in vendors:
            return {"integrated": "intel", "discrete": "nvidia"}
        if "amd" in vendors and "intel" in vendors:
            return {"integrated": "intel", "discrete": "amd"}
        return {}

    @staticmethod
    def is_nouveau():
        if os.path.isdir("/sys/module/nouveau"):
            return True
        try:
            with open("/proc/modules", encoding="utf-8", errors="replace") as source:
                modules = {line.split(" ", 1)[0] for line in source if line.strip()}
        except OSError:
            modules = set()
        if "nouveau" in modules:
            logging.warning("Nouveau driver detected, this may cause issues")
            return True
        return False

    def get_gpu(self):
        checks = {
            "nvidia": {"query": "(VGA|3D|Display).*NVIDIA"},
            "amd": {"query": "(VGA|3D|Display).*AMD/ATI"},
            "intel": {"query": "(VGA|3D|Display).*Intel"},
        }
        gpus = {
            "nvidia": {
                "vendor": "nvidia",
                "envs": {
                    "__NV_PRIME_RENDER_OFFLOAD": "1",
                    "__GLX_VENDOR_LIBRARY_NAME": "nvidia",
                    "__VK_LAYER_NV_optimus": "NVIDIA_only",
                },
                "icd": self.vk.get_vk_icd("nvidia", as_string=True),
                "nvngx_path": get_nvidia_dll_path(),
            },
            "amd": {
                "vendor": "amd",
                "envs": {"DRI_PRIME": "1"},
                "icd": self.vk.get_vk_icd("amd", as_string=True),
            },
            "intel": {
                "vendor": "intel",
                "envs": {"DRI_PRIME": "1"},
                "icd": self.vk.get_vk_icd("intel", as_string=True),
            },
        }
        found = []
        result = {"vendors": {}, "prime": {"integrated": None, "discrete": None}}

        nouveau_icd = self.vk.get_vk_icd("nouveau", as_string=True)
        if self.is_nouveau() or (not gpus["nvidia"]["icd"] and nouveau_icd):
            gpus["nvidia"]["envs"] = {"DRI_PRIME": "1"}
            gpus["nvidia"]["icd"] = nouveau_icd

        stdout = self._lspci_output()
        for _check in checks:
            if re.search(checks[_check]["query"], stdout, re.IGNORECASE):
                found.append(_check)
                result["vendors"][_check] = gpus[_check]

        if len(found) >= 2:
            _discrete = self.assume_discrete(found)
            if _discrete:
                _integrated = _discrete["integrated"]
                _discrete = _discrete["discrete"]
                result["prime"]["integrated"] = gpus[_integrated]
                result["prime"]["discrete"] = gpus[_discrete]

        return result

    @staticmethod
    @lru_cache
    def is_gpu(vendor: GPUVendors) -> bool:
        try:
            stdout = subprocess.check_output(["lspci"], text=True)
            return re.search(vendor.value, stdout, re.IGNORECASE) is not None
        except (subprocess.CalledProcessError, FileNotFoundError):
            return False
