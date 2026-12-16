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

import json
import os
import shutil
import tempfile
import uuid
from fcntl import LOCK_EX, LOCK_UN, flock
from pathlib import Path
from typing import Literal, TypedDict

from bottles.backend.utils.proc import ProcUtils
from bottles.backend.utils.steam import SteamUtils


class _MigrationMove(TypedDict):
    source: str
    destination: str
    temporary: str
    rollback_temporary: str


class _MigrationBackup(TypedDict):
    original: str
    backup: str


class _MigrationPlan(TypedDict):
    version: int
    phase: Literal["moving", "committed"]
    source_root: str
    source_entries: list[str]
    moves: list[_MigrationMove]
    backups: list[_MigrationBackup]
    copies: list[str]


class PrefixError(OSError):
    """A prefix cannot be used or migrated without losing data."""


_MIGRATION_JOURNAL = ".bottles-prefix-migration.json"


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


def _journal_relative(root: Path, path: Path) -> str:
    return str(path.relative_to(root))


def _new_move(root: Path, source: Path, destination: Path) -> _MigrationMove:
    token = uuid.uuid4().hex
    return {
        "source": _journal_relative(root, source),
        "destination": _journal_relative(root, destination),
        "temporary": _journal_relative(
            root, destination.with_name(f".{destination.name}.migration-{token}.tmp")
        ),
        "rollback_temporary": _journal_relative(
            root, source.with_name(f".{source.name}.migration-{token}.tmp")
        ),
    }


def _plan_merge(
    root: Path,
    source: Path,
    destination: Path,
    prefer_source: bool,
    plan: _MigrationPlan,
) -> None:
    if not os.path.lexists(destination):
        plan["moves"].append(_new_move(root, source, destination))
        return

    source_link = source.is_symlink()
    destination_link = destination.is_symlink()
    source_dir = source.is_dir() and not source_link
    destination_dir = destination.is_dir() and not destination_link

    if source_dir != destination_dir:
        if prefer_source:
            _plan_backup(root, destination, plan)
            plan["moves"].append(_new_move(root, source, destination))
        else:
            _plan_backup(root, source, plan)
        return

    if not source_dir:
        if prefer_source:
            _plan_backup(root, destination, plan)
            plan["moves"].append(_new_move(root, source, destination))
        else:
            _plan_backup(root, source, plan)
        return

    for entry in list(source.iterdir()):
        _plan_merge(root, entry, destination / entry.name, prefer_source, plan)


def _plan_backup(root: Path, path: Path, plan: _MigrationPlan) -> None:
    token = uuid.uuid4().hex
    backup = path.with_name(f".{path.name}.migration-{token}.bak")
    plan["backups"].append(
        {
            "original": _journal_relative(root, path),
            "backup": _journal_relative(root, backup),
        }
    )


def _write_journal(root: Path, plan: _MigrationPlan) -> None:
    journal_path = root / _MIGRATION_JOURNAL
    if journal_path.is_symlink():
        raise PrefixError(f"Refusing to use a linked migration journal: {journal_path}")
    descriptor, temporary = tempfile.mkstemp(dir=root, prefix=".prefix-migration-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(plan, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, journal_path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _journal_path(root: Path, relative: str, allow_root: bool = False) -> Path:
    candidate = Path(relative)
    if (
        candidate.is_absolute()
        or ".." in candidate.parts
        or (candidate == Path(".") and not allow_root)
    ):
        raise PrefixError("Prefix migration journal contains an unsafe path.")
    if candidate == Path("."):
        return root
    path = root / candidate
    for parent in path.parents:
        if parent == root:
            break
        if parent.is_symlink():
            raise PrefixError(
                f"Prefix migration journal traverses a symbolic link: {parent}"
            )
    return path


def _load_journal(root: Path) -> _MigrationPlan:
    journal_path = root / _MIGRATION_JOURNAL
    if journal_path.is_symlink():
        raise PrefixError(
            f"Refusing to read a linked migration journal: {journal_path}"
        )
    try:
        with journal_path.open(encoding="utf-8") as stream:
            raw_plan = json.load(stream)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise PrefixError(f"Cannot read prefix migration journal: {error}") from error
    if not isinstance(raw_plan, dict):
        raise PrefixError(f"Invalid prefix migration journal: {journal_path}")
    version = raw_plan.get("version")
    phase = raw_plan.get("phase")
    source_root = raw_plan.get("source_root")
    source_entries = raw_plan.get("source_entries")
    raw_moves = raw_plan.get("moves")
    raw_backups = raw_plan.get("backups")
    raw_copies = raw_plan.get("copies", [])
    if (
        version != 1
        or not isinstance(phase, str)
        or phase not in {"moving", "committed"}
        or not isinstance(source_root, str)
        or not isinstance(source_entries, list)
        or not all(
            isinstance(item, str)
            and item not in {"", ".", ".."}
            and Path(item).name == item
            for item in source_entries
        )
        or not isinstance(raw_moves, list)
        or not isinstance(raw_backups, list)
        or not isinstance(raw_copies, list)
        or not all(isinstance(item, str) for item in raw_copies)
    ):
        raise PrefixError(f"Invalid prefix migration journal: {journal_path}")

    moves: list[_MigrationMove] = []
    for move in raw_moves:
        if not isinstance(move, dict) or any(
            not isinstance(move.get(key), str)
            for key in ("source", "destination", "temporary", "rollback_temporary")
        ):
            raise PrefixError(
                f"Invalid move in prefix migration journal: {journal_path}"
            )
        moves.append(
            {
                "source": move["source"],
                "destination": move["destination"],
                "temporary": move["temporary"],
                "rollback_temporary": move["rollback_temporary"],
            }
        )

    backups: list[_MigrationBackup] = []
    for backup in raw_backups:
        if not isinstance(backup, dict) or any(
            not isinstance(backup.get(key), str) for key in ("original", "backup")
        ):
            raise PrefixError(
                f"Invalid backup in prefix migration journal: {journal_path}"
            )
        backups.append({"original": backup["original"], "backup": backup["backup"]})

    plan: _MigrationPlan = {
        "version": version,
        "phase": "moving" if phase == "moving" else "committed",
        "source_root": source_root,
        "source_entries": source_entries,
        "moves": moves,
        "backups": backups,
        "copies": raw_copies,
    }
    _journal_path(root, plan["source_root"], allow_root=True)
    for move in moves:
        for key in ("source", "destination", "temporary", "rollback_temporary"):
            _journal_path(root, move[key])
    for backup in backups:
        for key in ("original", "backup"):
            _journal_path(root, backup[key])
    for relative in raw_copies:
        _journal_path(root, relative)
    return plan


def _copy_entry(source: Path, destination: Path) -> None:
    if source.is_dir() and not source.is_symlink():
        shutil.copytree(source, destination, symlinks=True)
    else:
        shutil.copy2(source, destination, follow_symlinks=False)


def _move(source: Path, destination: Path, temporary: Path | None = None) -> None:
    try:
        os.rename(source, destination)
    except OSError:
        if temporary is None:
            temporary = destination.with_name(
                f".{destination.name}.migration-{uuid.uuid4().hex}.tmp"
            )
        try:
            _copy_entry(source, temporary)
            os.rename(temporary, destination)
        except OSError:
            if os.path.lexists(temporary):
                _remove(temporary)
            raise


def _restore_move(source: Path, destination: Path, temporary: Path) -> None:
    try:
        os.rename(source, destination)
    except OSError:
        if os.path.lexists(temporary):
            _remove(temporary)
        try:
            _copy_entry(source, temporary)
            os.rename(temporary, destination)
        except OSError:
            if os.path.lexists(temporary):
                _remove(temporary)
            raise
        _remove(source)


def _rollback_journal(root: Path, plan: _MigrationPlan) -> None:
    for move in reversed(plan["moves"]):
        source = _journal_path(root, move["source"])
        destination = _journal_path(root, move["destination"])
        temporary = _journal_path(root, move["temporary"])
        rollback_temporary = _journal_path(root, move["rollback_temporary"])
        if os.path.lexists(temporary):
            _remove(temporary)
        if os.path.lexists(source) and os.path.lexists(destination):
            _remove(destination)
        elif not os.path.lexists(source) and os.path.lexists(destination):
            _restore_move(destination, source, rollback_temporary)
        elif not os.path.lexists(source) and not os.path.lexists(destination):
            raise PrefixError(
                f"Cannot recover prefix migration; both paths are missing: {source}"
            )
        if os.path.lexists(rollback_temporary):
            _remove(rollback_temporary)

    for backup in reversed(plan["backups"]):
        original = _journal_path(root, backup["original"])
        saved = _journal_path(root, backup["backup"])
        if os.path.lexists(original) and os.path.lexists(saved):
            raise PrefixError(
                f"Cannot restore prefix migration backup without overwriting: {original}"
            )
        if not os.path.lexists(original) and os.path.lexists(saved):
            os.rename(saved, original)
        elif not os.path.lexists(original) and not os.path.lexists(saved):
            raise PrefixError(f"Prefix migration backup is missing: {saved}")


def _remove_empty_directories(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        return
    for entry in list(path.iterdir()):
        _remove_empty_directories(entry)
    try:
        path.rmdir()
    except OSError:
        pass


def _finish_committed_journal(root: Path, plan: _MigrationPlan) -> None:
    copies = plan["copies"]
    copy_paths = set(copies)
    for move in plan["moves"]:
        source = _journal_path(root, move["source"])
        destination = _journal_path(root, move["destination"])
        if not os.path.lexists(destination):
            raise PrefixError(
                f"Committed prefix migration destination is missing: {destination}"
            )
        if os.path.lexists(source) and move["source"] not in copy_paths:
            raise PrefixError(
                f"Unexpected source remains after prefix migration: {source}"
            )
    for relative in copies:
        source = _journal_path(root, relative)
        if os.path.lexists(source):
            _remove(source)
    for backup in plan["backups"]:
        saved = _journal_path(root, backup["backup"])
        if os.path.lexists(saved):
            _remove(saved)
    source_root = _journal_path(root, plan["source_root"], allow_root=True)
    for name in plan["source_entries"]:
        _remove_empty_directories(source_root / name)
    journal_path = root / _MIGRATION_JOURNAL
    journal_path.unlink()


def _recover_migration(root: Path) -> None:
    journal_path = root / _MIGRATION_JOURNAL
    if not os.path.lexists(journal_path):
        return
    plan = _load_journal(root)
    if plan["phase"] == "committed":
        _finish_committed_journal(root, plan)
    else:
        _rollback_journal(root, plan)
        journal_path.unlink()


def _migrate_entries(
    source: Path,
    destination: Path,
    prefer_source: bool,
    transaction_root: Path,
) -> None:
    root = Path(os.path.abspath(transaction_root))
    source = Path(os.path.abspath(source))
    destination = Path(os.path.abspath(destination))
    plan: _MigrationPlan = {
        "version": 1,
        "phase": "moving",
        "source_root": _journal_relative(root, source),
        "source_entries": [
            name for name in SteamUtils._PROTON_PREFIX_ENTRIES if name != "pfx"
        ],
        "moves": [],
        "backups": [],
        "copies": [],
    }
    for name in plan["source_entries"]:
        entry = source / name
        if os.path.lexists(entry):
            _plan_merge(root, entry, destination / name, prefer_source, plan)
    if not plan["moves"] and not plan["backups"]:
        for name in plan["source_entries"]:
            _remove_empty_directories(source / name)
        return

    _write_journal(root, plan)
    try:
        for backup in plan["backups"]:
            original = _journal_path(root, backup["original"])
            saved = _journal_path(root, backup["backup"])
            if os.path.lexists(saved):
                if os.path.lexists(original):
                    raise PrefixError(f"Migration backup path already exists: {saved}")
                continue
            os.rename(original, saved)

        for move in plan["moves"]:
            move_source = _journal_path(root, move["source"])
            move_destination = _journal_path(root, move["destination"])
            if os.path.lexists(move_source) and not os.path.lexists(move_destination):
                _move(
                    move_source,
                    move_destination,
                    _journal_path(root, move["temporary"]),
                )
            elif not os.path.lexists(move_source) and os.path.lexists(move_destination):
                continue
            elif os.path.lexists(move_source) and os.path.lexists(move_destination):
                raise PrefixError(
                    f"Both migration paths exist before moving: {move_source}"
                )
            else:
                raise PrefixError(f"Both migration paths are missing: {move_source}")

        plan["copies"] = [
            move["source"]
            for move in plan["moves"]
            if os.path.lexists(_journal_path(root, move["source"]))
        ]
        plan["phase"] = "committed"
        _write_journal(root, plan)
        _finish_committed_journal(root, plan)
    except OSError as error:
        try:
            _recover_migration(root)
        except OSError as recovery_error:
            raise PrefixError(
                f"Prefix migration failed ({error}) and recovery is incomplete "
                f"({recovery_error}); the journal is retained at {root / _MIGRATION_JOURNAL}"
            ) from error
        raise


def _remove(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink()
    else:
        shutil.rmtree(path)


def _repair_nested(pfx: Path, root: Path) -> None:
    """Flatten a nested ``pfx/pfx`` left by an older Bottles version."""
    nested = pfx / "pfx"
    if not os.path.lexists(nested):
        return
    if nested.is_symlink():
        nested.unlink()
        return
    if nested.is_dir():
        _migrate_entries(nested, pfx, prefer_source=False, transaction_root=root)
        try:
            nested.rmdir()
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
    lock_path = root / ".bottles-prefix-migration.lock"
    if lock_path.is_symlink():
        raise PrefixError(f"Refusing to use a linked migration lock: {lock_path}")
    with lock_path.open("a") as lock_file:
        flock(lock_file, LOCK_EX)
        try:
            return _ensure_layout_locked(root, proton)
        finally:
            flock(lock_file, LOCK_UN)


def _ensure_layout_locked(root: Path, proton: bool) -> Path:
    _recover_migration(Path(os.path.abspath(root)))
    pfx = root / "pfx"

    _drop_self_link(pfx, root)

    if proton:
        _refuse_linked_pfx(pfx)
        if os.path.lexists(pfx) and not pfx.is_dir():
            raise PrefixError(f"Proton pfx path is not a directory: {pfx}")
        pfx.mkdir(exist_ok=True)
        _repair_nested(pfx, root)
        _migrate_entries(root, pfx, prefer_source=False, transaction_root=root)
        return pfx

    if pfx.is_symlink():
        _refuse_linked_pfx(pfx)
    if pfx.is_dir():
        _repair_nested(pfx, root)
        _migrate_entries(pfx, root, prefer_source=True, transaction_root=root)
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
