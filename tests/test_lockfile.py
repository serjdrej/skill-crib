"""Runtime ownership state and publication against the Stage 3 contracts."""

import errno
import json
import os
import stat
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from test_conflicts import linked
from test_contracts import CONTRACTS, validator

from skill_crib import lockfile, rules
from skill_crib.library_lock import LibraryLockError, acquire_library_lock, probe_library_lock
from skill_crib.lockfile import (
    LockFileUnusable,
    ensure_lock_published_marker,
    lock_entry_sha256,
    read_lock_published_marker,
    read_lockfile,
    validate_lock_published_marker,
    validate_lockfile,
    write_lockfile,
)
from skill_crib.state import LibraryState

EXAMPLES = CONTRACTS / "examples"
PUBLISHED = {"schema_version": 1, "first_published_at": "2026-11-23T10:00:00Z"}
EMPTY = {"schema_version": 1, "sources": []}
END_OF_DAY = "2026-01-01T24:00:00Z"


@pytest.fixture
def state(tmp_path):
    return LibraryState(tmp_path / "skills", root=tmp_path / "state")


@pytest.fixture
def owned():
    return json.loads((EXAMPLES / "lock" / "valid-single-git-source.json").read_bytes())


@pytest.mark.parametrize("example", sorted((EXAMPLES / "lock").rglob("*.json")), ids=lambda path: path.stem[:29])
def test_ownership_reader_matches_all_contract_examples(example, state):
    state.library_dir.mkdir(parents=True)
    path = state.library_dir / "sources.lock.json"
    data = example.read_bytes()
    path.write_bytes(data)
    document = json.loads(data)
    valid = validator(CONTRACTS / "lock.schema.json").is_valid(document) and not rules.violations("lock", document)
    assert valid == example.name.startswith("valid-")
    if valid:
        validate_lockfile(document)
        assert read_lockfile(state) == document
    else:
        with pytest.raises(LockFileUnusable):
            validate_lockfile(document)
        with pytest.raises(LockFileUnusable) as caught:
            read_lockfile(state)
        assert caught.value.exit_code == 5
        assert str(state.root) not in str(caught.value)
    assert not (state.library_dir / "lock.published").exists()


def test_import_time_rejects_hour_24(owned):
    owned["sources"][0]["imported_at"] = END_OF_DAY
    assert not validator(CONTRACTS / "lock.schema.json").is_valid(owned)
    with pytest.raises(LockFileUnusable):
        validate_lockfile(owned)


@pytest.mark.parametrize(
    "example", sorted((EXAMPLES / "lock-published").rglob("*.json")), ids=lambda path: path.stem[:29],
)
def test_marker_reader_matches_all_contract_examples(example, state):
    state.library_dir.mkdir(parents=True)
    data = example.read_bytes()
    (state.library_dir / "lock.published").write_bytes(data)
    (state.library_dir / "sources.lock.json").write_text(json.dumps(EMPTY), encoding="utf-8")
    document = json.loads(data)
    valid = validator(CONTRACTS / "lock-published.schema.json").is_valid(document)
    assert valid == example.name.startswith("valid-")
    if valid:
        assert read_lock_published_marker(state) == document
        assert read_lockfile(state) == EMPTY
    else:
        with pytest.raises(LockFileUnusable):
            read_lock_published_marker(state)
        with pytest.raises(LockFileUnusable):
            read_lockfile(state)


def test_absent_state_is_distinct_from_published_empty_ownership(state):
    assert read_lockfile(state) is None
    assert read_lock_published_marker(state) is None
    assert not state.root.exists()
    with acquire_library_lock(state, command="build") as lock:
        assert ensure_lock_published_marker(lock) is None
        write_lockfile(lock, EMPTY)
    assert read_lockfile(state) == EMPTY
    assert read_lock_published_marker(state) is not None


def test_marker_with_hour_24_refuses_reads_and_publication(state, owned):
    invalid_marker = {**PUBLISHED, "first_published_at": END_OF_DAY}
    assert not validator(CONTRACTS / "lock-published.schema.json").is_valid(invalid_marker)
    with pytest.raises(LockFileUnusable):
        validate_lock_published_marker(invalid_marker)

    with acquire_library_lock(state, command="build") as lock:
        write_lockfile(lock, owned)
        ownership = state.library_dir / "sources.lock.json"
        original = ownership.read_bytes()
        marker = state.library_dir / "lock.published"
        marker_bytes = json.dumps(invalid_marker).encode("utf-8")
        marker.write_bytes(marker_bytes)
        with pytest.raises(LockFileUnusable):
            read_lockfile(state)
        with pytest.raises(LockFileUnusable):
            write_lockfile(lock, EMPTY)
        assert ownership.read_bytes() == original
        assert marker.read_bytes() == marker_bytes


def test_first_publication_order_and_later_marker_preservation(state, owned, monkeypatch):
    calls = []
    replace = os.replace

    def observe(source, target, **kwargs):
        assert probe_library_lock(state)
        assert source.parent == target.parent and source != target
        calls.append(target.name)
        if target.name == "lock.published":
            assert read_lockfile(state) == owned
        replace(source, target, **kwargs)

    monkeypatch.setattr(os, "replace", observe)
    with acquire_library_lock(state, command="build") as lock:
        write_lockfile(lock, owned)
        assert calls == ["sources.lock.json", "lock.published"]
        marker = state.library_dir / "lock.published"
        first_bytes = marker.read_bytes()
        first_status = marker.stat()
        write_lockfile(lock, EMPTY)
        assert calls == ["sources.lock.json", "lock.published", "sources.lock.json"]
        assert read_lockfile(state) == EMPTY
        assert read_lock_published_marker(state) == json.loads(first_bytes)
    assert marker.read_bytes() == first_bytes
    assert os.path.samestat(first_status, marker.stat())


@pytest.mark.parametrize("failure", ["sources.lock.json", "lock.published"], ids=["lock", "marker"])
def test_interruption_between_atomic_replacements_can_be_backfilled(state, owned, monkeypatch, failure):
    replace = os.replace

    def fail_at(target_name):
        def fail(source, target, **kwargs):
            if target.name == target_name:
                raise PermissionError(f"private error at {target}")
            replace(source, target, **kwargs)
        return fail

    with acquire_library_lock(state, command="build") as lock:
        monkeypatch.setattr(os, "replace", fail_at(failure))
        with pytest.raises(LockFileUnusable, match="^the ownership lock state cannot be used$"):
            write_lockfile(lock, owned)
    assert not list(state.library_dir.glob("*.tmp"))
    assert read_lock_published_marker(state) is None
    assert read_lockfile(state) == (None if failure == "sources.lock.json" else owned)

    monkeypatch.setattr(os, "replace", replace)
    with acquire_library_lock(state, command="build") as lock:
        if failure == "sources.lock.json":
            assert ensure_lock_published_marker(lock) is None
        else:
            path = state.library_dir / "sources.lock.json"
            stamp = datetime.fromisoformat(PUBLISHED["first_published_at"]).timestamp()
            os.utime(path, (stamp, stamp))
            assert ensure_lock_published_marker(lock) == PUBLISHED
            assert ensure_lock_published_marker(lock) == PUBLISHED
            assert read_lockfile(state) == owned


def test_updating_a_legacy_lock_first_backfills_the_original_time(state, owned, monkeypatch):
    state.library_dir.mkdir(parents=True)
    path = state.library_dir / "sources.lock.json"
    path.write_text(json.dumps(owned), encoding="utf-8")
    stamp = datetime.fromisoformat(PUBLISHED["first_published_at"]).astimezone(UTC).timestamp()
    os.utime(path, (stamp, stamp))
    assert read_lockfile(state) == owned
    assert read_lock_published_marker(state) is None
    replace = os.replace

    def observe(source, target, **kwargs):
        if target.name == path.name:
            assert read_lock_published_marker(state) == PUBLISHED
        replace(source, target, **kwargs)

    monkeypatch.setattr(os, "replace", observe)
    with acquire_library_lock(state, command="build") as lock:
        write_lockfile(lock, EMPTY)
    assert read_lock_published_marker(state) == PUBLISHED
    assert read_lockfile(state) == EMPTY


def test_missing_published_lock_is_c9_and_preserves_the_marker(state):
    with acquire_library_lock(state, command="build") as lock:
        write_lockfile(lock, EMPTY)
        ownership = state.library_dir / "sources.lock.json"
        ownership.unlink()
        marker = (state.library_dir / "lock.published").read_bytes()
        for operation in (lambda: read_lockfile(state), lambda: ensure_lock_published_marker(lock),
                          lambda: write_lockfile(lock, EMPTY)):
            with pytest.raises(LockFileUnusable):
                operation()
        assert not ownership.exists()
        assert (state.library_dir / "lock.published").read_bytes() == marker


@pytest.mark.parametrize("target", ["sources.lock.json", "lock.published"], ids=["lock", "marker"])
@pytest.mark.parametrize("damage", ["duplicate", "unreadable", "directory", "utf8"], ids=["dup", "io", "dir", "utf8"])
def test_bad_local_files_are_path_free_c9(state, monkeypatch, target, damage):
    with acquire_library_lock(state, command="build") as lock:
        write_lockfile(lock, EMPTY)
        path = state.library_dir / target
        if damage == "duplicate":
            path.write_bytes(b'{"schema_version":1,' + path.read_bytes()[1:])
        elif damage == "directory":
            path.unlink()
            path.mkdir()
        elif damage == "utf8":
            path.write_bytes(b'{"bad": "\xff"}')
        else:
            original = os.open

            def refuse(candidate, *args, **kwargs):
                if candidate == path or (kwargs.get("dir_fd") is not None and Path(candidate).name == path.name):
                    raise PermissionError(f"private path {candidate}")
                return original(candidate, *args, **kwargs)

            monkeypatch.setattr(os, "open", refuse)
        for operation in (lambda: read_lockfile(state), lambda: ensure_lock_published_marker(lock),
                          lambda: write_lockfile(lock, EMPTY)):
            with pytest.raises(LockFileUnusable, match="^the ownership lock state cannot be used$"):
                operation()


@pytest.mark.parametrize("target,kind", [
    ("sources.lock.json", "symlink"), ("lock.published", "symlink"), ("library", "symlink"),
    ("libraries", "junction"), ("library", "junction"),
])
def test_linked_ownership_state_is_c9_even_with_valid_json(state, tmp_path, target, kind):
    with acquire_library_lock(state, command="build") as lock:
        write_lockfile(lock, EMPTY)
    path = {
        "library": state.library_dir, "libraries": state.library_dir.parent,
    }.get(target, state.library_dir / target)
    external = path.rename(tmp_path / "outside-state")
    linked(path, external, kind)
    for read in (read_lockfile, read_lock_published_marker):
        with pytest.raises(LockFileUnusable, match="^the ownership lock state cannot be used$"):
            read(state)


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptors")
@pytest.mark.parametrize("reader,swap_on", [
    ("pair", "lock.published"), ("pair", "sources.lock.json"), ("marker", "lock.published"),
], ids=["before-pair", "between-pair", "marker-only"])
def test_ownership_reads_pin_directory_across_parent_symlink_swap(state, owned, tmp_path, monkeypatch, reader, swap_on):
    state.library_dir.mkdir(parents=True)
    (state.library_dir / "sources.lock.json").write_text(json.dumps(owned), encoding="utf-8")
    (state.library_dir / "lock.published").write_text(json.dumps(PUBLISHED), encoding="utf-8")
    external = tmp_path / "external"
    external.mkdir()
    (external / "sources.lock.json").write_text(json.dumps(EMPTY), encoding="utf-8")
    (external / "lock.published").write_text(
        json.dumps({**PUBLISHED, "first_published_at": "2026-10-01T00:00:00Z"}), encoding="utf-8",
    )
    open_file = os.open
    opened = []

    def swap(path, flags, *args, dir_fd=None):
        name = Path(path).name
        if name == swap_on:
            state.library_dir.rename(tmp_path / "held")
            state.library_dir.symlink_to(external, target_is_directory=True)
        if name in {"lock.published", "sources.lock.json"}:
            assert Path(path) == Path(name) and dir_fd is not None
            opened.append((name, dir_fd))
        return open_file(path, flags, *args, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", swap)
        if reader == "pair":
            assert read_lockfile(state) == owned
            assert [name for name, _ in opened] == ["lock.published", "sources.lock.json"]
        else:
            assert read_lock_published_marker(state) == PUBLISHED
            assert [name for name, _ in opened] == ["lock.published"]
    assert len({fd for _, fd in opened}) == 1
    with pytest.raises(LockFileUnusable):
        read_lockfile(state)


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptors")
@pytest.mark.parametrize("swap_parent", ["key", "libraries"])
@pytest.mark.parametrize("operation", ["write", "backfill"])
def test_ownership_writes_pin_directory_after_reading_pair(state, owned, tmp_path, monkeypatch, operation, swap_parent):
    key_dir = state.library_dir
    swapped = key_dir if swap_parent == "key" else key_dir.parent
    external = tmp_path / "external"
    external_key = external / key_dir.relative_to(swapped)
    external_key.mkdir(parents=True)
    held = tmp_path / "held"
    held_key = held / key_dir.relative_to(swapped)
    status = None
    pinned = None
    calls = []
    read_json, open_file, replace, fsync = lockfile._read_json_file, os.open, os.replace, os.fsync

    def read_then_swap(path, **kwargs):
        nonlocal pinned
        record = read_json(path, **kwargs)
        if path.name == "sources.lock.json":
            pinned = kwargs["dir_fd"]
            swapped.rename(held)
            swapped.symlink_to(external, target_is_directory=True)
        return record

    def check_pinned(fd):
        assert fd is not None and fd == pinned
        assert os.path.samestat(os.fstat(fd), status)

    def record_open(path, flags, *args, dir_fd=None):
        if Path(path).suffix == ".tmp":
            check_pinned(dir_fd)
            assert Path(path).parent == Path(".")
            calls.append(("open", path.name))
        return open_file(path, flags, *args, dir_fd=dir_fd)

    def record_replace(source, target, *, src_dir_fd=None, dst_dir_fd=None):
        check_pinned(src_dir_fd)
        check_pinned(dst_dir_fd)
        assert source.parent == target.parent == Path(".")
        assert calls[-1] == ("open", source.name)
        calls.append(("replace", target.name))
        replace(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    def record_sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            check_pinned(fd)
            calls.append(("sync", None))
        fsync(fd)

    with acquire_library_lock(state, command="build") as lock:
        status = key_dir.stat()
        if operation == "backfill":
            (key_dir / "sources.lock.json").write_text(json.dumps(EMPTY), encoding="utf-8")
        with monkeypatch.context() as patch:
            patch.setattr(lockfile, "_read_json_file", read_then_swap)
            patch.setattr(os, "open", record_open)
            patch.setattr(os, "replace", record_replace)
            patch.setattr(os, "fsync", record_sync)
            if operation == "write":
                write_lockfile(lock, owned)
            else:
                assert ensure_lock_published_marker(lock) is not None

    assert list(external_key.iterdir()) == []
    assert not list(held_key.glob("*.tmp"))
    assert json.loads((held_key / "sources.lock.json").read_bytes()) == (owned if operation == "write" else EMPTY)
    validate_lock_published_marker(json.loads((held_key / "lock.published").read_bytes()))
    assert [call for call in calls if call[0] != "open"] == (
        [("replace", "sources.lock.json"), ("sync", None), ("replace", "lock.published"), ("sync", None)]
        if operation == "write" else [("sync", None), ("replace", "lock.published"), ("sync", None)]
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptors")
@pytest.mark.parametrize("closed_first", [False, True], ids=["before-close", "after-close"])
def test_interrupted_parent_close_releases_both_ownership_descriptors(state, monkeypatch, closed_first):
    import fcntl

    state.library_dir.mkdir(parents=True)
    open_file, close = os.open, os.close
    opened = []
    closed = set()
    interrupted = False

    def record_open(*args, **kwargs):
        fd = open_file(*args, **kwargs)
        opened.append(fd)
        return fd

    def interrupt_close(fd):
        nonlocal interrupted
        assert fd not in closed
        if fd == opened[0] and not interrupted:
            assert len(opened) == 2
            interrupted = True
            if closed_first:
                close(fd)
                closed.add(fd)
            raise KeyboardInterrupt
        close(fd)
        closed.add(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", record_open)
        patch.setattr(os, "close", interrupt_close)
        with pytest.raises(KeyboardInterrupt):
            read_lockfile(state)

    assert len(opened) == 2
    for fd in opened:
        with pytest.raises(OSError) as caught:
            fcntl.fcntl(fd, fcntl.F_GETFD)
        assert caught.value.errno == errno.EBADF


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptors")
def test_interrupted_parent_close_preserves_reused_descriptor(state, monkeypatch):
    import fcntl

    state.library_dir.mkdir(parents=True)
    open_file, close = os.open, os.close
    reuse = state.root.parent / "reused-descriptor"
    reuse.write_bytes(b"reused")
    opened = []
    interrupted = False
    reused_fd = None

    def record_open(*args, **kwargs):
        fd = open_file(*args, **kwargs)
        opened.append(fd)
        return fd

    def interrupt_close(fd):
        nonlocal interrupted, reused_fd
        if fd == opened[0] and not interrupted:
            interrupted = True
            close(fd)
            reused_fd = open_file(reuse, os.O_RDONLY)
            assert reused_fd == fd
            raise KeyboardInterrupt
        close(fd)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", record_open)
            patch.setattr(os, "close", interrupt_close)
            with pytest.raises(KeyboardInterrupt):
                read_lockfile(state)

        assert len(opened) == 2 and reused_fd == opened[0]
        assert fcntl.fcntl(reused_fd, fcntl.F_GETFD) >= 0
        assert os.read(reused_fd, 1) == b"r"
        with pytest.raises(OSError) as caught:
            fcntl.fcntl(opened[1], fcntl.F_GETFD)
        assert caught.value.errno == errno.EBADF
    finally:
        if reused_fd is not None:
            try:
                close(reused_fd)
            except OSError:
                pass


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptors")
def test_ownership_reads_allow_symlink_above_state_root(tmp_path):
    alias = tmp_path / "var"
    physical = tmp_path / "private-var"
    physical.mkdir()
    state = LibraryState(tmp_path / "skills", root=alias / "state")
    assert state.root == alias / "state"
    linked(alias, physical, "symlink")
    state.library_dir.mkdir(parents=True)
    (state.library_dir / "sources.lock.json").write_text(json.dumps(EMPTY), encoding="utf-8")
    (state.library_dir / "lock.published").write_text(json.dumps(PUBLISHED), encoding="utf-8")
    assert read_lockfile(state) == EMPTY
    assert read_lock_published_marker(state) == PUBLISHED


def test_write_validates_before_any_replacement_and_requires_active_lock(state, owned, monkeypatch):
    with acquire_library_lock(state, command="build") as lock:
        write_lockfile(lock, owned)
        monkeypatch.setattr(os, "replace", lambda *_, **__: pytest.fail("unexpected replacement"))
        duplicate = {**owned["sources"][0], "destination": "disjoint"}
        with pytest.raises(LockFileUnusable):
            write_lockfile(lock, {"schema_version": 1, "sources": [*owned["sources"], duplicate]})
        assert read_lockfile(state) == owned
    for operation in (lambda: write_lockfile(lock, EMPTY), lambda: ensure_lock_published_marker(lock)):
        with pytest.raises(LibraryLockError):
            operation()


@pytest.mark.parametrize("count", [1, 1.0, 20_000.0], ids=["int", "whole-float", "maximum"])
def test_lock_entry_digest_is_canonical_utf8_and_source_local(state, owned, count):
    entry = {**owned["sources"][0], "destination": "vendor/café", "imported_skill_count": count}
    canonical = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    expected = sha256(canonical).hexdigest()
    assert lock_entry_sha256(None) is None
    assert lock_entry_sha256(entry) == expected
    assert lock_entry_sha256(dict(reversed(list(entry.items())))) == expected
    other = {**entry, "id": "other", "destination": "other"}
    with acquire_library_lock(state, command="build") as lock:
        write_lockfile(lock, {"schema_version": 1, "sources": [entry]})
        assert lock_entry_sha256(read_lockfile(state)["sources"][0]) == expected
        write_lockfile(lock, {"schema_version": 1, "sources": [other, entry]})
        assert lock_entry_sha256(read_lockfile(state)["sources"][1]) == expected


@pytest.mark.parametrize("literal, expected", [
    ("0", 0), ("1.0", 1), ("1e0", 1), ("1e2", 100), ("20000", 20_000), ("2e4", 20_000),
    ("-1", None), ("-0", None), ("-0.0", None), ("20001", None), ("2.0001e4", None),
    ("1.000000000000000001", None), ("1e9999999", None), ("1e99999999999999999999999", None),
    ("20000.000000000000000001", None),
])
def test_imported_skill_count_accepts_only_exact_in_range_values(state, owned, literal, expected):
    state.library_dir.mkdir(parents=True)
    path = state.library_dir / "sources.lock.json"
    path.write_text(
        json.dumps(owned).replace('"imported_skill_count": 1', '"imported_skill_count": ' + literal),
        encoding="utf-8",
    )
    if expected is None:
        with pytest.raises(LockFileUnusable):
            read_lockfile(state)
    else:
        document = read_lockfile(state)
        assert document["sources"][0]["imported_skill_count"] == expected
        with acquire_library_lock(state, command="build") as lock:
            write_lockfile(lock, document)
        assert read_lockfile(state) == document


@pytest.mark.parametrize("literal", ["0e99999999999999999999999", "0.0E99999999999999999999999"])
def test_exact_zero_with_oversized_exponent_keeps_the_decimal_zero_digest(state, owned, literal):
    state.library_dir.mkdir(parents=True)
    path = state.library_dir / "sources.lock.json"
    entry = owned["sources"][0]
    entry["imported_skill_count"] = 0.0
    path.write_text(json.dumps(owned).replace('"imported_skill_count": 0.0',
                                             '"imported_skill_count": ' + literal), encoding="utf-8")
    document = read_lockfile(state)
    validate_lockfile(document)
    assert document == owned
    assert lock_entry_sha256(document["sources"][0]) == lock_entry_sha256(entry)


def test_schema_version_still_rejects_an_oversized_number(state):
    state.library_dir.mkdir(parents=True)
    (state.library_dir / "sources.lock.json").write_text(
        '{"schema_version": 1e9999999, "sources": []}', encoding="utf-8",
    )
    with pytest.raises(LockFileUnusable):
        read_lockfile(state)


def test_owned_paths_are_unique_under_the_collision_key(owned):
    paths = owned["sources"][0]["owned_paths"]
    paths[0]["path"] = "Café/SKILL.md"
    paths.append({**paths[0], "path": "cafe\u0301/skill.md", "sha256": "d" * 64})
    with pytest.raises(LockFileUnusable):
        validate_lockfile(owned)


def test_lock_and_marker_sync_before_replacement_and_sync_parent_after(state, monkeypatch):
    fsync, replace = os.fsync, os.replace
    calls = []

    def record_sync(descriptor):
        calls.append("directory" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "file")
        fsync(descriptor)

    def record_replace(source, target, **kwargs):
        calls.append(target.name)
        replace(source, target, **kwargs)

    with acquire_library_lock(state, command="build") as lock:
        monkeypatch.setattr(os, "fsync", record_sync)
        monkeypatch.setattr(os, "replace", record_replace)
        write_lockfile(lock, EMPTY)

    expected = []
    for name in ("sources.lock.json", "lock.published"):
        expected.extend(("file", name))
        if os.name == "posix":
            expected.append("directory")
    assert calls == expected


@pytest.mark.parametrize("retry", ["ensure", "write"])
def test_marker_backfill_retries_directory_sync_before_publishing(state, monkeypatch, retry):
    replace = os.replace
    calls = []

    def record_replace(source, target, **kwargs):
        calls.append(target.name)
        replace(source, target, **kwargs)

    def sync_directory(path, **kwargs):
        dir_fd = kwargs.get("dir_fd")
        if os.name == "posix":
            assert path == Path(".")
            assert dir_fd is not None and os.path.samestat(os.fstat(dir_fd), state.library_dir.stat())
        else:
            assert path == state.library_dir and dir_fd is None
        calls.append("sync")
        if calls == ["sources.lock.json", "sync"]:
            raise OSError("simulated directory fsync failure")

    with acquire_library_lock(state, command="build") as lock:
        monkeypatch.setattr(os, "replace", record_replace)
        monkeypatch.setattr(lockfile, "_sync_parent", sync_directory)
        with pytest.raises(LockFileUnusable):
            write_lockfile(lock, EMPTY)
        assert read_lockfile(state) == EMPTY
        assert read_lock_published_marker(state) is None
        assert calls == ["sources.lock.json", "sync"]
        calls.clear()
        if retry == "write":
            write_lockfile(lock, EMPTY)
        else:
            ensure_lock_published_marker(lock)

    assert calls[:3] == ["sync", "lock.published", "sync"]
    assert read_lock_published_marker(state) is not None
