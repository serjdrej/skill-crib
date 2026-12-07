"""Language packs and the shared analysis pipeline for search and indexing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

from skill_crib import rules

_MAX_BYTES = 1_048_576
_SHIPPED = {"ru": "ru.json"}
_FIELDS = {"schema_version", "language", "script", "min_stem_length", "stopwords", "stems", "synonyms"}
_SCHEMA_ERROR = "fails the language-pack contract"
# Well-formed langtag production from language-pack.schema.json.
_TAG = re.compile(
    r"(?:[A-Za-z]{2,3}(?:-[A-Za-z]{3}){0,3}|[A-Za-z]{4}|[A-Za-z]{5,8})"
    r"(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))?"
    r"(?:-(?:[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3}))*"
    r"(?:-[0-9A-WY-Za-wy-z](?:-[A-Za-z0-9]{2,8})+)*"
    r"(?:-[Xx](?:-[A-Za-z0-9]{1,8})+)?"
)
_GRANDFATHERED = frozenset("""
    en-gb-oed i-ami i-bnn i-default i-enochian i-hak i-klingon i-lux i-mingo
    i-navajo i-pwn i-tao i-tay i-tsu sgn-be-fr sgn-be-nl sgn-ch-de art-lojban
    cel-gaulish no-bok no-nyn zh-guoyu zh-hakka zh-min-nan zh-min zh-xiang
""".split())

_EN_STOPWORDS = """
    a an and are as at be been being but by can could did do does doing for from
    had has have having he her here him his how i if in into is it its me my of
    on or our she so than that the their them then there these they this those
    to up us was we were what when where which who why will with would you your
""".split()
_EN_STEMS = {
    "gging": "g", "nning": "n", "tting": "t",
    "gged": "g", "nned": "n", "tted": "t",
    "ing": "", "ied": "y", "ed": "", "ies": "y",
    "ches": "ch", "shes": "sh", "sses": "ss", "xes": "x", "zzes": "zz",
    "ss": "ss", "us": "us", "is": "is", "s": "",
}


class LexiconLoadError(ValueError):
    """User pack or selection failure. Diagnostics are ready for start-up stderr."""

    def __init__(self, diagnostics: Iterable[str]) -> None:
        self.diagnostics = tuple(diagnostics)
        super().__init__(self.diagnostics[0])


class BuiltinLexiconError(LexiconLoadError):
    """A shipped pack failed to load (exit 7 / internal_error)."""


class _InvalidPack(ValueError):
    """A fixed reason safe to include in a pack diagnostic."""


def _diagnostic(basename: str, reason: str) -> str:
    from skill_crib import catalog  # Keep the parser out of normal lexicon imports.

    return f"skill-crib: lexicon-invalid: {catalog.escape_for_diagnostic(basename)}: {reason}"


def is_language_tag(tag: object) -> bool:
    """Check the language tag grammar shared by packs and persisted indexes."""
    return isinstance(tag, str) and bool(_TAG.fullmatch(tag)) and tag.lower() not in _GRANDFATHERED


def _string_list(value: object) -> bool:
    return (
        isinstance(value, list)
        and all(isinstance(item, str) and item for item in value)
        and len(set(value)) == len(value)
    )


def _is_integer(value: object) -> bool:
    if isinstance(value, Decimal):
        return value.is_finite() and value == value.to_integral_value()
    return type(value) is int or (type(value) is float and value.is_integer())


def validate_language_pack(document: object) -> None:
    """Check a decoded JSON pack against the schema and cross-rules.

    Raises ValueError with a fixed reason or a rules.py identifier.
    """
    if not isinstance(document, dict):
        raise _InvalidPack("is not a JSON object")
    if document.keys() != _FIELDS:
        raise _InvalidPack(_SCHEMA_ERROR)

    version = document["schema_version"]
    if not _is_integer(version) or version != 1:
        raise _InvalidPack("unsupported schema version")

    minimum = document["min_stem_length"]
    if not _is_integer(minimum) or minimum < 1:
        raise _InvalidPack(_SCHEMA_ERROR)
    script = document["script"]
    if (
        not is_language_tag(document["language"])
        or not isinstance(script, str)
        or not re.fullmatch(r"[A-Z][a-z]{3}", script)
    ):
        raise _InvalidPack(_SCHEMA_ERROR)
    if not _string_list(document["stopwords"]):
        raise _InvalidPack(_SCHEMA_ERROR)

    stems = document["stems"]
    if not isinstance(stems, dict) or any(
        not isinstance(key, str) or not key or not isinstance(value, str)
        for key, value in stems.items()
    ):
        raise _InvalidPack(_SCHEMA_ERROR)
    synonyms = document["synonyms"]
    if not isinstance(synonyms, dict) or any(
        not isinstance(key, str) or not key or not value or not _string_list(value)
        for key, value in synonyms.items()
    ):
        raise _InvalidPack(_SCHEMA_ERROR)

    broken = rules.violations("language-pack", document)
    if broken:
        raise _InvalidPack(broken[0])


def _nonblocking_open(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _read(source: Traversable) -> tuple[bytes, tuple[int, int] | None]:
    try:
        if isinstance(source, Path):
            # Windows can collapse ".." before checking the directory it traverses.
            if os.name == "nt" and any(
                parent.name == ".." and not parent.parent.is_dir() for parent in source.parents
            ):
                raise _InvalidPack("cannot be read")
            if not stat.S_ISREG(source.stat().st_mode):
                raise _InvalidPack("not a regular file")
            with open(source, "rb", opener=_nonblocking_open) as stream:
                status = os.fstat(stream.fileno())
                if not stat.S_ISREG(status.st_mode):
                    raise _InvalidPack("not a regular file")
                return stream.read(_MAX_BYTES + 1), (status.st_dev, status.st_ino)
        if not source.is_file():
            raise _InvalidPack("not a regular file")
        with source.open("rb") as stream:
            return stream.read(_MAX_BYTES + 1), None
    except _InvalidPack:
        raise
    except (OSError, ValueError):
        raise _InvalidPack("cannot be read") from None


def _reject_constant(_: str) -> None:
    raise ValueError("not a JSON number")


def _parse_float(value: str) -> Decimal:
    mantissa, separator, exponent = value.lower().partition("e")
    if not separator:
        return Decimal(mantissa)
    digits = exponent.lstrip("+-0")
    if len(digits) > len(str(_MAX_BYTES)):
        # The mantissa has at most _MAX_BYTES digits. At this scale the
        # exponent's sign determines whether a nonzero result is larger than
        # any stem length or has magnitude below one.
        digits = str(10 * _MAX_BYTES)
    sign = "-" if exponent.startswith("-") else ""
    return Decimal(f"{mantissa}e{sign}{digits or '0'}")


def _parse(data: bytes) -> object:
    if len(data) > _MAX_BYTES:
        raise _InvalidPack("exceeds the size limit")
    if data.startswith(b"\xef\xbb\xbf"):
        raise _InvalidPack("has a byte-order mark")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _InvalidPack("is not valid UTF-8") from None
    try:
        # Preserve JSON number precision and avoid Python's int string length limit.
        return json.loads(text, parse_int=Decimal, parse_float=_parse_float, parse_constant=_reject_constant)
    except (ValueError, InvalidOperation, RecursionError):
        raise _InvalidPack("is not valid JSON") from None


def tokenize(text: str) -> tuple[str, ...]:
    """Stage 1 terms in occurrence order, including repetitions."""
    terms: list[str] = []
    run: list[str] = []
    for character in unicodedata.normalize("NFC", text):
        # Unicode \w is isalnum() plus underscore, which separates terms here.
        if character.isalnum() or unicodedata.category(character).startswith("M"):
            run.append(character)
        elif run:
            terms.append("".join(run).casefold())
            run.clear()
    if run:
        terms.append("".join(run).casefold())
    return tuple(terms)


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _term_scripts(term: str) -> frozenset[str]:
    return frozenset(map(rules.script_of, term))


@dataclass(frozen=True, eq=False)
class _Pack:
    language: str
    scripts: frozenset[str]
    minimum: int | Decimal
    stopwords: frozenset[str]
    suffixes: tuple[tuple[str, str], ...]
    synonyms: dict[tuple[str, ...], set[str]]
    sha256: str | None

    def stem(self, term: str) -> str:
        for suffix, replacement in self.suffixes:
            if term.endswith(suffix) and len(term) - len(suffix) + len(replacement) >= self.minimum:
                return term[:-len(suffix)] + replacement
        return term

    @classmethod
    def compile(cls, document: dict[str, Any], sha256: str | None = None) -> _Pack:
        scripts = rules.pack_scripts(document["script"])
        assert scripts is not None
        pack = cls(
            document["language"],
            scripts,
            document["min_stem_length"],
            frozenset(map(_fold, document["stopwords"])),
            tuple(sorted(
                ((_fold(suffix), _fold(replacement)) for suffix, replacement in document["stems"].items()),
                key=lambda pair: (-len(pair[0]), pair[0]),
            )),
            {},
            sha256,
        )
        for key, values in document["synonyms"].items():
            terms = tokenize(key)
            if terms:
                normalized = tuple(pack.stem(term) if scripts & _term_scripts(term) else term for term in terms)
                pack.synonyms.setdefault(normalized, set()).update(values)
        return pack


_ENGLISH = _Pack.compile({
    "language": "en", "script": "Latn", "min_stem_length": 3,
    "stopwords": _EN_STOPWORDS, "stems": _EN_STEMS, "synonyms": {},
})


def _term_variants(term: str, matching: tuple[_Pack, ...]) -> tuple[str, ...]:
    if any(term in pack.stopwords for pack in matching):
        return ()
    if matching:
        return tuple(sorted({pack.stem(term) for pack in matching}))
    return (term,)


@dataclass(frozen=True)
class QueryAnalysis:
    """Search terms mapped to the non-stopword positions they represent."""

    _positions_by_term: dict[str, set[int]]
    _token_count: int

    @property
    def terms(self) -> frozenset[str]:
        return frozenset(self._positions_by_term)

    def covers(self, matched_terms: Iterable[str]) -> bool:
        """Whether the matches account for every non-stopword query token."""
        covered: set[int] = set()
        for term in matched_terms:
            covered.update(self._positions_by_term.get(term, ()))
        return len(covered) == self._token_count


@dataclass(frozen=True)
class LexiconSet:
    """A snapshot of active language packs. English is always included."""

    _json_packs: tuple[_Pack, ...] = ()

    @property
    def index_lexicons(self) -> list[dict[str, str]]:
        """The index.json lexicons array, in lowercased tag order."""
        return [
            {"language": pack.language, "sha256": pack.sha256}
            for pack in self._json_packs
            if pack.sha256 is not None
        ]

    def _tokens(self, text: str) -> list[tuple[str, tuple[_Pack, ...]]]:
        packs = (_ENGLISH, *self._json_packs)
        result = []
        for term in tokenize(text):
            scripts = _term_scripts(term)
            matching = tuple(pack for pack in packs if not pack.scripts.isdisjoint(scripts))
            result.append((term, matching))
        return result

    def _analyze(self, tokens: list[tuple[str, tuple[_Pack, ...]]]) -> Counter[str]:
        counts: Counter[str] = Counter()
        for term, matching in tokens:
            counts.update(_term_variants(term, matching))
        return counts

    def analyze_text(self, text: str) -> Counter[str]:
        """Term frequencies for one skill field.

        When scripts overlap, any matching pack can filter a stopword, and
        each distinct resulting stem counts once per occurrence.
        """
        return self._analyze(self._tokens(text))

    def expand_query(self, text: str) -> frozenset[str]:
        """Analyze a query and add one hop of synonym targets in index term form."""
        return self.analyze_query(text).terms

    def analyze_query(self, text: str) -> QueryAnalysis:
        """Expand a query, retaining the source positions of each expansion."""
        tokens = self._tokens(text)
        positions_by_term: dict[str, set[int]] = {}
        live_positions: set[int] = set()
        for position, (term, matching) in enumerate(tokens):
            variants = _term_variants(term, matching)
            if variants:
                live_positions.add(position)
                for variant in variants:
                    positions_by_term.setdefault(variant, set()).add(position)
        if not live_positions:
            return QueryAnalysis(positions_by_term, 0)

        targets: dict[str, set[int]] = {}
        for pack in self._json_packs:
            if not pack.synonyms:
                continue
            normalized = tuple(pack.stem(term) if pack in matching else term for term, matching in tokens)
            lengths = sorted({len(key) for key in pack.synonyms})
            for start in range(len(normalized)):
                for length in lengths:
                    end = start + length
                    if end > len(normalized):
                        break
                    values = pack.synonyms.get(normalized[start:end])
                    if values:
                        source_positions = live_positions.intersection(range(start, end))
                        if source_positions:
                            for value in values:
                                targets.setdefault(value, set()).update(source_positions)
        for value, positions in targets.items():
            for term in self.analyze_text(value):
                positions_by_term.setdefault(term, set()).update(positions)
        return QueryAnalysis(positions_by_term, len(live_positions))


def _user_paths(directory: Path, diagnostics: list[str]) -> list[Path]:
    try:
        return sorted(path for path in directory.iterdir() if path.name.endswith(".json"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        diagnostics.append(_diagnostic(directory.name or "lexicons", "cannot be read"))
        return []


def _load_user_packs(
    directory: Path | None,
    paths: list[Path],
    tags: set[str],
    *,
    default: bool,
    diagnostics: list[str],
    skip_inaccessible_path: Callable[[Path], bool] | None,
) -> tuple[dict[str, _Pack], set[str], bool]:
    candidates = [(path, True) for path in paths]
    tag_lookup_complete = directory is not None or skip_inaccessible_path is None
    if directory is not None and (default or tags):
        candidates.extend((path, default) for path in _user_paths(directory, diagnostics))

    packs: dict[str, _Pack] = {}
    claimed: set[str] = set()
    seen: set[tuple[int, int]] = set()
    for path, selected in candidates:
        if skip_inaccessible_path is not None and skip_inaccessible_path(path):
            # The file's language tag may differ from its basename.
            tag_lookup_complete = False
            continue
        document = None
        identity = None
        try:
            data, identity = _read(path)
            if identity in seen:
                continue
            document = _parse(data)
            problem = None
        except _InvalidPack as error:
            problem = str(error)

        language = document.get("language") if isinstance(document, dict) else None
        # The document identifies a pack. For a damaged file with no usable
        # tag, its conventional filename lets a matching selection report why.
        tag = language.lower() if is_language_tag(language) else path.stem.lower()
        if not selected and tag not in tags:
            continue
        if identity is not None:
            seen.add(identity)
        claimed.add(tag)
        try:
            if problem is not None:
                raise _InvalidPack(problem)
            validate_language_pack(document)
            if tag in packs:
                raise _InvalidPack("duplicate language tag")
        except _InvalidPack as error:
            diagnostics.append(_diagnostic(path.name or "--lexicon", str(error)))
        else:
            packs[tag] = _Pack.compile(document, hashlib.sha256(data).hexdigest())
    return packs, claimed, tag_lookup_complete


def load_lexicons(
    lexicons_dir: str | os.PathLike[str] | None = None,
    selections: Iterable[str | os.PathLike[str]] = (),
    *,
    skip_inaccessible_path: Callable[[Path], bool] | None = None,
) -> LexiconSet:
    """Load the default packs or the explicitly selected tags and paths.

    Paths are relative to the caller's working directory. Each call reads the
    current files so callers can recover after repairing a pack. When state
    inspection is blocked at start-up, the predicate skips files that need
    it. If the guard blocks a candidate pack, unresolved tags remain unchecked.
    """
    selections = tuple(selections)
    paths: list[Path] = []
    tags: set[str] = set()
    diagnostics: list[str] = []
    for selection in selections:
        value = os.fspath(selection)
        if (
            isinstance(selection, os.PathLike)
            or value.lower().endswith(".json")
            or "/" in value
            or "\\" in value
            or Path(value).drive
        ):
            path = Path(value)
            if value.endswith(".json"):
                paths.append(path)
            elif skip_inaccessible_path is None or not skip_inaccessible_path(path):
                diagnostics.append(_diagnostic(path.name or "--lexicon", "filename must end in .json"))
        elif is_language_tag(value):
            tags.add(value.lower())
        else:
            diagnostics.append(_diagnostic("--lexicon", "invalid language tag or path"))

    packs, claimed, tag_lookup_complete = _load_user_packs(
        Path(lexicons_dir) if lexicons_dir is not None else None,
        paths, tags, default=not selections, diagnostics=diagnostics,
        skip_inaccessible_path=skip_inaccessible_path,
    )
    if tag_lookup_complete:
        for tag in sorted(tags - claimed - _SHIPPED.keys() - {"en"}):
            diagnostics.append(_diagnostic(tag, "unknown language tag"))

    builtin_diagnostics: list[str] = []
    shipped_tags = _SHIPPED.keys() if not selections else tags & _SHIPPED.keys()
    for tag in sorted(shipped_tags):
        basename = _SHIPPED[tag]
        try:
            source = resources.files("skill_crib").joinpath("lexicons", basename)
            data, _ = _read(source)
            document = _parse(data)
            validate_language_pack(document)
            if document["language"].lower() != tag:
                raise _InvalidPack("shipped language tag mismatch")
        except _InvalidPack as error:
            builtin_diagnostics.append(_diagnostic(basename, str(error)))
        except (ImportError, OSError, ValueError):
            builtin_diagnostics.append(_diagnostic(basename, "cannot be read"))
        else:
            if tag not in packs:
                packs[tag] = _Pack.compile(document, hashlib.sha256(data).hexdigest())

    if builtin_diagnostics:
        raise BuiltinLexiconError((*builtin_diagnostics, *diagnostics))
    if diagnostics:
        raise LexiconLoadError(diagnostics)
    return LexiconSet(tuple(packs[tag] for tag in sorted(packs)))
