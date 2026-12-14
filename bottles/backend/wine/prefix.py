"""Prefix layout for Wine and Proton runners.

A bottle directory and a Wine prefix are two different things:

* a *bottle* is the folder Bottles owns (``~/.local/share/bottles/bottles/Name``);
* a *prefix* is the Wine tree (``drive_c``, ``system.reg``, ``dosdevices``…).

Proton keeps its tree under ``<bottle>/pfx`` (Steam calls this compatdata), a
plain Wine runner keeps it directly in ``<bottle>``. The layout must never
depend on symlinks between the two: a ``pfx`` link that points back at the
bottle, or a nested ``pfx/pfx``, makes Wine and tools walk in circles while the
real files stay in the other folder.

So this module:
detect where a Wine tree really is (``wine_tree``),
report it through ``PrefixLayout.tree``, whatever the configured runner,
*move* entries between the two layouts when the runner changes, never link them.
"""

import os
import shutil
from pathlib import Path

from bottles.backend.utils.proc import ProcUtils
from bottles.backend.utils.steam import SteamUtils


class PrefixError(OSError):
    """A prefix cannot be used or migrated without losing data."""


def has_wine_tree(path: str | Path) -> bool:
    """True when ``path`` holds a Wine tree, not just folders."""
    path = Path(path)
    return (path / "system.reg").is_file() or (path / "drive_c").is_dir()


def wine_tree(root: str | Path) -> Path | None:
    """Return the folder that holds the Wine tree, or None when there is none.

    Detection follows what is on disk, like Steam's compatdata and other
    launchers do: the ``pfx`` folder wins when it holds a tree, otherwise the
    bottle root does. Never trust only the runner name, because a bottle can be
    created by one runner and opened with the other.
    """
    root = Path(root)
    pfx = root / "pfx"
    pfx_is_dir = pfx.is_dir() and not pfx.is_symlink()

    if pfx_is_dir and has_wine_tree(pfx):
        return pfx
    if has_wine_tree(root):
        return root
    if pfx_is_dir and any(
        (root / marker).exists() for marker in SteamUtils._PROTON_PREFIX_ENTRIES
    ):
        # Proton wrote its markers but the tree is still missing or empty.
        return pfx
    return None


def _drop_self_link(pfx: Path, root: Path) -> None:
    """Remove a ``pfx`` link that points at its own bottle (a legacy loop)."""
    if not pfx.is_symlink():
        return
    if pfx.resolve(strict=False) == root.resolve(strict=False):
        pfx.unlink()


def _merge(
    source: Path,
    destination: Path,
    prefer_source: bool,
    moved: list[tuple[Path, Path]] | None = None,
) -> None:
    """Move ``source`` to ``destination``, merging folders.

    ``prefer_source`` picks the winner when both sides hold the same entry.
    Symlinks are moved as links and never followed, so a link that points back
    at an ancestor cannot be walked into. ``moved`` records every move so a
    failed migration can be undone.
    """
    if not os.path.lexists(destination):
        _move(source, destination)
        if moved is not None:
            moved.append((source, destination))
        return

    source_link = source.is_symlink()
    destination_link = destination.is_symlink()
    source_dir = source.is_dir() and not source_link
    destination_dir = destination.is_dir() and not destination_link

    if source_dir != destination_dir:
        if prefer_source:
            _remove(destination)
            _move(source, destination)
            if moved is not None:
                moved.append((source, destination))
            return
        _remove(source)
        return

    if not source_dir:
        if prefer_source:
            _remove(destination)
            _move(source, destination)
            if moved is not None:
                moved.append((source, destination))
        else:
            _remove(source)
        return

    for entry in list(source.iterdir()):
        _merge(entry, destination / entry.name, prefer_source, moved)
    try:
        source.rmdir()
    except OSError:
        pass


def _move(source: Path, destination: Path) -> None:
    try:
        os.rename(source, destination)
    except OSError:
        # Another filesystem: copy, then drop the source.
        if source.is_dir() and not source.is_symlink():
            shutil.copytree(source, destination, symlinks=True)
            shutil.rmtree(source)
        else:
            shutil.copy2(source, destination, follow_symlinks=False)
            source.unlink()


def _remove(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink()
    else:
        shutil.rmtree(path)


def _repair_nested(pfx: Path) -> None:
    """Flatten a nested ``pfx/pfx`` left by an older Bottles version."""
    nested = pfx / "pfx"
    if not os.path.lexists(nested):
        return
    if nested.is_symlink():
        nested.unlink()
        return
    if nested.is_dir():
        _migrate_entries(nested, pfx, prefer_source=False)
        try:
            nested.rmdir()
        except OSError:
            pass


def _migrate_entries(source: Path, destination: Path, prefer_source: bool) -> None:
    moved: list[tuple[Path, Path]] = []
    try:
        for name in SteamUtils._PROTON_PREFIX_ENTRIES:
            if name == "pfx":
                continue
            entry = source / name
            if not os.path.lexists(entry):
                continue
            _merge(entry, destination / name, prefer_source, moved)
    except OSError:
        _rollback(moved)
        raise


def _rollback(moved: list[tuple[Path, Path]]) -> None:
    """Put moved entries back where they were, newest move first."""
    for source, destination in reversed(moved):
        if os.path.lexists(source) or not os.path.lexists(destination):
            continue
        try:
            _move(destination, source)
        except OSError:
            pass


def _refuse_linked_pfx(pfx: Path) -> None:
    if pfx.is_symlink():
        raise PrefixError(
            f"Refusing to replace non-self Proton pfx link: {pfx}. "
            "Its prefix files must live inside the bottle."
        )


def migration_needed(root: str | Path, proton: bool) -> bool:
    """True when the tree has to move to match the runner."""
    detected = wine_tree(root)
    if detected is None:
        return False
    expected = Path(root) / "pfx" if proton else Path(root)
    return detected != expected


def is_prefix_in_use(root: str | Path) -> bool:
    """True when a Wine process still uses the prefix in ``root``."""
    root = Path(root)
    candidates = {root, root / "pfx"}
    for candidate in candidates:
        if ProcUtils.get_by_env(f"WINEPREFIX={candidate}"):
            return True
    return False


def ensure_layout(root: str | Path, proton: bool) -> Path:
    """Create the layout for the runner and return the Wine tree path.

    Proton bottles get ``<root>/pfx``, Wine bottles use ``<root>`` itself.
    Existing files are moved, never linked. A tree found in the other place is
    migrated, so a bottle that was created with one runner keeps working after
    a runner change.
    """
    root = Path(root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    pfx = root / "pfx"

    _drop_self_link(pfx, root)

    if proton:
        _refuse_linked_pfx(pfx)
        if os.path.lexists(pfx) and not pfx.is_dir():
            raise PrefixError(f"Proton pfx path is not a directory: {pfx}")
        pfx.mkdir(exist_ok=True)
        _repair_nested(pfx)
        _migrate_entries(root, pfx, prefer_source=False)
        return pfx

    if pfx.is_symlink():
        _refuse_linked_pfx(pfx)
    if pfx.is_dir():
        _repair_nested(pfx)
        _migrate_entries(pfx, root, prefer_source=True)
        try:
            pfx.rmdir()
        except OSError:
            pass
    return root


class PrefixLayout:
    """The prefix shape a bottle has, or should have, for its runner."""

    def __init__(self, bottle_path: str | Path, proton: bool = False):
        self.bottle_path = Path(bottle_path)
        self._proton = proton

    @classmethod
    def for_runner(
        cls, bottle_path: str | Path, runner_path: str, proton: bool | None = None
    ) -> "PrefixLayout":
        if proton is None:
            proton = SteamUtils.is_proton(runner_path)
        return cls(bottle_path, proton)

    @classmethod
    def detect(cls, bottle_path: str | Path) -> "PrefixLayout":
        """Build a layout from what is on disk, ignoring the configured runner."""
        root = Path(bottle_path)
        return cls(root, proton=wine_tree(root) == root / "pfx")

    @property
    def root(self) -> Path:
        return self.bottle_path

    @property
    def is_proton(self) -> bool:
        return self._proton

    @property
    def expected_tree(self) -> Path:
        """Where this runner keeps its tree, whether it exists yet or not."""
        return self.root / "pfx" if self._proton else self.root

    @property
    def tree(self) -> Path:
        """Where the Wine tree really is; falls back to the expected place."""
        return wine_tree(self.root) or self.expected_tree

    @property
    def prefix_path(self) -> Path:
        """The folder Wine must receive as ``WINEPREFIX``."""
        return self.tree

    @property
    def profile_user(self) -> str | None:
        return "steamuser" if self._proton else None

    @property
    def needs_migration(self) -> bool:
        """True when the tree sits in the other layout."""
        return migration_needed(self.root, self._proton)

    def is_in_use(self) -> bool:
        """True when a Wine process still uses this bottle's prefix."""
        return is_prefix_in_use(self.root)

    def prepare(self) -> Path:
        """Create or migrate the layout and return the tree path."""
        return ensure_layout(self.root, proton=self._proton)

    def after_template(self) -> Path:
        """Normalise the layout after a template was unpacked into the bottle."""
        return self.prepare()

    def flatten(self) -> Path:
        """Move the tree to the bottle root (used when leaving Proton)."""
        return ensure_layout(self.root, proton=False)
