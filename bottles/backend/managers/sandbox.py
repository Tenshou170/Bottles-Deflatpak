# sandbox.py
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

import atexit
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import List, Optional

from bottles.backend.globals import sandbox_available


class SandboxUnavailableError(OSError):
    """A requested sandbox cannot be started on this system."""


class SandboxManager:
    """
    Native bubblewrap sandbox manager for Bottles Native+.

    Uses bwrap with a deny-by-default policy and selectively shares only
    the resources (GPU, display, sound, network) requested by the bottle
    configuration. Callers that require isolation pass ``require_bwrap=True``;
    without bubblewrap, those launches fail instead of running unsandboxed.
    Optional callers (dedicated sandbox disabled) keep the plain host command.

    The host D-Bus session bus is not exposed directly. When display or sound
    sharing is requested, a filtered ``xdg-dbus-proxy`` bus is started and only
    that socket is mounted. If the proxy is unavailable, the host bus socket is
    mounted as before.

    Process tracking: running launcher PIDs are stored per WINEPREFIX so
    that terminate_prefix() can reliably kill the entire process group even
    when the Wine processes are grandchildren of the bwrap call.
    """

    # Per-WINEPREFIX list of running bwrap Popen handles.
    _running: dict[str, list[subprocess.Popen]] = {}
    _DBUS_TALK_POLICY = ("org.freedesktop.portal.*",)

    def __init__(
        self,
        envs: Optional[dict] = None,
        chdir: Optional[str] = None,
        clear_env: bool = False,
        share_paths_ro: Optional[list] = None,
        share_paths_rw: Optional[list] = None,
        share_net: bool = False,
        share_user: bool = False,
        share_host_ro: bool = True,
        share_display: bool = True,
        share_sound: bool = True,
        share_gpu: bool = True,
        share_input: bool = False,
        share_usb: bool = False,
        share_hidraw: bool = False,
        share_webcam: bool = False,
        use_dbus_proxy: bool = True,
        dbus_talk: Optional[list] = None,
        track_prefix: Optional[str] = None,
        require_bwrap: bool = False,
    ):
        self.envs = envs or {}
        self.chdir = chdir
        self.clear_env = clear_env
        self.share_paths_ro = list(share_paths_ro or [])
        self.share_paths_rw = list(share_paths_rw or [])
        self.share_net = share_net
        self.share_user = share_user
        self.share_host_ro = share_host_ro
        self.share_display = share_display
        self.share_sound = share_sound
        self.share_gpu = share_gpu
        self.share_input = share_input
        self.share_usb = share_usb
        self.share_hidraw = share_hidraw
        self.share_webcam = share_webcam
        self.use_dbus_proxy = use_dbus_proxy
        self.dbus_talk = tuple(dbus_talk or self._DBUS_TALK_POLICY)
        self.track_prefix = track_prefix
        self.require_bwrap = require_bwrap
        self.__uid = str(os.environ.get("UID", os.getuid()))
        self.__xdg_runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
        self._proxy_process: Optional[subprocess.Popen] = None
        self._proxy_dir: Optional[str] = None
        self._proxy_socket: Optional[str] = None
        self._proxy_lock = threading.Lock()

    @staticmethod
    def _data_roots() -> list[str]:
        roots = []
        for value in (
            os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
        ).split(os.pathsep):
            if value and value not in roots:
                roots.append(value)
        for extra in ("/usr/share", "/usr/local/share", "/run/current-system/sw/share"):
            if extra not in roots:
                roots.append(extra)
        return roots

    @staticmethod
    def _gpu_driver_dirs() -> list[str]:
        from glob import glob

        dirs = [
            "/usr/share/vulkan",
            "/etc/vulkan",
            "/usr/share/glvnd",
            "/etc/glvnd",
            "/usr/lib/dri",
            "/usr/lib64/dri",
            "/run/opengl-driver",
            "/run/opengl-driver-32",
            "/run/current-system/sw/share/vulkan",
            "/run/current-system/sw/lib",
            "/etc/static",
        ]
        dirs.extend(sorted(glob("/usr/lib/*/dri")))
        return list(dict.fromkeys(dirs))

    @staticmethod
    def __native_search_path(value: str) -> str:
        """Drop Flatpak export directories from a search path.

        The host XDG_DATA_DIRS often lists Flatpak export trees that this
        native build does not use; forwarding them only makes sandboxed
        programs look in the wrong place.
        """
        entries = [
            entry
            for entry in value.split(os.pathsep)
            if entry and "flatpak" not in entry
        ]
        return os.pathsep.join(entries) if entries else value

    @staticmethod
    def supports_input_devices() -> bool:
        return os.path.isdir("/dev/input")

    @staticmethod
    def supports_usb_devices() -> bool:
        return os.path.isdir("/dev/bus/usb")

    @staticmethod
    def supports_hidraw_devices() -> bool:
        return os.path.isdir("/dev/hidraw")

    @staticmethod
    def supports_webcam() -> bool:
        return os.path.exists("/dev/video0")

    @staticmethod
    def dbus_proxy_available() -> bool:
        return bool(shutil.which("xdg-dbus-proxy"))

    def _host_bus_socket(self) -> Optional[str]:
        if not self.__xdg_runtime_dir:
            return None
        socket = os.path.join(self.__xdg_runtime_dir, "bus")
        return socket if os.path.exists(socket) else None

    def _host_bus_address(self, socket: Optional[str]) -> Optional[str]:
        address = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        if address:
            return address
        if socket:
            return f"unix:path={socket}"
        return None

    def _start_dbus_proxy(self) -> Optional[str]:
        """Start a filtered D-Bus proxy for this sandbox and return its socket."""
        with self._proxy_lock:
            if self._proxy_socket is not None:
                return self._proxy_socket
            if not self.use_dbus_proxy or not self.__xdg_runtime_dir:
                return None
            proxy = shutil.which("xdg-dbus-proxy")
            host_socket = self._host_bus_socket()
            address = self._host_bus_address(host_socket)
            if not proxy or not address:
                return None
            try:
                proxy_dir = tempfile.mkdtemp(
                    prefix=".bottles-dbus-", dir=self.__xdg_runtime_dir
                )
            except OSError:
                return None
            socket_path = os.path.join(proxy_dir, "bus")
            argv = [proxy, address, socket_path, "--filter"]
            argv.extend(f"--talk={name}" for name in self.dbus_talk)
            try:
                process = subprocess.Popen(
                    argv,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                shutil.rmtree(proxy_dir, ignore_errors=True)
                return None
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if os.path.exists(socket_path):
                    break
                if process.poll() is not None:
                    break
                time.sleep(0.02)
            if process.poll() is not None or not os.path.exists(socket_path):
                try:
                    process.terminate()
                    process.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    process.kill()
                shutil.rmtree(proxy_dir, ignore_errors=True)
                return None
            self._proxy_process = process
            self._proxy_dir = proxy_dir
            self._proxy_socket = socket_path
            atexit.register(self.close_dbus_proxy)
            return socket_path

    def close_dbus_proxy(self) -> None:
        with self._proxy_lock:
            process = self._proxy_process
            proxy_dir = self._proxy_dir
            self._proxy_process = None
            self._proxy_dir = None
            self._proxy_socket = None
        if process is not None:
            try:
                process.terminate()
                process.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    process.kill()
                except OSError:
                    pass
        if proxy_dir and os.path.basename(proxy_dir).startswith(".bottles-dbus-"):
            shutil.rmtree(proxy_dir, ignore_errors=True)

    def watch_process(self, process: subprocess.Popen) -> None:
        """Stop the D-Bus proxy when *process* exits."""
        if self._proxy_process is None:
            return

        def wait_for_exit():
            try:
                process.wait()
            except Exception:
                pass
            self.close_dbus_proxy()

        threading.Thread(target=wait_for_exit, daemon=True).start()

    def __get_bwrap_args(self) -> List[str]:
        args = ["bwrap", "--unshare-all", "--die-with-parent"]

        # Environment variables
        if self.clear_env:
            args.append("--clearenv")
        for k, v in self.envs.items():
            args.extend(["--setenv", k, str(v)])

        # Basic filesystem skeleton
        args.extend(["--proc", "/proc"])
        args.extend(["--dev", "/dev"])
        if os.path.exists("/dev/shm"):
            args.extend(["--dev-bind-try", "/dev/shm", "/dev/shm"])
        if os.path.exists("/dev/pts"):
            args.extend(["--dev-bind-try", "/dev/pts", "/dev/pts"])
        args.extend(["--tmpfs", "/tmp"])
        args.extend(["--dir", "/var"])
        args.extend(["--dir", "/run"])

        # Essential system paths (bind read-only where present)
        for p in [
            "/usr",
            "/lib",
            "/lib64",
            "/bin",
            "/sbin",
            # NixOS / immutable-rootfs distros
            "/nix/store",
            "/nix/var/nix/profiles",
            "/run/current-system",
            "/run/booted-system",
            "/run/wrappers",
            "/etc/profiles/per-user",
            "/etc/static",
        ]:
            if os.path.exists(p):
                args.extend(["--ro-bind", p, p])

        # Essential config & font files, with data dirs from the host XDG config.
        config_paths = [
            "/etc/ld.so.cache",
            "/etc/ld.so.conf",
            "/etc/ld.so.conf.d",
            "/etc/alternatives",
            "/etc/fonts",
            "/etc/localtime",
            "/etc/machine-id",
        ]
        for root in self._data_roots():
            for sub in (
                "icons",
                "themes",
                "fontconfig",
                "applications",
                "desktop-directories",
                "mime",
            ):
                config_paths.append(os.path.join(root, sub))
        for p in dict.fromkeys(config_paths):
            if os.path.exists(p):
                args.extend(["--ro-bind", p, p])

        # Broader host read-only access (respects share_host_ro flag)
        if self.share_host_ro:
            args.extend(["--ro-bind-try", "/etc", "/etc"])

        # Working directory: expose and chdir into it
        if self.chdir:
            args.extend(["--chdir", self.chdir])
            args.extend(["--bind", self.chdir, self.chdir])

        # Caller-specified read-only paths
        for p in self.share_paths_ro:
            if p and os.path.exists(p):
                args.extend(["--ro-bind", p, p])

        # Caller-specified read-write paths
        for p in self.share_paths_rw:
            if p and os.path.exists(p):
                args.extend(["--bind", p, p])

        # D-Bus access (portal / browser handover / display / sound). Prefer a
        # filtered xdg-dbus-proxy bus so the sandbox never sees the full session
        # bus. Fall back to the host bus socket only if the proxy is unavailable.
        if (self.share_display or self.share_sound) and self.__xdg_runtime_dir:
            proxy_socket = self._start_dbus_proxy()
            if proxy_socket is not None:
                proxy_dir = os.path.dirname(proxy_socket)
                args.extend(["--dir", proxy_dir])
                args.extend(["--bind", proxy_dir, proxy_dir])
                args.extend(
                    [
                        "--setenv",
                        "DBUS_SESSION_BUS_ADDRESS",
                        f"unix:path={proxy_socket}",
                    ]
                )
            else:
                dbus_socket = os.path.join(self.__xdg_runtime_dir, "bus")
                if os.path.exists(dbus_socket):
                    args.extend(["--bind", dbus_socket, dbus_socket])
                    args.extend(
                        [
                            "--setenv",
                            "DBUS_SESSION_BUS_ADDRESS",
                            f"unix:path={dbus_socket}",
                        ]
                    )
            doc_socket = os.path.join(self.__xdg_runtime_dir, "doc")
            if os.path.exists(doc_socket):
                args.extend(["--bind", doc_socket, doc_socket])

            # Export the runtime dir itself so tools inside the sandbox can
            # locate sockets by convention (bus, doc, pulse, pipewire). The
            # browser handoff wrapper also uses it as the handoff log location.
            args.extend(["--setenv", "XDG_RUNTIME_DIR", self.__xdg_runtime_dir])

        # Networking (the --share-net/--unshare-net flag is emitted once, below)
        if self.share_net and os.path.exists("/etc/resolv.conf"):
            args.extend(["--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf"])

        # User namespace & Home directory sharing
        if self.share_user:
            home = os.path.expanduser("~")
            if os.path.exists(home):
                args.extend(["--bind", home, home])

        # Display sharing — X11 + Wayland
        if self.share_display:
            x_display = os.environ.get("DISPLAY")
            if x_display:
                args.extend(["--setenv", "DISPLAY", x_display])
                display_num = x_display.split(":")[-1].split(".")[0]
                x_socket = f"/tmp/.X11-unix/X{display_num}"
                if os.path.exists(x_socket):
                    # /tmp is a fresh tmpfs inside the sandbox; create the
                    # parent directory before mounting the X11 socket.
                    args.extend(["--dir", "/tmp/.X11-unix"])
                    args.extend(["--bind", x_socket, x_socket])
                xauth = os.environ.get("XAUTHORITY") or os.path.expanduser(
                    "~/.Xauthority"
                )
                if os.path.exists(xauth):
                    args.extend(["--setenv", "XAUTHORITY", xauth])
                    args.extend(["--ro-bind", xauth, xauth])

            wayland_display = os.environ.get("WAYLAND_DISPLAY")
            if wayland_display and self.__xdg_runtime_dir:
                args.extend(["--setenv", "WAYLAND_DISPLAY", wayland_display])
                wayland_socket = os.path.join(self.__xdg_runtime_dir, wayland_display)
                if os.path.exists(wayland_socket):
                    args.extend(["--bind", wayland_socket, wayland_socket])

            for env_key in [
                "XDG_CURRENT_DESKTOP",
                "DESKTOP_SESSION",
                "XDG_DATA_DIRS",
                "XDG_CONFIG_DIRS",
            ]:
                val = os.environ.get(env_key)
                if val and env_key not in self.envs:
                    args.extend(["--setenv", env_key, self.__native_search_path(val)])

        # Sound sharing — PulseAudio + PipeWire
        if self.share_sound and self.__xdg_runtime_dir:
            pulse_socket = os.getenv("PULSE_SERVER")
            if pulse_socket and pulse_socket.startswith("unix:"):
                pulse_path = pulse_socket[5:]
                if os.path.exists(pulse_path):
                    args.extend(["--bind", pulse_path, pulse_path])
            else:
                pulse_dir = os.path.join(self.__xdg_runtime_dir, "pulse")
                if os.path.exists(pulse_dir):
                    args.extend(["--bind", pulse_dir, pulse_dir])

            pw_socket = os.path.join(self.__xdg_runtime_dir, "pipewire-0")
            if os.path.exists(pw_socket):
                args.extend(["--bind", pw_socket, pw_socket])

        # GPU sharing — DRI + NVIDIA + Vulkan / EGL ICDs + NixOS OpenGL drivers
        if self.share_gpu:
            if os.path.exists("/dev/dri"):
                args.extend(["--dev-bind", "/dev/dri", "/dev/dri"])

            # Device nodes
            for i in range(16):
                dev = f"/dev/nvidia{i}"
                if os.path.exists(dev):
                    args.extend(["--dev-bind", dev, dev])
            for dev in [
                "/dev/nvidiactl",
                "/dev/nvidia-modeset",
                "/dev/nvidia-uvm",
                "/dev/nvidia-uvm-tools",
                "/dev/dma_heap",
                "/dev/ion",
            ]:
                if os.path.exists(dev):
                    args.extend(["--dev-bind", dev, dev])

            # Drivers & ICD manifests (standard distros and NixOS)
            for p in self._gpu_driver_dirs():
                if os.path.exists(p):
                    args.extend(["--ro-bind", p, p])

        # Input / USB / HID device access: block by default, bind when explicitly shared
        if not self.share_input and os.path.isdir("/dev/input"):
            args.extend(["--tmpfs", "/dev/input"])
        elif self.share_input and self.supports_input_devices():
            args.extend(["--dev-bind", "/dev/input", "/dev/input"])
        if os.path.exists("/run/udev"):
            args.extend(["--ro-bind", "/run/udev", "/run/udev"])

        if not self.share_usb and os.path.isdir("/dev/bus/usb"):
            args.extend(["--tmpfs", "/dev/bus/usb"])
        elif self.share_usb and self.supports_usb_devices():
            args.extend(["--dev-bind", "/dev/bus/usb", "/dev/bus/usb"])

        if self.share_webcam and self.supports_webcam():
            args.extend(["--dev-bind", "/dev/video0", "/dev/video0"])

        if self.share_net:
            args.append("--share-net")
        else:
            args.append("--unshare-net")

        if not self.share_user:
            args.append("--unshare-user")

        if self.share_hidraw and self.supports_hidraw_devices():
            args.extend(["--dev-bind", "/dev/hidraw", "/dev/hidraw"])

        # Mark the sandbox so helpers can detect that the host session bus is
        # not reachable (the browser handoff wrapper skips portal/systemd-run
        # strategies based on this flag instead of probing and failing).
        args.extend(["--setenv", "BOTTLES_SANDBOX", "1"])

        return args

    def get_cmd_list(self, cmd: str) -> List[str]:
        """Return the full argv list for this sandboxed command."""
        self.ensure_available()
        if sandbox_available:
            args = self.__get_bwrap_args()
            args.extend(["/bin/sh", "-c", cmd])
            return args
        return ["/bin/sh", "-c", cmd]

    def ensure_available(self) -> None:
        if self.require_bwrap and not sandbox_available:
            raise SandboxUnavailableError(
                "Bubblewrap is required for this dedicated sandbox but is not "
                "available. Install bubblewrap or disable the dedicated sandbox."
            )

    def get_cmd(self, cmd: str) -> str:
        """Return the full command as a shell-safe string."""
        return " ".join(shlex.quote(a) for a in self.get_cmd_list(cmd))

    def run(self, cmd: str) -> subprocess.Popen[bytes]:
        """Launch *cmd* inside the sandbox and return the Popen handle."""
        env = os.environ.copy()
        if not sandbox_available:
            # No bwrap: inject envs directly into the host environment copy.
            env.update(self.envs)

        proc = subprocess.Popen(
            self.get_cmd_list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=env,
        )

        # Track by WINEPREFIX so terminate_prefix() can find this process.
        prefix = self.track_prefix or self.envs.get("WINEPREFIX")
        if prefix:
            self._running.setdefault(prefix, []).append(proc)
        self.watch_process(proc)

        return proc

    @classmethod
    def terminate_prefix(
        cls, prefix: str, sig: int = signal.SIGKILL, timeout: Optional[float] = None
    ) -> int:
        """Kill the process group of every sandbox launcher started for the
        given WINEPREFIX. Returns how many were signalled. Finished launchers
        are pruned."""
        killed = 0
        deadline = time.monotonic() + timeout if timeout is not None else None
        for proc in cls._running.get(prefix, []):
            if proc.poll() is not None:
                continue
            try:
                os.killpg(os.getpgid(proc.pid), sig)
                killed += 1
            except ProcessLookupError:
                continue
            except OSError:
                if timeout is not None:
                    raise
            if deadline is not None:
                proc.wait(timeout=max(0, deadline - time.monotonic()))
        cls._running[prefix] = []
        return killed
