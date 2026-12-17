import ctypes
import ctypes.util
import json
import os
from concurrent.futures import CancelledError
from threading import Event

import pytest

from bottles.fvs.blake3 import hexdigest
from bottles.fvs.exceptions import FVSNothingToCommit
from bottles.fvs.repo import FVSRepo


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def test_native_snapshots_restore_and_branch_without_fvs2(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    bottle = tmp_path / "bottle"
    bottle.mkdir()
    repo = FVSRepo(str(bottle), use_compression=True)
    assert (bottle / ".bottles-snapshots").is_dir()
    assert not (bottle / ".fvs2").exists()

    program = bottle / "drive_c" / "program.exe"
    program.parent.mkdir()
    program.write_bytes(b"first version" * 100)
    repo.commit("initial")
    repo._refresh()
    first_state = repo.active_state_id
    repo.create_branch("testing")

    program.write_bytes(b"second version")
    extra_file = bottle / "drive_c" / "extra.txt"
    extra_file.write_text("extra", encoding="utf-8")
    repo.commit("updated")
    repo._refresh()
    assert repo.active_branch == "main"
    assert repo.active_state_id != first_state

    repo.checkout("testing")
    repo._refresh()
    assert repo.active_state_id == first_state
    repo.restore_state(first_state)
    assert program.read_bytes() == b"first version" * 100
    assert not extra_file.exists()

    with pytest.raises(FVSNothingToCommit):
        repo.commit("no change")


def test_native_raw_block_starting_with_compression_magic(tmp_path):
    bottle = tmp_path / "bottle"
    bottle.mkdir()
    repo = FVSRepo(str(bottle))
    file_path = bottle / "payload.bin"
    original = b"BTSZ" + b"not compressed data"
    file_path.write_bytes(original)
    repo.commit("raw block")
    repo._refresh()
    state_id = repo.active_state_id

    file_path.write_bytes(b"changed")
    repo.restore_state(state_id)
    assert file_path.read_bytes() == original


def test_cancelled_commit_does_not_publish_partial_state(tmp_path, monkeypatch):
    bottle = tmp_path / "bottle"
    bottle.mkdir()
    repo = FVSRepo(str(bottle), block_size=4)
    (bottle / "payload.bin").write_bytes(b"multiple blocks")
    cancel_event = Event()
    put_block = repo._put_block

    def cancel_after_first_block(data):
        block_id = put_block(data)
        cancel_event.set()
        return block_id

    monkeypatch.setattr(repo, "_put_block", cancel_after_first_block)
    with pytest.raises(CancelledError):
        repo.commit("cancelled", cancel_event=cancel_event)
    repo._refresh()
    assert repo.active_state_id is None
    assert repo.states == {}
    assert list((bottle / ".bottles-snapshots" / "commits").iterdir()) == []


def test_dirty_check_respects_exclusion_patterns(tmp_path):
    bottle = tmp_path / "bottle"
    bottle.mkdir()
    repo = FVSRepo(str(bottle))
    (bottle / "drive_c").mkdir()
    (bottle / "drive_c" / "keep.dat").write_text("tracked", encoding="utf-8")
    cache = bottle / "drive_c" / "cache-data"
    cache.write_text("before", encoding="utf-8")
    repo.commit("excluding cache", ignore=["*cache*"])
    repo._refresh()

    cache.write_text("after", encoding="utf-8")
    repo.check_dirty(ignore=["*cache*"])
    assert not repo.dirty
    repo.check_dirty()
    assert repo.dirty


def test_imports_legacy_inline_states_preserving_history(tmp_path):
    bottle = tmp_path / "bottle"
    old_meta = bottle / ".fvs2"
    block_size = 4
    data = b"old snapshot data"
    blocks = [data[i : i + block_size] for i in range(0, len(data), block_size)]
    block_ids = [hexdigest(block) for block in blocks]
    for block_id, block in zip(block_ids, blocks):
        path = old_meta / "blocks" / block_id
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(block)

    state_id = "a" * 64
    write_json(old_meta / "config.json", {"block_size": block_size})
    write_json(
        old_meta / "commits" / f"{state_id}.json",
        {
            "id": state_id,
            "time_utc": 1234,
            "message": "legacy state",
            "block_size": block_size,
            "files": [
                {
                    "path": "drive_c/legacy.dat",
                    "mode": 0o644,
                    "size": len(data),
                    "mod_time": 1234,
                    "blocks": block_ids,
                }
            ],
        },
    )
    write_json(old_meta / "HEAD.json", {"type": "branch", "name": "main"})
    ref = old_meta / "refs" / "heads" / "main"
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(f"{state_id}\n", encoding="utf-8")
    feature_ref = ref.parent / "testing"
    feature_ref.write_text(f"{state_id}\n", encoding="utf-8")

    repo = FVSRepo(str(bottle))
    assert repo.active_state_id == state_id
    assert repo.branches == ["main", "testing"]
    assert repo.states[state_id] == {"timestamp": 1234, "message": "legacy state"}
    assert (old_meta / "commits" / f"{state_id}.json").exists()
    assert (bottle / ".bottles-snapshots" / "commits" / f"{state_id}.json").exists()

    restored_file = bottle / "drive_c" / "legacy.dat"
    restored_file.parent.mkdir(parents=True)
    restored_file.write_text("changed", encoding="utf-8")
    repo.restore_state(state_id[:12])
    assert restored_file.read_bytes() == data
    assert (old_meta / "commits" / f"{state_id}.json").exists()


def test_imports_current_tree_states_and_symlinks(tmp_path):
    bottle = tmp_path / "bottle"
    old_meta = bottle / ".fvs2"
    block_data = b"tree snapshot"
    block_id = hexdigest(block_data)
    root_tree = json.dumps(
        [{"n": "drive_c", "k": "d", "m": 0o755, "d": "TREE_CHILD"}],
        separators=(",", ":"),
    ).encode()
    child_tree = json.dumps(
        [
            {
                "n": "data.bin",
                "k": "f",
                "m": 0o644,
                "s": len(block_data),
                "t": 1234,
                "b": [block_id],
                "z": [len(block_data)],
            },
            {"n": "shortcut", "k": "l", "m": 0o777, "t": 1234, "l": "data.bin"},
        ],
        separators=(",", ":"),
    ).encode()
    child_id = hexdigest(child_tree)
    root_tree = root_tree.replace(b"TREE_CHILD", child_id.encode())
    root_id = hexdigest(root_tree)
    for object_id, content in (
        (block_id, block_data),
        (child_id, child_tree),
        (root_id, root_tree),
    ):
        path = old_meta / "blocks" / object_id
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    state_id = "b" * 64
    write_json(old_meta / "config.json", {"format": 4, "block_size": 4096})
    write_json(
        old_meta / "commits" / f"{state_id}.json",
        {
            "id": state_id,
            "format": 4,
            "time_utc": 1234,
            "message": "tree state",
            "root_tree": root_id,
        },
    )
    write_json(old_meta / "HEAD.json", {"type": "branch", "name": "main"})
    ref = old_meta / "refs" / "heads" / "main"
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(f"{state_id}\n", encoding="utf-8")

    repo = FVSRepo(str(bottle))
    repo.restore_state(state_id)
    assert (bottle / "drive_c" / "data.bin").read_bytes() == block_data
    assert os.readlink(bottle / "drive_c" / "shortcut") == "data.bin"


def test_failed_import_preserves_fvs2_and_does_not_initialize_native_repo(tmp_path):
    bottle = tmp_path / "bottle"
    old_meta = bottle / ".fvs2"
    state_id = "c" * 64
    block_id = hexdigest(b"expected data")
    block_path = old_meta / "blocks" / block_id
    block_path.parent.mkdir(parents=True, exist_ok=True)
    block_path.write_bytes(b"corrupted")
    write_json(old_meta / "config.json", {"block_size": 4096})
    write_json(
        old_meta / "commits" / f"{state_id}.json",
        {
            "id": state_id,
            "time_utc": 1234,
            "message": "broken",
            "block_size": 4096,
            "files": [
                {
                    "path": "drive_c/file.dat",
                    "mode": 0o644,
                    "size": len(b"expected data"),
                    "blocks": [block_id],
                }
            ],
        },
    )

    with pytest.raises(ValueError, match="BLAKE3 verification"):
        FVSRepo(str(bottle))
    assert not (bottle / ".bottles-snapshots").exists()
    assert block_path.read_bytes() == b"corrupted"
    assert list(bottle.glob(".bottles-snapshots-import-*")) == []


def test_import_rejects_packed_repositories_without_modifying_source(tmp_path):
    bottle = tmp_path / "bottle"
    blocks = bottle / ".fvs2" / "blocks"
    blocks.mkdir(parents=True)
    pack = blocks / "pack-123.pack"
    pack.write_bytes(b"packed data")

    with pytest.raises(RuntimeError, match="packed blocks"):
        FVSRepo(str(bottle))
    assert pack.read_bytes() == b"packed data"
    assert not (bottle / ".bottles-snapshots").exists()


def test_imports_zstandard_compressed_blocks(tmp_path):
    library_name = ctypes.util.find_library("zstd")
    if not library_name:
        pytest.skip("libzstd is not available")
    library = ctypes.CDLL(library_name)
    library.ZSTD_compressBound.argtypes = (ctypes.c_size_t,)
    library.ZSTD_compressBound.restype = ctypes.c_size_t
    library.ZSTD_compress.argtypes = (
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int,
    )
    library.ZSTD_compress.restype = ctypes.c_size_t

    bottle = tmp_path / "bottle"
    old_meta = bottle / ".fvs2"
    data = b"compressed legacy block" * 10
    source = ctypes.create_string_buffer(data)
    bound = library.ZSTD_compressBound(len(data))
    compressed = ctypes.create_string_buffer(bound)
    written = library.ZSTD_compress(
        compressed,
        bound,
        source,
        len(data),
        3,
    )
    block_id = hexdigest(data)
    block_path = old_meta / "blocks" / block_id
    block_path.parent.mkdir(parents=True)
    block_path.write_bytes(compressed.raw[:written])

    state_id = "d" * 64
    write_json(old_meta / "config.json", {"block_size": len(data)})
    write_json(
        old_meta / "commits" / f"{state_id}.json",
        {
            "id": state_id,
            "time_utc": 1234,
            "message": "compressed",
            "block_size": len(data),
            "files": [
                {
                    "path": "drive_c/data.bin",
                    "mode": 0o644,
                    "size": len(data),
                    "blocks": [block_id],
                }
            ],
        },
    )
    write_json(old_meta / "HEAD.json", {"type": "branch", "name": "main"})
    ref = old_meta / "refs" / "heads" / "main"
    ref.parent.mkdir(parents=True)
    ref.write_text(f"{state_id}\n", encoding="utf-8")

    repo = FVSRepo(str(bottle))
    repo.restore_state(state_id)
    assert (bottle / "drive_c" / "data.bin").read_bytes() == data


def test_imports_legacy_states_directory_without_deleting_source(tmp_path):
    bottle = tmp_path / "bottle"
    states = bottle / "states"
    first = states / "0" / "drive_c" / "game.exe"
    first.parent.mkdir(parents=True)
    first.write_bytes(b"first legacy state")
    second = states / "1" / "drive_c" / "game.exe"
    second.parent.mkdir(parents=True)
    second.write_bytes(b"second legacy state")
    extra = states / "1" / "drive_c" / "new.txt"
    extra.write_text("added later", encoding="utf-8")
    (states / "states.yml").write_text(
        "States:\n"
        "  0:\n"
        "    Message: First legacy\n"
        "    Date: 100\n"
        "  1:\n"
        "    Message: Second legacy\n"
        "    Date: 200\n",
        encoding="utf-8",
    )

    repo = FVSRepo(str(bottle))

    assert (bottle / ".bottles-snapshots").is_dir()
    assert (states / "states.yml").is_file()
    assert len(repo.states) == 2
    messages = sorted(info["message"] for info in repo.states.values())
    assert messages == ["First legacy", "Second legacy"]
    assert repo.active_state_id is not None
    (bottle / "drive_c").mkdir()
    (bottle / "drive_c" / "game.exe").write_bytes(b"changed")
    older = next(
        state_id
        for state_id, info in repo.states.items()
        if info["message"] == "First legacy"
    )
    repo.restore_state(older)
    assert (bottle / "drive_c" / "game.exe").read_bytes() == b"first legacy state"


def test_imports_fvs_v1_repository_without_deleting_source(tmp_path):
    import hashlib

    bottle = tmp_path / "bottle"
    meta = bottle / ".fvs"
    first_data = b"fvs v1 first content"
    second_data = b"fvs v1 second content"
    first_sha = hashlib.sha1(first_data).hexdigest()
    second_sha = hashlib.sha1(second_data).hexdigest()
    blob_dir = meta / "data" / "g"
    blob_dir.mkdir(parents=True)
    (blob_dir / first_sha).write_bytes(first_data)
    (blob_dir / second_sha).write_bytes(second_data)
    write_json(
        meta / "repo.json",
        {
            "id": 1,
            "compression": False,
            "states": {
                "0": {"message": "v1 initial", "timestamp": 10},
                "1": {"message": "v1 updated", "timestamp": 20},
            },
        },
    )
    write_json(
        meta / "states" / "0" / "files.json",
        {
            "count": 1,
            "added": {
                first_sha: {
                    "file_name": "game.exe",
                    "sha1": first_sha,
                    "relative_paths": ["drive_c/game.exe"],
                }
            },
            "modified": {},
            "removed": {},
            "intact": {},
        },
    )
    write_json(
        meta / "states" / "1" / "files.json",
        {
            "count": 1,
            "added": {},
            "modified": {
                second_sha: {
                    "file_name": "game.exe",
                    "sha1": second_sha,
                    "relative_paths": ["drive_c/game.exe"],
                }
            },
            "removed": {},
            "intact": {},
        },
    )

    repo = FVSRepo(str(bottle))

    assert (bottle / ".bottles-snapshots").is_dir()
    assert (meta / "repo.json").is_file()
    assert sorted(info["message"] for info in repo.states.values()) == [
        "v1 initial",
        "v1 updated",
    ]
    older = next(
        state_id
        for state_id, info in repo.states.items()
        if info["message"] == "v1 initial"
    )
    repo.restore_state(repo.active_state_id)
    assert (bottle / "drive_c" / "game.exe").read_bytes() == second_data
    repo.restore_state(older)
    assert (bottle / "drive_c" / "game.exe").read_bytes() == first_data


def test_prune_removes_old_states_and_unused_blocks(tmp_path):
    bottle = tmp_path / "bottle"
    bottle.mkdir()
    repo = FVSRepo(str(bottle))
    file_path = bottle / "drive_c" / "data.bin"
    file_path.parent.mkdir(parents=True)
    file_path.write_bytes(b"unique first state" * 100)
    repo.commit("first")
    repo._refresh()
    first = repo.active_state_id
    file_path.write_bytes(b"unique second state" * 100)
    repo.commit("second")
    repo._refresh()
    second = repo.active_state_id
    file_path.write_bytes(b"unique third state" * 100)
    repo.commit("third")
    repo._refresh()
    third = repo.active_state_id
    assert len({first, second, third}) == 3

    result = repo.prune()

    assert result["removed_states"] == 2
    assert result["kept_states"] == 1
    assert set(repo.states) == {third}
    assert result["removed_blocks"] >= 1
    assert repo.active_state_id == third

    repo.create_branch("keep-old")
    (bottle / "drive_c" / "data.bin").write_bytes(b"unique fourth state" * 100)
    repo.commit("fourth")
    repo._refresh()
    repo.create_branch("keep-extra")
    repo.checkout("keep-extra")
    (bottle / "drive_c" / "data.bin").write_bytes(b"unique fifth state" * 100)
    repo.commit("fifth")
    repo._refresh()
    result = repo.prune(keep_last=1)
    # both branches and the active state are protected
    assert result["removed_states"] == 0
