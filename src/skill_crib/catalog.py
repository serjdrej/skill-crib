"""One scan of a library root to a snapshot.

Implements docs/contracts.md, "The library" (Identifier, NFC, A path outside the
grammar is never served and is always reported, Finding skills, Collisions, What
the server does about a collision, Start-up) and "The MCP surface"
(`library_unavailable`).  Nothing here writes to the library or to the error
stream: the snapshot carries the start-up lines, and `serve` writes them.
"""

import hashlib
import os
import re
import stat
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from skill_crib import rules
from skill_crib.front_matter import MAX_SKILL_MD_BYTES, SkillRefused, SkillText, parse_skill_md

# The control characters of the grammar (C0 and DEL), as the inside of a character
# class: the one place they are written.
CONTROL_CLASS = r"\x00-\x1F\x7F"

# The grammar of `skill_id`: entry_path, which is repository_relative_path
# (contracts/sources.schema.json) and not "."; a test holds this to the schema's pattern.
SKILL_ID_PATTERN = re.compile(
    r"^(?!/)(?![A-Za-z]:)(?!.*\\)(?!.*(?:^|/)\.\.(?:/|(?![\s\S])))[^" + CONTROL_CLASS + r"]+(?![\s\S])"
)


def has_surrogate(text: str) -> bool:
    """True when `text` holds a code point of category Cs (U+D800 to U+DFFF): the one
    place that range is written."""
    return any(0xD800 <= ord(character) <= 0xDFFF for character in text)

SKILL_MD = "SKILL.md"

# "Finding skills": the two fixed phrases and the fixed message of an unlisted directory.
LINK_LEAVES_MESSAGE = "SKILL.md is a link that leaves its skill directory"
COULD_NOT_READ_MESSAGE = "SKILL.md could not be read"
UNLISTED_MESSAGE = "A directory at or above this skill could not be listed, so the skill cannot be found or read"

# "Start-up": the three reasons a library is unusable.
ROOT_MISSING = "the library root is missing"
ROOT_NOT_A_DIRECTORY = "the library root is not a directory"
ROOT_UNREADABLE = "the library root cannot be read"

_OUTSIDE_GRAMMAR_REASON = "the path cannot be a skill identifier"
_UNREADABLE_DIRECTORY_REASON = "the directory could not be listed"


@dataclass(frozen=True)
class Skill:
    id: str
    directory: Path
    text: SkillText


@dataclass(frozen=True)
class Unavailable:
    id: str
    message: str


@dataclass(frozen=True)
class Snapshot:
    skills: dict[str, Skill]
    unavailable: dict[str, Unavailable]
    diagnostics: tuple[str, ...]
    # NFC paths, relative to the root, of directories below it that could not be
    # listed ("Finding skills", A scan error is never an empty result).
    unlisted: tuple[str, ...] = ()

    def is_under_unlisted(self, skill_id: str) -> bool:
        """True when `skill_id` is at or below a directory that could not be listed,
        so that it is answered `unreadable_skill` with `UNLISTED_MESSAGE`."""
        return any(skill_id == path or skill_id.startswith(path + "/") for path in self.unlisted)


class LibraryUnavailable(Exception):
    """The library as a whole cannot be used ("The MCP surface", `library_unavailable`).
    `reason` is one of the three fixed reasons of "The library", Start-up."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason

    @property
    def diagnostic(self) -> str:
        return f"skill-crib: library-unavailable: {self.reason}"


def escape_for_diagnostic(text: str) -> str:
    """"The library", Start-up, Escaping: every backslash and every character that
    `str.isprintable()` refuses becomes `\\xNN`, `\\uNNNN` or `\\UNNNNNNNN`, the
    shortest that holds the code point, lowercase and zero-padded."""
    pieces = []
    for character in text:
        if character != "\\" and character.isprintable():
            pieces.append(character)
            continue
        code = ord(character)
        if code <= 0xFF:
            pieces.append(f"\\x{code:02x}")
        elif code <= 0xFFFF:
            pieces.append(f"\\u{code:04x}")
        else:
            pieces.append(f"\\U{code:08x}")
    return "".join(pieces)


def in_grammar(identifier: str) -> bool:
    """True when `identifier` can be a skill identifier: the grammar of `skill_id`,
    never ".", and no code point of category Cs ("The library", Identifier)."""
    if identifier == ".":
        return False
    if has_surrogate(identifier):
        return False
    return SKILL_ID_PATTERN.match(identifier) is not None


def is_valid_scope(scope: str) -> bool:
    """True when `scope` is a canonical skill-id prefix suitable for isolation."""
    if not isinstance(scope, str) or not scope:
        return False
    if not in_grammar(scope):
        return False
    if not unicodedata.is_normalized("NFC", scope):
        return False
    if any(part in ("", ".", "..") for part in scope.split("/")):
        return False
    return not any(
        unicodedata.category(character).startswith("C") or unicodedata.category(character) in {"Zl", "Zp"}
        for character in scope
    )


def normalize_scopes(scopes: Sequence[str] | None) -> tuple[str, ...] | None:
    """Validate scopes and deduplicate them in first-use order."""
    if scopes is None:
        return None
    if isinstance(scopes, (str, bytes)):
        raise ValueError("scopes must be a sequence, not one string")
    if not isinstance(scopes, Sequence):
        raise TypeError("scopes must be a sequence")
    if len(scopes) == 0:
        raise ValueError("scopes must not be empty")
    normalized: list[str] = []
    for item in scopes:
        if not isinstance(item, str):
            raise TypeError("each scope must be a string")
        if not is_valid_scope(item):
            raise ValueError("invalid scope")
        if item not in normalized:
            normalized.append(item)
    return tuple(normalized)


def in_scopes(skill_id: str, scopes: tuple[str, ...] | None) -> bool:
    """True when `skill_id` is exactly a scope or sits below one by segment."""
    if scopes is None:
        return True
    return any(skill_id == scope or skill_id.startswith(scope + "/") for scope in scopes)


def filter_snapshot(snapshot: Snapshot, scopes: tuple[str, ...] | None) -> Snapshot:
    """Project one scan to the active scopes without changing its diagnostics."""
    if scopes is None:
        return snapshot
    return Snapshot(
        skills={skill_id: skill for skill_id, skill in snapshot.skills.items() if in_scopes(skill_id, scopes)},
        unavailable={
            skill_id: unavailable
            for skill_id, unavailable in snapshot.unavailable.items()
            if in_scopes(skill_id, scopes)
        },
        diagnostics=snapshot.diagnostics,
        unlisted=tuple(
            path
            for path in snapshot.unlisted
            if in_scopes(path, scopes) or any(scope == path or scope.startswith(path + "/") for scope in scopes)
        ),
    )


def _line(kind: str, path: str, reason: str) -> str:
    return f"skill-crib: {kind}: {escape_for_diagnostic(path)}: {reason}"


def _check_root(root: str) -> None:
    try:
        status = os.stat(root)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        raise LibraryUnavailable(ROOT_MISSING) from None
    except OSError:
        raise LibraryUnavailable(ROOT_UNREADABLE) from None
    if not stat.S_ISDIR(status.st_mode):
        raise LibraryUnavailable(ROOT_NOT_A_DIRECTORY)


def _skill_md_kind(entry: "os.DirEntry[str]") -> str | None:
    """How the `SKILL.md` entry, as listed, holds a skill, judged by `lstat` alone:
    "link", "file", None (it holds none) or "unknown" (its type cannot be told).
    Each type test is asked once."""
    try:
        if entry.is_symlink():
            return "link"
        return "file" if entry.is_file(follow_symlinks=False) else None
    except OSError:
        return "unknown"


def listed_skill_md_kind(entries: "list[os.DirEntry[str]]") -> str | None:
    """"The library", Finding skills: whether a directory *holds a `SKILL.md`*, judged
    on the entry named exactly `SKILL.md` as the directory's own listing returns it
    (see `_skill_md_kind`).  The one definition, for discovery, the listing of
    resources and the reading of one."""
    entry = next((entry for entry in entries if entry.name == SKILL_MD), None)
    return _skill_md_kind(entry) if entry is not None else None


_NAME_SURROGATE_BIT =0x20000000  # Microsoft's IsReparseTagNameSurrogate: the entry names another path


def _descent(entry: "os.DirEntry[str]") -> str:
    """"descend", "skip" or "unlisted" (the entry's type cannot be told, so it is a
    directory that cannot be listed).  Never through a link: what `is_symlink()` or
    `os.path.isjunction()` reports, or a reparse tag with the name-surrogate bit.  Where
    that cannot be decided, not through it, and diagnosed."""
    try:
        if entry.is_symlink():
            return "skip"
        if os.path.isjunction(entry.path):
            return "skip"
        if not entry.is_dir(follow_symlinks=False):
            return "skip"
        if os.name == "nt":
            # Only a reparse tag with the name-surrogate bit makes a link; any other
            # reparse point (a cloud placeholder, deduplication) is an ordinary directory.
            if getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0) & _NAME_SURROGATE_BIT:
                return "skip"
    except (OSError, ValueError):
        return "unlisted"
    return "descend"


def _link_stays_inside(skill_dir: str, skill_md: str) -> bool:
    """True when the resolved link lies inside its skill directory.  Raises OSError
    when that cannot be decided; the caller then fails closed.  The comparison is of
    the spellings the resolution returns: on a case-insensitive file system that
    does not canonicalise case, a link spelled with other case reads as leaving."""
    try:
        return path_is_inside(os.path.realpath(skill_dir), os.path.realpath(skill_md))
    except ValueError:
        return False


def path_is_inside(base: str, path: str) -> bool:
    """True when `path` is `base` or lies below it.  Both are resolved paths; the
    comparison is of the spellings given, case-normalised for the platform."""
    base = os.path.normcase(base)
    try:
        return os.path.commonpath([base, os.path.normcase(path)]) == base
    except ValueError:
        return False  # another drive


def walk(
    top: str,
    visit: Callable[[tuple[str, ...], str, "list[os.DirEntry[str]]"], "list[os.DirEntry[str]]"],
    unlisted: Callable[[tuple[str, ...]], None],
) -> None:
    """The one traversal of a directory tree: a stack, `scandir`, names sorted, and the
    handling of a directory that cannot be listed.  `visit(parts, path, entries)` is
    called for each directory listed, `parts` being its components below `top`, and
    returns the entries to descend into.  `unlisted(parts)` is called for a directory
    that could not be listed (with `()` for `top` itself); it may raise."""
    stack: list[tuple[tuple[str, ...], str]] = [((), top)]
    while stack:
        parts, path = stack.pop()
        try:
            with os.scandir(path) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError:
            unlisted(parts)
            continue
        for entry in reversed(visit(parts, path, entries)):
            stack.append(((*parts, entry.name), entry.path))


def _open_regular(path: str, flags: int) -> int:
    """An opener for `open`: never waits on a FIFO or a device, and refuses what is
    not a regular file."""
    descriptor = os.open(path, flags | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("not a regular file")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


@dataclass(frozen=True)
class _Candidate:
    on_disk: str  # path relative to the root as the file system spells it
    identifier: str  # its NFC form
    path: str
    kind: str  # "link", "file" or "unknown"


def _read(candidate: _Candidate, *, include_digest: bool = False) -> SkillText | str:
    """The parsed `SKILL.md`, or the reason it cannot be served."""
    skill_md = os.path.join(candidate.path, SKILL_MD)
    if candidate.kind == "unknown":
        return COULD_NOT_READ_MESSAGE
    if candidate.kind == "link":
        try:
            inside = _link_stays_inside(candidate.path, skill_md)
        except OSError:
            return COULD_NOT_READ_MESSAGE
        if not inside:
            return LINK_LEAVES_MESSAGE
    try:
        with open(skill_md, "rb", opener=_open_regular) as handle:
            data = handle.read(MAX_SKILL_MD_BYTES + 1)
    except OSError:
        return COULD_NOT_READ_MESSAGE
    try:
        text = parse_skill_md(data)
    except SkillRefused as refusal:
        return f"{refusal.rule}: {refusal.message}"
    return replace(text, sha256=hashlib.sha256(data).hexdigest()) if include_digest else text


def reread(root: Path, skill: Skill) -> SkillText | str | None:
    """`skill`'s `SKILL.md` as it is now, by every per-skill rule of the scan: the descent
    rule on each directory from `root` down to the skill's own, `listed_skill_md_kind`,
    `_open_regular` and `parse_skill_md`.  The library may have changed since the scan.
    Returns the parsed text; or None when the skill is gone (a directory on the way is
    missing or is now a link or a file, or the directory no longer holds a `SKILL.md`);
    or the reason it cannot be served (a string, as in `Unavailable`), which is
    `UNLISTED_MESSAGE` when a directory on the way cannot be listed or its kind cannot
    be told, as the scan answers it."""
    try:
        parts = Path(os.path.relpath(skill.directory, root)).parts
    except ValueError:
        return None
    if not parts or ".." in parts:
        return None
    path = os.fspath(root)
    for name in parts:
        try:
            with os.scandir(path) as listing:
                entries = list(listing)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except (OSError, ValueError):
            return UNLISTED_MESSAGE
        entry = next((entry for entry in entries if entry.name == name), None)
        if entry is None:
            return None
        decision = _descent(entry)
        if decision == "unlisted":
            return UNLISTED_MESSAGE  # as the scan: a kind that cannot be told is a directory that cannot be listed
        if decision != "descend":
            return None
        path = entry.path
    try:
        with os.scandir(path) as listing:
            entries = list(listing)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return UNLISTED_MESSAGE
    kind = listed_skill_md_kind(entries)
    if kind is None:
        return None
    identifier = unicodedata.normalize("NFC", "/".join(parts))
    return _read(_Candidate("/".join(parts), identifier, path, kind))


def scan(root: Path, *, include_digests: bool = False, target_skill_id: str | None = None) -> Snapshot:
    """Scan `root` once.  Raises `LibraryUnavailable` when the root cannot be used;
    every other failure is in the snapshot, by name. Optionally hash the same
    SKILL.md bytes that were parsed for each available skill. A target limits
    parsing to its own group, while discovery still visits the full tree."""
    root_path = os.fspath(root)
    _check_root(root_path)

    diagnostics: list[str] = []
    unlisted: list[str] = []
    candidates: list[_Candidate] = []

    def cannot_list(parts: tuple[str, ...]) -> None:
        if not parts:
            raise LibraryUnavailable(ROOT_UNREADABLE) from None
        relative = "/".join(parts)
        unlisted.append(unicodedata.normalize("NFC", relative))
        diagnostics.append(_line("unreadable-directory", relative, _UNREADABLE_DIRECTORY_REASON))

    def visit(parts: tuple[str, ...], path: str, entries: "list[os.DirEntry[str]]") -> "list[os.DirEntry[str]]":
        kind = listed_skill_md_kind(entries)
        if kind is not None:
            relative = "/".join(parts) if parts else "."
            identifier = unicodedata.normalize("NFC", relative)
            if in_grammar(identifier):
                candidates.append(_Candidate(relative, identifier, path, kind))
            else:
                diagnostics.append(_line("outside-grammar", relative, _OUTSIDE_GRAMMAR_REASON))

        descend: list["os.DirEntry[str]"] = []
        for entry in entries:
            # A SKILL.md entry of unknown type may be a directory: if its type test
            # raises here too, it is listed as a directory that cannot be listed.
            decision = _descent(entry)
            if decision == "descend":
                descend.append(entry)
            elif decision == "unlisted":
                relative = "/".join((*parts, entry.name))
                unlisted.append(unicodedata.normalize("NFC", relative))
                diagnostics.append(_line("unreadable-directory", relative, _UNREADABLE_DIRECTORY_REASON))
        return descend

    walk(root_path, visit, cannot_list)

    groups: dict[str, list[_Candidate]] = {}
    for candidate in candidates:
        groups.setdefault(rules.collision_key(candidate.identifier), []).append(candidate)

    skills: dict[str, Skill] = {}
    unavailable: dict[str, Unavailable] = {}
    skill_lines: list[tuple[str, str]] = []  # (sort key, line)
    for group in groups.values():
        if target_skill_id is not None and not any(c.identifier == target_skill_id for c in group):
            continue
        if len(group) > 1:
            names = ", ".join(escape_for_diagnostic(c.on_disk) for c in sorted(group, key=lambda c: c.on_disk))
            message = f"Skill directories collide under the collision key: {names}"
            for identifier in sorted({c.identifier for c in group}):
                unavailable[identifier] = Unavailable(identifier, message)
                skill_lines.append((identifier, _line("collision", identifier, message)))
            continue
        candidate = group[0]
        rules.check_skill_identifier_nfc(candidate.identifier)
        outcome = _read(candidate, include_digest=include_digests)
        if isinstance(outcome, SkillText):
            skills[candidate.identifier] = Skill(candidate.identifier, Path(candidate.path), outcome)
        else:
            unavailable[candidate.identifier] = Unavailable(candidate.identifier, outcome)
            skill_lines.append((candidate.identifier, _line("unavailable", candidate.identifier, outcome)))

    diagnostics.extend(line for _, line in sorted(skill_lines))
    # "Finding skills": a directory that cannot be listed wins over a skill found
    # under the same identifier (another normalisation form of it could be read).
    unlisted_paths = tuple(unlisted)
    for identifier in [i for i in skills if any(i == p or i.startswith(p + "/") for p in unlisted_paths)]:
        del skills[identifier]
    return Snapshot(
        skills=dict(sorted(skills.items())),
        unavailable=dict(sorted(unavailable.items())),
        diagnostics=tuple(diagnostics),
        unlisted=tuple(unlisted),
    )
