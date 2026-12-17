from gettext import gettext as _
from pathlib import Path

from gi.repository import Gio, Gtk

from bottles.backend.umu import UMU_STORE_IDS
from bottles.frontend.utils.umu import get_umu_store_title

STORE_IDS = UMU_STORE_IDS
DEPENDENCY_TOOL_IDS = ("bottles", "winetricks")


def _store_labels():
    return tuple(
        _("None") if store == "none" else get_umu_store_title(store)
        for store in STORE_IDS
    )


def _store_title(store):
    return _store_labels()[STORE_IDS.index(store)]


def _dependency_tool_labels():
    return (_("Bottles Dependencies"), "Winetricks")


def _selected_id(combo, values):
    position = combo.get_selected()
    if position >= len(values):
        return values[0]
    return values[position]


def _select_id(combo, values, value):
    try:
        combo.set_selected(values.index(value))
    except ValueError:
        combo.set_selected(0)


def _windows_file_filters(title, patterns):
    filters = Gio.ListStore.new(Gtk.FileFilter)
    windows_filter = Gtk.FileFilter()
    windows_filter.set_name(title)
    for pattern in patterns:
        windows_filter.add_pattern(pattern)
    filters.append(windows_filter)
    return filters, windows_filter


def _validate_windows_file(path, allowed_suffixes):
    candidate = Path(path).expanduser()
    if not candidate.is_file():
        raise ValueError(_("The selected file does not exist."))

    suffix = candidate.suffix.casefold()
    if suffix not in allowed_suffixes:
        raise ValueError(_("The selected file type is not supported."))

    try:
        with candidate.open("rb") as stream:
            header = stream.read(8)
    except OSError as error:
        raise ValueError(_("The selected file cannot be read.")) from error

    signatures = {
        ".exe": b"MZ",
        ".msi": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
    }
    if not header.startswith(signatures[suffix]):
        raise ValueError(_("The selected file is not a valid Windows program."))
    return candidate.resolve()


def _proton_title(catalog, value):
    for choice in catalog.list_choices(include_unstable=True):
        if choice.value == value or choice.component_name == value:
            return choice.title
    return Path(value).name or value
