import fnmatch
import json
import logging
import os
import shutil
import stat
import tempfile
import time
import zlib
from concurrent.futures import CancelledError
from contextlib import contextmanager
from fcntl import LOCK_EX, LOCK_NB, LOCK_UN, flock
from threading import Lock
from typing import ClassVar

from bottles.fvs.blake3 import hexdigest
from bottles.fvs.exceptions import (
    FVSNothingToCommit,
    FVSNothingToRestore,
    FVSStateNotFound,
)
from bottles.fvs.legacy import import_fvs1, import_fvs2, import_legacy_states

logger = logging.getLogger(__name__)

DEFAULT_BLOCK_SIZE = 1024 * 1024
NATIVE_DIR = ".bottles-snapshots"
LEGACY_DIR = ".fvs2"
_NATIVE_BLOCK_MAGIC = b"BTSZ"
_INTERNAL_PATHS = {NATIVE_DIR, LEGACY_DIR, ".fvs", "states"}
_MAX_BLOCK_SIZE = 64 * 1024 * 1024


class FVSRepo:
    _REPO_LOCKS: ClassVar[dict] = {}
    _REPO_LOCKS_LOCK: ClassVar[Lock] = Lock()

    def __init__(
        self,
        repo_path: str,
        use_compression: bool = False,
        no_init: bool = False,
        block_size: int = DEFAULT_BLOCK_SIZE,
    ):
        self._repo_path = os.path.realpath(repo_path)
        if not os.path.isdir(self._repo_path):
            raise FileNotFoundError(self._repo_path)
        if block_size <= 0 or block_size > _MAX_BLOCK_SIZE:
            raise ValueError(f"Invalid snapshot block size: {block_size}")
        self._meta_path = os.path.join(self._repo_path, NATIVE_DIR)
        self._use_compression = use_compression
        self._block_size = block_size
        self._lock = self._get_repo_lock(self._repo_path)

        self.__states = {}
        self.__active_state_id = None
        self.__active_branch = None
        self.__branches = []
        self.__has_no_states = True
        self.__dirty = False
        self.__changed_files = 0

        if not no_init:
            self._init_repo()
        self._refresh()

    @contextmanager
    def _commit_lock(self, cancel_event=None):
        lock_path = os.path.join(self._meta_path, "lock")
        descriptor = os.open(
            lock_path,
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(descriptor, "a+") as lock_file:
            try:
                while True:
                    try:
                        flock(lock_file, LOCK_EX | LOCK_NB)
                        break
                    except BlockingIOError:
                        if cancel_event and cancel_event.is_set():
                            raise CancelledError
                        time.sleep(0.1)
                yield
            finally:
                flock(lock_file, LOCK_UN)

    @classmethod
    def _get_repo_lock(cls, repo_path):
        repo_path = os.path.realpath(repo_path)
        with cls._REPO_LOCKS_LOCK:
            return cls._REPO_LOCKS.setdefault(repo_path, Lock())

    @staticmethod
    def _sync_directory(path):
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @classmethod
    def _write_atomic(cls, path, data, mode=0o644):
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=".bottles-write-", dir=directory
        )
        try:
            with os.fdopen(descriptor, "wb") as target:
                target.write(data)
                target.flush()
                os.fchmod(target.fileno(), mode)
                os.fsync(target.fileno())
            os.replace(temporary, path)
            cls._sync_directory(directory)
        finally:
            try:
                os.remove(temporary)
            except FileNotFoundError:
                pass

    @staticmethod
    def _write_block_atomic(path, data):
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=".bottles-block-", dir=directory
        )
        try:
            with os.fdopen(descriptor, "wb") as target:
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, path)
        finally:
            try:
                os.remove(temporary)
            except FileNotFoundError:
                pass

    @classmethod
    def _write_json(cls, path, value):
        data = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        cls._write_atomic(path, data + b"\n")

    @staticmethod
    def _read_json(path):
        with open(path, "rb") as source:
            return json.load(source)

    def _init_repo(self):
        if os.path.lexists(self._meta_path):
            self._validate_native_store()
            return

        legacy_path = os.path.join(self._repo_path, LEGACY_DIR)
        if os.path.exists(legacy_path):
            self._import_fvs2()
            return

        if os.path.exists(os.path.join(self._repo_path, "states", "states.yml")):
            try:
                self._import_legacy_store(import_legacy_states, "states/states.yml")
            except Exception as error:
                logger.warning(
                    "Could not import legacy snapshots from states/states.yml: %s",
                    error,
                )
            return

        if os.path.exists(os.path.join(self._repo_path, ".fvs")):
            try:
                self._import_legacy_store(import_fvs1, ".fvs")
            except Exception as error:
                logger.warning(
                    "Could not import legacy FVS v1 snapshots from .fvs: %s",
                    error,
                )
            return

        self._initialize_native_store()

    def _initialize_native_store(self):
        temporary = tempfile.mkdtemp(
            prefix=".bottles-snapshots-init-",
            dir=self._repo_path,
        )
        try:
            blocks = os.path.join(temporary, "blocks")
            commits = os.path.join(temporary, "commits")
            refs = os.path.join(temporary, "refs")
            refs_heads = os.path.join(refs, "heads")
            for directory in (blocks, commits, refs_heads):
                os.makedirs(directory)
            self._write_json(
                os.path.join(temporary, "config.json"),
                {
                    "format": 1,
                    "block_size": self._block_size,
                    "compression": self._use_compression,
                },
            )
            self._write_atomic(os.path.join(refs_heads, "main"), b"\n")
            self._write_json(
                os.path.join(temporary, "HEAD.json"),
                {"type": "branch", "name": "main"},
            )
            self._write_atomic(os.path.join(temporary, "lock"), b"")
            for directory in (blocks, commits, refs_heads, refs, temporary):
                self._sync_directory(directory)
            try:
                os.rename(temporary, self._meta_path)
            except OSError:
                if not os.path.isdir(self._meta_path):
                    raise
                self._validate_native_store()
            else:
                self._sync_directory(self._repo_path)
        finally:
            if os.path.isdir(temporary):
                shutil.rmtree(temporary)

    def _import_fvs2(self):
        self._import_legacy_store(import_fvs2, LEGACY_DIR)

    def _import_legacy_store(self, importer, source):
        temporary = tempfile.mkdtemp(
            prefix=".bottles-snapshots-import-",
            dir=self._repo_path,
        )
        try:
            blocks = os.path.join(temporary, "blocks")
            commits_path = os.path.join(temporary, "commits")
            refs_path = os.path.join(temporary, "refs", "heads")
            os.makedirs(blocks)
            os.makedirs(commits_path)
            os.makedirs(refs_path)

            def store_block(data):
                block_id = hexdigest(data)
                destination = os.path.join(blocks, block_id)
                if os.path.exists(destination):
                    return block_id
                encoded = data
                if self._use_compression:
                    compressed = zlib.compress(data, level=6)
                    if len(compressed) < len(data) or data.startswith(
                        _NATIVE_BLOCK_MAGIC
                    ):
                        encoded = _NATIVE_BLOCK_MAGIC + compressed
                self._write_block_atomic(destination, encoded)
                return block_id

            imported = importer(
                self._repo_path,
                store_block,
                lambda block_id: os.path.exists(os.path.join(blocks, block_id)),
            )
            self._sync_directory(blocks)
            for commit in imported["commits"]:
                self._write_json(
                    os.path.join(commits_path, f"{commit['id']}.json"),
                    commit,
                )
            for branch, state_id in imported["branches"].items():
                self._validate_branch_name(branch)
                self._write_atomic(
                    os.path.join(refs_path, branch),
                    f"{state_id}\n".encode(),
                )
            self._write_json(
                os.path.join(temporary, "HEAD.json"),
                imported["head"],
            )
            self._write_json(
                os.path.join(temporary, "config.json"),
                {
                    "format": 1,
                    "block_size": self._block_size,
                    "compression": self._use_compression,
                    "imported_from": source,
                },
            )
            self._write_atomic(os.path.join(temporary, "lock"), b"")
            self._sync_directory(os.path.join(temporary, "refs"))
            self._sync_directory(temporary)
            try:
                os.rename(temporary, self._meta_path)
            except OSError:
                if not os.path.isdir(self._meta_path):
                    raise
                self._read_json(os.path.join(self._meta_path, "config.json"))
            else:
                self._sync_directory(self._repo_path)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        if os.path.isdir(temporary):
            shutil.rmtree(temporary)

    @staticmethod
    def _validate_path(path):
        if not isinstance(path, str) or not path or "\0" in path:
            raise ValueError(f"Invalid snapshot path: {path!r}")
        normalized = path.replace("\\", "/")
        parts = normalized.split("/")
        if (
            normalized.startswith("/")
            or any(part in ("", ".", "..") for part in parts)
            or parts[0] in _INTERNAL_PATHS
        ):
            raise ValueError(f"Unsafe snapshot path: {path!r}")
        return normalized

    @staticmethod
    def _validate_branch_name(branch_name):
        if (
            not isinstance(branch_name, str)
            or not branch_name
            or branch_name in (".", "..")
            or ".." in branch_name
            or "/" in branch_name
            or "\\" in branch_name
            or any(ord(char) < 32 for char in branch_name)
        ):
            raise ValueError("Invalid branch name")

    def _validate_native_store(self):
        if os.path.islink(self._meta_path) or not os.path.isdir(self._meta_path):
            raise ValueError("Native snapshot metadata must be a real directory")
        for relative in ("blocks", "commits", "refs", os.path.join("refs", "heads")):
            path = os.path.join(self._meta_path, relative)
            if os.path.islink(path) or not os.path.isdir(path):
                raise ValueError(f"Invalid native snapshot directory: {relative}")
        config = self._read_json(os.path.join(self._meta_path, "config.json"))
        if not isinstance(config, dict) or config.get("format") != 1:
            raise RuntimeError("Unsupported native snapshot repository format")

    @staticmethod
    def _is_state_id(state_id):
        return (
            isinstance(state_id, str)
            and len(state_id) == 64
            and all(char in "0123456789abcdef" for char in state_id)
        )

    def _is_ignored(self, path, patterns):
        parts = path.split("/")
        return any(
            part in _INTERNAL_PATHS
            or part.startswith(
                (".bottles-snapshots-import-", ".bottles-snapshots-init-")
            )
            for part in parts
        ) or any(
            fnmatch.fnmatchcase(path, pattern)
            for pattern in patterns or ()
            if isinstance(pattern, str)
        )

    def _put_block(self, data):
        block_id = hexdigest(data)
        destination = os.path.join(self._meta_path, "blocks", block_id)
        if os.path.exists(destination):
            self._read_block(block_id)
            return block_id
        encoded = data
        if self._use_compression:
            compressed = zlib.compress(data, level=6)
            if len(compressed) < len(data) or data.startswith(_NATIVE_BLOCK_MAGIC):
                encoded = _NATIVE_BLOCK_MAGIC + compressed
        self._write_block_atomic(destination, encoded)
        return block_id

    def _read_block(self, block_id):
        if (
            not isinstance(block_id, str)
            or len(block_id) != 64
            or any(char not in "0123456789abcdef" for char in block_id)
        ):
            raise ValueError(f"Invalid snapshot block id: {block_id!r}")
        path = os.path.join(self._meta_path, "blocks", block_id)
        if os.path.getsize(path) > _MAX_BLOCK_SIZE:
            raise ValueError(
                f"Snapshot block exceeds the supported size limit: {block_id}"
            )
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as source:
            stored = source.read(_MAX_BLOCK_SIZE + 1)
        if len(stored) > _MAX_BLOCK_SIZE:
            raise ValueError(
                f"Snapshot block exceeds the supported size limit: {block_id}"
            )
        if hexdigest(stored) == block_id:
            return stored
        if stored.startswith(_NATIVE_BLOCK_MAGIC):
            try:
                decoder = zlib.decompressobj()
                data = decoder.decompress(
                    stored[len(_NATIVE_BLOCK_MAGIC) :],
                    _MAX_BLOCK_SIZE + 1,
                )
            except zlib.error as error:
                raise ValueError(f"Corrupt snapshot block: {block_id}") from error
            if (
                len(data) > _MAX_BLOCK_SIZE
                or decoder.unconsumed_tail
                or decoder.unused_data
                or not decoder.eof
            ):
                raise ValueError(f"Invalid compressed snapshot block: {block_id}")
        else:
            data = stored
        if hexdigest(data) != block_id:
            raise ValueError(f"Snapshot block failed BLAKE3 verification: {block_id}")
        return data

    def _scan_files(
        self,
        ignore=None,
        task_id=None,
        cancel_event=None,
        store_blocks=True,
    ):
        entries = []
        for directory, subdirectories, filenames in os.walk(
            self._repo_path,
            topdown=True,
            followlinks=False,
        ):
            relative_directory = os.path.relpath(directory, self._repo_path)
            if relative_directory == ".":
                relative_directory = ""
            kept_directories = []
            for name in sorted(subdirectories):
                relative = (
                    os.path.join(relative_directory, name)
                    if relative_directory
                    else name
                )
                relative = relative.replace(os.sep, "/")
                if self._is_ignored(relative, ignore):
                    continue
                relative = self._validate_path(relative)
                full_path = os.path.join(directory, name)
                info = os.lstat(full_path)
                if stat.S_ISLNK(info.st_mode):
                    entries.append(self._entry_for_special(relative, full_path, info))
                else:
                    if not stat.S_ISDIR(info.st_mode):
                        raise ValueError(f"Unsupported filesystem entry: {relative}")
                    entries.append(self._entry_for_directory(relative, info))
                    kept_directories.append(name)
            subdirectories[:] = kept_directories

            for name in sorted(filenames):
                relative = (
                    os.path.join(relative_directory, name)
                    if relative_directory
                    else name
                )
                relative = relative.replace(os.sep, "/")
                if self._is_ignored(relative, ignore):
                    continue
                relative = self._validate_path(relative)
                full_path = os.path.join(directory, name)
                info = os.lstat(full_path)
                if stat.S_ISREG(info.st_mode):
                    entry = self._entry_for_file(
                        relative,
                        full_path,
                        info,
                        task_id,
                        cancel_event,
                        store_blocks,
                    )
                else:
                    entry = self._entry_for_special(relative, full_path, info)
                entries.append(entry)
        return sorted(entries, key=lambda entry: entry["path"])

    @staticmethod
    def _entry_for_directory(path, info):
        return {
            "path": path,
            "kind": "dir",
            "mode": stat.S_IMODE(info.st_mode),
            "size": 0,
            "mtime_ns": info.st_mtime_ns,
            "link": "",
            "blocks": [],
            "block_sizes": [],
        }

    @staticmethod
    def _entry_for_special(path, full_path, info):
        if stat.S_ISLNK(info.st_mode):
            kind = "symlink"
            link = os.readlink(full_path)
        elif stat.S_ISFIFO(info.st_mode):
            kind = "fifo"
            link = ""
        else:
            raise ValueError(f"Unsupported filesystem entry: {path}")
        return {
            "path": path,
            "kind": kind,
            "mode": stat.S_IMODE(info.st_mode),
            "size": 0,
            "mtime_ns": info.st_mtime_ns,
            "link": link,
            "blocks": [],
            "block_sizes": [],
        }

    def _entry_for_file(
        self,
        path,
        full_path,
        info,
        task_id,
        cancel_event,
        store_blocks,
    ):
        from bottles.backend.state import TaskManager

        block_ids = []
        block_sizes = []
        descriptor = os.open(full_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            with os.fdopen(descriptor, "rb") as source:
                actual_info = os.fstat(source.fileno())
                if not stat.S_ISREG(actual_info.st_mode):
                    raise ValueError(f"File changed type while snapshotting: {path}")
                while True:
                    if cancel_event and cancel_event.is_set():
                        raise CancelledError
                    data = source.read(self._block_size)
                    if not data:
                        break
                    block_ids.append(
                        self._put_block(data) if store_blocks else hexdigest(data)
                    )
                    block_sizes.append(len(data))
                info = actual_info
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            raise
        if task_id:
            task = TaskManager.get(task_id)
            if task:
                task.subtitle = path
        return {
            "path": path,
            "kind": "file",
            "mode": stat.S_IMODE(info.st_mode),
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "link": "",
            "blocks": block_ids,
            "block_sizes": block_sizes,
        }

    def _head(self):
        return self._read_json(os.path.join(self._meta_path, "HEAD.json"))

    def _read_ref(self, branch):
        self._validate_branch_name(branch)
        path = os.path.join(self._meta_path, "refs", "heads", branch)
        if os.path.islink(path) or not os.path.isfile(path):
            raise ValueError(f"Invalid native snapshot branch reference: {branch}")
        with open(path, "r", encoding="utf-8") as source:
            return source.read().strip()

    def _active_id(self, head=None):
        head = head or self._head()
        if head.get("type") == "branch":
            branch = head.get("name", "")
            self._validate_branch_name(branch)
            return self._read_ref(branch)
        if head.get("type") == "commit":
            return head.get("id", "")
        raise ValueError("Invalid native snapshot HEAD")

    def _commit_path(self, state_id):
        return os.path.join(self._meta_path, "commits", f"{state_id}.json")

    def _load_commit(self, state_id):
        path = self._commit_path(state_id)
        if not os.path.isfile(path):
            raise FVSStateNotFound(state_id)
        commit = self._read_json(path)
        if commit.get("id") != state_id or not isinstance(commit.get("files"), list):
            raise ValueError(f"Invalid native snapshot metadata: {state_id}")
        return commit

    def _resolve_state(self, state_id):
        state_id = str(state_id)
        if not state_id:
            raise FVSStateNotFound(state_id)
        available = list(self.__states)
        matches = [key for key in available if key.startswith(state_id)]
        if len(matches) == 1:
            return matches[0]
        raise FVSStateNotFound(state_id)

    def commit(
        self,
        message: str,
        ignore: list | None = None,
        task_id: str | None = None,
        cancel_event=None,
    ):
        """Create a snapshot without refreshing cached state properties."""
        if cancel_event and cancel_event.is_set():
            raise CancelledError
        with self._lock, self._commit_lock(cancel_event):
            files = self._scan_files(ignore, task_id, cancel_event)
            head = self._head()
            active_id = self._active_id(head)
            if active_id:
                previous = self._load_commit(active_id)
                if files == previous["files"]:
                    raise FVSNothingToCommit()
            if cancel_event and cancel_event.is_set():
                raise CancelledError
            timestamp = int(time.time())
            created_ns = time.time_ns()
            document = {
                "format": 1,
                "time_utc": timestamp,
                "created_ns": created_ns,
                "message": str(message),
                "files": files,
            }
            encoded = json.dumps(
                document,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            state_id = hexdigest(encoded)
            document["id"] = state_id
            self._sync_directory(os.path.join(self._meta_path, "blocks"))
            self._write_json(self._commit_path(state_id), document)
            if head.get("type") == "branch":
                branch = head.get("name")
                self._validate_branch_name(branch)
                self._write_atomic(
                    os.path.join(self._meta_path, "refs", "heads", branch),
                    f"{state_id}\n".encode(),
                )
            else:
                self._write_json(
                    os.path.join(self._meta_path, "HEAD.json"),
                    {"type": "commit", "id": state_id},
                )

    def restore_state(
        self,
        state_id: str,
        ignore: list | None = None,
        reset: bool = True,
        task_id: str | None = None,
    ):
        from bottles.backend.state import TaskManager

        with self._lock, self._commit_lock():
            resolved_id = self._resolve_state(state_id)
            commit = self._load_commit(resolved_id)
            target = {}
            for entry in commit["files"]:
                if not isinstance(entry, dict):
                    raise TypeError("Invalid native snapshot file entry")
                path = self._validate_path(entry.get("path"))
                if self._is_ignored(path, ignore):
                    continue
                if path in target:
                    raise ValueError(f"Duplicate path in snapshot: {path}")
                kind = entry.get("kind")
                if kind not in ("file", "dir", "symlink", "fifo"):
                    raise ValueError(f"Invalid snapshot entry kind for {path}")
                if kind == "symlink" and not isinstance(entry.get("link"), str):
                    raise ValueError(f"Invalid snapshot symlink target for {path}")
                target[path] = entry
            for path, entry in target.items():
                parts = path.split("/")
                for index in range(1, len(parts)):
                    parent = "/".join(parts[:index])
                    if parent in target and target[parent]["kind"] != "dir":
                        raise ValueError(
                            f"Non-directory snapshot entry is a parent of {path!r}"
                        )
                if entry["kind"] == "file":
                    block_ids = entry.get("blocks")
                    block_sizes = entry.get("block_sizes")
                    if (
                        not isinstance(block_ids, list)
                        or not isinstance(block_sizes, list)
                        or len(block_ids) != len(block_sizes)
                        or any(
                            not isinstance(size, int) or size < 0
                            for size in block_sizes
                        )
                        or sum(block_sizes) != entry.get("size")
                    ):
                        raise ValueError(f"Invalid snapshot block metadata for {path}")
                    for block_id, block_size in zip(block_ids, block_sizes):
                        if len(self._read_block(block_id)) != block_size:
                            raise ValueError(f"Snapshot block size mismatch for {path}")
                elif entry.get("blocks") or entry.get("block_sizes"):
                    raise ValueError(f"Unexpected data blocks for {path}")
            current = {
                entry["path"]: entry
                for entry in self._scan_files(
                    ignore,
                    task_id,
                    store_blocks=False,
                )
            }
            if current == target:
                raise FVSNothingToRestore()

            if reset:
                remove_paths = [
                    path
                    for path, entry in current.items()
                    if (path in target and target[path]["kind"] != entry["kind"])
                    or (path not in target and entry["kind"] != "dir")
                ]
                for path in sorted(
                    remove_paths,
                    key=lambda value: value.count("/"),
                    reverse=True,
                ):
                    self._remove_path(path)

            directory_entries = []
            for path, entry in sorted(
                target.items(),
                key=lambda item: (item[0].count("/"), item[0]),
            ):
                if task_id:
                    task = TaskManager.get(task_id)
                    if task:
                        task.subtitle = path
                full_path = os.path.join(self._repo_path, *path.split("/"))
                self._ensure_parent(path)
                kind = entry["kind"]
                if kind == "dir":
                    if os.path.lexists(full_path) and (
                        os.path.islink(full_path) or not os.path.isdir(full_path)
                    ):
                        self._remove_path(path)
                    os.makedirs(full_path, exist_ok=True)
                    directory_entries.append((full_path, entry))
                elif kind == "symlink":
                    if os.path.lexists(full_path):
                        self._remove_path(path)
                    os.symlink(entry["link"], full_path)
                    os.utime(
                        full_path,
                        ns=(entry["mtime_ns"], entry["mtime_ns"]),
                        follow_symlinks=False,
                    )
                elif kind == "fifo":
                    if os.path.lexists(full_path):
                        self._remove_path(path)
                    os.mkfifo(full_path, entry["mode"])
                    os.chmod(full_path, entry["mode"])
                    os.utime(full_path, ns=(entry["mtime_ns"], entry["mtime_ns"]))
                elif kind == "file":
                    current_entry = current.get(path)
                    if current_entry == entry:
                        continue
                    self._write_file(full_path, entry)
                else:
                    raise ValueError(f"Unsupported snapshot entry kind: {kind!r}")

            if reset:
                current_directories = [
                    path
                    for path, entry in current.items()
                    if entry["kind"] == "dir" and path not in target
                ]
                for path in sorted(
                    current_directories,
                    key=lambda value: value.count("/"),
                    reverse=True,
                ):
                    full_path = os.path.join(self._repo_path, *path.split("/"))
                    try:
                        os.rmdir(full_path)
                    except OSError:
                        pass

            for full_path, entry in reversed(directory_entries):
                os.chmod(full_path, entry["mode"])
                os.utime(
                    full_path,
                    ns=(entry["mtime_ns"], entry["mtime_ns"]),
                    follow_symlinks=False,
                )

    def _ensure_parent(self, path):
        current = self._repo_path
        for part in path.split("/")[:-1]:
            current = os.path.join(current, part)
            if os.path.lexists(current) and (
                os.path.islink(current) or not os.path.isdir(current)
            ):
                relative = os.path.relpath(current, self._repo_path)
                self._remove_path(relative)
            os.makedirs(current, exist_ok=True)

    def _remove_path(self, path):
        self._validate_path(path)
        full_path = os.path.join(self._repo_path, *path.split("/"))
        if not os.path.lexists(full_path):
            return
        if os.path.islink(full_path) or not os.path.isdir(full_path):
            os.unlink(full_path)
        else:
            os.rmdir(full_path)

    def _write_file(self, full_path, entry):
        if len(entry["blocks"]) != len(entry["block_sizes"]):
            raise ValueError(f"Invalid snapshot block metadata for {entry['path']}")
        directory = os.path.dirname(full_path)
        descriptor, temporary = tempfile.mkstemp(
            prefix=".bottles-restore-", dir=directory
        )
        try:
            with os.fdopen(descriptor, "wb") as target:
                total = 0
                for block_id, block_size in zip(entry["blocks"], entry["block_sizes"]):
                    data = self._read_block(block_id)
                    if len(data) != block_size:
                        raise ValueError(
                            f"Snapshot block size mismatch for {entry['path']}"
                        )
                    target.write(data)
                    total += len(data)
                if total != entry["size"]:
                    raise ValueError(f"Snapshot file size mismatch for {entry['path']}")
                target.flush()
                os.fchmod(target.fileno(), entry["mode"])
                os.fsync(target.fileno())
            os.replace(temporary, full_path)
            os.utime(
                full_path,
                ns=(entry["mtime_ns"], entry["mtime_ns"]),
                follow_symlinks=False,
            )
        finally:
            try:
                os.remove(temporary)
            except FileNotFoundError:
                pass

    def _refresh(self):
        with self._lock:
            self.__states = {}
            self.__active_state_id = None
            self.__active_branch = None
            self.__branches = []
            self.__has_no_states = True
            self.__dirty = False
            self.__changed_files = 0
            if not os.path.isdir(self._meta_path):
                return

            self._validate_native_store()
            commits_path = os.path.join(self._meta_path, "commits")
            for filename in os.listdir(commits_path):
                if not filename.endswith(".json"):
                    continue
                commit = self._read_json(os.path.join(commits_path, filename))
                state_id = commit.get("id")
                if not self._is_state_id(state_id) or filename != f"{state_id}.json":
                    raise ValueError(f"Invalid native snapshot file: {filename}")
                self.__states[state_id] = {
                    "timestamp": int(commit.get("time_utc", 0)),
                    "message": str(commit.get("message", "")),
                }
            head = self._head()
            if head.get("type") == "branch":
                self.__active_branch = head.get("name")
            active_state_id = self._active_id(head)
            if active_state_id and active_state_id not in self.__states:
                raise ValueError("Native snapshot HEAD points to a missing state")
            self.__active_state_id = active_state_id or None
            refs_path = os.path.join(self._meta_path, "refs", "heads")
            self.__branches = []
            for name in os.listdir(refs_path):
                if name.startswith("."):
                    continue
                self._validate_branch_name(name)
                state_id = self._read_ref(name)
                if state_id and state_id not in self.__states:
                    raise ValueError(f"Branch {name!r} points to a missing snapshot")
                self.__branches.append(name)
            self.__branches.sort()
            self.__has_no_states = not bool(self.__states)

    def check_dirty(self, ignore: list | None = None):
        with self._lock:
            self.__dirty = False
            self.__changed_files = 0
            if not os.path.isdir(self._meta_path) or not self.__active_state_id:
                return
            current = {
                entry["path"]: entry
                for entry in self._scan_files(ignore, store_blocks=False)
            }
            previous = {
                entry["path"]: entry
                for entry in self._load_commit(self.__active_state_id)["files"]
            }
            changed = {
                path
                for path in current.keys() | previous.keys()
                if current.get(path) != previous.get(path)
            }
            self.__changed_files = len(changed)
            self.__dirty = bool(changed)

    def prune(self, keep_last=None):
        """Delete states not reachable from refs and unreferenced blocks."""
        if keep_last is not None:
            if not isinstance(keep_last, int) or keep_last < 0:
                raise ValueError("keep_last must be a non-negative integer")
        with self._lock, self._commit_lock():
            commits_dir = os.path.join(self._meta_path, "commits")
            blocks_dir = os.path.join(self._meta_path, "blocks")
            commits = {}
            for filename in os.listdir(commits_dir):
                if not filename.endswith(".json"):
                    continue
                state_id = filename[:-5]
                if not self._is_state_id(state_id):
                    raise ValueError(f"Invalid native snapshot file: {filename}")
                commit = self._read_json(os.path.join(commits_dir, filename))
                if (
                    not isinstance(commit, dict)
                    or commit.get("id") != state_id
                    or not isinstance(commit.get("files"), list)
                ):
                    raise ValueError(f"Invalid native snapshot metadata: {filename}")
                commits[state_id] = commit
            keep = set()
            refs_path = os.path.join(self._meta_path, "refs", "heads")
            for name in os.listdir(refs_path):
                if name.startswith("."):
                    continue
                self._validate_branch_name(name)
                state_id = self._read_ref(name)
                if state_id:
                    if state_id not in commits:
                        raise ValueError(
                            f"Branch {name!r} points to a missing snapshot"
                        )
                    keep.add(state_id)
            head = self._head()
            active = self._active_id(head)
            if active:
                if active not in commits:
                    raise ValueError("Native snapshot HEAD points to a missing state")
                keep.add(active)
            if keep_last is not None:
                newest = sorted(
                    commits,
                    key=lambda state_id: (
                        int(commits[state_id].get("time_utc", 0) or 0),
                        int(commits[state_id].get("created_ns", 0) or 0),
                        state_id,
                    ),
                    reverse=True,
                )
                keep.update(newest[:keep_last])
            referenced_blocks = set()
            for state_id in keep:
                for entry in commits[state_id]["files"]:
                    if not isinstance(entry, dict):
                        raise ValueError("Invalid native snapshot file entry")
                    for block_id in entry.get("blocks", []) or []:
                        if self._is_state_id(block_id):
                            referenced_blocks.add(block_id)
            removed_states = 0
            for state_id in sorted(set(commits) - keep):
                os.remove(os.path.join(commits_dir, f"{state_id}.json"))
                removed_states += 1
            removed_blocks = 0
            for name in os.listdir(blocks_dir):
                if name.startswith(".") or not self._is_state_id(name):
                    continue
                if name in referenced_blocks:
                    continue
                path = os.path.join(blocks_dir, name)
                if os.path.isfile(path) and not os.path.islink(path):
                    os.unlink(path)
                    removed_blocks += 1
            self._sync_directory(commits_dir)
            self._sync_directory(blocks_dir)
        self._refresh()
        return {
            "removed_states": removed_states,
            "removed_blocks": removed_blocks,
            "kept_states": len(keep),
        }

    @property
    def has_no_states(self) -> bool:
        return self.__has_no_states

    @property
    def states(self) -> dict:
        return self.__states

    @property
    def active_state_id(self) -> str | None:
        return self.__active_state_id

    @property
    def active_branch(self) -> str | None:
        return self.__active_branch

    @property
    def dirty(self) -> bool:
        return self.__dirty

    @property
    def changed_files(self) -> int:
        return self.__changed_files

    @property
    def branches(self) -> list:
        return self.__branches

    def create_branch(self, branch_name: str):
        with self._lock, self._commit_lock():
            self._validate_branch_name(branch_name)
            path = os.path.join(self._meta_path, "refs", "heads", branch_name)
            if os.path.exists(path):
                raise ValueError(f"Branch already exists: {branch_name}")
            self._write_atomic(
                path,
                f"{self._active_id()}\n".encode(),
            )

    def delete_branch(self, branch_name: str):
        with self._lock, self._commit_lock():
            self._validate_branch_name(branch_name)
            head = self._head()
            if head.get("type") == "branch" and head.get("name") == branch_name:
                raise ValueError("Cannot delete the active branch")
            path = os.path.join(self._meta_path, "refs", "heads", branch_name)
            if not os.path.isfile(path):
                raise ValueError(f"Branch does not exist: {branch_name}")
            os.remove(path)
            self._sync_directory(os.path.dirname(path))

    def checkout(self, target: str):
        with self._lock, self._commit_lock():
            self._validate_branch_name(target)
            path = os.path.join(self._meta_path, "refs", "heads", target)
            if os.path.isfile(path):
                head = {"type": "branch", "name": target}
            else:
                state_id = self._resolve_state(target)
                head = {"type": "commit", "id": state_id}
            self._write_json(os.path.join(self._meta_path, "HEAD.json"), head)
