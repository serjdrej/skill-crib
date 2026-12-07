"""Read and publish the per-library search sidecars with stdlib validation."""

import json
import os
import re
import stat
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import MAX_EMAX, Decimal, DecimalException
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Any, BinaryIO, NotRequired, TypedDict, cast
from uuid import uuid4

from skill_crib import __version__, catalog, lexicon, markdown, rules
from skill_crib.library_lock import LibraryLockError, _utc_timestamp, acquire_library_lock
from skill_crib.state import LibraryState

MAX_ALIASES_BYTES = 1_048_576
MAX_INDEX_BYTES = 67_108_864

_Path = str | os.PathLike[str]
_LIBRARY_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_INDEX_REQUIRED = {"schema_version", "library_key", "built_at", "tool_version", "lexicons", "skills"}
_TERM_FIELDS = {"name", "description", "body", "aliases"}
_INDEX_WRITE_FAILED = "skill-crib: index-unavailable: the index cannot be written"
# Leave room for shifting the exponent by every digit of the mantissa.
_SAFE_DECIMAL_EXPONENT = str(MAX_EMAX - MAX_INDEX_BYTES)


@dataclass(frozen=True, slots=True)
class LargeExponentNumber:
    """An exact JSON number kept in its original notation beyond the Decimal range used here."""

    literal: str
    is_positive_integer: bool


class SkillRecord(TypedDict):
    skill_md_sha256: str
    terms: dict[str, dict[str, int | Decimal | LargeExponentNumber]]


class IndexDocument(TypedDict):
    schema_version: int
    library_key: str
    built_at: str
    tool_version: str
    lexicons: list[dict[str, str]]
    aliases_sha256: NotRequired[str | None]
    skills: dict[str, SkillRecord]


class _SidecarError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AliasesInvalid(_SidecarError):
    """Aliases cannot be read or fail their input contract."""


class IndexUnavailable(_SidecarError):
    """A present index cannot be read or used. `reason` is path-free."""


class IndexBuildError(Exception):
    """The build cannot publish an index. Diagnostics are ready for stderr."""

    def __init__(self, *diagnostics: str) -> None:
        super().__init__(diagnostics[0])
        self.diagnostics = diagnostics


def _nonblocking_open(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


@contextmanager
def _open_sidecar(
    path: Path, error: type[_SidecarError], *, limit: int | None = None
) -> Iterator[BinaryIO | None]:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise error("not a regular file")
        stream = open(path, "rb", opener=_nonblocking_open)
    except FileNotFoundError:
        # A dangling symlink is present but cannot be read.
        try:
            path.lstat()
        except FileNotFoundError:
            stream = None
        except (OSError, ValueError):
            raise error("cannot be read") from None
        else:
            raise error("cannot be read") from None
    except _SidecarError:
        raise
    except (OSError, ValueError):
        raise error("cannot be read") from None

    if stream is None:
        yield None
        return
    try:
        with stream:
            status = os.fstat(stream.fileno())
            if not stat.S_ISREG(status.st_mode):
                raise error("not a regular file")
            if limit is not None and status.st_size > limit:
                raise error("exceeds the size limit")
            yield stream
    except _SidecarError:
        raise
    except (OSError, ValueError):
        raise error("cannot be read") from None


def _read_regular(path: Path, limit: int, error: type[_SidecarError]) -> bytes | None:
    with _open_sidecar(path, error, limit=limit) as stream:
        if stream is None:
            return None
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise error("exceeds the size limit")
    return data


def _parse_int(value: str) -> int | Decimal:
    try:
        return int(value)
    except ValueError:
        # JSON allows integers beyond Python's integer string conversion limit.
        return Decimal(value)


def _parse_float(value: str) -> Decimal | LargeExponentNumber:
    mantissa, separator, exponent = value.lower().partition("e")
    if not separator:
        return Decimal(mantissa)
    digits = exponent.lstrip("+-0") or "0"
    negative_exponent = exponent.startswith("-")
    if (len(digits), digits) <= (len(_SAFE_DECIMAL_EXPONENT), _SAFE_DECIMAL_EXPONENT):
        sign = "-" if negative_exponent else ""
        return Decimal(f"{mantissa}e{sign}{digits}")

    # At this magnitude the exponent outscales the entire mantissa. A
    # nonzero positive mantissa yields an integer only for a positive exponent.
    positive_integer = not negative_exponent and not mantissa.startswith("-") and any(
        digit in "123456789" for digit in mantissa
    )
    return LargeExponentNumber(value, positive_integer)


def _reject_constant(_: str) -> None:
    raise ValueError("not a JSON number")


def _read_object(data: bytes, error: type[_SidecarError]) -> dict[str, Any]:
    if data.startswith(b"\xef\xbb\xbf"):
        raise error("has a byte-order mark")
    try:
        source = data.decode("utf-8")
    except UnicodeDecodeError:
        raise error("is not valid UTF-8") from None
    try:
        document = json.loads(source, parse_int=_parse_int, parse_float=_parse_float, parse_constant=_reject_constant)
    except (ValueError, DecimalException, RecursionError):
        raise error("is not valid JSON") from None
    if not isinstance(document, dict):
        raise error("is not a JSON object")
    return document


def _is_current_version(version: object) -> bool:
    return type(version) in (int, Decimal) and version == 1


def _is_nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _is_frequency(value: object) -> bool:
    if isinstance(value, LargeExponentNumber):
        return value.is_positive_integer
    if isinstance(value, Decimal):
        return value >= 1 and value == value.to_integral_value()
    return type(value) is int and value >= 1


def _is_lexicon_record(record: object) -> bool:
    return (
        isinstance(record, dict)
        and record.keys() == {"language", "sha256"}
        and lexicon.is_language_tag(record["language"])
        and _matches(_SHA256, record["sha256"])
    )


def _is_skill_record(record: object) -> bool:
    if not isinstance(record, dict) or record.keys() != {"skill_md_sha256", "terms"}:
        return False
    terms = record["terms"]
    return (
        _matches(_SHA256, record["skill_md_sha256"])
        and isinstance(terms, dict)
        and terms.keys() == _TERM_FIELDS
        and all(
            isinstance(frequencies, dict)
            and all(term and _is_frequency(count) for term, count in frequencies.items())
            for frequencies in terms.values()
        )
    )


def _validate_index(document: Mapping[str, Any], expected_key: str) -> None:
    if "schema_version" in document and not _is_current_version(document["schema_version"]):
        raise IndexUnavailable("unsupported schema version")
    if not _INDEX_REQUIRED <= document.keys() <= _INDEX_REQUIRED | {"aliases_sha256"}:
        raise IndexUnavailable("fails the index contract")
    lexicons, skills = document["lexicons"], document["skills"]
    aliases_sha256 = document.get("aliases_sha256")
    if not (
        _matches(_LIBRARY_KEY, document["library_key"])
        and _utc_timestamp(document["built_at"])
        and _is_nonempty_string(document["tool_version"])
        and (aliases_sha256 is None or _matches(_SHA256, aliases_sha256))
        and isinstance(lexicons, list)
        and all(_is_lexicon_record(record) for record in lexicons)
        and isinstance(skills, dict)
        and all(catalog.in_grammar(skill_id) and _is_skill_record(record) for skill_id, record in skills.items())
    ) or rules.violations("index", document):
        raise IndexUnavailable("fails the index contract")
    if document["library_key"] != expected_key:
        raise IndexUnavailable("library key mismatch")


def read_index(path: _Path, *, expected_key: str) -> IndexDocument | None:
    """Read a compatible index, or return None for absence.

    Raise IndexUnavailable on an unusable file. Integral JSON numbers written
    with a fraction or exponent are preserved as Decimal frequencies, or as
    LargeExponentNumber when the exponent is too large for safe Decimal use.
    """
    data = _read_regular(Path(path), MAX_INDEX_BYTES, IndexUnavailable)
    if data is None:
        return None
    document = _read_object(data, IndexUnavailable)
    _validate_index(document, expected_key)
    document["schema_version"] = 1
    return cast(IndexDocument, document)


def _validate_aliases(document: dict[str, Any]) -> None:
    if document.keys() != {"schema_version", "aliases"} or not _is_current_version(document["schema_version"]):
        raise AliasesInvalid("fails the aliases contract")
    aliases = document["aliases"]
    if not isinstance(aliases, dict) or not all(
        catalog.in_grammar(skill_id)
        and isinstance(phrases, list)
        and phrases
        and all(_is_nonempty_string(phrase) for phrase in phrases)
        and len(phrases) == len(set(phrases))
        for skill_id, phrases in aliases.items()
    ) or rules.violations("aliases", document):
        raise AliasesInvalid("fails the aliases contract")


def _aliases_text_path(path: _Path) -> str:
    try:
        text = os.fspath(path)
    except TypeError:
        raise AliasesInvalid("cannot be read") from None
    if not isinstance(text, str) or not text or catalog.has_surrogate(text) or "\0" in text:
        raise AliasesInvalid("cannot be read")
    return text


def read_aliases(path: _Path, *, required: bool = False) -> tuple[dict[str, list[str]], str | None]:
    """Read the alias map and exact-byte digest, or return ({}, None) for absence.

    Raise AliasesInvalid on an unusable file. A required file never reports
    absence as an empty mapping.
    """
    data = _read_regular(Path(_aliases_text_path(path)), MAX_ALIASES_BYTES, AliasesInvalid)
    if data is None:
        if required:
            raise AliasesInvalid("is missing")
        return {}, None
    document = _read_object(data, AliasesInvalid)
    _validate_aliases(document)
    return document["aliases"], sha256(data).hexdigest()


def read_aliases_digest(path: _Path, *, required: bool = False) -> str | None:
    """Check alias freshness using file bytes alone."""
    with _open_sidecar(Path(_aliases_text_path(path)), AliasesInvalid) as stream:
        if stream is None:
            if required:
                raise AliasesInvalid("is missing")
            return None
        return file_digest(stream, "sha256").hexdigest()


def validate_aliases_mapping(aliases: Mapping[str, Sequence[str]]) -> dict[str, tuple[str, ...]]:
    """Validate an in-memory alias mapping by the aliases contract and freeze it."""
    if not isinstance(aliases, Mapping):
        raise ValueError("aliases do not fit the aliases contract")
    normalized: dict[str, tuple[str, ...]] = {}
    collision_keys: set[str] = set()
    for skill_id, phrases in aliases.items():
        valid = (
            isinstance(skill_id, str)
            and catalog.in_grammar(skill_id)
            and unicodedata.is_normalized("NFC", skill_id)
            and not catalog.has_surrogate(skill_id)
            and isinstance(phrases, Sequence)
            and not isinstance(phrases, (str, bytes))
            and bool(phrases)
        )
        values: list[str] = []
        if valid:
            values = list(phrases)
            valid = (
                all(isinstance(phrase, str) and bool(phrase) and not catalog.has_surrogate(phrase) for phrase in values)
                and len(values) == len(set(values))
            )
        if not valid or rules.collision_key(skill_id) in collision_keys:
            raise ValueError("aliases do not fit the aliases contract")
        collision_keys.add(rules.collision_key(skill_id))
        normalized[skill_id] = tuple(values)
    document = {"schema_version": 1, "aliases": {key: list(value) for key, value in normalized.items()}}
    if rules.violations("aliases", document):
        raise ValueError("aliases do not fit the aliases contract")
    return normalized


def build_memory_records(
    snapshot: catalog.Snapshot, aliases: Mapping[str, Sequence[str]], lexicons: lexicon.LexiconSet
) -> dict[str, SkillRecord]:
    """Build fresh index records in memory without consulting library state."""
    return {
        skill_id: _index_skill(skill, aliases.get(skill_id, ()), lexicons)
        for skill_id, skill in snapshot.skills.items()
    }


def _index_skill(skill: catalog.Skill, aliases: Iterable[str], lexicons: lexicon.LexiconSet) -> SkillRecord:
    text = skill.text
    if text.sha256 is None:
        raise RuntimeError("the catalog did not include SKILL.md digests")
    alias_terms: Counter[str] = Counter()
    for phrase in aliases:
        alias_terms.update(lexicons.analyze_text(phrase))
    return {
        "skill_md_sha256": text.sha256,
        "terms": {
            "name": dict(lexicons.analyze_text(text.name)),
            "description": dict(lexicons.analyze_text(text.description)),
            "body": dict(lexicons.analyze_text(markdown.body_with_plain_headings(text.body))),
            "aliases": dict(alias_terms),
        },
    }


def _check_publication_directory(state: LibraryState) -> None:
    """Report an obstructed index directory before trying to read aliases from it."""
    for path in (state.root, state.library_dir.parent, state.library_dir):
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            return
        except OSError:
            raise IndexBuildError(_INDEX_WRITE_FAILED) from None
        if not stat.S_ISDIR(mode):
            raise IndexBuildError(_INDEX_WRITE_FAILED)


def _publish_index(state: LibraryState, temporary: Path, data: bytes) -> None:
    created = False
    try:
        state.library_dir.mkdir(parents=True, exist_ok=True)
        with temporary.open("xb") as stream:
            created = True
            stream.write(data)
        os.replace(temporary, state.index_path)
        created = False
    except OSError:
        raise IndexBuildError(_INDEX_WRITE_FAILED) from None
    finally:
        if created:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass  # Keep the original publication error.


def build_index(
    library: _Path,
    *,
    allow_unavailable: bool = False,
    lexicon_selections: Iterable[str | os.PathLike[str]] = (),
    max_bytes: int | None = None,
    state_root: _Path | None = None,
    aliases_path: _Path | None = None,
) -> tuple[str, ...]:
    """Register the library and publish its index, returning omission diagnostics.

    Raise IndexBuildError on discovery refusals, size or publication failures,
    and propagate typed catalog, state, lexicon and aliases errors. `max_bytes`
    can lower the writer's byte limit.
    """
    state = LibraryState(library, root=state_root)
    lock_path = state.library_dir / "library.lock"
    if aliases_path is None:
        state.check_paths(state.aliases_path, state.lexicons_dir, lock_path)
    else:
        state.check_paths(state.lexicons_dir, lock_path)
    state.read_config()
    _check_publication_directory(state)
    try:
        lock_path.lstat()
    except FileNotFoundError:
        # On first use, refuse an unavailable library before creating state.
        _scan_for_index(Path(library), allow_unavailable, include_digests=False)
    except OSError:
        raise IndexBuildError(f"skill-crib: index-unavailable: {LibraryLockError.message}") from None
    else:
        # Check the root even when a previous run has already created the lock.
        catalog._check_root(os.fspath(library))
        try:
            with os.scandir(library) as entries:
                next(entries, None)
        except OSError:
            raise catalog.LibraryUnavailable(catalog.ROOT_UNREADABLE) from None

    lexicon_selections = tuple(lexicon_selections)
    lexicon.load_lexicons(state.lexicons_dir, lexicon_selections)
    if aliases_path is None:
        read_aliases(state.aliases_path)
    else:
        read_aliases(aliases_path, required=True)
    temporary = state.library_dir / f".index-{uuid4().hex}.tmp"
    state.check_paths(state.library_dir.parent, temporary)
    config_temporary = state.prepare_registry_update()

    try:
        with acquire_library_lock(state, command="index"):
            lexicons = lexicon.load_lexicons(state.lexicons_dir, lexicon_selections)
            if aliases_path is None:
                aliases, digest = read_aliases(state.aliases_path)
            else:
                aliases, digest = read_aliases(aliases_path, required=True)
            snapshot = _scan_for_index(Path(library), allow_unavailable)
            data = _index_bytes(state, snapshot, lexicons, aliases, digest, max_bytes)
            state.register_library(temporary=config_temporary)
            _publish_index(state, temporary, data)
    except LibraryLockError as error:
        raise IndexBuildError(f"skill-crib: index-unavailable: {error.message}") from None
    return snapshot.diagnostics


def _scan_for_index(library: Path, allow_unavailable: bool, *, include_digests: bool = True) -> catalog.Snapshot:
    snapshot = catalog.scan(library, include_digests=include_digests)
    if snapshot.diagnostics and not allow_unavailable:
        raise IndexBuildError(*snapshot.diagnostics)
    return snapshot


def _index_bytes(
    state: LibraryState,
    snapshot: catalog.Snapshot,
    lexicons: lexicon.LexiconSet,
    aliases: dict[str, list[str]],
    digest: str | None,
    max_bytes: int | None,
) -> bytes:
    document: IndexDocument = {
        "schema_version": 1,
        "library_key": state.key,
        "built_at": datetime.now(UTC).isoformat(timespec="microseconds").removesuffix("+00:00") + "Z",
        "tool_version": __version__,
        "lexicons": lexicons.index_lexicons,
        "aliases_sha256": digest,
        "skills": {
            skill_id: _index_skill(skill, aliases.get(skill_id, ()), lexicons)
            for skill_id, skill in snapshot.skills.items()
        },
    }
    _validate_index(document, state.key)
    serialized = json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n"
    # UTF-8 encodes all characters except surrogates, which backslashreplace
    # emits as JSON-compatible \uXXXX escapes.
    data = serialized.encode("utf-8", errors="backslashreplace")
    limit = MAX_INDEX_BYTES if max_bytes is None else min(MAX_INDEX_BYTES, max_bytes)
    if len(data) > limit:
        raise IndexBuildError("skill-crib: index-unavailable: exceeds the size limit")
    return data
