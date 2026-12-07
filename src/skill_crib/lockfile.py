"""Validate and publish per-library ownership state."""

import errno
import json
import math
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Any, TypedDict
from uuid import uuid4

from skill_crib import rules
from skill_crib.library_lock import LibraryLock, _format_utc, _utc_timestamp, _windows_link
from skill_crib.rules import lock_entry_sha256 as lock_entry_sha256
from skill_crib.sources import (
    _REPOSITORY_PATH,
    _decode_json,
    _fields,
    _is_current_version,
    _is_json_integer,
    _matches,
    _read_json_file,
    _validate_source_fields,
)
from skill_crib.state import LibraryState, StateError, _sync_directory

_SHA256 = re.compile(r"[0-9a-f]{64}")
_REVISION = re.compile(r"[0-9a-f]{40}")
_REQUIRED = {
    "id", "url", "source_path", "destination", "tool_version", "provenance", "imported_skill_count",
    "owned_paths", "excluded_skills", "dangling_references", "omitted_paths",
}
_IMPORTED = {"revision", "resolved_from", "imported_at", "review", "copy_policy_revision"}
_OPTIONAL = _IMPORTED | {"exclude"}


class LockFileUnusable(StateError):
    """C9 or a failed publication, with a path-free diagnostic."""

    message = "the ownership lock state cannot be used"
    exit_code = 5


class LockPublishedMarker(TypedDict):
    schema_version: int
    first_published_at: str


@dataclass(frozen=True)
class _ExistingLock:
    document: dict[str, Any]
    mtime: float


def _nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _repository_path(value: object) -> bool:
    return _matches(_REPOSITORY_PATH, value)


def _entry_path(value: object) -> bool:
    return _repository_path(value) and value != "."


def _valid_review(review: object) -> bool:
    return (
        _fields(review, {"manifest_id", "approval"})
        and _matches(_SHA256, review["manifest_id"])
        and review["approval"] in ("approved", "skipped")
    )


def _validate_owned_paths(paths: object, *, adopted: bool) -> None:
    if not isinstance(paths, list):
        raise ValueError("invalid owned_paths")
    origins = ("adopted",) if adopted else ("imported", "adopted")
    for owned in paths:
        if not (
            _fields(owned, {"path", "mode", "sha256", "origin"})
            and _repository_path(owned["path"])
            and owned["mode"] in ("100644", "100755")
            and _matches(_SHA256, owned["sha256"])
            and owned["origin"] in origins
        ):
            raise ValueError("invalid owned path")


def _validate_reports(source: dict[str, Any]) -> None:
    excluded = source["excluded_skills"]
    if not (
        isinstance(excluded, list)
        and all(_repository_path(path) for path in excluded)
        and len(set(excluded)) == len(excluded)
    ):
        raise ValueError("invalid excluded_skills")

    dangling = source["dangling_references"]
    if not isinstance(dangling, list):
        raise ValueError("invalid dangling_references")
    references = set()
    for item in dangling:
        if not (
            _fields(item, {"skill", "file", "reference"})
            and _repository_path(item["skill"])
            and _entry_path(item["file"])
            and _nonempty_string(item["reference"])
        ):
            raise ValueError("invalid dangling reference")
        key = item["skill"], item["file"], item["reference"]
        if key in references:
            raise ValueError("duplicate dangling reference")
        references.add(key)

    omitted = source["omitted_paths"]
    if not isinstance(omitted, list):
        raise ValueError("invalid omitted_paths")
    omissions = set()
    for item in omitted:
        if not (
            _fields(item, {"path", "reason"})
            and _entry_path(item["path"])
            and _nonempty_string(item["reason"])
        ):
            raise ValueError("invalid omitted path")
        key = item["path"], item["reason"]
        if key in omissions:
            raise ValueError("duplicate omitted path")
        omissions.add(key)


def _validate_lockfile(document: Any) -> None:
    if not (
        _fields(document, {"schema_version", "sources"})
        and _is_current_version(document["schema_version"])
        and isinstance(document["sources"], list)
    ):
        raise ValueError("invalid ownership lock document")

    sources = document["sources"]
    for source in sources:
        if not _fields(source, _REQUIRED, _OPTIONAL):
            raise ValueError("invalid ownership fields")
        _validate_source_fields(source)
        if not _nonempty_string(source["tool_version"]):
            raise ValueError("invalid tool_version")
        provenance = source["provenance"]
        if provenance == "imported":
            if not (
                _IMPORTED <= source.keys()
                and _matches(_REVISION, source["revision"])
                and _nonempty_string(source["resolved_from"])
                and _utc_timestamp(source["imported_at"])
                and _valid_review(source["review"])
                and _nonempty_string(source["copy_policy_revision"])
            ):
                raise ValueError("invalid import provenance")
        elif provenance != "adopted" or _IMPORTED & source.keys():
            raise ValueError("invalid adoption provenance")
        adopted = provenance == "adopted"
        _validate_owned_paths(source["owned_paths"], adopted=adopted)
        count = source["imported_skill_count"]
        if not (_is_json_integer(count) and 0 <= count <= rules.MAX_REVIEW_ENTRIES):
            raise ValueError("invalid imported_skill_count")
        if count == 0 and math.copysign(1, count) < 0:
            raise ValueError("invalid imported_skill_count")
        if (adopted or not source["owned_paths"]) and count != 0:
            raise ValueError("invalid imported_skill_count")
        _validate_reports(source)

    if rules.violations("lock", document):
        raise ValueError("invalid ownership invariants")


def validate_lockfile(document: Any) -> None:
    """Validate the document's schema and ownership invariants."""
    try:
        _validate_lockfile(document)
    except (ValueError, DecimalException):
        raise LockFileUnusable() from None


def validate_lock_published_marker(document: Any) -> None:
    """Validate a first-publication marker."""
    if not (
        _fields(document, {"schema_version", "first_published_at"})
        and _is_current_version(document["schema_version"])
        and _utc_timestamp(document["first_published_at"])
    ):
        raise LockFileUnusable()


def _ownership_paths(state: LibraryState) -> tuple[Path, Path]:
    return state.library_dir / "sources.lock.json", state.library_dir / "lock.published"


def _directory_fd_is_open(fd: int, expected_identity: tuple[int, int]) -> bool:
    try:
        info = os.fstat(fd)
    except OSError as error:
        if error.errno != errno.EBADF:
            raise
        return False
    return stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == expected_identity


@contextmanager
def _ownership_reader(state: LibraryState) -> Iterator[tuple[Path, Path, int | None] | None]:
    ownership, marker = _ownership_paths(state)
    parent = None
    parent_identity = None
    fd = None
    try:
        state.check_paths(ownership, marker)
        parts = state.library_dir.relative_to(state.root).parts
        try:
            if os.name == "posix":
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                fd = os.open(state.root, flags)
                for part in parts:
                    parent = fd
                    parent_identity = None
                    fd = None
                    info = os.fstat(parent)
                    parent_identity = (info.st_dev, info.st_ino)
                    fd = os.open(part, flags, dir_fd=parent)
                    os.close(parent)
                    parent = None
                ownership, marker = Path(ownership.name), Path(marker.name)
            else:
                directory = state.root
                for part in parts:
                    directory /= part
                    info = directory.lstat()
                    if _windows_link(info) or not stat.S_ISDIR(info.st_mode):
                        raise LockFileUnusable()
        except FileNotFoundError:
            yield None
            return
        for path in (ownership, marker):
            try:
                info = os.lstat(path, dir_fd=fd)
            except FileNotFoundError:
                continue
            if _windows_link(info) or not stat.S_ISREG(info.st_mode):
                raise LockFileUnusable()
        yield ownership, marker, fd
    except (OSError, ValueError, DecimalException, RecursionError, StateError):
        raise LockFileUnusable() from None
    finally:
        try:
            # An interruption can surface on either side of the parent close.
            if parent is not None and (
                parent_identity is None or _directory_fd_is_open(parent, parent_identity)
            ):
                os.close(parent)
        finally:
            if fd is not None:
                os.close(fd)


def _read_marker(path: Path, *, dir_fd: int | None) -> LockPublishedMarker | None:
    record = _read_json_file(path, nofollow=True, dir_fd=dir_fd)
    if record is None:
        return None
    document, _ = record
    validate_lock_published_marker(document)
    return {"schema_version": 1, "first_published_at": document["first_published_at"]}


def read_lock_published_marker(state: LibraryState) -> LockPublishedMarker | None:
    """Read and validate the marker, or return None when absent."""
    with _ownership_reader(state) as paths:
        if paths is None:
            return None
        _, marker, fd = paths
        return _read_marker(marker, dir_fd=fd)


def _lock_decimal(literal: str) -> Decimal:
    mantissa = re.split("[eE]", literal, maxsplit=1)[0]
    if not mantissa.lstrip("-").strip("0."):
        return Decimal("-0" if mantissa.startswith("-") else "0")
    return Decimal(literal)


def _decode_ownership(data: bytes) -> Any:
    return _decode_json(
        data, parse_float=_lock_decimal, parse_int=lambda literal: Decimal("-0") if literal == "-0" else int(literal),
    )


def _read_open_pair(
    ownership: Path, marker: Path, dir_fd: int | None,
) -> tuple[_ExistingLock | None, LockPublishedMarker | None]:
    # A reader may race the first publication. If it sees the marker,
    # the ownership file has already been replaced.
    published = _read_marker(marker, dir_fd=dir_fd)
    record = _read_json_file(ownership, decode=_decode_ownership, nofollow=True, dir_fd=dir_fd)
    if record is None:
        if published is not None:
            raise LockFileUnusable()
        return None, None
    document, status = record
    validate_lockfile(document)
    document["schema_version"] = 1
    for source in document["sources"]:
        count = source["imported_skill_count"]
        if isinstance(count, Decimal):
            source["imported_skill_count"] = float(count)
    return _ExistingLock(document, status.st_mtime), published


def _read_pair(state: LibraryState) -> tuple[_ExistingLock | None, LockPublishedMarker | None]:
    with _ownership_reader(state) as paths:
        return (None, None) if paths is None else _read_open_pair(*paths)


def read_lockfile(state: LibraryState) -> dict[str, Any] | None:
    """Read ownership state, or return None when both files are absent."""
    existing, _ = _read_pair(state)
    return None if existing is None else existing.document


def _sync_parent(path: Path, *, dir_fd: int | None) -> None:
    if dir_fd is None:
        _sync_directory(path)
    else:
        os.fsync(dir_fd)


def _atomic_replace(temporary: Path, target: Path, data: bytes, *, dir_fd: int | None = None) -> None:
    if dir_fd is not None:
        temporary = Path(temporary.name)
        target = Path(target.name)
    created = False
    try:
        fd = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600, dir_fd=dir_fd,
        )
        created = True
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if dir_fd is None:
            os.replace(temporary, target)
        else:
            os.replace(temporary, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        created = False
        _sync_parent(target.parent, dir_fd=dir_fd)
    except OSError:
        raise LockFileUnusable() from None
    finally:
        if created:
            try:
                os.unlink(temporary, dir_fd=dir_fd)
            except OSError:
                pass


def _serialize_lockfile(document: dict[str, Any]) -> bytes:
    entries = ",".join(rules._canonical_lock_entry(source) for source in document["sources"])
    return ('{"schema_version":1,"sources":[' + entries + "]}\n").encode("utf-8")


def _write_marker(temporary: Path, marker: Path, time: datetime, *, dir_fd: int | None) -> LockPublishedMarker:
    document: LockPublishedMarker = {"schema_version": 1, "first_published_at": _format_utc(time)}
    validate_lock_published_marker(document)
    data = (json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    _atomic_replace(temporary, marker, data, dir_fd=dir_fd)
    return document


def _temporary_path(state: LibraryState, target: Path) -> Path:
    target = state.library_dir / target
    temporary = target.with_name(f".{target.name}-{uuid4().hex}.tmp")
    try:
        state.check_paths(temporary)
    except StateError:
        raise LockFileUnusable() from None
    return temporary


def _lock_mtime(existing: _ExistingLock) -> datetime:
    try:
        return datetime.fromtimestamp(existing.mtime, UTC)
    except (ValueError, OSError, OverflowError):
        raise LockFileUnusable() from None


def _backfill_marker(
    temporary: Path, marker: Path, existing: _ExistingLock, *, dir_fd: int | None,
) -> LockPublishedMarker:
    try:
        _sync_parent(marker.parent, dir_fd=dir_fd)
    except OSError:
        raise LockFileUnusable() from None
    return _write_marker(temporary, marker, _lock_mtime(existing), dir_fd=dir_fd)


def ensure_lock_published_marker(lock: LibraryLock) -> LockPublishedMarker | None:
    """Backfill the marker from an existing lock's mtime, under the active writer lock."""
    state = lock.state
    with _ownership_reader(state) as paths:
        if paths is None:
            raise LockFileUnusable()
        _, marker, dir_fd = paths
        existing, published = _read_open_pair(*paths)
        if published is None and existing is not None:
            return _backfill_marker(_temporary_path(state, marker), marker, existing, dir_fd=dir_fd)
        return published


def write_lockfile(lock: LibraryLock, document: dict[str, Any]) -> None:
    """Replace the ownership lock, then create its first-publication marker if needed."""
    state = lock.state
    validate_lockfile(document)
    try:
        data = _serialize_lockfile(document)
    except (ValueError, TypeError, RecursionError):
        raise LockFileUnusable() from None

    with _ownership_reader(state) as paths:
        if paths is None:
            raise LockFileUnusable()
        ownership, marker, dir_fd = paths
        existing, published = _read_open_pair(*paths)
        temporary = _temporary_path(state, ownership)
        marker_temp = _temporary_path(state, marker) if published is None else None

        if marker_temp is not None and existing is not None:
            # Preserve the first publication time across an update after a crash.
            _backfill_marker(marker_temp, marker, existing, dir_fd=dir_fd)
        _atomic_replace(temporary, ownership, data, dir_fd=dir_fd)
        if marker_temp is not None and existing is None:
            _write_marker(marker_temp, marker, datetime.now(UTC), dir_fd=dir_fd)
