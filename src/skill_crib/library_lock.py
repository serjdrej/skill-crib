"""The persistent OS lock shared by writers of one library."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import DecimalException
from pathlib import Path
from typing import Any, NotRequired, TypedDict

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from skill_crib.sources import _decode_json, _fields, _is_current_version, _is_json_integer
from skill_crib.state import LibraryState, StateError

DEFAULT_LOCK_TIMEOUT = 10.0
_COMMANDS = ("build", "index", "doctor")
_UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]+)?Z"
)
# Keep the mandatory Windows lock past the diagnostic bytes, so another
# process can read metadata without having access to the locked range.
_LOCK_BYTE = 1 << 20
_MAX_METADATA_BYTES = 4096
_CONTENTION = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}
_MOUNT_ESCAPE = re.compile(r"\\(040|011|012|134)")


class LibraryLockMetadata(TypedDict):
    schema_version: int
    command: str
    acquired_at: str
    pid: NotRequired[int]


class LibraryLockError(StateError):
    """The library lock path cannot be used."""

    message = "the library lock cannot be used"
    exit_code = 5


class LibraryLockHeld(LibraryLockError):
    """A live OS lock outlasted the wait."""

    message = "the library lock is held by another process"

    def __init__(self, holder: LibraryLockMetadata | None = None) -> None:
        super().__init__()
        self.holder = holder


class LibraryLock:
    """An active writer lock for code that publishes library state."""

    _state: LibraryState | None = None
    _fd: int | None = None
    _outer: _OuterLock

    @property
    def state(self) -> LibraryState:
        if self._state is None:
            raise LibraryLockError()
        return self._state

    def close_inner(self) -> None:
        """Release the diagnostic lock while retaining the key's outer lock."""
        self._state = None
        if self._fd is not None:
            _close_inner(self._fd, locked=True)
            self._fd = None

    def retire_outer(self) -> None:
        self._outer.retire()


def _utc_timestamp(value: object) -> bool:
    if not isinstance(value, str) or not _UTC_TIMESTAMP.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _format_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().removesuffix("+00:00") + "Z"


def validate_library_lock_metadata(document: Any) -> None:
    """Raise ValueError if the holder record fails the library-lock schema."""
    if not (
        _fields(document, {"schema_version", "command", "acquired_at"}, {"pid"})
        and _is_current_version(document["schema_version"])
        and document["command"] in _COMMANDS
        and _utc_timestamp(document["acquired_at"])
    ):
        raise ValueError("invalid library lock metadata")
    if "pid" in document and (not _is_json_integer(document["pid"]) or document["pid"] < 1):
        raise ValueError("invalid library lock pid")


def _read_holder(fd: int) -> LibraryLockMetadata | None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        data = os.read(fd, _MAX_METADATA_BYTES + 1)
        if len(data) > _MAX_METADATA_BYTES:
            return None
        document = _decode_json(data)
        validate_library_lock_metadata(document)
    except (OSError, ValueError, DecimalException, RecursionError):
        return None
    holder: LibraryLockMetadata = {
        "schema_version": 1,
        "command": document["command"],
        "acquired_at": document["acquired_at"],
    }
    # PIDs are optional. Only expose values within the range of an OS PID.
    if "pid" in document and document["pid"] <= 0xFFFFFFFF:
        holder["pid"] = int(document["pid"])
    return holder


def _write_holder(fd: int, command: str) -> None:
    holder: LibraryLockMetadata = {
        "schema_version": 1,
        "command": command,
        "acquired_at": _format_utc(datetime.now(UTC)),
        "pid": os.getpid(),
    }
    validate_library_lock_metadata(holder)
    data = (json.dumps(holder) + "\n").encode("ascii")
    os.lseek(fd, 0, os.SEEK_SET)
    if os.write(fd, data) != len(data):
        raise LibraryLockError()
    os.ftruncate(fd, len(data))


def _windows_link(status: os.stat_result) -> bool:
    return os.name == "nt" and status.st_reparse_tag in (
        stat.IO_REPARSE_TAG_SYMLINK,
        stat.IO_REPARSE_TAG_MOUNT_POINT,
    )


def _parse_mountinfo(text: str) -> frozenset[str]:
    mounts = set()
    for line in text.split("\n"):
        if line:
            fields = line.split(" ", 5)
            if len(fields) != 6 or not fields[4].startswith("/"):
                raise OSError("invalid mount table")
            path = _MOUNT_ESCAPE.sub(lambda match: chr(int(match[1], 8)), fields[4])
            mounts.add(os.path.normpath(path))
    return frozenset(mounts)


def _linux_mounts() -> frozenset[str] | None:
    if sys.platform.startswith("linux"):
        return _parse_mountinfo(os.fsdecode(Path("/proc/self/mountinfo").read_bytes()))
    return None


def _is_mount_point(path: Path, linux_mounts: frozenset[str] | None) -> bool:
    return (linux_mounts is not None and os.path.normpath(path) in linux_mounts) or path.is_mount()


def outer_lock_path(state: LibraryState) -> Path:
    return state.library_dir.parent / f".lock-{state.key}"


def _preflight(state: LibraryState) -> None:
    outer = outer_lock_path(state)
    inner = state.library_dir / "library.lock"
    state.check_paths(state.library_dir.parent, outer, inner)
    for directory in (state.root, state.library_dir.parent, state.library_dir):
        try:
            status = directory.lstat()
        except FileNotFoundError:
            break
        if _windows_link(status) or not stat.S_ISDIR(status.st_mode):
            raise LibraryLockError()
    _lock_file_status(outer, empty=True)
    _lock_file_status(inner)


def _lock_file_status(path: Path, *, empty: bool = False) -> os.stat_result | None:
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    if (
        _windows_link(status) or not stat.S_ISREG(status.st_mode)
        or status.st_nlink != 1 or (empty and status.st_size != 0)
        or _is_mount_point(path, _linux_mounts())
    ):
        raise LibraryLockError()
    return status


def _open_lock_file(path: Path, *, create: bool, exclusive: bool = False) -> int:
    if exclusive:
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
    else:
        flags = os.O_RDWR if create else os.O_RDONLY
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    return os.open(path, flags, 0o600)


def _open_lock(state: LibraryState, *, create: bool) -> int | None:
    path = state.library_dir / "library.lock"
    missing = _lock_file_status(path) is None
    if missing:
        if not create:
            return None
        state.library_dir.mkdir(parents=True, exist_ok=True)
        _preflight(state)
    try:
        fd = _open_lock_file(path, create=create, exclusive=missing)
    except FileExistsError:
        if not missing:
            raise
        _lock_file_status(path)
        fd = _open_lock_file(path, create=create)
    try:
        _check_current_lock(fd, path)
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        raise
    return fd


def _check_current_lock(fd: int, path: Path, *, empty: bool = False) -> os.stat_result:
    opened = os.fstat(fd)
    if opened.st_nlink != 1:
        raise LibraryLockError()
    current = path.lstat()
    if not (
        stat.S_ISREG(opened.st_mode) and stat.S_ISREG(current.st_mode)
        and current.st_nlink == 1
        and not _windows_link(current) and os.path.samestat(opened, current)
        and (not empty or opened.st_size == current.st_size == 0)
        and not _is_mount_point(path, _linux_mounts())
    ):
        raise LibraryLockError()
    return current


def _try_file_lock(fd: int) -> bool:
    try:
        if os.name == "nt":
            os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in _CONTENTION:
            return False
        raise
    return True


# Retry the OS operation directly if acquisition failed before recording ownership.
_acquire_raw_for_cleanup = _try_file_lock


def _try_lock(fd: int) -> bool:
    return _try_file_lock(fd)


def _unlock_windows(fd: int) -> None:
    if os.name == "nt":
        os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def _close_inner(fd: int, *, locked: bool) -> None:
    try:
        if locked:
            with suppress(OSError):
                _unlock_windows(fd)
    finally:
        with suppress(OSError):
            os.close(fd)


def _remove_empty_lock(path: Path, opened: os.stat_result) -> None:
    current = _lock_file_status(path, empty=True)
    if current is not None and os.path.samestat(opened, current):
        path.unlink(missing_ok=True)


@dataclass
class _OuterLock:
    path: Path
    fd: int
    created: bool = False
    locked: bool = False
    retired: os.stat_result | None = None

    def retire(self) -> None:
        if not self.locked:
            raise LibraryLockError()
        opened = _check_current_lock(self.fd, self.path, empty=True)
        if os.name == "nt":
            self.retired = opened
        else:
            _remove_empty_lock(self.path, opened)

    def retire_if_created(self) -> None:
        if self.created:
            with suppress(OSError, LibraryLockError):
                if not self.locked:
                    self.locked = _acquire_raw_for_cleanup(self.fd)
                if self.locked:
                    self.retire()

    def close(self) -> None:
        # Closing this descriptor releases the outer lock on both platforms.
        with suppress(OSError):
            os.close(self.fd)
        if self.retired is not None:
            with suppress(OSError, LibraryLockError):
                _remove_empty_lock(self.path, self.retired)


def _wait(deadline: float, backoff: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LibraryLockHeld()
    time.sleep(min(backoff, remaining))
    return min(backoff * 2, 0.25)


@contextmanager
def _hold_outer(path: Path, *, create: bool, deadline: float) -> Iterator[_OuterLock | None]:
    backoff = 0.05
    while True:
        exists = _lock_file_status(path, empty=True) is not None
        if not exists and not create:
            yield None
            return
        created = False
        try:
            if create and not exists:
                try:
                    fd = _open_lock_file(path, create=True, exclusive=True)
                except FileExistsError:
                    _lock_file_status(path, empty=True)
                    fd = _open_lock_file(path, create=True)
                else:
                    created = True
            else:
                fd = _open_lock_file(path, create=create)
        except FileNotFoundError:
            if not create and _lock_file_status(path, empty=True) is None:
                yield None
                return
            if time.monotonic() >= deadline:
                raise LibraryLockError() from None
            continue
        lease = _OuterLock(path, fd, created=created)
        yielded = False
        try:
            while not _try_file_lock(fd):
                backoff = _wait(deadline, backoff)
            lease.locked = True
            try:
                _check_current_lock(fd, path, empty=True)
            except (FileNotFoundError, LibraryLockError):
                if os.name == "nt" or os.fstat(fd).st_nlink != 0:
                    raise
            else:
                yielded = True
                yield lease
                return
        except BaseException as error:
            if not yielded and not isinstance(error, LibraryLockHeld):
                lease.retire_if_created()
            raise
        finally:
            lease.close()
        if not create and _lock_file_status(path, empty=True) is None:
            yield None
            return
        if time.monotonic() >= deadline:
            raise LibraryLockHeld()


def _holder_for_state(state: LibraryState) -> LibraryLockMetadata | None:
    with suppress(OSError, LibraryLockError):
        fd = _open_lock(state, create=False)
        if fd is not None:
            try:
                return _read_holder(fd)
            finally:
                os.close(fd)
    return None


@contextmanager
def hold_probe_lock(state: LibraryState) -> Iterator[bool | None]:
    """Hold a free existing lock. Yield True for contention or None for absence."""
    stack = ExitStack()
    fd = None
    acquired = False
    try:
        try:
            _preflight(state)
            outer = stack.enter_context(_hold_outer(outer_lock_path(state), create=False, deadline=time.monotonic()))
            fd = _open_lock(state, create=False)
            if fd is not None:
                acquired = _try_lock(fd)
                if acquired:
                    _check_current_lock(fd, state.library_dir / "library.lock")
        except LibraryLockHeld:
            yield True
            return
        except OSError:
            raise LibraryLockError() from None
        yield (None if outer is None else False) if fd is None else not acquired
    finally:
        if fd is not None:
            _close_inner(fd, locked=acquired)
        stack.close()


def probe_library_lock(state: LibraryState) -> bool:
    """Return whether the existing OS lock is held, without creating or updating it."""
    with hold_probe_lock(state) as held:
        return held is True


@contextmanager
def acquire_library_lock(
    state: LibraryState, *, command: str, timeout: float = DEFAULT_LOCK_TIMEOUT
) -> Iterator[LibraryLock]:
    """Hold the exclusive OS lock and retain the lock file after releasing it."""
    if command not in _COMMANDS:
        raise ValueError("invalid library lock command")
    if not 0 <= timeout <= DEFAULT_LOCK_TIMEOUT:
        raise ValueError("invalid library lock timeout")

    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        try:
            _preflight(state)
            outer_path = outer_lock_path(state)
            outer_path.parent.mkdir(parents=True, exist_ok=True)
            outer = stack.enter_context(_hold_outer(outer_path, create=True, deadline=deadline))
            assert outer is not None
        except LibraryLockHeld:
            raise LibraryLockHeld(_holder_for_state(state)) from None
        except OSError:
            raise LibraryLockError() from None
        fd = None
        locked = False
        contended = False
        lock = LibraryLock()
        try:
            _preflight(state)
            fd = _open_lock(state, create=True)
            assert fd is not None
            backoff = 0.05
            while not _try_lock(fd):
                backoff = _wait(deadline, backoff)
            locked = True
            _check_current_lock(outer.fd, outer.path, empty=True)
            _check_current_lock(fd, state.library_dir / "library.lock")
            _write_holder(fd, command)
            lock._state = state
            lock._fd = fd
            lock._outer = outer
            fd = None
        except LibraryLockHeld:
            contended = True
            raise LibraryLockHeld(_read_holder(fd)) from None
        except OSError:
            raise LibraryLockError() from None
        finally:
            if lock._fd is None:
                if fd is not None:
                    _close_inner(fd, locked=locked)
                if not contended:
                    outer.retire_if_created()
        try:
            yield lock
        finally:
            lock.close_inner()
