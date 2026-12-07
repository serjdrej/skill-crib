"""A skill's resources: the listing that `read_skill` carries, and reading one file.

Implements docs/contracts.md, "The MCP surface" (Three fields exist so that a failure
cannot be silent; the checks of the `read_skill_resource` order) and, within it,
"Search, outline and resources" (The servable tree, Listing, Reading a resource, in
two phases).  The traversal rules are those of `skill_crib.catalog` ("The library",
Finding skills): the helpers that decide them are imported from there, not written
twice.  `is_test_file` is carried over from an earlier implementation and brought to
the contract's rule for test files.

Nothing here writes to the library.  The one thing written is the `unrepresentable`
line of "The library", Start-up, on the error stream the caller names (`log_line`).
"""

import os
import re
import stat
import sys
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from skill_crib.catalog import (
    CONTROL_CLASS,
    SKILL_MD,
    UNLISTED_MESSAGE,
    Skill,
    _descent,
    _line,
    _open_regular,
    has_surrogate,
    in_grammar,
    listed_skill_md_kind,
    path_is_inside,
    walk,
)
from skill_crib.front_matter import MAX_SKILL_MD_BYTES

# "The library", Size: one limit for a `SKILL.md` and for a resource.
MAX_RESOURCE_BYTES = MAX_SKILL_MD_BYTES

# The messages of the four codes.  None carries a path.
OUTSIDE_MESSAGE = "The path is outside the files this skill serves"
UNKNOWN_MESSAGE = "No file exists at this path in the skill"
NOT_A_FILE_MESSAGE = "The path is not a regular file"
COULD_NOT_READ_MESSAGE = "The file could not be read"
TOO_LARGE_MESSAGE = f"The file is larger than 1 MiB ({MAX_RESOURCE_BYTES} bytes)"
NOT_UTF8_MESSAGE = "The file is not valid UTF-8"

# "The library", Start-up: the reason of an `unrepresentable` line.
UNREPRESENTABLE_REASON = "the name cannot be carried in a result"

_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_CONTROL = re.compile(f"[{CONTROL_CLASS}]")
# "Reading a resource, in two phases": on Windows a colon names an alternate data stream.
_ON_WINDOWS = os.name == "nt"

# The paths already reported on the error stream while this process runs: an
# `unrepresentable` line is written once for the same path ("The library", Start-up, When).
_reported: set[str] = set()
_reported_lock = threading.Lock()


@dataclass(frozen=True)
class Listing:
    resources: tuple[tuple[str, int], ...]
    hidden_test_files: int
    unavailable_paths: tuple[str, ...]


class ResourceError(Exception):
    """A failed check of `read_skill_resource`: `code` is one of its codes."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def is_test_file(relative: PurePosixPath) -> bool:
    """True when `relative` (a path already relative to the skill directory) is a test
    file by the rule of "Search, outline and resources", Listing.  Only the listing
    leaves such a file out: it stays readable at its exact path."""
    name = relative.name.casefold()
    if name == "conftest.py":
        return True
    if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
        return True
    return any(part.casefold() == "tests" for part in relative.parent.parts)


def _outside() -> ResourceError:
    return ResourceError("resource_outside_skill", OUTSIDE_MESSAGE)


def _spelled_outside(relative_path: str) -> bool:
    """Phase 1, before any file-system call: absolute (a leading `/` or `\\`, a drive
    or UNC prefix, on every platform), or holding a backslash, a control character,
    a code point of category Cs or, on Windows, a colon."""
    return (
        relative_path.startswith(("/", "\\"))
        or _DRIVE_PREFIX.match(relative_path) is not None
        or "\\" in relative_path
        or _CONTROL.search(relative_path) is not None
        or has_surrogate(relative_path)
        or (_ON_WINDOWS and ":" in relative_path)
    )


def _parts_below(real_dir: str, resolved: str) -> tuple[str, ...] | None:
    """The components of `resolved` below `real_dir`, or None when it is not inside."""
    if not path_is_inside(real_dir, resolved):
        return None
    rest = resolved[len(real_dir) :].replace(os.altsep or os.sep, os.sep)
    return tuple(part for part in rest.split(os.sep) if part)


def _directory_holds_skill_md(directory: str) -> bool:
    """Whether `directory`, a directory inside the skill, holds a `SKILL.md` by the
    one definition of "The library", Finding skills: its entry named exactly
    `SKILL.md`, as the directory's listing returns it.  A path that is not a directory
    holds none, and a directory that can be entered but not listed holds no visible one."""
    try:
        with os.scandir(directory) as listing:
            return listed_skill_md_kind(list(listing)) is not None
    except (OSError, ValueError):
        return False


def _is_skills_own_skill_md(resolved: str, parts: tuple[str, ...], own_skill_md: str) -> bool:
    """The skill's own `SKILL.md`: the file its listed entry names, or leads to by a
    link.  On a file system that does not tell case apart another spelling of the
    name reaches the same file, so a one-component path spelled like it is compared
    by identity."""
    if os.path.normcase(resolved) == os.path.normcase(own_skill_md):
        return True
    if len(parts) == 1 and parts[0].casefold() == SKILL_MD.casefold():
        try:
            return os.path.samefile(resolved, own_skill_md)
        except (OSError, ValueError):
            return False
    return False


def _servable_parts(real_dir: str, resolved: str, own_skill_md: str) -> tuple[str, ...] | None:
    """The components of `resolved` below the skill directory when it is in the
    servable tree, else None ("Search, outline and resources", The servable tree).
    Outside the skill nothing is touched; inside it a directory on the path is listed,
    to decide inner skills by their listed entry.  Dotted components are judged on the
    path as resolved."""
    parts = _parts_below(real_dir, resolved)
    if parts is None:
        return None
    if any(part.startswith(".") for part in parts):
        return None
    if parts and not in_grammar("/".join(parts)):
        return None
    if parts and _is_skills_own_skill_md(resolved, parts, own_skill_md):
        return None
    for depth in range(1, len(parts) + 1):
        # An inner skill directory, and everything below it, is the inner skill's.
        if _directory_holds_skill_md(os.path.join(real_dir, *parts[:depth])):
            return None
    return parts


def resolve_inside(skill: Skill, relative_path: str) -> Path:
    """Phase 1 of "Reading a resource, in two phases": containment by resolution.
    Raises `ResourceError("resource_outside_skill", ...)`.  Opens no file for reading
    and touches only metadata outside the skill; inside it, lists directories on the
    resolved path to find inner skills."""
    if _spelled_outside(relative_path):
        raise _outside()
    try:
        real_dir = os.path.realpath(skill.directory)
        resolved = os.path.realpath(os.path.join(real_dir, relative_path))
        own_skill_md = os.path.realpath(os.path.join(real_dir, SKILL_MD))
    except (OSError, ValueError):
        raise _outside() from None
    if _servable_parts(real_dir, resolved, own_skill_md) is None:
        raise _outside()
    return Path(resolved)


def _phase_two(resolved: Path, max_bytes: int = MAX_RESOURCE_BYTES) -> str:
    """Phase 2: the checks of the contract's order on the resolved path, and on nothing
    else.  Only here is a file opened or read."""
    path = os.fspath(resolved)
    try:
        status = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        raise ResourceError("unknown_resource", UNKNOWN_MESSAGE) from None
    except (OSError, ValueError):
        raise ResourceError("unreadable_resource", COULD_NOT_READ_MESSAGE) from None
    if not stat.S_ISREG(status.st_mode):
        raise ResourceError("resource_not_a_file", NOT_A_FILE_MESSAGE)
    try:
        with open(path, "rb", opener=_open_regular) as handle:
            data = handle.read(max_bytes + 1)
    except OSError:
        raise ResourceError("unreadable_resource", COULD_NOT_READ_MESSAGE) from None
    if len(data) > max_bytes:
        message = TOO_LARGE_MESSAGE if max_bytes == MAX_RESOURCE_BYTES else f"The file is larger than {max_bytes} bytes"
        raise ResourceError("unreadable_resource", message)
    try:
        return data.decode("utf-8")  # strict: bytes of a surrogate are not text
    except UnicodeDecodeError:
        raise ResourceError("unreadable_resource", NOT_UTF8_MESSAGE) from None


def read_resource(skill: Skill, relative_path: str, *, max_bytes: int = MAX_RESOURCE_BYTES) -> str:
    """The text of one resource: phase 1, then phase 2.  The bytes are returned as
    they are, decoded, with no change of line ends."""
    return _phase_two(resolve_inside(skill, relative_path), max_bytes)


def write_process_stderr(line: str) -> None:
    """The writer of a caller that was given none: one line to the process's error stream.  A line the
    stream cannot encode is written escaped; with no error stream at all, nothing is written."""
    stream = sys.stderr
    if stream is None:
        return  # never to standard output
    try:
        try:
            stream.write(line + "\n")
        except UnicodeEncodeError:
            stream.write(line.encode("ascii", "backslashreplace").decode("ascii") + "\n")
        stream.flush()
    except (OSError, ValueError):
        pass  # a diagnostic never stops the server ("Exit codes"); the same rule as every other writer


def _report_unrepresentable(
    skill: Skill,
    relative: str,
    log_line: Callable[[str], None],
    *,
    reported: set[str] | None = None,
    reported_lock: AbstractContextManager[object] | None = None,
) -> None:
    path = f"{skill.id}/{relative}"
    seen = _reported if reported is None else reported
    guard = _reported_lock if reported is None else (reported_lock or _reported_lock)
    with guard:
        if path in seen:
            return
        seen.add(path)
    try:
        log_line(_line("unrepresentable", path, UNREPRESENTABLE_REASON))
    except (OSError, ValueError):
        pass  # a closed error stream cannot make the listing fail


def list_resources(
    skill: Skill,
    log_line: Callable[[str], None] | None = None,
    *,
    reported: set[str] | None = None,
    reported_lock: AbstractContextManager[object] | None = None,
) -> Listing:
    """The skill's files in the servable tree other than `SKILL.md`, sorted by code
    point ("Search, outline and resources", Listing).  One pass, which also counts
    the test files it leaves out.  It never descends through a link, and reads no
    file's content.  The `unrepresentable` lines ("The library", Start-up) go to
    `log_line`, the server's own error stream; the process's when none is given."""
    log_line = log_line or write_process_stderr
    real_dir = os.path.realpath(skill.directory)
    own_skill_md = os.path.realpath(os.path.join(real_dir, SKILL_MD))
    own_target: str | None = None  # where a `SKILL.md` that is a link leads

    resources: list[tuple[str, int]] = []
    unavailable: list[str] = []
    hidden_test_files = 0

    def cannot_list(parts: tuple[str, ...]) -> None:
        if not parts:
            # The skill's own directory: "The MCP surface" answers `unreadable_skill`.
            raise ResourceError("unreadable_skill", UNLISTED_MESSAGE) from None
        unavailable.append("/".join(parts))

    def visit(parts: tuple[str, ...], path: str, entries: "list[os.DirEntry[str]]") -> "list[os.DirEntry[str]]":
        nonlocal own_target, hidden_test_files
        kind = listed_skill_md_kind(entries)
        if parts and kind is not None:
            return []  # an inner skill: the inner skill's, with everything below it
        if not parts and kind == "link":
            own_target = own_skill_md
        descend: list["os.DirEntry[str]"] = []

        for entry in entries:
            name = entry.name
            if name.startswith(".") or (not parts and name == SKILL_MD):
                continue
            relative_parts = (*parts, name)
            relative = "/".join(relative_parts)
            if not in_grammar(relative):
                _report_unrepresentable(skill, relative, log_line, reported=reported, reported_lock=reported_lock)
                continue
            decision = _descent(entry)
            if decision == "descend":
                descend.append(entry)
                continue
            if decision == "unlisted":
                unavailable.append(relative)
                continue
            try:
                if entry.is_symlink():
                    resolved = os.path.realpath(entry.path)
                    if _servable_parts(real_dir, resolved, own_skill_md) is None:
                        continue  # a link that does not resolve into the servable tree
                    status = os.stat(resolved)
                elif entry.is_file(follow_symlinks=False):
                    if own_target is not None and os.path.normcase(os.path.realpath(entry.path)) == os.path.normcase(
                        own_target
                    ):
                        continue  # the file the skill's own `SKILL.md` leads to
                    resolved = entry.path
                    status = entry.stat(follow_symlinks=False)
                else:
                    continue  # a directory link, a junction, a FIFO, a device: not a file
                if not stat.S_ISREG(status.st_mode):
                    continue  # a link to something that is not a file
                os.close(_open_regular(resolved, os.O_RDONLY))
            except (OSError, ValueError):
                unavailable.append(relative)
                continue
            if is_test_file(PurePosixPath(relative)):
                hidden_test_files += 1
            else:
                resources.append((relative, status.st_size))
        return descend

    walk(os.fspath(skill.directory), visit, cannot_list)
    return Listing(tuple(sorted(resources)), hidden_test_files, tuple(sorted(set(unavailable))))
