import ctypes
import ctypes.util
import json
import os
import re

from bottles.fvs.blake3 import hexdigest

_BLOCK_ID = re.compile(r"^[0-9a-f]{64}$")
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_ZSTD_UNKNOWN_SIZE = (1 << 64) - 1
_ZSTD_ERROR_SIZE = (1 << 64) - 2
_MAX_ZSTD_BLOCK_SIZE = 64 * 1024 * 1024
_RESERVED_PATHS = {".bottles-snapshots", ".fvs2", ".fvs", "states"}


def _read_json(path):
    with open(path, "rb") as source:
        return json.load(source)


def _safe_relative_path(value):
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError(f"Invalid FVS path: {value!r}")
    path = value.replace("\\", "/")
    if path.startswith("/") or any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError(f"Unsafe FVS path: {value!r}")
    if path.split("/")[0] in _RESERVED_PATHS:
        raise ValueError(f"FVS state refers to reserved application data: {value!r}")
    return path


def _zstd_decompress(data):
    library_name = ctypes.util.find_library("zstd")
    if not library_name:
        raise RuntimeError(
            "This FVS2 repository contains Zstandard-compressed blocks, "
            "but libzstd is not available."
        )
    library = ctypes.CDLL(library_name)
    library.ZSTD_getFrameContentSize.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
    library.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
    library.ZSTD_decompress.argtypes = (
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
    )
    library.ZSTD_decompress.restype = ctypes.c_size_t
    library.ZSTD_isError.argtypes = (ctypes.c_size_t,)
    library.ZSTD_isError.restype = ctypes.c_uint
    library.ZSTD_getErrorName.argtypes = (ctypes.c_size_t,)
    library.ZSTD_getErrorName.restype = ctypes.c_char_p

    source = ctypes.create_string_buffer(data)
    size = library.ZSTD_getFrameContentSize(source, len(data))
    if size == _ZSTD_ERROR_SIZE:
        raise ValueError("Invalid or size-unknown Zstandard block")
    expected_size = None if size == _ZSTD_UNKNOWN_SIZE else size
    if size == _ZSTD_UNKNOWN_SIZE:
        get_decompress_bound = getattr(library, "ZSTD_decompressBound", None)
        if get_decompress_bound is None:
            raise ValueError("Could not determine Zstandard block size")
        get_decompress_bound.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
        get_decompress_bound.restype = ctypes.c_ulonglong
        size = get_decompress_bound(source, len(data))
        if size in (_ZSTD_UNKNOWN_SIZE, _ZSTD_ERROR_SIZE) or size == 0:
            raise ValueError("Could not determine Zstandard block size")
    if size > _MAX_ZSTD_BLOCK_SIZE:
        raise ValueError("Zstandard block exceeds the supported size limit")
    destination = ctypes.create_string_buffer(max(1, size))
    written = library.ZSTD_decompress(destination, size, source, len(data))
    if library.ZSTD_isError(written):
        error = library.ZSTD_getErrorName(written).decode("utf-8", "replace")
        raise ValueError(f"Could not decompress Zstandard block: {error}")
    if expected_size is not None and written != expected_size:
        raise ValueError("Zstandard block decompressed to an unexpected size")
    return destination.raw[:written]


def _read_block(blocks_path, block_id):
    if not isinstance(block_id, str) or not _BLOCK_ID.fullmatch(block_id):
        raise ValueError(f"Invalid FVS block id: {block_id!r}")
    path = os.path.join(blocks_path, block_id)
    if os.path.getsize(path) > _MAX_ZSTD_BLOCK_SIZE:
        raise ValueError(f"FVS block exceeds the supported size limit: {block_id}")
    with open(path, "rb") as source:
        stored = source.read()

    if hexdigest(stored) == block_id:
        return stored
    if stored.startswith(_ZSTD_MAGIC):
        data = _zstd_decompress(stored)
        if hexdigest(data) == block_id:
            return data
    raise ValueError(f"FVS block failed BLAKE3 verification: {block_id}")


def _block_store_path(meta_path, config):
    blocks_path = config.get("blocks_path")
    if blocks_path:
        if not isinstance(blocks_path, str):
            raise ValueError("Invalid FVS blocks_path setting")
        if not os.path.isabs(blocks_path):
            blocks_path = os.path.join(meta_path, blocks_path)
        return os.path.realpath(blocks_path)
    return os.path.join(meta_path, "blocks")


def _check_loose_block_store(blocks_path):
    if not os.path.isdir(blocks_path):
        raise ValueError(f"FVS block store is missing: {blocks_path}")
    entries = os.listdir(blocks_path)
    if any(name.startswith("pack-") and name.endswith(".pack") for name in entries):
        raise RuntimeError(
            "This FVS2 repository contains packed blocks, which cannot yet be "
            "imported. The original .fvs2 data has been preserved."
        )
    object_store = os.path.join(blocks_path, ".objects")
    if os.path.isdir(object_store):
        with os.scandir(object_store) as entries:
            if any(entries):
                raise RuntimeError(
                    "This FVS2 repository uses object-backed blocks, which cannot "
                    "yet be imported. The original .fvs2 data has been preserved."
                )


def _tree_files(blocks_path, root_tree):
    output = []
    active_trees = set()
    tree_cache = {}
    manifest_cache = {}

    def read_object(block_id):
        return _read_block(blocks_path, block_id)

    def read_tree(block_id, prefix=""):
        if block_id in active_trees:
            raise ValueError(f"Cyclic FVS tree reference: {block_id}")
        if block_id not in tree_cache:
            tree_cache[block_id] = json.loads(read_object(block_id))
        entries = tree_cache[block_id]
        if not isinstance(entries, list):
            raise TypeError(f"Invalid FVS tree object: {block_id}")
        active_trees.add(block_id)
        for entry in entries:
            if not isinstance(entry, dict):
                raise TypeError(f"Invalid FVS tree entry in {block_id}")
            name = _safe_relative_path(entry.get("n"))
            if "/" in name:
                raise ValueError(f"Invalid FVS tree entry name: {name!r}")
            path = f"{prefix}/{name}" if prefix else name
            kind = entry.get("k")
            mode = int(entry.get("m", 0o755))
            mtime = int(entry.get("tn", 0)) or int(entry.get("t", 0)) * 1_000_000_000
            if kind == "d":
                output.append(
                    {
                        "path": path,
                        "kind": "dir",
                        "mode": mode,
                        "size": 0,
                        "mtime_ns": mtime,
                        "link": "",
                        "blocks": [],
                        "block_sizes": [],
                    }
                )
                read_tree(entry.get("d"), path)
            elif kind in ("l", "p"):
                output.append(
                    {
                        "path": path,
                        "kind": "symlink" if kind == "l" else "fifo",
                        "mode": mode,
                        "size": 0,
                        "mtime_ns": mtime,
                        "link": entry.get("l", ""),
                        "blocks": [],
                        "block_sizes": [],
                    }
                )
            elif kind == "f":
                block_ids = entry.get("b", [])
                block_sizes = entry.get("z", [])
                if entry.get("mf"):
                    manifest_id = entry["mf"]
                    if manifest_id not in manifest_cache:
                        manifest_cache[manifest_id] = json.loads(
                            read_object(manifest_id)
                        )
                    manifest = manifest_cache[manifest_id]
                    block_ids = manifest.get("b", [])
                    block_sizes = manifest.get("z", [])
                output.append(
                    {
                        "path": path,
                        "kind": "file",
                        "mode": mode,
                        "size": int(entry.get("s", 0)),
                        "mtime_ns": mtime,
                        "link": "",
                        "blocks": block_ids,
                        "block_sizes": block_sizes,
                    }
                )
            else:
                raise ValueError(f"Unsupported FVS tree entry kind: {kind!r}")
        active_trees.remove(block_id)

    read_tree(root_tree)
    return output


def _normalize_file(file, block_size, blocks_path, store_block, has_block):
    if not isinstance(file, dict):
        raise TypeError("Invalid FVS file entry")
    path = _safe_relative_path(file.get("path"))
    kind = file.get("kind") or ("symlink" if file.get("link") else "file")
    if kind not in ("file", "dir", "symlink", "fifo"):
        raise ValueError(f"Unsupported FVS file kind: {kind!r}")
    mode = int(file.get("mode", 0o644))
    size = int(file.get("size", 0))
    mtime_ns = (
        int(file.get("mtime_ns", 0)) or int(file.get("mod_time", 0)) * 1_000_000_000
    )
    block_ids = file.get("blocks", [])
    if not isinstance(block_ids, list):
        raise TypeError(f"Invalid block list for FVS path: {path}")
    block_sizes = file.get("block_sizes", [])
    if not isinstance(block_sizes, list) or (
        block_sizes and len(block_sizes) != len(block_ids)
    ):
        raise ValueError(f"Invalid block sizes for FVS path: {path}")
    if not block_sizes and block_ids:
        if block_size <= 0:
            raise ValueError(f"Missing FVS block size for path: {path}")
        block_sizes = [block_size] * (len(block_ids) - 1)
        block_sizes.append(size - sum(block_sizes))
    if len(block_ids) != len(block_sizes):
        raise ValueError(f"Invalid block metadata for FVS path: {path}")
    if kind == "file":
        if any(not isinstance(value, int) or value < 0 for value in block_sizes):
            raise ValueError(f"Invalid block size for FVS path: {path}")
        if sum(block_sizes) != size:
            raise ValueError(f"FVS file size does not match blocks: {path}")
        for block_id, block_length in zip(block_ids, block_sizes):
            if has_block(block_id):
                continue
            data = _read_block(blocks_path, block_id)
            if len(data) != block_length:
                raise ValueError(f"FVS block length mismatch for path: {path}")
            store_block(data)
    else:
        if block_ids or block_sizes:
            raise ValueError(f"Unexpected data blocks for non-file path: {path}")
    link = file.get("link", "")
    if kind == "symlink" and not isinstance(link, str):
        raise TypeError(f"Invalid symlink target for FVS path: {path}")
    return {
        "path": path,
        "kind": kind,
        "mode": mode,
        "size": size,
        "mtime_ns": mtime_ns,
        "link": link,
        "blocks": block_ids,
        "block_sizes": block_sizes,
    }


def import_fvs2(root, store_block, has_block):
    """Read loose FVS2 state data and copy verified blocks via store_block."""
    meta_path = os.path.join(root, ".fvs2")
    config_path = os.path.join(meta_path, "config.json")
    config = _read_json(config_path) if os.path.exists(config_path) else {}
    format_version = int(config.get("format", 1) or 1)
    if format_version < 1:
        raise RuntimeError(f"Unsupported FVS2 format: {format_version}")
    if format_version > 4:
        raise RuntimeError(
            f"FVS2 format {format_version} is newer than the supported format 4."
        )
    block_size = int(config.get("block_size", 0))
    blocks_path = _block_store_path(meta_path, config)
    _check_loose_block_store(blocks_path)

    commits_path = os.path.join(meta_path, "commits")
    commits = []
    for filename in sorted(os.listdir(commits_path)):
        if not filename.endswith(".json"):
            continue
        document = _read_json(os.path.join(commits_path, filename))
        commit_id = document.get("id")
        if not isinstance(commit_id, str) or not _BLOCK_ID.fullmatch(commit_id):
            raise ValueError(f"Invalid FVS commit id in {filename}")
        if filename != f"{commit_id}.json":
            raise ValueError(f"FVS commit filename does not match id: {filename}")
        version = int(document.get("format", format_version) or format_version)
        if version > 4:
            raise RuntimeError(
                f"FVS state format {version} is newer than the supported format 4."
            )
        if document.get("root_tree"):
            files = _tree_files(blocks_path, document["root_tree"])
        else:
            files = document.get("files", [])
        if not isinstance(files, list):
            raise TypeError(f"Invalid file list in FVS commit {commit_id}")
        normalized = [
            _normalize_file(
                file,
                int(document.get("block_size", block_size)),
                blocks_path,
                store_block,
                has_block,
            )
            for file in files
        ]
        paths = {file["path"]: file for file in normalized}
        if len(paths) != len(normalized):
            raise ValueError(f"Duplicate paths in FVS commit {commit_id}")
        for path in paths:
            parts = path.split("/")
            for index in range(1, len(parts)):
                parent = "/".join(parts[:index])
                if parent in paths and paths[parent]["kind"] != "dir":
                    raise ValueError(f"Non-directory FVS entry is a parent of {path!r}")
        commits.append(
            {
                "id": commit_id,
                "time_utc": int(document.get("time_utc", 0)),
                "message": str(document.get("message", "")),
                "files": sorted(normalized, key=lambda item: item["path"]),
            }
        )

    refs_path = os.path.join(meta_path, "refs", "heads")
    branches = {}
    if os.path.isdir(refs_path):
        for name in os.listdir(refs_path):
            path = os.path.join(refs_path, name)
            if os.path.isfile(path) and not name.startswith("."):
                if name in ("", ".", "..") or "/" in name or "\\" in name:
                    raise ValueError(f"Invalid FVS branch name: {name!r}")
                with open(path, "r", encoding="utf-8") as source:
                    branches[name] = source.read().strip()

    head_path = os.path.join(meta_path, "HEAD.json")
    head = (
        _read_json(head_path)
        if os.path.exists(head_path)
        else {
            "type": "branch",
            "name": "main",
        }
    )
    if head.get("type") == "branch":
        name = head.get("name", "main")
        if (
            not isinstance(name, str)
            or name in ("", ".", "..")
            or "/" in name
            or "\\" in name
        ):
            raise ValueError("Invalid FVS HEAD branch name")
        branches.setdefault(name, "")
    elif head.get("type") == "commit":
        state_id = head.get("id")
        if not isinstance(state_id, str) or not _BLOCK_ID.fullmatch(state_id):
            raise ValueError("Invalid detached FVS HEAD")
    else:
        raise ValueError("Invalid FVS HEAD metadata")

    known_ids = {commit["id"] for commit in commits}
    for branch, state_id in branches.items():
        if state_id and state_id not in known_ids:
            raise ValueError(f"FVS branch {branch!r} points to a missing state")
    if head.get("type") == "commit" and head["id"] not in known_ids:
        raise ValueError("FVS HEAD points to a missing state")

    return {"commits": commits, "branches": branches, "head": head}
