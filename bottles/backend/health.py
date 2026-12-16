# health.py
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

import contextlib
import os
import shutil
import subprocess
import sys
from pathlib import Path


from bottles.backend.logger import Logger
from bottles.backend.params import APP_VERSION
from bottles.backend.utils import yaml
from bottles.backend.utils.display import DisplayUtils
from bottles.backend.utils.file import FileUtils
from bottles.backend.utils.generic import is_glibc_min_available
from bottles.backend.utils.gpu import GPUUtils
from bottles.backend.utils.vulkan import VulkanUtils
from bottles.backend.umu.provider import UmuProvider, UmuProviderError

logging = Logger()


class HealthChecker:
    x11: bool = False
    x11_port: str = ""
    wayland: bool = False
    xwayland: bool = False
    desktop: str = ""
    gpus: dict = {}
    vulkan: bool = False
    cabextract: bool = False
    p7zip: bool = False
    patool: bool = False
    icoextract: bool = False
    pefile: bool = False
    markdown: bool = False
    xdpyinfo: bool = False
    ImageMagick: bool = False
    FVS: bool = False
    glibc_min: str = ""
    kernel: str = ""
    kernel_version: str = ""
    bottles_envs: dict = {}
    bubblewrap: bool = False
    sandbox_usable: bool = False
    sandbox_detail: str = ""
    sandbox_action: str = ""
    umu_available: bool = False
    umu_version: str | None = None
    umu_source: str | None = None
    umu_detail: str = ""
    umu_action: str = ""

    def __init__(self):
        self.file_utils = FileUtils()
        self.x11 = self.check_x11()
        self.wayland = self.check_wayland()
        self.xwayland = self.x11 and self.wayland
        self.desktop = self.check_desktop()
        self.gpus = GPUUtils().get_gpu()
        self.vulkan = VulkanUtils.check_support()
        self.glibc_min = is_glibc_min_available()
        self.bottles_envs = self.get_bottles_envs()
        self.check_tools()
        self.check_sandbox_readiness()
        self.check_umu_readiness()
        self.check_system_info()

    def check_tools(self):
        tools = [
            "cabextract",
            "p7zip",
            "patool",
            "icoextract",
            "pefile",
            "markdown",
            "xdpyinfo",
            "convert",  # ImageMagick
            "fvs2",  # FVS versioning backend
        ]

        for tool in tools:
            key = tool
            if tool == "convert":
                key = "ImageMagick"
            elif tool == "fvs2":
                key = "FVS"
            elif tool == "p7zip":
                has_7z = bool(
                    shutil.which("7z")
                    or shutil.which("7zz")
                    or shutil.which("7za")
                    or shutil.which("7zr")
                    or shutil.which("p7zip")
                )
                setattr(self, "p7zip", has_7z)
                continue

            # Check for python modules or binaries
            if tool in ["icoextract", "pefile", "markdown", "patool"]:
                try:
                    __import__("patoolib" if tool == "patool" else tool)
                    setattr(self, tool, True)
                except ImportError:
                    setattr(self, tool, False)
            else:
                # Check for binaries
                setattr(self, key, bool(shutil.which(tool)))
        self.disk = self.get_disk_data()
        self.ram = {"MemTotal": "n/a", "MemAvailable": "n/a"}
        self.get_ram_data()

    def check_sandbox_readiness(self):
        bwrap = shutil.which("bwrap")
        self.bubblewrap = bool(bwrap)
        self.sandbox_usable = False
        if not bwrap:
            self.sandbox_detail = "Bubblewrap is not available on PATH."
            self.sandbox_action = (
                "Install bubblewrap; dedicated sandbox launches require it."
            )
            return

        try:
            result = subprocess.run(
                [
                    bwrap,
                    "--unshare-all",
                    "--ro-bind",
                    "/",
                    "/",
                    "--",
                    sys.executable,
                    "-c",
                    "pass",
                ],
                capture_output=True,
                check=False,
                shell=False,
                text=True,
                timeout=2,
            )
        except subprocess.TimeoutExpired:
            self.sandbox_detail = "The Bubblewrap namespace probe timed out."
            self.sandbox_action = (
                "Check whether the system permits unprivileged user namespaces."
            )
            return
        except OSError as error:
            self.sandbox_detail = f"Bubblewrap could not be executed: {error}"
            self.sandbox_action = (
                "Check the Bubblewrap installation and its executable permissions."
            )
            return

        self.sandbox_usable = result.returncode == 0
        if self.sandbox_usable:
            self.sandbox_detail = (
                "Bubblewrap successfully created the required namespaces."
            )
            self.sandbox_action = ""
        else:
            self.sandbox_detail = (
                result.stderr.strip()
                or f"Bubblewrap exited with status {result.returncode}."
            )
            self.sandbox_action = (
                "Check whether the system permits unprivileged user namespaces."
            )

    def check_umu_readiness(self):
        try:
            installation = UmuProvider(timeout=2).resolve()
        except UmuProviderError as error:
            self.umu_available = False
            self.umu_version = None
            self.umu_source = None
            self.umu_detail = str(error).replace(str(Path.home()), "~")
            self.umu_action = "Install umu-launcher or configure a usable UMU launcher."
            return

        self.umu_available = True
        self.umu_version = installation.version
        self.umu_source = installation.source
        self.umu_detail = (
            f"Found UMU launcher version {installation.version} "
            f"from {installation.source}."
        )
        self.umu_action = ""

    def check_x11(self):
        port = DisplayUtils.get_x_display()
        if port:
            self.x11_port = port
            return True
        return False

    @staticmethod
    def check_wayland():
        return "WAYLAND_DISPLAY" in os.environ or "WAYLAND_SOCKET" in os.environ

    def check_desktop(self):
        return os.environ.get("DESKTOP_SESSION")

    @staticmethod
    def get_bottles_envs():
        look = [
            "TESTING_REPOS",
            "LOCAL_INSTALLERS",
            "LOCAL_COMPONENTS",
            "LOCAL_DEPENDENCIES",
        ]

        for _look in look:
            if _look in os.environ:
                return {_look: os.environ[_look]}

    def check_system_info(self):
        self.kernel = os.uname().sysname
        self.kernel_version = os.uname().release

    def get_disk_data(self):
        disk_data = self.file_utils.get_disk_size("/", False)
        return {"Total": disk_data["total"], "Free": disk_data["free"]}

    def get_ram_data(self):
        with contextlib.suppress(FileNotFoundError, PermissionError):
            with open("/proc/meminfo") as file:
                for line in file:
                    if "MemTotal" in line:
                        self.ram["MemTotal"] = self.file_utils.get_human_size_legacy(
                            float(line.split()[1]) * 1024.0
                        )
                    if "MemAvailable" in line:
                        self.ram["MemAvailable"] = (
                            self.file_utils.get_human_size_legacy(
                                float(line.split()[1]) * 1024.0
                            )
                        )

    def get_results(self, plain: bool = False):
        results = {
            "Official Package": False,  # native build, not a sandboxed package
            "Version": APP_VERSION,
            "DE/WM": self.desktop,
            "Display": {
                "X.org": self.x11,
                "X.org (port)": self.x11_port,
                "Wayland": self.wayland,
            },
            "Graphics": {**self.gpus, "Vulkan": self.vulkan},
            "Kernel": {"Type": self.kernel, "Version": self.kernel_version},
            "Disk": self.disk,
            "RAM": self.ram,
            "Bottles_envs": self.bottles_envs,
            "Tools": {
                "cabextract": self.cabextract,
                "p7zip": self.p7zip,
                "patool": self.patool,
                "icoextract": self.icoextract,
                "pefile": self.pefile,
                "markdown": self.markdown,
                "xdpyinfo": self.xdpyinfo,
                "ImageMagick": self.ImageMagick,
                "FVS": self.FVS,
                "bubblewrap": self.bubblewrap,
                "umu-launcher": self.umu_available,
            },
            "Readiness": {
                "Dedicated sandbox": {
                    "available": self.bubblewrap and self.sandbox_usable,
                    "severity": (
                        "ok" if self.bubblewrap and self.sandbox_usable else "warning"
                    ),
                    "detail": self.sandbox_detail,
                    "action": self.sandbox_action,
                    "applies_when": "A bottle's Dedicated Sandbox is enabled.",
                },
                "UMU": {
                    "available": self.umu_available,
                    "severity": "ok" if self.umu_available else "info",
                    "version": self.umu_version,
                    "source": self.umu_source,
                    "detail": self.umu_detail,
                    "action": self.umu_action,
                },
            },
        }

        if plain:
            _yaml = yaml.dump(results, sort_keys=False, indent=4)
            _yaml = _yaml.replace("&id", "&amp;id")
            return _yaml

        return results
