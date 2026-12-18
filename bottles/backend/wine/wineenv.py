import os
import tempfile
from typing import Iterable, Optional

from bottles.backend.globals import lsfg_vk_version
from bottles.backend.identity import start_identity_bridge
from bottles.backend.logger import Logger
from bottles.backend.utils.display import DisplayUtils
from bottles.backend.utils.generic import get_host_architecture
from bottles.backend.utils.hidraw import normalize_hidraw_id
from bottles.backend.utils.lsfgvk import get_lsfg_vk_dll_path

logging = Logger()


def _is_enabled_value(value) -> bool:
    return value not in (None, "", "0", False)


class WineEnv:
    """
    This class is used to store and return a command environment.
    """

    __env: dict = {}
    __result: dict = {"envs": {}, "overrides": []}

    def __init__(
        self, clean: bool = False, allowed_keys: Optional[Iterable[str]] = None
    ):
        self.__env = {}
        self.__result = {"envs": {}, "overrides": []}
        if clean:
            return

        if allowed_keys is None:
            self.__env = os.environ.copy()
            return

        for key in allowed_keys:
            if not isinstance(key, str):
                continue
            if key in os.environ:
                self.__env[key] = os.environ[key]

    def add(self, key, value, override=False):
        if key in self.__env:
            if override:
                self.__result["overrides"].append(f"{key}={value}")
            else:
                return
        self.__env[key] = value

    def add_bundle(self, bundle, override=False):
        for key, value in bundle.items():
            self.add(key, value, override)

    def get(self):
        result = self.__result
        result["count_envs"] = len(result["envs"])
        result["count_overrides"] = len(result["overrides"])
        result["envs"] = self.__env
        return result

    def remove(self, key):
        if key in self.__env:
            del self.__env[key]

    def is_empty(self, key):
        return len(self.__env.get(key, "").strip()) == 0

    def concat(self, key, values, sep=":"):
        if isinstance(values, str):
            values = [values]
        values = sep.join(values)

        if self.has(key):
            values = self.__env[key] + sep + values
        self.add(key, values, True)

    def has(self, key):
        return key in self.__env

    def get_value(self, key):
        return self.__env.get(key)

    def is_enabled(self, key):
        return _is_enabled_value(self.__env.get(key))


def _proton_option_enabled(get_value, option: str) -> bool:
    for key in (f"PROTON_USE_{option}", f"PROTON_ENABLE_{option}"):
        value = get_value(key)
        if value is not None:
            return _is_enabled_value(value)
    return False


def _wayland_requested(env: "WineEnv", params) -> bool:
    return getattr(params, "wayland", False) or _proton_option_enabled(
        env.get_value, "WAYLAND"
    )


def _wayland_available(env: "WineEnv") -> bool:
    return DisplayUtils.display_server_type() == "wayland" and bool(
        env.has("WAYLAND_DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )


def apply_wayland_preferences(
    env: "WineEnv", params, xlocale_dir: Optional[str] = None, proton: bool = False
) -> None:
    proton_wayland_enabled = _proton_option_enabled(env.get_value, "WAYLAND") or (
        proton and getattr(params, "wayland", False)
    )
    if not _wayland_requested(env, params):
        return
    if DisplayUtils.display_server_type() != "wayland":
        return
    wayland_display = os.environ.get("WAYLAND_DISPLAY")
    if not env.has("WAYLAND_DISPLAY") and wayland_display:
        env.add("WAYLAND_DISPLAY", wayland_display, override=True)
    if env.has("WAYLAND_DISPLAY") or wayland_display:
        env.add("WINE_USE_EGL", "1", override=True)
        if proton_wayland_enabled:
            if env.has("PROTON_WAYLAND_MONITOR"):
                env.add(
                    "WAYLANDDRV_PRIMARY_MONITOR",
                    env.get_value("PROTON_WAYLAND_MONITOR"),
                    override=True,
                )
            env.concat(
                "WINEDLLOVERRIDES",
                ["winex11.drv=d", "winewayland.drv=b"],
                sep=";",
            )
            env.add("WINE_DISABLE_FULLSCREEN_HACK", "1", override=True)
            env.add("WINE_MOVE_HACK", "1")
            env.add("PROTON_USE_XALIA", "0", override=True)
            env.add("PROTON_NO_STEAMINPUT", "1", override=True)
            env.remove("SteamVirtualGamepadInfo")
            env.remove("SDL_GAMECONTROLLER_IGNORE_DEVICES")
            env.remove("SDL_GAMECONTROLLER_ALLOW_STEAM_VIRTUAL_GAMEPAD")
            if xlocale_dir:
                env.add("XLOCALEDIR", xlocale_dir)
        env.remove("DISPLAY")


def apply_hdr_preferences(env: "WineEnv", params, gamescope_activated: bool) -> None:
    if gamescope_activated:
        env.remove("ENABLE_HDR_WSI")

    hdr_enabled = getattr(params, "hdr", False) or _proton_option_enabled(
        env.get_value, "HDR"
    )
    if not hdr_enabled:
        return

    if not gamescope_activated and not (
        _wayland_requested(env, params) and _wayland_available(env)
    ):
        return

    env.add("DXVK_HDR", "1")
    if gamescope_activated:
        env.remove("DISABLE_GAMESCOPE_WSI")
        env.add("ENABLE_GAMESCOPE_WSI", "1", override=True)


def apply_lsfg_vk_preferences(
    env: "WineEnv", params, bottle_path: str, version: Optional[int] = None
) -> None:
    if version is None:
        version = lsfg_vk_version

    if not getattr(params, "lsfg_vk", False):
        return

    dll = get_lsfg_vk_dll_path(bottle_path)
    try:
        multiplier = int(getattr(params, "lsfg_vk_multiplier", 2))
        flow_scale = float(getattr(params, "lsfg_vk_flow_scale", 1.0))
    except (TypeError, ValueError):
        multiplier = 0
        flow_scale = 0
    enabled = (
        version in (1, 2)
        and os.path.isfile(dll)
        and os.access(dll, os.R_OK)
        and 2 <= multiplier <= 4
        and 0.25 <= flow_scale <= 1.0
    )
    if not enabled:
        env.add("DISABLE_LSFG", "1", override=True)
        env.add("DISABLE_LSFGVK", "1", override=True)
        return

    multiplier_value = str(multiplier)
    flow_scale_value = str(flow_scale)
    performance = "1" if getattr(params, "lsfg_vk_performance_mode", False) else "0"

    if version == 2:
        env.add("DISABLE_LSFG", "1", override=True)
        env.remove("DISABLE_LSFGVK")
        env.add("LSFGVK_ENV", "1", override=True)
        env.add("LSFGVK_DLL_PATH", dll, override=True)
        env.add("LSFGVK_MULTIPLIER", multiplier_value, override=True)
        env.add("LSFGVK_FLOW_SCALE", flow_scale_value, override=True)
        env.add("LSFGVK_PERFORMANCE_MODE", performance, override=True)
        return

    env.remove("DISABLE_LSFG")
    env.add("DISABLE_LSFGVK", "1", override=True)
    env.add("LSFG_LEGACY", "1", override=True)
    env.add("LSFG_DLL_PATH", dll, override=True)
    env.add("LSFG_MULTIPLIER", multiplier_value, override=True)
    env.add("LSFG_FLOW_SCALE", flow_scale_value, override=True)
    env.add("LSFG_PERFORMANCE_MODE", performance, override=True)


def apply_frame_rate_limit(env: "WineEnv", params) -> None:
    try:
        limit = int(getattr(params, "frame_rate_limit", 0))
    except (TypeError, ValueError):
        return

    if limit <= 0:
        return

    dxvk_config = env.get_value("DXVK_CONFIG")
    frame_rate_config = f"dxgi.maxFrameRate = {limit}; d3d9.maxFrameRate = {limit}"
    if dxvk_config:
        frame_rate_config = f"{dxvk_config.rstrip('; ')}; {frame_rate_config}"

    env.add("DXVK_CONFIG", frame_rate_config, override=True)
    env.add("VKD3D_FRAME_RATE", str(limit), override=True)


def apply_hidraw_preferences(env: "WineEnv", params) -> None:
    selected = []
    for value in getattr(params, "hidraw_devices", []):
        identifier = normalize_hidraw_id(value)
        if identifier and identifier not in selected:
            selected.append(identifier)

    if selected:
        env.add("PROTON_ENABLE_HIDRAW", ",".join(selected), override=True)


def apply_openxr_preferences(
    env: "WineEnv", runner_name: str, runner_path: str, bottle_path: str
) -> None:
    if not runner_name.lower().startswith("soda-"):
        return

    source = os.path.join(runner_path, "share/openxr/wineopenxr64.json")
    if not os.path.isfile(source):
        return

    target_dir = os.path.join(bottle_path, "drive_c/openxr")
    try:
        bottle_root = os.path.realpath(bottle_path)
        target_parent = os.path.realpath(os.path.dirname(target_dir))
        if os.path.commonpath((bottle_root, target_parent)) != bottle_root:
            raise OSError("OpenXR manifest path escapes the bottle")

        os.makedirs(target_dir, exist_ok=True)
        if (
            os.path.commonpath((bottle_root, os.path.realpath(target_dir)))
            != bottle_root
        ):
            raise OSError("OpenXR manifest path escapes the bottle")

        with open(source, "rb") as manifest:
            data = manifest.read(4097)
        if len(data) > 4096 or b"wineopenxr.dll" not in data:
            raise OSError("Invalid OpenXR manifest")

        target = os.path.join(target_dir, "wineopenxr64.json")
        if os.path.isfile(target):
            with open(target, "rb") as current:
                if current.read(4097) == data:
                    env.add("SODA_OPENXR_RUNTIME", "host")
                    return

        fd, temporary = tempfile.mkstemp(prefix=".wineopenxr-", dir=target_dir)
        try:
            with os.fdopen(fd, "wb") as manifest:
                manifest.write(data)
                manifest.flush()
                os.fsync(manifest.fileno())
            os.chmod(temporary, 0o644)
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)
        env.add("SODA_OPENXR_RUNTIME", "host")
    except OSError as error:
        logging.warning(f"Could not prepare Soda OpenXR: {error}")


def apply_fex_preferences(env: "WineEnv", runner_name: str, runner_path: str) -> None:
    if get_host_architecture() != "aarch64" or not runner_name.lower().startswith(
        "soda-"
    ):
        return

    config = os.path.join(runner_path, "share/fex-emu/Config.json")
    unixlib = os.path.join(runner_path, "lib/wine/aarch64-unix/libwow64fex.so")
    if not os.path.isfile(config) or not os.path.isfile(unixlib):
        return

    env.add("FEX_APP_CONFIG", config)
    env.add("FEX_APP_CONFIG_LOCATION", os.path.dirname(config))


def apply_identity_bridge(
    env: "WineEnv", runner_name: str, runner_path: str, bottle_path: str
) -> None:
    unixlib = "windows.security.authentication.onlineid.so"
    locations = (
        os.path.join(runner_path, "lib/wine/x86_64-unix", unixlib),
        os.path.join(runner_path, "lib64/wine/x86_64-unix", unixlib),
        os.path.join(runner_path, "lib/wine/i386-unix", unixlib),
        os.path.join(runner_path, "lib/wine/aarch64-unix", unixlib),
        os.path.join(runner_path, "lib64/wine/aarch64-unix", unixlib),
    )
    if not runner_name.lower().startswith("soda-") or not any(
        os.path.isfile(location) for location in locations
    ):
        return
    socket_path = start_identity_bridge(bottle_path)
    if socket_path:
        env.add("SODA_IDENTITY_BRIDGE_SOCKET", socket_path, override=True)
