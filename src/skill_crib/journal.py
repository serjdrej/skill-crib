"""Per-source intent and recovery. Mutating callers hold library.lock.

The caller validates the ownership file and supplies this source's current
digest. Read-only callers can inspect journal entries without taking the lock.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Any, BinaryIO, Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from skill_crib import rules
from skill_crib.state import LibraryState, StateError, _sync_directory, canonicalize_resolved_path

MAX_JOURNAL_BYTES = 16 * 1024 * 1024
Phase = Literal["prepared", "writing", "published", "rolling_back", "completed"]
RecoveryOutcome = Literal["absent", "before", "intended", "completed"]

_SOURCE = re.compile(r"[a-z0-9][a-z0-9-]*")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_UUID4 = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]+)?Z"
)
_FORBIDDEN_PATH_TEXT = re.compile(r"[\\\x00-\x1f\x7f]|^[A-Za-z]:")
_WINDOWS_RESERVED = re.compile(
    r'[<>:"|?*]|[ .]$|^(?:CON(?:IN\$|OUT\$)?|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]) *(?:\.|$)', re.I
)
_MODES = ("100644", "100755")
_TRANSITIONS = {
    "prepared": ("writing",),
    "writing": ("published", "rolling_back"),
    "published": ("completed",),
    "rolling_back": ("completed",),
    "completed": (),
}
_FILE_STATES = {
    "create": (False, True),
    "replace": (True, True),
    "delete": (True, False),
    "move": (True, True),
}


class FileState(TypedDict):
    mode: str
    sha256: str


class _PlannedWrite(TypedDict):
    path: str
    action: Literal["create", "replace", "delete", "move"]
    expected_before: FileState | None
    expected_after: FileState | None


class _BeforeImage(FileState):
    path: str


class _Recovery(TypedDict):
    started_at: str
    restored_paths: list[str]
    removed_paths: list[str]


class Journal(TypedDict):
    schema_version: int
    operation: Literal["build", "relocate", "remove"]
    operation_id: str
    source: str
    destination: str
    source_destination: NotRequired[str]
    discard: NotRequired[bool]
    manifest_id: str | None
    previous_lock_entry_sha256: str | None
    expected_lock_entry_sha256: str | None
    phase: Phase
    planned_writes: list[_PlannedWrite]
    created_directories: list[str]
    before_images: list[_BeforeImage]
    recovery: NotRequired[_Recovery]


class JournalError(Exception):
    """Unusable local state (exit 5). Diagnostics use relative paths."""

    exit_code = 5


class JournalNamedCaseError(JournalError):
    """One of the two cases in which recovery cannot claim an outcome."""

    def __init__(self, case: Literal[1, 2], path: str) -> None:
        self.case = case
        self.path = path
        reason = {
            1: "unexpected tree or ownership state",
            2: "before-image is missing or damaged",
        }[case]
        super().__init__(f"journal named case {case}: {reason} at {path!r}")


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _valid_path(value: object) -> bool:
    return (
        isinstance(value, str)
        and not _FORBIDDEN_PATH_TEXT.search(value)
        and all(component not in ("", ".", "..") for component in value.split("/"))
    )


def _valid_paths(value: object) -> bool:
    return (
        isinstance(value, list)
        and all(_valid_path(path) for path in value)
        and len(set(value)) == len(value)
    )


def _valid_state(value: object) -> bool:
    return (
        isinstance(value, dict)
        and value.keys() == {"mode", "sha256"}
        and value["mode"] in _MODES
        and _matches(_DIGEST, value["sha256"])
    )


def _valid_write(value: object) -> bool:
    if not isinstance(value, dict) or value.keys() != _PlannedWrite.__required_keys__:
        return False
    action = value["action"]
    if not isinstance(action, str) or action not in _FILE_STATES or not _valid_path(value["path"]):
        return False
    return all(
        _valid_state(value[key]) if present else value[key] is None
        for key, present in zip(("expected_before", "expected_after"), _FILE_STATES[action])
    )


def _valid_image(value: object) -> bool:
    return (
        isinstance(value, dict)
        and value.keys() == {"path", "mode", "sha256"}
        and _valid_path(value["path"])
        and _valid_state({"mode": value["mode"], "sha256": value["sha256"]})
    )


def _valid_recovery(value: object) -> bool:
    if not isinstance(value, dict) or value.keys() != _Recovery.__required_keys__:
        return False
    timestamp = value["started_at"]
    if not _matches(_TIMESTAMP, timestamp):
        return False
    try:
        datetime.fromisoformat(timestamp)
    except ValueError:
        return False
    return _valid_paths(value["restored_paths"]) and _valid_paths(value["removed_paths"])


def validate_journal(document: object) -> Journal:
    """Validate the version 1 schema and cross-rules, returning a normalized record."""
    invalid = JournalError("the intent journal is invalid")
    if not isinstance(document, dict):
        raise invalid
    # Explicit optional keys also work on Python 3.12, where postponed
    # annotations prevent TypedDict from resolving NotRequired at runtime.
    optional = {"source_destination", "discard", "recovery"}
    required = Journal.__annotations__.keys() - optional
    if not required <= document.keys() <= required | optional:
        raise invalid

    version = document["schema_version"]
    if type(version) not in (int, float, Decimal) or version != 1:
        raise invalid
    if (
        document["operation"] not in ("build", "relocate", "remove")
        or document["phase"] not in tuple(_TRANSITIONS)
        or not _matches(_UUID4, document["operation_id"])
        or not _matches(_SOURCE, document["source"])
        or not _valid_path(document["destination"])
        or ("source_destination" in document and not _valid_path(document["source_destination"]))
        or ("discard" in document and type(document["discard"]) is not bool)
        or ("recovery" in document and not _valid_recovery(document["recovery"]))
    ):
        raise invalid
    for field in ("manifest_id", "previous_lock_entry_sha256", "expected_lock_entry_sha256"):
        if document[field] is not None and not _matches(_DIGEST, document[field]):
            raise invalid
    for field, valid_item in (("planned_writes", _valid_write), ("before_images", _valid_image)):
        if not isinstance(document[field], list) or not all(map(valid_item, document[field])):
            raise invalid
    if not _valid_paths(document["created_directories"]) or rules.violations("intent-journal", document):
        raise invalid
    return cast(Journal, {**document, "schema_version": 1})


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _invalid_constant(_: str) -> None:
    raise ValueError


@contextmanager
def _io_errors(relative: str) -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError):
        # File names and OS diagnostics can reveal absolute paths.
        raise JournalError(f"cannot access journal or tree at {relative!r}") from None


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0) & 0x20000000)


@dataclass(frozen=True)
class _Entry:
    name: Path | str
    fd: int | None = None

    def stat(self) -> os.stat_result | None:
        try:
            return os.stat(self.name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def unlink(self) -> None:
        os.unlink(self.name, dir_fd=self.fd)

    def rmdir(self) -> None:
        os.rmdir(self.name, dir_fd=self.fd)

    def mkdir(self, mode: int = 0o777) -> None:
        os.mkdir(self.name, mode, dir_fd=self.fd)

    def replace(self, target: _Entry) -> None:
        os.replace(self.name, target.name, src_dir_fd=self.fd, dst_dir_fd=target.fd)

    def sibling(self, name: str) -> _Entry:
        return _Entry(name, self.fd) if self.fd is not None else _Entry(Path(self.name).with_name(name))

    def sync_parent(self) -> None:
        if self.fd is not None:
            os.fsync(self.fd)
        else:
            _sync_directory(Path(self.name).parent)


@contextmanager
def _open_regular(entry: _Entry) -> Iterator[BinaryIO]:
    info = entry.stat()
    if info is None:
        raise FileNotFoundError
    if _is_link(info) or not stat.S_ISREG(info.st_mode):
        raise OSError
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(entry.name, flags, dir_fd=entry.fd), "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError
        yield handle


def _open_directory(entry: _Entry) -> int:
    return os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=entry.fd)


def _directory_fd_identity(fd: int) -> tuple[int, int]:
    info = os.fstat(fd)
    return info.st_dev, info.st_ino


def _close_directory_fd(fd: int, expected_identity: tuple[int, int] | None = None) -> None:
    try:
        if expected_identity is not None:
            try:
                info = os.fstat(fd)
            except OSError:
                return
            if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != expected_identity:
                return
        os.close(fd)
    except OSError:
        pass


def _open_directory_child(entry: _Entry, parent_fd: int, *, close_parent: bool) -> tuple[int, tuple[int, int]]:
    child = _open_directory(entry)
    child_identity = None
    try:
        child_identity = _directory_fd_identity(child)
        if close_parent:
            os.close(parent_fd)
    except BaseException:
        _close_directory_fd(child, child_identity)
        raise
    return child, child_identity


def _write_new(entry: _Entry, write: Callable[[BinaryIO], object], *, mode: int) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    descriptor = os.open(entry.name, flags, 0o600, dir_fd=entry.fd)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            write(handle)
            handle.flush()
            if os.name == "posix":
                os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
    except BaseException:
        try:
            entry.unlink()
        except OSError:
            pass
        raise


def _atomic_write(path: Path, temporary: Path, write: Callable[[BinaryIO], object], *, mode: int) -> None:
    _write_new(_Entry(temporary), write, mode=mode)
    try:
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass  # A crash can leave a private state staging file.


def _check_state(state: LibraryState, *paths: Path) -> None:
    try:
        root = Path(os.path.realpath(state.root))
    except (OSError, ValueError):
        raise JournalError("the journal state root cannot be resolved") from None
    if root != state.root:
        raise JournalError("the journal state root changed")
    try:
        state.check_paths(*paths)
    except StateError as error:
        raise JournalError(str(error)) from None


def _directory_exists(path: Path) -> bool:
    info = _Entry(path).stat()
    if info is None:
        return False
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise OSError
    return True


def _state_directory_exists(state: LibraryState, path: Path) -> bool:
    directory = state.root
    if not _directory_exists(directory):
        return False
    for part in path.relative_to(directory).parts:
        directory /= part
        if not _directory_exists(directory):
            return False
    return True


def _try_rmdir(entry: _Entry) -> None:
    try:
        entry.rmdir()
    except OSError as error:
        if error.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
            raise
    else:
        entry.sync_parent()


def _remove_regular(path: Path) -> None:
    info = _Entry(path).stat()
    if info is not None:
        if _is_link(info) or not stat.S_ISREG(info.st_mode):
            raise OSError
        path.unlink()


def _private_directory(path: Path) -> None:
    if _directory_exists(path):
        return
    path.mkdir(mode=0o700)
    if os.name == "posix":
        path.chmod(0o700)
    _sync_directory(path.parent)


def _state_parents(path: Path) -> None:
    missing = []
    while not path.is_dir():
        missing.append(path)
        path = path.parent
    for path in reversed(missing):
        path.mkdir()
        _sync_directory(path.parent)


@dataclass(frozen=True)
class _JournalFiles:
    state: LibraryState
    source: str

    def __post_init__(self) -> None:
        if not _matches(_SOURCE, self.source):
            raise JournalError("the intent journal source id is invalid")

    @property
    def directory(self) -> Path:
        return self.state.library_dir / "journal"

    @property
    def entry(self) -> Path:
        return self.directory / f"src-{self.source}.json"

    @property
    def before(self) -> Path:
        return self.directory / f"src-{self.source}.before"

    @property
    def temporary(self) -> Path:
        digest = hashlib.sha256(self.source.encode("ascii")).hexdigest()
        return self.directory / f".entry-{digest}.tmp"

    @property
    def staging(self) -> Path:
        return self.temporary.with_suffix(".restore")

    @property
    def staging_temporary(self) -> Path:
        return self.staging.with_suffix(".restore.tmp")

    @property
    def relative(self) -> str:
        return f"journal/{self.entry.name}"

    def read(self) -> Journal | None:
        _check_state(self.state, self.directory, self.entry)
        with _io_errors(self.relative):
            if not _state_directory_exists(self.state, self.directory):
                return None
            try:
                with _open_regular(_Entry(self.entry)) as handle:
                    data = handle.read(MAX_JOURNAL_BYTES + 1)
            except FileNotFoundError:
                return None
        try:
            if len(data) > MAX_JOURNAL_BYTES or data.startswith(b"\xef\xbb\xbf"):
                raise ValueError
            document = validate_journal(json.loads(
                data.decode("utf-8"),
                parse_float=Decimal,
                parse_constant=_invalid_constant,
                object_pairs_hook=_unique_object,
            ))
            if document["source"] == self.source:
                return document
        except (JournalError, ValueError, RecursionError, DecimalException):
            pass
        raise JournalError(f"invalid intent journal at {self.relative!r}")

    def write(self, document: Journal, *, data: bytes | None = None) -> None:
        if data is None:
            data = self.serialize(document)
        temporary = self.temporary
        _check_state(self.state, self.directory, self.entry, temporary)
        with _io_errors(self.relative):
            if not _state_directory_exists(self.state, self.directory):
                raise OSError
            _remove_regular(temporary)
            _atomic_write(self.entry, temporary, lambda handle: handle.write(data), mode=0o600)

    def serialize(self, document: Journal, *, optional: bool = False) -> bytes:
        validated = validate_journal(document)
        data = (json.dumps(validated, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(data) > MAX_JOURNAL_BYTES and not optional:
            raise JournalError(f"intent journal is too large at {self.relative!r}")
        return data

    def save_image(self, source: BinaryIO, digest: str) -> None:
        image = self.before / digest
        temporary = self.before / f".{uuid4().hex}.tmp"
        _check_state(self.state, self.directory, self.before, image, temporary)
        with _io_errors(f"journal/{self.before.name}/{digest}"):
            if not _state_directory_exists(self.state, self.before):
                _private_directory(self.before)
            if _Entry(image).stat() is not None:
                with _open_regular(_Entry(image)) as handle:
                    if hashlib.file_digest(handle, "sha256").hexdigest() == digest:
                        return
            _atomic_write(image, temporary, lambda handle: _copy(source, handle, digest), mode=0o600)

    def image(self, digest: str, relative: str) -> Path:
        image = self.before / digest
        try:
            _check_state(self.state, self.directory, self.before, image)
            if _state_directory_exists(self.state, self.before):
                with _open_regular(_Entry(image)) as handle:
                    if hashlib.file_digest(handle, "sha256").hexdigest() == digest:
                        return image
        except (JournalError, OSError):
            pass
        raise JournalNamedCaseError(2, relative)

    def read_stage(self, document: Journal) -> _Stage | None:
        _check_state(self.state, self.directory, self.staging)
        with _io_errors(self.relative):
            if not _state_directory_exists(self.state, self.directory):
                raise OSError
            try:
                with _open_regular(_Entry(self.staging)) as handle:
                    data = handle.read(MAX_JOURNAL_BYTES + 1)
            except FileNotFoundError:
                return None
            if len(data) > MAX_JOURNAL_BYTES:
                raise ValueError
            try:
                parsed = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
                return _Stage.parse(parsed, document["operation_id"])
            except RecursionError:
                raise ValueError from None

    def write_stage(self, document: Journal, stage: _Stage) -> None:
        data = json.dumps({
            "operation_id": document["operation_id"],
            "path": stage.path,
            "token": stage.token,
            "identity": stage.identity,
            "copy_identity": stage.copy_identity,
        }).encode("utf-8")
        _check_state(self.state, self.directory, self.staging, self.staging_temporary)
        with _io_errors(self.relative):
            if not _state_directory_exists(self.state, self.directory):
                raise OSError
            _remove_regular(self.staging_temporary)
            _atomic_write(self.staging, self.staging_temporary, lambda handle: handle.write(data), mode=0o600)

    def clear_stage(self) -> None:
        _check_state(self.state, self.directory, self.staging, self.staging_temporary)
        with _io_errors(self.relative):
            if not _state_directory_exists(self.state, self.directory):
                raise OSError
            _remove_regular(self.staging_temporary)
            _remove_regular(self.staging)
            _sync_directory(self.directory)

    def cleanup(self, document: Journal) -> None:
        paths = [self.before / digest for digest in sorted({item["sha256"] for item in document["before_images"]})]
        _check_state(self.state, self.directory, self.entry, self.before, self.temporary, *paths)
        with _io_errors(self.relative):
            if not _state_directory_exists(self.state, self.directory):
                raise OSError
            if document["operation"] == "build":
                _ApplyFiles(self.state, self.source).clear_stage()
            _remove_regular(self.temporary)
            if _state_directory_exists(self.state, self.before):
                for path in paths:
                    _remove_regular(path)
                _sync_directory(self.before)
                _try_rmdir(_Entry(self.before))
            self.entry.unlink()
            _sync_directory(self.directory)


class _ApplyFiles(_JournalFiles):
    """Forward staging uses a separate slot from rollback staging."""

    @property
    def staging(self) -> Path:
        return self.temporary.with_suffix(".apply")

    @property
    def staging_temporary(self) -> Path:
        return self.staging.with_suffix(".apply.tmp")


def read_journal(state: LibraryState, source_id: str) -> Journal | None:
    """Read the source's current entry, or return None when absent."""
    return _JournalFiles(state, source_id).read()


def list_journals(state: LibraryState) -> dict[str, Journal | JournalError]:
    """Scan entries by source id, retaining per-source errors for reporting.

    A disappeared entry is skipped. An unusable journal directory raises
    JournalError for the library. Completed entries are included.
    """
    directory = state.library_dir / "journal"
    _check_state(state, directory)
    with _io_errors("journal"):
        names = sorted(path.name for path in directory.iterdir()) if _state_directory_exists(state, directory) else []

    entries: dict[str, Journal | JournalError] = {}
    for name in names:
        if not name.startswith("src-") or not name.endswith(".json"):
            continue
        source = name[4:-5]
        try:
            document = read_journal(state, source)
        except JournalError as error:
            entries[source] = error
        else:
            if document is not None:
                entries[source] = document
    return entries


def _copy(source: BinaryIO, target: BinaryIO, digest: str) -> None:
    hashed = hashlib.sha256()
    while chunk := source.read(1024 * 1024):
        target.write(chunk)
        hashed.update(chunk)
    if hashed.hexdigest() != digest:
        raise OSError


@dataclass(frozen=True)
class _Directory:
    path: Path | None
    fd: int | None

    def entry(self, name: str) -> _Entry:
        if self.path is not None:
            return _Entry(self.path / name)
        return _Entry(name, self.fd)

    def names(self) -> list[str]:
        return os.listdir(self.path if self.path is not None else self.fd)


@contextmanager
def _child_directory(entry: _Entry) -> Iterator[_Directory]:
    if entry.fd is None:
        yield _Directory(Path(entry.name), None)
        return
    fd = _open_directory(entry)
    try:
        yield _Directory(None, fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class _Stage:
    path: str
    token: str
    identity: tuple[int, int] | None = None
    copy_identity: tuple[int, int] | None = None

    @property
    def name(self) -> str:
        return f".restore-{self.token}"

    @classmethod
    def parse(cls, data: object, operation_id: str) -> _Stage:
        required = {"operation_id", "path", "token", "identity"}
        if (
            not isinstance(data, dict)
            or not required <= data.keys() <= required | {"copy_identity"}
            or data["operation_id"] != operation_id
            or not _valid_path(data["path"])
            or not _matches(_UUID4, data["token"])
        ):
            raise ValueError
        identity = _stage_identity(data["identity"])
        copy_identity = _stage_identity(data.get("copy_identity"))
        if identity is None and copy_identity is not None:
            raise ValueError
        return cls(data["path"], data["token"], identity, copy_identity)


def _stage_identity(value: object) -> tuple[int, int] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 2 or any(type(item) is not int for item in value):
        raise ValueError
    return value[0], value[1]


def _library_root(state: LibraryState, relative: str) -> Path:
    with _io_errors(relative):
        root = Path(os.path.realpath(state.original_path))
        identity = canonicalize_resolved_path(
            str(root), windows=os.name == "nt", macos=sys.platform == "darwin"
        )
    if identity != state.canonical_identity:
        raise JournalError("the library identity changed during journal recovery")
    return root


@dataclass(frozen=True)
class _Tree:
    root: _Directory
    document: Journal
    conversions: set[str]

    @classmethod
    @contextmanager
    def open(cls, root: Path, document: Journal) -> Iterator[_Tree]:
        with _io_errors(document["destination"]):
            if not _directory_exists(root):
                raise JournalNamedCaseError(1, document["destination"])
            directories = set(document["created_directories"])
            conversions = {
                f'{document["destination"]}/{write["path"]}'
                for write in document["planned_writes"]
                if write["action"] == "delete" and f'{document["destination"]}/{write["path"]}' in directories
            }
            if os.name != "posix":
                # On Windows, directory() checks stable ancestors for symlinks
                # and junctions. Concurrent parent swaps are outside D2
                # (docs/contracts.md).
                yield cls(_Directory(root, None), document, conversions)
                return

            # Pin even the resolved root without following a replaced ancestor.
            fd = _open_directory(_Entry(Path(root.anchor)))
            fd_identity = None
            try:
                fd_identity = _directory_fd_identity(fd)
                for part in root.parts[1:]:
                    fd, fd_identity = _open_directory_child(_Entry(part, fd), fd, close_parent=True)
                yield cls(_Directory(None, fd), document, conversions)
            finally:
                _close_directory_fd(fd, fd_identity)

    @contextmanager
    def directory(self, relative: str, *, create: bool = False) -> Iterator[_Directory | None]:
        parts = relative.split("/") if relative else []
        # The portable schema also admits POSIX names that Windows aliases.
        if os.name == "nt" and any(_WINDOWS_RESERVED.search(part) for part in parts):
            raise JournalError(f"cannot access tree at {relative!r}")
        fd = self.root.fd
        fd_identity = None
        path = self.root.path
        try:
            for index, part in enumerate(parts):
                if fd is not None:
                    entry = _Entry(part, fd)
                else:
                    assert path is not None
                    entry = _Entry(path / part)
                info = entry.stat()
                if info is None:
                    if not create:
                        yield None
                        return
                    entry.mkdir()
                    entry.sync_parent()
                elif _is_link(info) or not stat.S_ISDIR(info.st_mode):
                    prefix = "/".join(parts[:index + 1])
                    if not create and prefix in self.conversions and stat.S_ISREG(info.st_mode):
                        # The planned deletion is verified on its own path.
                        yield None
                        return
                    raise JournalNamedCaseError(1, relative)
                if fd is None:
                    path = Path(entry.name)
                else:
                    fd, fd_identity = _open_directory_child(
                        entry, fd, close_parent=fd_identity is not None,
                    )
            if not parts:
                yield self.root
            elif fd is not None:
                yield _Directory(None, fd)
            else:
                assert path is not None
                yield _Directory(path, None)
        finally:
            if fd_identity is not None:
                _close_directory_fd(fd, fd_identity)

    @contextmanager
    def entry(self, relative: str, *, create: bool = False) -> Iterator[_Entry | None]:
        parent, _, name = relative.rpartition("/")
        if os.name == "nt" and _WINDOWS_RESERVED.search(name):
            raise JournalError(f"cannot access tree at {relative!r}")
        with _io_errors(relative):
            try:
                with self.directory(parent, create=create) as directory:
                    yield directory.entry(name) if directory is not None else None
            except JournalNamedCaseError as error:
                if error.path == parent:
                    raise JournalNamedCaseError(1, relative) from None
                raise

    def inspect(self, relative: str) -> os.stat_result | None:
        with self.entry(relative) as entry:
            return self._inspect(entry, relative)

    def _inspect(self, entry: _Entry | None, relative: str) -> os.stat_result | None:
        info = entry.stat() if entry is not None else None
        if info is not None and _is_link(info):
            raise JournalNamedCaseError(1, relative)
        return info

    def _file_state(self, entry: _Entry | None, relative: str) -> FileState | None:
        info = self._inspect(entry, relative)
        if info is None or (relative in self.conversions and stat.S_ISDIR(info.st_mode)):
            return None
        if not stat.S_ISREG(info.st_mode):
            raise JournalNamedCaseError(1, relative)
        assert entry is not None
        with _open_regular(entry) as handle:
            return {
                "mode": "100755" if os.fstat(handle.fileno()).st_mode & stat.S_IXUSR else "100644",
                "sha256": hashlib.file_digest(handle, "sha256").hexdigest(),
            }

    def file_state(self, relative: str) -> FileState | None:
        with self.entry(relative) as entry:
            return self._file_state(entry, relative)

    @contextmanager
    def open_file(self, relative: str) -> Iterator[BinaryIO]:
        with self.entry(relative) as entry:
            if entry is None:
                raise JournalNamedCaseError(1, relative)
            with _open_regular(entry) as handle:
                yield handle

    def children(self, relative: str) -> list[tuple[str, os.stat_result | None]]:
        with _io_errors(relative), self.directory(relative) as directory:
            if directory is None:
                return []
            return [(name, directory.entry(name).stat()) for name in sorted(directory.names())]

    def remove(self, relative: str, expected: FileState) -> None:
        with self.entry(relative) as entry:
            if entry is None or not _same_state(self._file_state(entry, relative), expected):
                raise JournalNamedCaseError(1, relative)
            entry.unlink()
            entry.sync_parent()

    def prune(self, relative: str) -> None:
        with self.entry(relative) as entry:
            info = self._inspect(entry, relative)
            if info is None or (relative in self.conversions and stat.S_ISREG(info.st_mode)):
                return
            if not stat.S_ISDIR(info.st_mode):
                raise JournalNamedCaseError(1, relative)
            assert entry is not None
            _try_rmdir(entry)

    def discard_stage(
        self, stage: _Stage, expected_sha256: str, before: AbstractContextManager[BinaryIO]
    ) -> None:
        with self.entry(stage.path) as target:
            if target is None:
                return
            directory = target.sibling(stage.name)
            info = directory.stat()
            if info is None:
                return
            if _is_link(info) or not stat.S_ISDIR(info.st_mode):
                raise JournalNamedCaseError(1, stage.path)
            with _child_directory(directory) as scratch:
                if scratch.fd is not None:
                    info = os.fstat(scratch.fd)
                names = scratch.names()
                if stage.identity is None:
                    # The process had not recorded ownership or written any bytes.
                    if names:
                        raise JournalNamedCaseError(1, stage.path)
                else:
                    if (
                        (info.st_dev, info.st_ino) != stage.identity
                        or names not in ([], ["content"], ["pending"])
                    ):
                        raise JournalNamedCaseError(1, stage.path)
                    if names:
                        self._discard_stage_file(scratch.entry(names[0]), names[0], stage, expected_sha256, before)
            directory.rmdir()
            directory.sync_parent()

    def _discard_stage_file(
        self, entry: _Entry, name: str, stage: _Stage, expected_sha256: str,
        before: AbstractContextManager[BinaryIO],
    ) -> None:
        try:
            with _open_regular(entry) as handle:
                info = os.fstat(handle.fileno())
                if stage.copy_identity is not None and (info.st_dev, info.st_ino) != stage.copy_identity:
                    raise JournalNamedCaseError(1, stage.path)
                if name == "content":
                    if hashlib.file_digest(handle, "sha256").hexdigest() != expected_sha256:
                        raise JournalNamedCaseError(1, stage.path)
                elif stage.copy_identity is None:
                    # Creation can be interrupted before the empty work file
                    # is recorded. Copying starts only after that record.
                    if info.st_size != 0:
                        raise JournalNamedCaseError(1, stage.path)
                else:
                    with before as expected:
                        while chunk := handle.read(1024 * 1024):
                            if expected.read(len(chunk)) != chunk:
                                raise JournalNamedCaseError(1, stage.path)
        except OSError:
            raise JournalNamedCaseError(1, stage.path) from None
        entry.unlink()

    def restore(
        self, files: _JournalFiles, relative: str, source: BinaryIO, wanted: FileState, current: FileState | None
    ) -> None:
        with self.entry(relative, create=True) as target:
            assert target is not None
            if not _same_state(self._file_state(target, relative), current):
                raise JournalNamedCaseError(1, relative)
            # Only an exclusively allocated private workspace from this operation
            # may be cleaned on resume. A sibling file's bytes prove no ownership.
            stage = _Stage(relative, uuid4().hex)
            directory = target.sibling(stage.name)
            if directory.stat() is not None:
                raise JournalNamedCaseError(1, relative)
            files.write_stage(self.document, stage)
            directory.mkdir(0o700)
            directory.sync_parent()
            with _child_directory(directory) as scratch:
                info = os.fstat(scratch.fd) if scratch.fd is not None else directory.stat()
                assert info is not None
                stage = _Stage(relative, stage.token, (info.st_dev, info.st_ino))
                files.write_stage(self.document, stage)
                pending = scratch.entry("pending")
                content = scratch.entry("content")
                mode = 0o755 if wanted["mode"] == "100755" else 0o644

                def copy_pending(handle: BinaryIO) -> None:
                    info = os.fstat(handle.fileno())
                    files.write_stage(
                        self.document, _Stage(relative, stage.token, stage.identity, (info.st_dev, info.st_ino))
                    )
                    _copy(source, handle, wanted["sha256"])

                # Seal the verified bytes by renaming the completed work file.
                _write_new(pending, copy_pending, mode=mode)
                pending.replace(content)
                content.sync_parent()
                if not _same_state(self._file_state(target, relative), current):
                    raise JournalNamedCaseError(1, relative)
                content.replace(target)
                target.sync_parent()
            directory.rmdir()
            directory.sync_parent()
            files.clear_stage()


def _same_state(observed: FileState | None, expected: FileState | None) -> bool:
    if os.name == "nt" and observed is not None and expected is not None:
        # Windows chmod has no executable bit. Both Git regular modes are files.
        return observed["sha256"] == expected["sha256"]
    return observed == expected


@dataclass(frozen=True)
class _Target:
    relative: str
    path: str
    before: FileState | None
    after: FileState | None
    action: Literal["create", "replace", "delete", "move"]


def _targets(document: Journal) -> Iterator[tuple[_Target, _Target | None]]:
    """Yield the original file and, for a move, its separate new location."""
    for write in document["planned_writes"]:
        path = write["path"]
        action = write["action"]
        destination = f'{document["destination"]}/{path}'
        if action == "move":
            source = f'{document["source_destination"]}/{path}'
            yield (
                _Target(source, path, write["expected_before"], None, action),
                _Target(destination, path, None, write["expected_after"], action),
            )
        else:
            yield _Target(destination, path, write["expected_before"], write["expected_after"], action), None


def _recovery_started() -> _Recovery:
    return {
        "started_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "restored_paths": [],
        "removed_paths": [],
    }


def _verify_state(tree: _Tree, target: _Target, expected: FileState | None) -> None:
    if not _same_state(tree.file_state(target.relative), expected):
        raise JournalNamedCaseError(1, target.relative)


def _verify_targets(
    tree: _Tree, targets: list[tuple[_Target, _Target | None]], *, before: bool
) -> None:
    for original, moved in targets:
        _verify_state(tree, original, original.before if before else original.after)
        if moved is not None:
            _verify_state(tree, moved, None if before else moved.after)


def _verify_owned_paths(
    tree: _Tree, owned_paths: Iterable[Mapping[str, str]], *,
    allow_missing: bool = False,
    created_directories: Mapping[str, str] | None = None,
    created_files: Mapping[str, str] | None = None,
) -> None:
    created_directories = created_directories or {}
    created_files = created_files or {}
    destination = tree.document["destination"]
    for item in owned_paths:
        relative = f'{destination}/{item["path"]}'
        expected = FileState(mode=item["mode"], sha256=item["sha256"])
        if allow_missing:
            parts = item["path"].split("/")
            ancestor_is_created_file = False
            for index in range(1, len(parts)):
                prefix = f'{destination}/{"/".join(parts[:index])}'
                created_file = created_files.get(rules.collision_key(prefix))
                if created_file is None:
                    continue
                try:
                    info = tree.inspect(prefix)
                except JournalNamedCaseError as error:
                    if error.path == prefix:
                        raise JournalNamedCaseError(1, relative) from None
                    raise
                if info is None:
                    ancestor_is_created_file = True
                    break
                if stat.S_ISREG(info.st_mode):
                    if prefix == created_file:
                        ancestor_is_created_file = True
                        break
                    actual = tree.inspect(created_file)
                    if actual is not None and os.path.samestat(actual, info):
                        ancestor_is_created_file = True
                        break
                    raise JournalNamedCaseError(1, relative)
                raise JournalNamedCaseError(1, relative)
            if ancestor_is_created_file:
                continue
            created_dir = created_directories.get(rules.collision_key(relative))
            if created_dir is not None:
                info = tree.inspect(relative)
                if info is None:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if created_dir == relative:
                        continue
                    actual = tree.inspect(created_dir)
                    if actual is not None and os.path.samestat(actual, info):
                        continue
                raise JournalNamedCaseError(1, relative)
            observed = tree.file_state(relative)
            if observed is None:
                continue
        else:
            observed = tree.file_state(relative)
        if not _same_state(observed, expected):
            raise JournalNamedCaseError(1, relative)


def _verify_images(
    files: _JournalFiles, document: Journal, targets: list[tuple[_Target, _Target | None]]
) -> dict[str, Path]:
    originals = {original.path: original.relative for original, _ in targets}
    return {
        image["path"]: files.image(image["sha256"], originals[image["path"]])
        for image in document["before_images"]
    }


def _verify_directories_not_created(tree: _Tree) -> None:
    for relative in tree.document["created_directories"]:
        info = tree.inspect(relative)
        # A planned directory can take the place of a file verified above.
        if info is not None and not (relative in tree.conversions and stat.S_ISREG(info.st_mode)):
            raise JournalNamedCaseError(1, relative)


def prepare_journal(state: LibraryState, document: Journal) -> Journal:
    """Verify the pre-write tree, save required bytes and publish prepared intent.

    The caller supplies the plan before any tree mutation. A move without a
    saved image must keep at least one copy at all times. An existing entry
    must be recovered or cleaned up first.
    """
    document = validate_journal(document)
    files = _JournalFiles(state, document["source"])
    if document["phase"] != "prepared" or files.read() is not None:
        raise JournalError(f"cannot prepare intent at {files.relative!r}")
    data = files.serialize(document)
    # Required recovery phases must fit. The rollback checkpoint is optional.
    files.serialize({**document, "phase": "rolling_back"})
    _check_state(state, files.directory, files.entry, files.before, files.temporary)

    root = _library_root(state, document["destination"])
    with _Tree.open(root, document) as tree:
        targets = list(_targets(document))
        _verify_targets(tree, targets, before=True)
        _verify_directories_not_created(tree)

        with _io_errors(files.relative):
            _state_directory_exists(state, files.before)
            _state_parents(files.directory.parent)
            _private_directory(files.directory)
        images = {image["path"]: image["sha256"] for image in document["before_images"]}
        for original, _ in targets:
            if original.path in images:
                with tree.open_file(original.relative) as source:
                    files.save_image(source, images[original.path])
    files.write(document, data=data)
    return document


def _transition(files: _JournalFiles, document: Journal, phase: Phase) -> Journal:
    if phase not in _TRANSITIONS[document["phase"]]:
        raise JournalError(f"invalid journal phase transition at {files.relative!r}")
    updated = document.copy()
    updated["phase"] = phase
    if phase == "rolling_back":
        updated["recovery"] = _recovery_started()
        data = files.serialize(updated, optional=True)
        if len(data) <= MAX_JOURNAL_BYTES:
            files.write(updated, data=data)
            return updated
    updated.pop("recovery", None)
    files.write(updated)
    return updated


def advance_phase(state: LibraryState, source_id: str, phase: Phase) -> Journal:
    """Persist one legal phase transition for the source under library.lock."""
    files = _JournalFiles(state, source_id)
    document = files.read()
    if document is None:
        raise JournalError(f"intent journal is missing at {files.relative!r}")
    if phase == "completed" and phase in _TRANSITIONS[document["phase"]]:
        _verify_images(files, document, list(_targets(document)))
    return _transition(files, document, phase)


def cleanup_completed(state: LibraryState, source_id: str) -> bool:
    """Remove a completed entry and its images. An absent entry returns False."""
    files = _JournalFiles(state, source_id)
    document = files.read()
    if document is None:
        return False
    if document["phase"] != "completed":
        raise JournalError(f"intent journal is unfinished at {files.relative!r}")
    _library_root(state, document["destination"])
    files.cleanup(document)
    return True


def _check_converted_directories(
    tree: _Tree, targets: list[tuple[_Target, _Target | None]], *, allowed: Iterable[str] = (),
) -> None:
    """A directory that must turn back into a file cannot hold unplanned data."""
    directories = tree.document["created_directories"]
    planned = {rules.collision_key(path): path for path in directories}
    planned.update(
        (rules.collision_key(target.relative), target.relative)
        for target, _ in targets if target.after is not None
    )
    planned.update((rules.collision_key(path), path) for path in allowed)
    directory_paths = set(directories)
    for converted in sorted(tree.conversions):
        pending = [converted]
        while pending:
            relative = pending.pop()
            info = tree.inspect(relative)
            if info is None or not stat.S_ISDIR(info.st_mode):
                continue
            seen = set()
            for name, child_info in tree.children(relative):
                child_relative = f"{relative}/{name}"
                recorded = planned.get(rules.collision_key(child_relative))
                if recorded is None or recorded in seen:
                    raise JournalNamedCaseError(1, child_relative)
                seen.add(recorded)
                # Directory listings can return a different normalization
                # on macOS. Distinguish that alias from a second entry.
                if recorded != child_relative:
                    actual = tree.inspect(recorded)
                    if actual is None or child_info is None or not os.path.samestat(actual, child_info):
                        raise JournalNamedCaseError(1, child_relative)
                if recorded in directory_paths:
                    pending.append(recorded)


def _checkpoint(
    files: _JournalFiles, document: Journal, restored: list[str], removed: list[str]
) -> None:
    recovery = document.get("recovery") or _recovery_started()
    updated = {
        **document, "recovery": {**recovery, "restored_paths": restored, "removed_paths": removed},
    }
    data = files.serialize(updated, optional=True)
    # The tree is the source of truth when resuming. Progress is optional
    # when duplicating the paths would overflow the journal's byte limit.
    if len(data) <= MAX_JOURNAL_BYTES:
        files.write(updated, data=data)


def _apply_temporary_path(files: _JournalFiles, document: Journal) -> str | None:
    """Return the forward scratch path recorded for an interrupted build."""
    if document["operation"] != "build" or document["phase"] != "writing":
        return None
    stage = _ApplyFiles(files.state, files.source).read_stage(document)
    if stage is None:
        return None
    parent, separator, _ = stage.path.rpartition("/")
    return f"{parent + '/' if separator else ''}.apply-{stage.token}.tmp"


def _inspect_rollback(
    document: Journal, tree: _Tree, targets: list[tuple[_Target, _Target | None]], images: dict[str, Path],
    apply_temporary: str | None = None,
) -> tuple[dict[str, FileState | None], list[str], list[str]]:
    recovery = document.get("recovery") or _recovery_started()
    restored = recovery["restored_paths"].copy()
    removed = recovery["removed_paths"].copy()
    restored_paths = set(restored)
    removed_paths = set(removed)
    observed: dict[str, FileState | None] = {}
    for original, moved in targets:
        current = tree.file_state(original.relative)
        checkpointed = original.path in (removed_paths if original.action == "create" else restored_paths)
        if not (_same_state(current, original.before) or
                (not checkpointed and _same_state(current, original.after))):
            raise JournalNamedCaseError(1, original.relative)
        observed[original.relative] = current
        if moved is not None:
            destination = tree.file_state(moved.relative)
            if destination is not None and (
                moved.path in removed_paths or not _same_state(destination, moved.after)
            ):
                raise JournalNamedCaseError(1, moved.relative)
            observed[moved.relative] = destination
            if current is None and destination is None and original.path not in images:
                raise JournalNamedCaseError(1, original.relative)

    for relative in document["created_directories"]:
        info = tree.inspect(relative)
        if info is not None and not (
            stat.S_ISDIR(info.st_mode) or (relative in tree.conversions and stat.S_ISREG(info.st_mode))
        ):
            raise JournalNamedCaseError(1, relative)
    allowed = () if apply_temporary is None else (apply_temporary,)
    _check_converted_directories(tree, targets, allowed=allowed)
    return observed, restored, removed


def _rollback(
    files: _JournalFiles, document: Journal, tree: _Tree,
    targets: list[tuple[_Target, _Target | None]], images: dict[str, Path],
    inspection: tuple[dict[str, FileState | None], list[str], list[str]] | None = None,
) -> None:
    observed, restored, removed = inspection or _inspect_rollback(
        document, tree, targets, images, _apply_temporary_path(files, document)
    )
    restored_paths = set(restored)
    removed_paths = set(removed)
    stage = files.read_stage(document)
    if stage is not None:
        original, moved = next((pair for pair in targets if pair[0].relative == stage.path), (None, None))
        if original is None or original.before is None:
            raise JournalError(f"invalid rollback staging at {files.relative!r}")
        image = images.get(original.path)
        if image is not None:
            before = _open_regular(_Entry(image))
        else:
            assert moved is not None  # A relocate can recover from either verified copy.
            available = moved if observed[original.relative] is None else original
            before = tree.open_file(available.relative)
        tree.discard_stage(stage, original.before["sha256"], before)
        files.clear_stage()

    for original, moved in targets:
        if moved is not None:
            assert original.before is not None
            if observed[original.relative] is None:
                image = images.get(original.path)
                source = _open_regular(_Entry(image)) if image is not None else tree.open_file(moved.relative)
                with _io_errors(original.relative), source as handle:
                    tree.restore(files, original.relative, handle, original.before, None)
            if original.path not in restored_paths:
                restored.append(original.path)
        if moved is not None or original.action == "create":
            created = moved if moved is not None else original
            current = observed[created.relative]
            if current is not None:
                tree.remove(created.relative, current)
            if created.path not in removed_paths:
                removed.append(created.path)

    for relative in reversed(document["created_directories"]):
        tree.prune(relative)
    if restored or removed:
        _checkpoint(files, document, restored, removed)

    for original, moved in targets:
        if moved is None and original.before is not None:
            current = observed[original.relative]
            if not _same_state(current, original.before):
                with _io_errors(original.relative), _open_regular(_Entry(images[original.path])) as source:
                    tree.restore(files, original.relative, source, original.before, current)
            if original.path not in restored_paths:
                restored.append(original.path)

    _verify_targets(tree, targets, before=True)
    _checkpoint(files, document, restored, removed)
    _transition(files, document, "completed")


def recover_journal(
    state: LibraryState, source_id: str, current_lock_entry_sha256: str | None, *,
    current_lock_entry: Mapping[str, Any] | None = None,
    discard_apply_stage: Callable[[_Tree], None] | None = None,
) -> RecoveryOutcome:
    """Recover a source under library.lock using its current ownership record and digest."""
    if current_lock_entry is not None:
        try:
            digest = rules.lock_entry_sha256(dict(current_lock_entry))
        except (TypeError, ValueError, RecursionError):
            raise JournalNamedCaseError(1, "sources.lock.json") from None
        if digest != current_lock_entry_sha256:
            raise JournalNamedCaseError(1, "sources.lock.json")

    files = _JournalFiles(state, source_id)
    document = files.read()
    if document is None:
        return "absent"
    root = _library_root(state, document["destination"])
    phase = document["phase"]
    if phase == "completed":
        files.cleanup(document)
        return "completed"

    previous = document["previous_lock_entry_sha256"]
    expected = document["expected_lock_entry_sha256"]
    if phase == "writing" and current_lock_entry_sha256 == expected:
        phase = "published"
    elif phase == "writing" and current_lock_entry_sha256 == previous:
        phase = "rolling_back"
    if phase == "writing" or current_lock_entry_sha256 != (expected if phase == "published" else previous):
        raise JournalNamedCaseError(1, "sources.lock.json")

    with _Tree.open(root, document) as tree:
        targets = list(_targets(document))
        images = _verify_images(files, document, targets)
        inspection = None
        if current_lock_entry is not None and phase != "published" and document["operation"] == "build":
            planned = {rules.collision_key(write["path"]) for write in document["planned_writes"]}
            if phase in ("writing", "rolling_back"):
                created_directories = {
                    rules.collision_key(path): path for path in document["created_directories"]
                }
                created_files = {}
                for write in document["planned_writes"]:
                    if write["action"] == "create":
                        relative = f'{document["destination"]}/{write["path"]}'
                        created_files[rules.collision_key(relative)] = relative
            else:
                created_directories = {}
                created_files = {}
            _verify_owned_paths(tree, (
                item for item in current_lock_entry["owned_paths"] if rules.collision_key(item["path"]) not in planned
            ), allow_missing=True, created_directories=created_directories, created_files=created_files)
        if phase == "prepared":
            _verify_targets(tree, targets, before=True)
            _verify_directories_not_created(tree)
        elif phase == "published":
            _verify_targets(tree, targets, before=False)
            if current_lock_entry is not None and document["operation"] == "build":
                _verify_owned_paths(tree, current_lock_entry["owned_paths"])
        else:
            inspection = _inspect_rollback(
                document, tree, targets, images,
                None if discard_apply_stage is None else _apply_temporary_path(files, document),
            )

        if discard_apply_stage is not None and document["phase"] == "writing":
            discard_apply_stage(tree)
        if phase != document["phase"]:
            document = _transition(files, document, phase)
        if phase == "prepared":
            # Persist completion before dropping images so cleanup can be retried.
            files.write({**document, "phase": "completed"})
            outcome = "before"
        elif phase == "published":
            _transition(files, document, "completed")
            outcome = "intended"
        else:
            _rollback(files, document, tree, targets, images, inspection)
            outcome = "before"
    files.cleanup(document)
    return outcome
