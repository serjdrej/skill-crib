"""Read importer declarations and run the read-only sources preflight."""

import json
import math
import os
import re
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast

from skill_crib import rules

MAX_SOURCES_BYTES = 1_048_576

_SOURCE_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
_REPOSITORY_PATH = re.compile(r"(?!/)(?![A-Za-z]:)(?!.*(?:^|/)\.\.(?:/|\Z))[^\\\x00-\x1f\x7f]+")
_DESTINATION = re.compile(
    r"(?![A-Za-z]:)(?!\.{1,2}(?:/|\Z))[^/\\\x00-\x1f\x7f]+"
    r"(?:/(?!\.{1,2}(?:/|\Z))[^/\\\x00-\x1f\x7f]+)*"
)
_REMOTE_URL = re.compile(
    r"(?:https://[^/\s]+(?:/[^\s]*)?|ssh://[^/\s]+(?:/[^\s]*)?"
    r"|(?!.*://)(?:(?:[^@/\s:]+@[^@/\s:]+)|[^@/\s:]{2,}):[^\s]+)"
)
_SOURCE_REQUIRED = {"id", "url", "destination"}
_SOURCE_OPTIONAL = {"ref", "source_path", "exclude", "dotted_source_path"}


class SourcesInvalid(ValueError):
    """An input-wide preflight failure."""

    exit_code = 1


class Source(TypedDict):
    id: str
    url: str
    destination: str
    ref: NotRequired[str]
    source_path: NotRequired[str]
    exclude: NotRequired[list[str]]
    dotted_source_path: NotRequired[bool]


@dataclass(frozen=True)
class SourcePolicyRefusal:
    source_id: str
    reason: str
    exit_code = 2


@dataclass(frozen=True)
class SourcesPreflight:
    """All declarations in file order, with any policy refusals keyed by source ID."""

    sources: tuple[Source, ...]
    policy_refusals: dict[str, SourcePolicyRefusal]


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("contains a duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("not a JSON number")


def _decode_json(
    data: bytes, *, parse_float: Callable[[str], Any] = Decimal, parse_int: Callable[[str], Any] = int
) -> Any:
    if data.startswith(b"\xef\xbb\xbf"):
        raise ValueError("has a byte-order mark")
    return json.loads(
        data.decode("utf-8"),
        parse_float=parse_float,
        parse_int=parse_int,
        parse_constant=_reject_constant,
        object_pairs_hook=_unique_object,
    )


def _read_json_file(
    path: Path, *, limit: int | None = None, decode: Callable[[bytes], Any] = _decode_json,
    nofollow: bool = False, dir_fd: int | None = None,
) -> tuple[Any, os.stat_result] | None:
    nofollow_flag = getattr(os, "O_NOFOLLOW", 0) if nofollow else 0
    try:
        expected = os.stat(path, dir_fd=dir_fd, follow_symlinks=not nofollow)
        if not stat.S_ISREG(expected.st_mode):
            raise ValueError("not a regular file")
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0) | nofollow_flag
        fd = os.open(path, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        try:
            os.lstat(path, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        raise ValueError("cannot be read") from None
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("not a regular file")
        if nofollow and not nofollow_flag and not os.path.samestat(expected, metadata):
            # A regular file may have been atomically published before open.
            current = os.lstat(path, dir_fd=dir_fd)
            if not stat.S_ISREG(current.st_mode) or not os.path.samestat(current, metadata):
                raise ValueError("file changed while opening")
        if limit is not None and metadata.st_size > limit:
            raise ValueError("exceeds the size limit")
        data = stream.read() if limit is None else stream.read(limit + 1)
        if limit is not None and len(data) > limit:
            raise ValueError("exceeds the size limit")
        return decode(data), metadata


def _is_current_version(value: object) -> bool:
    return type(value) in (int, Decimal, float) and value == 1


def _is_json_integer(value: object) -> bool:
    if type(value) is int:
        return True
    if isinstance(value, Decimal):
        return value.is_finite() and value == value.to_integral_value()
    return isinstance(value, float) and math.isfinite(value) and value.is_integer()


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _fields(value: object, required: set[str], optional: set[str] | None = None) -> bool:
    return isinstance(value, dict) and required <= value.keys() <= required | (optional or set())


def _validate_source_fields(source: dict[str, Any]) -> None:
    for field, pattern in (("id", _SOURCE_ID), ("url", _REMOTE_URL), ("destination", _DESTINATION)):
        if not _matches(pattern, source[field]):
            raise ValueError(f"invalid {field}")
    if "source_path" in source and not _matches(_REPOSITORY_PATH, source["source_path"]):
        raise ValueError("invalid source_path")
    if "exclude" in source:
        exclude = source["exclude"]
        if not isinstance(exclude, list) or not all(_matches(_REPOSITORY_PATH, item) for item in exclude):
            raise ValueError("invalid exclude")


def _check_unique_ids(sources: list[dict[str, Any]]) -> None:
    if len({source["id"] for source in sources}) != len(sources):
        raise ValueError("duplicate source id")


def _validate_sources(document: Any) -> None:
    if not _fields(document, {"schema_version", "sources"}) or not _is_current_version(document["schema_version"]):
        raise ValueError("invalid sources document")
    sources = document["sources"]
    if not isinstance(sources, list) or not sources:
        raise ValueError("invalid sources list")
    for source in sources:
        if not _fields(source, _SOURCE_REQUIRED, _SOURCE_OPTIONAL):
            raise ValueError("invalid source fields")
        _validate_source_fields(source)
        if "ref" in source and (not isinstance(source["ref"], str) or not source["ref"]):
            raise ValueError("invalid ref")
        if "dotted_source_path" in source and type(source["dotted_source_path"]) is not bool:
            raise ValueError("invalid dotted_source_path")
    rules.check_sources_declaration_text(document)
    _check_unique_ids(sources)
    rules.check_destinations_disjoint(document)


def read_sources(path: str | os.PathLike[str], *, check_policy: bool = True) -> SourcesPreflight:
    """Validate the whole file before collecting any per-source policy refusal."""
    try:
        file = _read_json_file(Path(path), limit=MAX_SOURCES_BYTES)
    except (OSError, ValueError, DecimalException, RecursionError) as error:
        # The OS and JSON decoder may attach paths or fragments of the input.
        detail = str(error) if type(error) is ValueError else "cannot be read as strict JSON"
        raise SourcesInvalid(f"sources.json: {detail}") from None
    if file is None:
        raise SourcesInvalid("sources.json: missing file")
    document, _ = file
    try:
        _validate_sources(document)
    except ValueError as error:
        raise SourcesInvalid(f"sources.json: {error}") from None

    sources = tuple(cast(list[Source], document["sources"]))
    return SourcesPreflight(sources, check_source_policies(sources) if check_policy else {})


def check_source_policies(declared: Iterable[Source]) -> dict[str, SourcePolicyRefusal]:
    """Collect policy refusals once the caller has validated the declarations."""
    refusals = {}
    for source in declared:
        try:
            rules.check_source_path(
                source.get("source_path", "."), dotted_source_path=source.get("dotted_source_path", False)
            )
        except ValueError as error:
            refusals[source["id"]] = SourcePolicyRefusal(source["id"], str(error))
    return refusals
