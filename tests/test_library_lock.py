"""Library-lock diagnostics and real OS-lock behavior."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from library_builder import can_make_symlinks, make_symlink
from test_contracts import CONTRACTS, validator

from skill_crib import library_lock
from skill_crib.library_lock import (
    LibraryLockError,
    LibraryLockHeld,
    acquire_library_lock,
    outer_lock_path,
    probe_library_lock,
    validate_library_lock_metadata,
)
from skill_crib.state import LibraryState, StatePathOverlap

EXAMPLES = CONTRACTS / "examples" / "library-lock"


@pytest.fixture
def state(tmp_path):
    return LibraryState(tmp_path / "skills", root=tmp_path / "state")


@pytest.mark.parametrize("example", sorted(EXAMPLES.rglob("*.json")), ids=lambda path: path.stem[:29])
def test_metadata_matches_all_contract_examples(example):
    document = json.loads(example.read_bytes())
    valid = validator(CONTRACTS / "library-lock.schema.json").is_valid(document)
    assert valid == example.name.startswith("valid-")
    if valid:
        validate_library_lock_metadata(document)
    else:
        with pytest.raises(ValueError):
            validate_library_lock_metadata(document)


def test_metadata_rejects_hour_24():
    metadata = {"schema_version": 1, "command": "build", "acquired_at": "2026-01-01T24:00:00Z"}
    assert not validator(CONTRACTS / "library-lock.schema.json").is_valid(metadata)
    with pytest.raises(ValueError, match="invalid library lock metadata"):
        validate_library_lock_metadata(metadata)


def test_probe_and_reacquisition_preserve_the_lock_file(state):
    assert probe_library_lock(state) is False
    assert not state.root.exists()
    path = state.library_dir / "library.lock"
    with acquire_library_lock(state, command="build") as lock:
        assert lock.state is state
        assert outer_lock_path(state).read_bytes() == b""
        assert probe_library_lock(state) is True
        status = path.stat()
        metadata = json.loads(path.read_bytes())
        validate_library_lock_metadata(metadata)
        assert metadata == {
            "schema_version": 1, "command": "build", "acquired_at": metadata["acquired_at"], "pid": os.getpid(),
        }
    with pytest.raises(LibraryLockError):
        _ = lock.state
    assert probe_library_lock(state) is False
    assert json.loads(path.read_bytes()) == metadata
    with acquire_library_lock(state, command="doctor"):
        assert json.loads(path.read_bytes())["command"] == "doctor"
        assert os.path.samestat(status, path.stat())


def test_contention_is_detected_across_processes(state):
    child = """
import json
import sys
from skill_crib.library_lock import LibraryLockHeld, acquire_library_lock, probe_library_lock
from skill_crib.state import LibraryState
state = LibraryState(sys.argv[1], root=sys.argv[2])
assert probe_library_lock(state)
try:
    with acquire_library_lock(state, command="index", timeout=0.06):
        raise AssertionError("acquired a lock held by the parent")
except LibraryLockHeld as error:
    print(json.dumps([error.exit_code, str(error), error.holder]))
"""
    with acquire_library_lock(state, command="build"):
        result = subprocess.run(
            [sys.executable, "-c", child, state.original_path, os.fspath(state.root)],
            capture_output=True, text=True, check=True, timeout=12,
        )
        metadata = json.loads((state.library_dir / "library.lock").read_bytes())
    assert json.loads(result.stdout) == [5, "the library lock is held by another process", metadata]
    assert not result.stderr


def test_retry_backoff_and_timeout_with_unreadable_metadata(state, monkeypatch):
    path = state.library_dir / "library.lock"
    state.library_dir.mkdir(parents=True)
    path.write_text('{"command": "index /private/path", "hostname": "private-name"}', encoding="utf-8")
    assert probe_library_lock(state) is False
    monkeypatch.setattr(library_lock, "_write_holder", lambda *_: None)
    delays = []
    monkeypatch.setattr(
        library_lock, "time", SimpleNamespace(monotonic=lambda: sum(delays), sleep=delays.append),
    )
    with acquire_library_lock(state, command="build"):
        with pytest.raises(LibraryLockHeld, match="^the library lock is held by another process$") as caught:
            with acquire_library_lock(state, command="index", timeout=0.9):
                pytest.fail("should time out")
    assert caught.value.holder is None
    assert delays == pytest.approx([0.05, 0.1, 0.2, 0.25, 0.25, 0.05])


def test_exception_releases_the_lock(state):
    with pytest.raises(RuntimeError, match="original failure"):
        with acquire_library_lock(state, command="build"):
            raise RuntimeError("original failure")
    assert probe_library_lock(state) is False


@pytest.mark.parametrize("fail_body", [False, True], ids=["success", "body-error"])
def test_cleanup_errors_preserve_the_operation_outcome(state, monkeypatch, fail_body):
    closed = []
    fd_to_close = []
    close = os.close

    def fail_to_unlock(fd):
        fd_to_close.append(fd)
        raise OSError("injected unlock error")

    def close_then_fail(fd):
        close(fd)
        if fd in fd_to_close:
            closed.append(fd)
            raise OSError("injected close error")

    original = RuntimeError("original failure")
    with monkeypatch.context() as patch:
        patch.setattr(library_lock, "_unlock_windows", fail_to_unlock)
        patch.setattr(os, "close", close_then_fail)
        if fail_body:
            with pytest.raises(RuntimeError) as caught:
                with acquire_library_lock(state, command="build"):
                    raise original
            assert caught.value is original
        else:
            with acquire_library_lock(state, command="build"):
                pass
    assert len(closed) == 1
    assert probe_library_lock(state) is False


def test_unusable_path_refuses_without_opening_nonregular_files(state):
    path = state.library_dir / "library.lock"
    path.mkdir(parents=True)
    with pytest.raises(LibraryLockError, match="^the library lock cannot be used$"):
        probe_library_lock(state)
    with pytest.raises(LibraryLockError):
        with acquire_library_lock(state, command="index"):
            pytest.fail("opened a directory as a lock")
    if hasattr(os, "mkfifo"):
        path.rmdir()
        os.mkfifo(path)
        with pytest.raises(LibraryLockError):
            probe_library_lock(state)


def test_a_hard_link_cannot_be_used_as_a_library_lock(state, tmp_path):
    sentinel = tmp_path / "sentinel"
    data = b"sentinel\x00\xff\r\n"
    sentinel.write_bytes(data)
    state.library_dir.mkdir(parents=True)
    try:
        os.link(sentinel, state.library_dir / "library.lock")
    except OSError:
        pytest.skip("requires hard-link support")

    with pytest.raises(LibraryLockError, match="^the library lock cannot be used$"):
        probe_library_lock(state)
    with pytest.raises(LibraryLockError, match="^the library lock cannot be used$"):
        with acquire_library_lock(state, command="index"):
            pytest.fail("opened a hard link as a lock")
    assert sentinel.read_bytes() == data


def test_a_hard_link_created_while_waiting_prevents_a_holder_write(state, tmp_path, monkeypatch):
    path = state.library_dir / "library.lock"
    state.library_dir.mkdir(parents=True)
    data = b"sentinel\x00\xff\r\n"
    path.write_bytes(data)
    sentinel = tmp_path / "sentinel"
    try_lock = library_lock._try_lock

    def wait_until_linked(fd):
        return sentinel.exists() and try_lock(fd)

    def link_while_waiting(_):
        try:
            os.link(path, sentinel)
        except OSError:
            pytest.skip("requires hard-link support while the file is open")

    monkeypatch.setattr(library_lock, "_try_lock", wait_until_linked)
    monkeypatch.setattr(
        library_lock, "time", SimpleNamespace(monotonic=library_lock.time.monotonic, sleep=link_while_waiting),
    )
    with pytest.raises(LibraryLockError, match="^the library lock cannot be used$"):
        with acquire_library_lock(state, command="index"):
            pytest.fail("acquired a lock that became hard-linked")
    assert sentinel.read_bytes() == data


@pytest.mark.parametrize("link_count", [2, 0], ids=["hard-linked", "unlinked"])
def test_probe_rejects_a_changed_link_count_and_releases_the_lock(state, monkeypatch, link_count):
    with acquire_library_lock(state, command="index"):
        pass
    try_lock = library_lock._try_lock
    fstat = os.fstat

    with monkeypatch.context() as patch:
        def lock_then_change_count(fd):
            assert try_lock(fd)

            def fstat_after_lock(other_fd):
                if other_fd == fd:
                    return SimpleNamespace(st_nlink=link_count)
                return fstat(other_fd)

            patch.setattr(os, "fstat", fstat_after_lock)
            return True

        patch.setattr(library_lock, "_try_lock", lock_then_change_count)
        with pytest.raises(LibraryLockError, match="^the library lock cannot be used$"):
            probe_library_lock(state)

    assert probe_library_lock(state) is False


def test_check_paths_refuses_before_creating_lock(tmp_path):
    library = tmp_path / "skills"
    state = LibraryState(library, root=library / "state")
    with pytest.raises(StatePathOverlap):
        probe_library_lock(state)
    with pytest.raises(StatePathOverlap):
        with acquire_library_lock(state, command="index"):
            pytest.fail("lock path overlaps the library")
    assert not library.exists()


def test_existing_symlink_is_neither_locked_nor_modified(state, tmp_path):
    if not can_make_symlinks(tmp_path):
        pytest.skip("requires symlinks")
    target = tmp_path / "unrelated"
    target.write_bytes(b"keep")
    state.library_dir.mkdir(parents=True)
    make_symlink(state.library_dir / "library.lock", target, directory=False)
    with pytest.raises(LibraryLockError):
        probe_library_lock(state)
    with pytest.raises(LibraryLockError):
        with acquire_library_lock(state, command="index"):
            pytest.fail("accepted a symlink as the lock")
    assert target.read_bytes() == b"keep"


def test_invalid_command_cannot_be_written(state):
    with pytest.raises(ValueError, match="^invalid library lock command$"):
        with acquire_library_lock(state, command="build --library /private/path"):
            pytest.fail("accepted unsafe metadata")
    assert not state.root.exists()


def test_foreign_outer_lock_is_refused_before_open_or_inner_creation(state, monkeypatch):
    path = outer_lock_path(state)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"foreign bytes")

    def unexpected(*args, **kwargs):
        pytest.fail("opened an unusable outer lock")

    monkeypatch.setattr(library_lock, "_open_lock_file", unexpected)
    with pytest.raises(LibraryLockError):
        probe_library_lock(state)
    with pytest.raises(LibraryLockError):
        with acquire_library_lock(state, command="index"):
            pytest.fail("acquired an unusable outer lock")
    assert path.read_bytes() == b"foreign bytes"
    assert not state.library_dir.exists()


@pytest.mark.parametrize("existing", [False, True], ids=["new-outer", "existing-outer"])
def test_inner_mkdir_failure_preserves_only_preexisting_outer_lock(state, monkeypatch, existing):
    path = outer_lock_path(state)
    if existing:
        path.parent.mkdir(parents=True)
        path.touch()
        original = path.stat()
    mkdir = Path.mkdir

    def deny_inner(directory, *args, **kwargs):
        if directory == state.library_dir:
            raise PermissionError
        return mkdir(directory, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", deny_inner)
    with pytest.raises(LibraryLockError):
        with acquire_library_lock(state, command="index"):
            pytest.fail("created the inner lock")
    assert not state.library_dir.exists()
    if existing:
        assert path.read_bytes() == b"" and os.path.samestat(path.stat(), original)
    else:
        assert not path.exists()


@pytest.mark.parametrize("failure", ["uncontended-error", "contended-error", "timeout"])
def test_failed_outer_acquisition_retires_new_file_only_when_uncontended(state, monkeypatch, failure):
    path = outer_lock_path(state)
    competitor = None

    def fail_on_new_lock(fd):
        nonlocal competitor
        assert path.is_file()
        if failure != "uncontended-error":
            competitor = os.open(path, os.O_RDWR)
            assert library_lock._acquire_raw_for_cleanup(competitor)
        if failure == "timeout":
            return False
        raise OSError("injected acquisition failure")

    monkeypatch.setattr(library_lock, "_try_file_lock", fail_on_new_lock)
    expected = LibraryLockHeld if failure == "timeout" else LibraryLockError
    try:
        with pytest.raises(expected) as caught:
            with acquire_library_lock(state, command="index", timeout=0):
                pytest.fail("acquired the outer lock")
    finally:
        if competitor is not None:
            os.close(competitor)
    assert type(caught.value) is expected
    assert not state.library_dir.exists()
    if failure == "uncontended-error":
        assert not path.exists()
    else:
        assert path.read_bytes() == b""


def test_new_outer_lock_is_retained_when_inner_lock_is_held(state):
    inner = state.library_dir / "library.lock"
    inner.parent.mkdir(parents=True)
    inner.touch()
    fd = os.open(inner, os.O_RDWR)
    try:
        assert library_lock._acquire_raw_for_cleanup(fd)
        with pytest.raises(LibraryLockHeld):
            with acquire_library_lock(state, command="index", timeout=0):
                pytest.fail("acquired the inner lock")
    finally:
        os.close(fd)
    assert outer_lock_path(state).read_bytes() == b""


def test_vanished_outer_lock_retries_exclusive_creation_and_retires_it_on_failure(state, monkeypatch):
    path = outer_lock_path(state)
    path.parent.mkdir(parents=True)
    path.touch()
    open_file = os.open
    mkdir = Path.mkdir
    opened = []

    def unlink_before_open(target, flags, *args, **kwargs):
        if target == path:
            opened.append(flags)
            if len(opened) == 1:
                path.unlink()
        return open_file(target, flags, *args, **kwargs)

    def deny_inner(directory, *args, **kwargs):
        if directory == state.library_dir:
            raise PermissionError
        return mkdir(directory, *args, **kwargs)

    monkeypatch.setattr(os, "open", unlink_before_open)
    monkeypatch.setattr(Path, "mkdir", deny_inner)
    with pytest.raises(LibraryLockError):
        with acquire_library_lock(state, command="index"):
            pytest.fail("acquired the inner lock")
    assert [flags & (os.O_CREAT | os.O_EXCL) for flags in opened] == [0, os.O_CREAT | os.O_EXCL]
    assert not state.library_dir.exists() and not path.exists()


@pytest.mark.parametrize("mounted", ["inner", "outer"])
@pytest.mark.parametrize("late", [False, True], ids=["preflight", "before-write"])
def test_mounted_lock_refuses_holder_write(state, monkeypatch, mounted, late):
    with acquire_library_lock(state, command="index"):
        pass
    inner = state.library_dir / "library.lock"
    outer = outer_lock_path(state)
    original = inner.read_bytes()
    is_mounted = not late
    target = inner if mounted == "inner" else outer
    try_lock = library_lock._try_lock

    def acquire_then_mount(fd):
        nonlocal is_mounted
        acquired = try_lock(fd)
        if acquired:
            is_mounted = True
        return acquired

    monkeypatch.setattr(library_lock, "_is_mount_point", lambda path, mounts: is_mounted and path == target)
    monkeypatch.setattr(library_lock, "_try_lock", acquire_then_mount)
    with pytest.raises(LibraryLockError):
        with acquire_library_lock(state, command="doctor"):
            pytest.fail("acquired a mounted lock")
    assert inner.read_bytes() == original and outer.read_bytes() == b""
