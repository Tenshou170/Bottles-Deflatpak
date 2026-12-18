# handoff.py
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
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
Single source of truth for XDG desktop, MIME, browser and URI handoff.

This module owns every piece of the bridge between a Wine prefix (possibly
inside Bottles' bubblewrap sandbox) and the host desktop session:

- the host environment variables copied through the Wine environment;
- the callback URI schemes that must reach the host desktop handler;
- the browser/opener names that Wine's winebrowser looks up on PATH;
- the generated POSIX sh browser handoff wrapper and its deployment;
- XDG MIME file associations and .desktop entry generation/management;
- document portal path resolution;
- opening a URI on the host from the Bottles process itself.
"""

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from glob import glob
from functools import lru_cache
from pathlib import Path
from typing import Optional

import icoextract  # type: ignore [import-untyped]
from gi.repository import GLib, Gio

from bottles.backend.globals import Paths
from bottles.backend.logger import Logger
from bottles.backend.models.config import BottleConfig
from bottles.backend.models.result import Result
from bottles.backend.params import APP_ID
from bottles.backend.state import SignalManager, Signals
from bottles.backend.utils.imagemagick import ImageMagickUtils

logging = Logger()

try:
    import gi

    gi.require_version("Xdp", "1.0")
    from gi.repository import Xdp

    portal = Xdp.Portal()
except (ImportError, ValueError, GLib.Error):
    Xdp = None
    portal = None
    logging.warning(
        "libportal (gi.repository.Xdp) not available — "
        "desktop entry creation will fall back to direct file writing."
    )


# --------------------------------------------------------------- constants
# Host environment variables saved by WineCommand.get_env() into
# BOTTLES_HOST_<name> and restored by the browser handoff wrapper.
HOST_ENV_VARIABLES = (
    "HOME",
    "USER",
    "USERNAME",
    "LOGNAME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "XDG_CONFIG_DIRS",
    "XDG_DATA_DIRS",
    "XDG_RUNTIME_DIR",
    "XDG_CURRENT_DESKTOP",
    "DESKTOP_SESSION",
    "XDG_SESSION_TYPE",
    "DBUS_SESSION_BUS_ADDRESS",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
)

# Callback schemes that return a login result to Bottles. They must reach the
# host desktop handler, never a browser binary. Keep in sync with
# data/com.usebottles.bottles.desktop.in.in.
IDENTITY_CALLBACK_SCHEME = "ms-appx-web"
CALLBACK_SCHEMES = (IDENTITY_CALLBACK_SCHEME, "bottles")

# Opener names used by Wine (winebrowser) and desktop launchers inside the
# prefix. They resolve to the handoff wrapper and then to host xdg-open.
WINE_OPENER_NAMES = ("winebrowser",)
OPENER_NAMES = (
    "xdg-open",
    "gio",
    "gnome-open",
    "kde-open",
    "kde-open5",
    "kfmclient",
)
OPENER_CALLERS = OPENER_NAMES + WINE_OPENER_NAMES

# Browser binary names invoked by URL handlers. They resolve to the handoff
# wrapper and then to the real host binary (or host xdg-open if missing).
BROWSER_NAMES = (
    "google-chrome",
    "google-chrome-stable",
    "google-chrome-beta",
    "google-chrome-unstable",
    "chromium",
    "chromium-browser",
    "brave",
    "brave-browser",
    "brave-bin",
    "brave-beta",
    "brave-beta-bin",
    "brave-nightly",
    "brave-nightly-bin",
    "brave-origin",
    "brave-origin-bin",
    "brave-origin-beta",
    "brave-origin-beta-bin",
    "brave-origin-nightly",
    "brave-origin-nightly-bin",
    "firefox",
    "firefox-developer-edition",
    "firefox-nightly",
    "firefox-esr",
    "firefox-bin",
    "vivaldi",
    "vivaldi-stable",
    "helium",
    "helium-browser",
    "zen-browser",
    "zen",
    "microsoft-edge",
    "microsoft-edge-stable",
    "microsoft-edge-beta",
    "microsoft-edge-dev",
    "opera",
    "opera-beta",
    "opera-developer",
    "epiphany",
    "midori",
    "floorp",
    "thorium-browser",
    "thorium",
    "librewolf",
    "waterfox",
)

# Every name deployed into the runner bin directories.
HELPER_BINARIES = OPENER_NAMES + BROWSER_NAMES
# In Paths.helpers, xdg-open is the wrapper file itself, so only the other
# names become symlinks.
HELPER_ALIASES = tuple(name for name in HELPER_BINARIES if name != "xdg-open")


def _shell_case_pattern(value: str) -> str:
    """Return a case-insensitive POSIX sh glob pattern for a literal string."""
    parts = []
    for character in value:
        if character.isalpha():
            parts.append(f"[{character.upper()}{character.lower()}]")
        else:
            parts.append(character)
    return "".join(parts)


def _host_restore_block() -> str:
    lines = []
    for variable in HOST_ENV_VARIABLES:
        lines.append(f'    {variable}="$BOTTLES_HOST_{variable}"')
        lines.append(
            f'    [ -n "${variable}" ] && export {variable} || unset {variable}'
        )
    return "\n".join(lines)


def _host_unset_block() -> str:
    lines = ["unset BOTTLES_HOST_ENV_VALID"]
    for variable in HOST_ENV_VARIABLES:
        lines.append(f"unset BOTTLES_HOST_{variable}")
    return "\n".join(lines)


def _callback_case_pattern() -> str:
    return "|".join(f"{_shell_case_pattern(scheme)}:*" for scheme in CALLBACK_SCHEMES)


def _opener_case_pattern() -> str:
    return "|".join(OPENER_CALLERS)


def _systemd_env_block() -> str:
    lines = ['    append_systemd_env PATH "$CLEAN_PATH"']
    for variable in HOST_ENV_VARIABLES:
        lines.append(
            f'    [ -n "${variable}" ] && append_systemd_env {variable} "${variable}"'
        )
    return "\n".join(lines)


@lru_cache(maxsize=1)
def _wrapper_template() -> str:
    return Path(__file__).with_name("handoff_wrapper.sh.in").read_text(encoding="utf-8")


def build_browser_handoff_wrapper() -> str:
    """
    Return the POSIX sh script deployed as the browser handoff wrapper.

    Wine prefixes resolve URL handlers through winebrowser, which shells
    out to xdg-open (or a browser binary by name). Inside Bottles those
    names resolve to this wrapper, which must hand the request over to
    the host desktop session without leaking the Wine/Proton environment:
    injected DLL overrides, Steam Runtime LD_LIBRARY_PATH and Vulkan
    layer variables abort sandboxed Chromium browsers (Brave, Vivaldi,
    Chromium, Edge, ...) on startup, and Wine's spoofed USER breaks
    D-Bus activation.

    Strategies, in order:
      1. FreeDesktop OpenURI portal over the session bus
      2. transient systemd --user unit over the session bus
      3. desktop session launchers (kstart, gio open)
      4. sanitized detached execution outside Bottles' sandbox only

    Strategies 1-2 are the important ones: they talk to the host session
    bus, so the browser is launched by the host session manager — outside
    the Wine process tree AND outside Bottles' bwrap namespace when the
    sandbox binds the bus socket (the browser then never runs inside the
    namespace, which is what aborts sandboxed Chromium browsers). When no
    host handoff is available, the wrapper fails inside Bottles' sandbox
    rather than starting a browser against a restricted profile. Outside
    the sandbox it may use a sanitized detached launch as a fallback.
    Failures are appended to $XDG_STATE_HOME/bottles/browser-handoff.log
    for diagnostics.
    """
    template = _wrapper_template()
    return (
        template.replace("@@HOST_RESTORE@@", _host_restore_block())
        .replace("@@HOST_UNSET@@", _host_unset_block())
        .replace("@@CALLBACK_CASE@@", _callback_case_pattern())
        .replace("@@OPENER_CASE@@", _opener_case_pattern())
        .replace("@@SYSTEMD_ENV@@", _systemd_env_block())
    )


def _ensure_symlink(link: str, target: str) -> None:
    try:
        if os.path.islink(link):
            if os.readlink(link) == target:
                return
            os.remove(link)
        elif os.path.isfile(link):
            os.remove(link)
        os.symlink(target, link)
    except OSError:
        pass


def _install_wrapper(target: str, content: str) -> bool:
    """Write the wrapper atomically, only when its content or mode changed."""
    try:
        current = None
        if os.path.isfile(target) and not os.path.islink(target):
            try:
                with open(target, encoding="utf-8") as existing:
                    current = existing.read()
            except OSError:
                current = None
        if current == content and os.access(target, os.X_OK):
            return True
        descriptor, temporary = tempfile.mkstemp(
            prefix=".xdg-open-", dir=os.path.dirname(target)
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.chmod(temporary, 0o755)
            os.replace(temporary, target)
        except OSError:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        return True
    except OSError:
        return False


def _remove_legacy_user_wrapper() -> None:
    """Remove the old ~/.local/bin copy, but only if Bottles wrote it."""
    legacy = os.path.expanduser("~/.local/bin/xdg-open")
    if not (os.path.isfile(legacy) or os.path.islink(legacy)):
        return
    try:
        with open(legacy, encoding="utf-8") as handle:
            head = handle.read(64)
        if head.startswith("#!/usr/bin/env sh") and any(
            marker in head
            for marker in ("Bottles", "Wine", "winebrowser", "Clean Wine", "handoff")
        ):
            os.remove(legacy)
            logging.info(
                "Removed legacy Bottles browser handoff wrapper from "
                "~/.local/bin/xdg-open."
            )
    except OSError:
        pass


def ensure_browser_helpers(runner_path: Optional[str] = None):
    """
    Deploy decoupled browser handoff and URL opener wrappers across helper
    directories and runner bin paths to ensure compatibility for Chrome,
    Brave, Chromium forks, and Firefox.

    The wrapper is written once into Paths.helpers and symlinked under the
    opener/browser names into every runner's bin directory, so Wine's
    winebrowser resolves it through PATH inside the prefix. ~/.local/bin
    is deliberately NOT touched: an earlier fork revision installed a copy
    there, which shadowed the user's real xdg-open system-wide; legacy
    copies left by that revision are removed on migration.
    """
    try:
        os.makedirs(Paths.helpers, exist_ok=True)
    except OSError:
        pass

    xdg_open_wrapper = os.path.join(Paths.helpers, "xdg-open")
    if not _install_wrapper(xdg_open_wrapper, build_browser_handoff_wrapper()):
        return

    # Link all binary aliases in the helpers directory.
    for bin_name in HELPER_ALIASES:
        _ensure_symlink(os.path.join(Paths.helpers, bin_name), xdg_open_wrapper)

    _remove_legacy_user_wrapper()

    target_dirs = []
    if runner_path and os.path.isdir(runner_path):
        for sub in ["bin", "files/bin"]:
            d = os.path.join(runner_path, sub)
            if os.path.isdir(d):
                target_dirs.append(d)

    if os.path.isdir(Paths.runners):
        for runner_dir in glob(f"{Paths.runners}/*/"):
            for sub in ["bin", "files/bin"]:
                d = os.path.join(runner_dir, sub)
                if os.path.isdir(d) and d not in target_dirs:
                    target_dirs.append(d)

    for target_dir in target_dirs:
        for bin_name in HELPER_BINARIES:
            _ensure_symlink(os.path.join(target_dir, bin_name), xdg_open_wrapper)


# ------------------------------------------------------------ host URI open
def open_uri_on_host(uri: str) -> bool:
    """Ask the host desktop session to open a URI with its default handler."""
    return bool(Gio.AppInfo.launch_default_for_uri(uri, None))


def open_uri_on_host_async(
    uri: str, callback: Optional[Callable[[bool], None]] = None
) -> None:
    """Open a URI on the host without blocking the caller."""

    def _finished(_source, result, _data):
        try:
            opened = bool(Gio.AppInfo.launch_default_for_uri_finish(result))
        except GLib.Error:
            opened = False
        if callback:
            callback(opened)

    Gio.AppInfo.launch_default_for_uri_async(uri, None, None, _finished, None)


def _load_xdp_gtk4():
    import gi

    gi.require_version("XdpGtk4", "1.0")
    from gi.repository import XdpGtk4

    return XdpGtk4


def open_uri_with_portal(parent, uri: str) -> bool:
    """Open a URI through the FreeDesktop OpenURI portal if available."""
    if portal is None or parent is None:
        return False
    try:
        xdp_gtk4 = _load_xdp_gtk4()
    except (ImportError, ValueError):
        return False
    try:
        portal_parent = xdp_gtk4.parent_new_gtk(parent)
        portal.open_uri(portal_parent, uri, Xdp.OpenUriFlags.NONE, None, None)
        return True
    except Exception:
        return False


# ------------------------------------------------------------- XDG MIME
def resolve_file_associations(value) -> tuple[list[str], list[str], list[str]]:
    if isinstance(value, str):
        candidates = [part for part in re.split(r"[\s,;]+", value) if part]
    elif isinstance(value, list):
        candidates = value
    else:
        candidates = []

    extensions = []
    mime_types = []
    invalid = []
    extension_pattern = re.compile(r"\.[a-z0-9][a-z0-9._+-]{0,31}")

    for candidate in candidates:
        if not isinstance(candidate, str):
            invalid.append(str(candidate))
            continue

        extension = candidate.strip().lower()
        if not extension.startswith("."):
            extension = f".{extension}"

        if (
            not extension_pattern.fullmatch(extension)
            or ".." in extension
            or extension.endswith(".")
        ):
            invalid.append(candidate)
            continue

        content_type, _uncertain = Gio.content_type_guess(f"file{extension}", None)
        mime_type = Gio.content_type_get_mime_type(content_type)
        if not mime_type or mime_type == "application/octet-stream":
            invalid.append(candidate)
            continue

        if extension not in extensions:
            extensions.append(extension)
        if mime_type not in mime_types:
            mime_types.append(mime_type)

    return extensions, mime_types, invalid


# ------------------------------------------------------- desktop entries
def quote_desktop_entry_exec_arg(value: str) -> str:
    value = validate_desktop_entry_value(value)
    value = value.replace("\\", "\\\\")
    for character in ('"', "`", "$"):
        value = value.replace(character, f"\\{character}")
    value = value.replace("%", "%%")
    return f'"{value}"'


def validate_desktop_entry_value(value) -> str:
    value = str(value or "")
    if re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError("desktop entry values cannot contain control characters")
    return value


def get_desktop_entry_exec(config, program: dict) -> str:
    umu_game = program.get("umu_game")
    if umu_game:
        return "{} umu run --game {}".format(
            "bottles-cli",
            quote_desktop_entry_exec_arg(umu_game),
        )

    _, mime_types, _ = resolve_file_associations(program.get("file_extensions", []))
    field_code = "%f" if mime_types else "%u"

    return "{} run -p {} -b {} -- {}".format(
        "bottles-cli",
        quote_desktop_entry_exec_arg(program.get("name", "")),
        quote_desktop_entry_exec_arg(config.get("Name", "")),
        field_code,
    )


def build_desktop_entry(
    config,
    program: dict,
    exec_cmd: str,
    icon_path: Optional[str] = None,
) -> str:
    _, mime_types, _ = resolve_file_associations(program.get("file_extensions", []))
    name = validate_desktop_entry_value(program.get("name", ""))
    executable = validate_desktop_entry_value(program.get("executable", ""))
    exec_cmd = validate_desktop_entry_value(exec_cmd)

    desktop_entry = GLib.KeyFile()
    group = "Desktop Entry"
    desktop_entry.set_string(group, "Exec", exec_cmd)
    desktop_entry.set_string(group, "Type", "Application")
    desktop_entry.set_boolean(group, "Terminal", False)
    desktop_entry.set_string(group, "Categories", "Game;")
    desktop_entry.set_string(group, "Comment", f"Launch {name} using Bottles.")
    wm_class = executable.lower()
    app_id = get_program_steam_app_id(config, program)
    if app_id:
        wm_class = f"steam_app_{app_id}"
    desktop_entry.set_string(group, "StartupWMClass", wm_class)
    if mime_types:
        desktop_entry.set_string(group, "MimeType", f"{';'.join(mime_types)};")
    if icon_path is not None:
        desktop_entry.set_string(group, "Name", name)
        desktop_entry.set_string(
            group,
            "Icon",
            validate_desktop_entry_value(icon_path),
        )
    return desktop_entry.to_data()[0]


def get_program_steam_app_id(config, program: dict) -> str:
    environments = (
        program.get("environment"),
        config.get("Environment_Variables"),
    )
    for environment in environments:
        if not isinstance(environment, dict):
            continue
        app_id = environment.get("SteamAppId")
        if isinstance(app_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,117}", app_id):
            return app_id

    return ""


def get_desktop_entry_id(config, program: dict):
    launcher_id = f"{config.get('Name')}.{program.get('name')}"
    return "{}.App_{}.desktop".format(
        APP_ID,
        GLib.compute_checksum_for_string(
            GLib.ChecksumType.SHA1,
            launcher_id,
            -1,
        ),
    )


def get_desktop_entry_filename(config, program: dict):
    safe_name = "".join(
        [c for c in (program.get("name") or "") if c.isalnum() or c in ("-", "_")]
    )
    safe_bottle = "".join(
        [c for c in (config.get("Name") or "") if c.isalnum() or c in ("-", "_")]
    )
    return f"bottles-{safe_bottle}-{safe_name}.desktop"


def is_missing_portal_entry_error(error: GLib.Error) -> bool:
    return error.matches(
        GLib.file_error_quark(), GLib.FileError.NOENT
    ) or error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_FOUND)


def is_cancelled_portal_error(error: GLib.Error) -> bool:
    return error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED)


def get_portal_desktop_entry_state(config, program: dict) -> Optional[bool]:
    if portal is None:
        return None
    desktop_entry_id = get_desktop_entry_id(config, program)
    try:
        portal.dynamic_launcher_get_desktop_entry(desktop_entry_id)
        return True
    except GLib.Error as error:
        if is_missing_portal_entry_error(error):
            return False
        logging.warning(
            f"Failed to query Dynamic Launcher entry {desktop_entry_id}: {error}"
        )
        return None


def get_manual_desktop_entry_paths(config, program: dict) -> tuple[str, list[str]]:
    desktop_entry_filename = get_desktop_entry_filename(config, program)
    applications_dir = os.path.expanduser("~/.local/share/applications")
    entry_paths = [os.path.join(applications_dir, desktop_entry_filename)]
    desktop_dir = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DESKTOP)
    if desktop_dir:
        entry_paths.append(os.path.join(desktop_dir, desktop_entry_filename))
    return applications_dir, entry_paths


def update_desktop_database(
    applications_dir: str, default_apps: Optional[dict] = None
) -> None:
    updater = shutil.which("update-desktop-database")
    if not updater:
        return

    try:
        result = subprocess.run(
            [updater, applications_dir],
            capture_output=True,
            check=False,
            text=True,
        )
        if result.returncode != 0:
            logging.warning(
                f"Failed to update the desktop database: {result.stderr.strip()}"
            )
            return

        for mime_type, app_info in (default_apps or {}).items():
            if app_info is None:
                continue
            if not app_info.set_as_default_for_type(mime_type):
                logging.warning(
                    f"Failed to preserve the default application for {mime_type}."
                )
    except OSError as error:
        logging.warning(f"Failed to update the desktop database: {error}")
    except GLib.Error as error:
        logging.warning(f"Failed to preserve a default application: {error}")


def remove_manual_desktop_entry(config, program: dict) -> bool:
    applications_dir, entry_paths = get_manual_desktop_entry_paths(config, program)
    application_removed = False
    success = True
    for entry_path in entry_paths:
        if not os.path.exists(entry_path):
            continue

        try:
            os.remove(entry_path)
            logging.info(f"Desktop entry removed: {entry_path}")
            if entry_path.startswith(applications_dir + os.sep):
                application_removed = True
        except OSError as error:
            success = False
            logging.warning(f"Failed to remove desktop entry {entry_path}: {error}")

    if application_removed:
        update_desktop_database(applications_dir)
    return success


def has_desktop_entry(config, program: dict) -> Optional[bool]:
    portal_state = get_portal_desktop_entry_state(config, program)
    if portal_state is True:
        return True

    _, entry_paths = get_manual_desktop_entry_paths(config, program)
    if any(os.path.exists(entry_path) for entry_path in entry_paths):
        return True
    return portal_state


def remove_desktop_entry(config, program: dict) -> bool:
    desktop_entry_id = get_desktop_entry_id(config, program)
    if portal is None:
        return remove_manual_desktop_entry(config, program)
    portal_state = get_portal_desktop_entry_state(config, program)
    if portal_state is False:
        # The portal has no launcher for this program: only a leftover
        # manual shortcut can be removed. When there is none either, the
        # removal is already done, which must count as success so that
        # removing a program without a desktop entry is not blocked.
        return remove_manual_desktop_entry(config, program)
    if portal_state is None:
        # The portal state could not be determined: fall back to a manual
        # shortcut and report that nothing was removed when there is none.
        _, entry_paths = get_manual_desktop_entry_paths(config, program)
        if not any(os.path.exists(entry_path) for entry_path in entry_paths):
            return False
        return remove_manual_desktop_entry(config, program)
    if portal_state:
        try:
            portal.dynamic_launcher_uninstall(desktop_entry_id)
            logging.info(f"Desktop entry removed: {desktop_entry_id}")
        except GLib.Error as error:
            if not is_missing_portal_entry_error(error):
                logging.warning(
                    f"Failed to remove desktop entry {desktop_entry_id}: {error}"
                )
                return False

    return remove_manual_desktop_entry(config, program)


def create_desktop_entry(
    config,
    program: dict,
    skip_icon: bool = False,
    custom_icon: str = "",
    callback: Callable[[Result], None] | None = None,
    on_created=None,
    on_failed=None,
    on_cancelled=None,
):
    """
    Create a desktop entry for the program.
    """
    icon = "com.usebottles.bottles-program"

    if not skip_icon and not custom_icon:
        from bottles.backend.wine.pathing import ProgramPathResolver

        icon = extract_icon(
            config,
            program.get("name") or "",
            ProgramPathResolver.source_path(program) or program.get("path") or "",
        )
    elif custom_icon:
        icon = custom_icon

    def notify(result: Result) -> None:
        if callback:
            callback(result)
            return
        SignalManager.send(Signals.DesktopEntryCreated, result)

    try:
        exec_cmd = get_desktop_entry_exec(config, program)
        portal_content = build_desktop_entry(config, program, exec_cmd)
    except ValueError as error:
        logging.error(f"Failed to create desktop entry: {error}")
        notify(Result(False, message=str(error)))
        if on_failed:
            on_failed()
        return

    def notify_created(method: str, paths=None, message: str = ""):
        data = {"method": method}
        if paths is not None:
            data["paths"] = paths
        notify(Result(True, data=data, message=message))
        if on_created:
            on_created()

    def notify_failed(message: str = "", method=None, paths=None):
        data = {}
        if method is not None:
            data["method"] = method
        if paths is not None:
            data["paths"] = paths
        notify(Result(False, data=data, message=message))
        if on_failed:
            on_failed()

    def create_manual_fallback(icon_path):
        """Create desktop entry manually when portal is unavailable."""
        filename = get_desktop_entry_filename(config, program)
        _, mime_types, _ = resolve_file_associations(program.get("file_extensions", []))
        default_apps = {
            mime_type: Gio.AppInfo.get_default_for_type(mime_type, False)
            for mime_type in mime_types
        }
        if icon_path == "com.usebottles.bottles-program":
            icon_path = APP_ID
        content = build_desktop_entry(
            config,
            program,
            exec_cmd,
            icon_path,
        )
        paths = []
        errors = []

        # Write to application menu (~/.local/share/applications)
        apps_dir = os.path.expanduser("~/.local/share/applications")
        apps_path = os.path.join(apps_dir, filename)
        try:
            os.makedirs(apps_dir, exist_ok=True)
            with open(apps_path, "w") as f:
                f.write(content)
            paths.append(apps_path)
            logging.info(f"Desktop entry created at {apps_path}")
            update_desktop_database(apps_dir, default_apps)
        except OSError as e:
            errors.append(str(e))
            logging.error(f"Failed to write desktop entry to applications: {e}")
            notify_failed("\n".join(errors), "manual", paths)
            return

        # Also write a shortcut to the desktop surface
        desktop_dir = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DESKTOP)
        if desktop_dir:
            desktop_path = os.path.join(desktop_dir, filename)
            try:
                with open(desktop_path, "w") as f:
                    f.write(content)
                # Mark executable so KDE/GNOME desktop shells will run it
                os.chmod(desktop_path, 0o755)
                paths.append(desktop_path)
                logging.info(f"Desktop shortcut created at {desktop_path}")
            except OSError as e:
                errors.append(str(e))
                logging.error(f"Failed to write desktop shortcut: {e}")

        notify_created("manual", paths, "\n".join(errors))

    if icon != "com.usebottles.bottles-program" and not os.path.exists(icon):
        logging.warning(f"Icon file not found: {icon}. Falling back to default.")
        icon = "com.usebottles.bottles-program"

    try:
        validate_desktop_entry_value(icon)
    except ValueError as error:
        logging.error(f"Failed to create desktop entry: {error}")
        notify_failed()
        return

    if portal is None:
        create_manual_fallback(icon)
        return

    portal_entry_state = get_portal_desktop_entry_state(config, program)
    if portal_entry_state is None:
        logging.warning("Could not determine the Dynamic Launcher state.")
        notify_failed()
        return

    def prepare_install_cb(self, result):
        # Handle portal preparation failure (e.g., KDE's broken implementation)
        try:
            ret = portal.dynamic_launcher_prepare_install_finish(result)
            if ret is None:
                logging.info("Dynamic Launcher portal request cancelled.")
                if on_cancelled:
                    on_cancelled()
                return
        except GLib.Error as e:
            if is_cancelled_portal_error(e):
                logging.info("Dynamic Launcher portal request cancelled.")
                if on_cancelled:
                    on_cancelled()
                return
            logging.warning(
                f"Dynamic Launcher portal preparation failed: {e}. "
                "Using the manual launcher when safe."
            )
            if portal_entry_state is False:
                create_manual_fallback(icon)
            else:
                notify_failed()
            return

        try:
            portal.dynamic_launcher_install(
                ret["token"],
                get_desktop_entry_id(config, program),
                portal_content,
            )
            if not remove_manual_desktop_entry(config, program):
                notify_failed()
                return
            notify_created("portal")
        except GLib.Error as e:
            logging.warning(
                f"Dynamic Launcher portal install failed: {e}. "
                "Using the manual launcher when safe."
            )
            if portal_entry_state is False:
                create_manual_fallback(icon)
            else:
                notify_failed()

    _icon = _get_portal_icon(icon)

    icon_v = Gio.BytesIcon.new(_icon.load_bytes()[0]).serialize()
    try:
        portal.dynamic_launcher_prepare_install(
            None,
            program.get("name"),
            icon_v,
            Xdp.LauncherType.APPLICATION,
            None,
            True,
            False,
            None,
            prepare_install_cb,
        )
    except GLib.Error as error:
        logging.warning(f"Dynamic Launcher portal request failed: {error}")
        if portal_entry_state is False:
            create_manual_fallback(icon)
        else:
            notify_failed()


# ------------------------------------------------------- icon helpers
def extract_icon(config: BottleConfig, program_name: str, program_path: str) -> str:
    from bottles.backend.utils.manager import ManagerUtils
    from bottles.backend.wine.winepath import WinePath

    winepath = WinePath(config)
    icon = "com.usebottles.bottles-program"
    bottle_icons_path = os.path.join(ManagerUtils.get_bottle_path(config), "icons")

    try:
        if winepath.is_windows(program_path):
            program_path = winepath.to_unix(program_path)

        ico_dest_temp = os.path.join(bottle_icons_path, f"_{program_name}.ico")
        ico_dest = os.path.join(bottle_icons_path, f"{program_name}.png")
        ico = icoextract.IconExtractor(program_path)
        os.makedirs(bottle_icons_path, exist_ok=True)

        if os.path.exists(ico_dest_temp):
            os.remove(ico_dest_temp)

        if os.path.exists(ico_dest):
            os.remove(ico_dest)

        ico.export_icon(ico_dest_temp)
        im = ImageMagickUtils(ico_dest_temp)
        im.convert(ico_dest)
        os.remove(ico_dest_temp)
        if is_png_image(ico_dest):
            icon = ico_dest
    except Exception as e:
        logging.error(f"Could not extract icon for {program_name}: {e}")

    return icon


def _get_portal_icon(icon: str) -> Gio.File:
    """Return a decodable Gio.File for the DynamicLauncher portal.

    Decode before handing the bytes to the portal: a malformed icon
    (e.g. an error page saved as .png) wedged portal backends
    mid-request and took down the whole portal session, killing
    every file picker on the desktop.
    """
    if icon == "com.usebottles.bottles-program":
        return Gio.File.new_for_uri(
            f"resource:/com/usebottles/bottles/icons/scalable/apps/{icon}.svg"
        )

    _icon = Gio.File.new_for_path(icon)
    try:
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        GdkPixbuf.Pixbuf.new_from_file(_icon.get_path())
    except Exception as e:
        logging.warning(
            f"Icon '{icon}' is not a decodable image ({e}). "
            "Falling back to the default Bottles icon."
        )
        return Gio.File.new_for_uri(
            "resource:/com/usebottles/bottles/icons/scalable/apps/"
            "com.usebottles.bottles-program.svg"
        )
    return _icon


def is_png_image(path: str) -> bool:
    try:
        with open(path, "rb") as image:
            return image.read(8) == b"\x89PNG\r\n\x1a\n"
    except OSError:
        return False


# ------------------------------------------------- document portal paths
def is_portal_document_path(path: str) -> bool:
    if not path:
        return False

    portal_root = f"/run/user/{os.getuid()}/doc"
    normalized = os.path.normpath(path)
    if normalized != path:
        return False

    try:
        if os.path.commonpath((portal_root, normalized)) != portal_root:
            return False
    except ValueError:
        return False

    relative_path = os.path.relpath(normalized, portal_root)
    if len(relative_path.split(os.sep)) < 2:
        return False

    return (
        os.path.isfile(normalized)
        and not os.path.islink(normalized)
        and os.path.realpath(normalized) == normalized
    )


def get_portal_host_path(path: str) -> Optional[str]:
    """Return the host path represented by a document portal path."""
    if not path or "/run/user/" not in path or "/doc/" not in path:
        return path

    def _to_str(value) -> str:
        if isinstance(value, bytes):
            raw = value
        elif isinstance(value, (list, tuple)):
            raw = bytes(value)
        else:
            return str(value)
        return raw.rstrip(b"\x00").decode("utf-8", "replace")

    try:
        documents = "org.freedesktop.portal.Documents"
        proxy = Gio.DBusProxy.new_sync(
            Gio.bus_get_sync(Gio.BusType.SESSION, None),
            Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES
            | Gio.DBusProxyFlags.DO_NOT_CONNECT_SIGNALS,
            None,
            documents,
            "/org/freedesktop/portal/documents",
            documents,
            None,
        )

        mount = _to_str(
            proxy.call_sync(
                "GetMountPoint", None, Gio.DBusCallFlags.NONE, -1, None
            ).unpack()[0]
        )
        if not mount or not path.startswith(mount + "/"):
            return None

        doc_id, _, remainder = path[len(mount) + 1 :].partition("/")

        hosts = proxy.call_sync(
            "GetHostPaths",
            GLib.Variant("(as)", ([doc_id],)),
            Gio.DBusCallFlags.NONE,
            -1,
            None,
        ).unpack()[0]
        if doc_id not in hosts:
            return None

        host = _to_str(hosts[doc_id])
        exported_name, _, nested_path = remainder.partition("/")
        if exported_name and os.path.basename(host) != exported_name:
            return None
        if nested_path:
            resolved = os.path.normpath(os.path.join(host, nested_path))
            if os.path.commonpath((host, resolved)) != os.path.normpath(host):
                return None
            return resolved
        return host
    except Exception as e:
        logging.warning(f"Could not resolve document portal path: {e}")
        return None


def resolve_portal_path(path: str) -> str:
    """
    Resolve a document portal path (/run/user/<uid>/doc/<id>/...) to its real
    host path through the Documents portal when the host path is accessible
    inside the sandbox. Returns the original path unchanged on any failure.
    """
    if not path or "/run/user/" not in path or "/doc/" not in path:
        return path

    resolved = get_portal_host_path(path)
    return resolved if resolved and os.path.exists(resolved) else path
