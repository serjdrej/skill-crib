"""A versioned, in-process facade over the three read-only skill tools.

`EMBED_API_VERSION` is 1 for the contract documented in docs/contracts.md.  The
facade keeps all mutable bookkeeping on the instance, never writes to the library,
and uses host-neutral diagnostic text.
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from skill_crib import catalog, index, lexicon, markdown, resources, search, tools
from skill_crib.input_schemas import INPUT_SCHEMAS
from skill_crib.state import StateError

__all__ = ["EMBED_API_VERSION", "EmbedInvalidParams", "SkillLibrary", "ToolCallResult", "ToolSpec"]

EMBED_API_VERSION: Final[int] = 1

_CANONICAL_NAMES: Final[tuple[str, ...]] = tuple(tools.ERROR_ORDER)
_TOOL_REFERENCE = re.compile(r"\b(?:search_skills|read_skill_resource|read_skill)\b")
_REBUILD_GUIDANCE = re.compile(r"; [Rr]ebuild with skill-crib index")


class EmbedInvalidParams(Exception):
    """Invalid tool input, with a fixed message that echoes no request value."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class ToolSpec:
    canonical_name: str
    name: str
    title: str
    description: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any]


@dataclass(frozen=True)
class ToolCallResult:
    is_error: bool
    payload: dict[str, Any]
    text: str


@dataclass
class _MemoryCache:
    fingerprint: object = None
    snapshot: catalog.Snapshot | None = None
    lexicons: lexicon.LexiconSet | None = None
    records: dict[str, index.SkillRecord] | None = None
    catalog_error: catalog.LibraryUnavailable | None = None
    lexicon_error: lexicon.LexiconLoadError | None = None
    aliases_error: index.AliasesInvalid | None = None
    fatal_error: Exception | None = None


def _json_text(payload: dict[str, Any]) -> str:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    text.encode("utf-8")
    return text


def _neutral_line(line: str) -> str:
    return _REBUILD_GUIDANCE.sub("", line.removeprefix(tools.LOG_PREFIX))


def _has_forbidden_control(text: str, *, allow_line_controls: bool = False) -> bool:
    for character in text:
        category = unicodedata.category(character)
        if category.startswith("C") and not (allow_line_controls and character in {"\n", "\t"}):
            return True
        if not allow_line_controls and category in {"Zl", "Zp"}:
            return True
    return False


def _plain_text(value: object, *, allow_line_controls: bool = False) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not _has_forbidden_control(value, allow_line_controls=allow_line_controls)
    )


def _public_name_text(value: object) -> bool:
    return _plain_text(value) and not any(character.isspace() for character in value)


def _frozen_path(value: Path | str, label: str) -> Path:
    if not isinstance(value, (str, os.PathLike)):
        raise TypeError(f"{label} must be a path or a string")
    try:
        text = os.fspath(value)
    except TypeError:
        raise TypeError(f"{label} must be a path or a string") from None
    if not isinstance(text, str):
        raise TypeError(f"{label} must be a text path")
    if not text:
        raise ValueError(f"{label} must not be empty")
    return Path(os.path.abspath(text))


def _frozen_aliases_path(value: Path | str) -> Path:
    if not isinstance(value, (str, os.PathLike)):
        raise TypeError("aliases_path must be a path or a string")
    try:
        text = os.fspath(value)
    except TypeError:
        raise TypeError("aliases_path must be a path or a string") from None
    if not isinstance(text, str):
        raise TypeError("aliases_path must be a text path")
    if not text:
        raise ValueError("aliases_path must not be empty")
    if catalog.has_surrogate(text) or "\0" in text:
        raise ValueError("aliases_path contains a forbidden character")
    if not Path(text).is_absolute():
        raise ValueError("aliases_path must be an absolute path")
    return Path(os.path.abspath(text))


def _path_selection(item: object) -> tuple[Path | None, str | None]:
    """Classify one lexicon selection, rejecting every relative file spelling."""
    if isinstance(item, os.PathLike):
        try:
            text = os.fspath(item)
        except TypeError:
            raise TypeError("a lexicon path must be a text path") from None
        if not isinstance(text, str):
            raise TypeError("a lexicon path must be a text path")
        path = Path(text)
        if not path.is_absolute() or not text.endswith(".json"):
            raise ValueError("a lexicon file must be an absolute .json path")
        return Path(os.path.abspath(text)), None
    if not isinstance(item, str):
        raise TypeError("a lexicon selection must be a language tag or a path")
    looks_like_path = "/" in item or "\\" in item or item.lower().endswith(".json") or bool(Path(item).drive)
    if looks_like_path:
        path = Path(item)
        if not path.is_absolute() or not item.endswith(".json"):
            raise ValueError("a lexicon file must be an absolute .json path")
        return Path(os.path.abspath(item)), None
    if not lexicon.is_language_tag(item):
        raise ValueError("a lexicon selection must be a valid language tag or an absolute .json path")
    return None, item


def _validate_lexicons(selections: Sequence[str | Path]) -> tuple[tuple[str | Path, ...], tuple[Path, ...]]:
    if isinstance(selections, (str, bytes)):
        raise ValueError("lexicons must be a sequence, not one string")
    if not isinstance(selections, Sequence):
        raise TypeError("lexicons must be a sequence")
    normalized: list[str | Path] = []
    files: list[Path] = []
    for item in selections:
        path, tag = _path_selection(item)
        if path is not None:
            normalized.append(path)
            files.append(path)
        else:
            assert tag is not None
            normalized.append(tag)
    return tuple(normalized), tuple(files)


def _validate_text_mapping(
    values: Mapping[str, str] | None, label: str, *, allow_line_controls: bool = False
) -> dict[str, str]:
    if values is None:
        return {}
    if not isinstance(values, Mapping):
        raise TypeError(f"{label} must be a mapping")
    result = {}
    for key, value in values.items():
        if key not in _CANONICAL_NAMES:
            raise ValueError(f"{label} has an unknown tool key")
        if not _plain_text(value, allow_line_controls=allow_line_controls):
            raise ValueError(f"{label} values must be nonempty text without forbidden control characters")
        result[key] = str(value)
    return result


def _replace_tool_names(text: str, names: Mapping[str, str]) -> str:
    return _TOOL_REFERENCE.sub(lambda match: names[match.group(0)], text)


def _schema_with_names(value: Any, names: Mapping[str, str]) -> Any:
    if isinstance(value, list):
        return [_schema_with_names(item, names) for item in value]
    if isinstance(value, dict):
        return {
            key: (
                _replace_tool_names(item, names)
                if key == "description" and isinstance(item, str)
                else _schema_with_names(item, names)
            )
            for key, item in value.items()
        }
    return value


def _stat_fields(path: Path) -> tuple[object, ...]:
    try:
        status = os.stat(path)
    except FileNotFoundError:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return ("missing",)
        except (OSError, ValueError):
            return ("error",)
        return ("dangling", info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
    except (OSError, ValueError):
        return ("error",)
    return (
        "ok",
        status.st_dev,
        status.st_ino,
        status.st_mtime_ns,
        status.st_size,
        status.st_mode,
        status.st_ctime_ns,
    )


def _candidate_fingerprint(on_disk: str, identifier: str, directory: str, kind: str) -> tuple[object, ...]:
    skill_md = os.path.join(directory, catalog.SKILL_MD)
    try:
        real_skill_dir = os.path.realpath(directory)
    except (OSError, ValueError):
        real_skill_dir = None
    target = None
    try:
        if kind == "link":
            target = os.path.realpath(skill_md)
            status = os.stat(skill_md)
        else:
            status = os.lstat(skill_md)
        fields: tuple[object, ...] = (
            status.st_dev,
            status.st_ino,
            status.st_mtime_ns,
            status.st_size,
            status.st_mode,
            status.st_ctime_ns,
        )
    except (OSError, ValueError):
        fields = (None,) * 6
    return (on_disk, identifier, real_skill_dir, kind, target, *fields)


def _tree_fingerprint(
    root: Path, lexicon_files: tuple[Path, ...], aliases_path: Path | None = None
) -> tuple[object, ...]:
    """Fingerprint discovery metadata without opening a SKILL.md for content."""
    root_text = os.fspath(root)
    catalog._check_root(root_text)
    candidates: list[tuple[object, ...]] = []
    unlisted: list[tuple[str, str]] = []
    outside: list[tuple[str, str]] = []

    def cannot_list(parts: tuple[str, ...]) -> None:
        if not parts:
            raise catalog.LibraryUnavailable(catalog.ROOT_UNREADABLE) from None
        relative = "/".join(parts)
        unlisted.append((relative, unicodedata.normalize("NFC", relative)))

    def visit(parts: tuple[str, ...], path: str, entries: list[os.DirEntry[str]]) -> list[os.DirEntry[str]]:
        entries = sorted(entries, key=lambda entry: entry.name)
        kind = catalog.listed_skill_md_kind(entries)
        if kind is not None:
            relative = "/".join(parts) if parts else "."
            identifier = unicodedata.normalize("NFC", relative)
            if catalog.in_grammar(identifier):
                candidates.append(_candidate_fingerprint(relative, identifier, path, kind))
            else:
                outside.append((relative, identifier))

        descend: list[os.DirEntry[str]] = []
        for entry in entries:
            decision = catalog._descent(entry)
            if decision == "descend":
                descend.append(entry)
            elif decision == "unlisted":
                relative = "/".join((*parts, entry.name))
                unlisted.append((relative, unicodedata.normalize("NFC", relative)))
        return descend

    catalog.walk(root_text, visit, cannot_list)
    external = []
    for path in lexicon_files:
        external.append((os.fspath(path), *_stat_fields(path)))
    if aliases_path is not None:
        external.append((os.fspath(aliases_path), *_stat_fields(aliases_path)))
    return (tuple(sorted(candidates)), tuple(sorted(unlisted)), tuple(sorted(outside)), tuple(external))


class SkillLibrary:
    """A thread-safe, read-only library facade for embedding hosts."""

    def __init__(
        self,
        root: Path | str,
        *,
        lexicons: Sequence[str | Path] = (),
        aliases: Mapping[str, Sequence[str]] | None = None,
        scopes: Sequence[str] | None = None,
        aliases_path: Path | str | None = None,
        expose_skill_root: bool = False,
        index_mode: Literal["memory", "state"] = "memory",
        immutable: bool = False,
        state_root: Path | str | None = None,
        max_resource_bytes: int = 4 * 1024 * 1024,
        tool_names: Mapping[str, str] | None = None,
        tool_descriptions: Mapping[str, str] | None = None,
        tool_titles: Mapping[str, str] | None = None,
        log_line: Callable[[str], None] | None = None,
    ) -> None:
        if index_mode not in ("memory", "state"):
            raise ValueError("index_mode must be 'memory' or 'state'")
        if type(immutable) is not bool:
            raise TypeError("immutable must be a bool")
        if immutable and index_mode != "memory":
            raise ValueError("immutable requires memory index mode")
        if index_mode == "memory" and state_root is not None:
            raise ValueError("state_root requires state index mode")
        if aliases is not None and aliases_path is not None:
            raise ValueError("aliases and aliases_path cannot both be given")
        if aliases is not None and index_mode != "memory":
            raise ValueError("aliases require memory index mode")
        if type(max_resource_bytes) is not int or max_resource_bytes < 1:
            raise ValueError("max_resource_bytes must be a positive integer")
        if type(expose_skill_root) is not bool:
            raise TypeError("expose_skill_root must be a bool")
        if log_line is not None and not callable(log_line):
            raise TypeError("log_line must be callable or None")

        self._root = _frozen_path(root, "root")
        self._state_root = None if state_root is None else _frozen_path(state_root, "state_root")
        self._index_mode = index_mode
        self._immutable = immutable
        self._expose_skill_root = expose_skill_root
        self._max_resource_bytes = max_resource_bytes
        self._lexicon_selections, self._lexicon_files = _validate_lexicons(lexicons)
        self._scopes = catalog.normalize_scopes(scopes)
        self._aliases = index.validate_aliases_mapping(aliases) if aliases is not None else {}
        self._aliases_path = None if aliases_path is None else _frozen_aliases_path(aliases_path)
        self._log_line = log_line if log_line is not None else lambda _line: None

        names_override = _validate_text_mapping(tool_names, "tool_names")
        descriptions_override = _validate_text_mapping(
            tool_descriptions, "tool_descriptions", allow_line_controls=True
        )
        titles_override = _validate_text_mapping(tool_titles, "tool_titles")
        self._names = {name: names_override.get(name, name) for name in _CANONICAL_NAMES}
        for name in self._names.values():
            if not _public_name_text(name):
                raise ValueError("tool names must be nonempty and free of spaces and control characters")
        if len(set(self._names.values())) != len(_CANONICAL_NAMES):
            raise ValueError("tool names must be pairwise distinct")
        self._descriptions = {
            name: descriptions_override.get(name, tools._DESCRIPTIONS[name]) for name in _CANONICAL_NAMES
        }
        self._description_overridden = frozenset(descriptions_override)
        self._titles = {name: titles_override.get(name, tools.TOOL_TITLES[name]) for name in _CANONICAL_NAMES}
        self._public_to_canonical = {self._names[name]: name for name in _CANONICAL_NAMES}
        self._tool_specs = self._make_tool_specs()

        self._lock = threading.RLock()
        self._reported_lock = threading.Lock()
        self._reported_unrepresentable: set[str] = set()
        self._cache: _MemoryCache | None = None
        self._listings_cache: dict[str, resources.Listing] = {}
        self._search_session: search.SearchSession | None = None

        if self._immutable:
            with self._lock:
                self._cache = self._build_memory_cache(None)

    def _make_tool_specs(self) -> tuple[ToolSpec, ...]:
        specs = []
        for canonical in _CANONICAL_NAMES:
            public = self._names[canonical]
            annotations = copy.deepcopy(tools.TOOL_ANNOTATIONS[canonical])
            annotations["title"] = self._titles[canonical]
            description = self._descriptions[canonical]
            if canonical not in self._description_overridden:
                description = _replace_tool_names(description, self._names)
            specs.append(
                ToolSpec(
                    canonical_name=canonical,
                    name=public,
                    title=self._titles[canonical],
                    description=description,
                    input_schema=_schema_with_names(copy.deepcopy(INPUT_SCHEMAS[canonical]), self._names),
                    annotations=annotations,
                )
            )
        return tuple(specs)

    def tool_specs(self) -> tuple[ToolSpec, ...]:
        """The advertised tools in canonical order, with defensive mutable copies."""
        return tuple(
            ToolSpec(
                canonical_name=spec.canonical_name,
                name=spec.name,
                title=spec.title,
                description=spec.description,
                input_schema=copy.deepcopy(spec.input_schema),
                annotations=copy.deepcopy(spec.annotations),
            )
            for spec in self._tool_specs
        )

    def _emit(self, line: str) -> None:
        try:
            self._log_line(_neutral_line(line))
        except Exception:
            pass  # A diagnostic never changes a tool answer.

    def _build_memory_cache(self, fingerprint: object) -> _MemoryCache:
        cache = _MemoryCache(fingerprint=fingerprint)
        try:
            cache.snapshot = catalog.scan(self._root, include_digests=True)
        except catalog.LibraryUnavailable as unavailable:
            cache.catalog_error = unavailable
        except Exception as error:
            cache.fatal_error = error

        try:
            cache.lexicons = lexicon.load_lexicons(None, self._lexicon_selections)
        except lexicon.LexiconLoadError as error:
            cache.lexicon_error = error
        except Exception as error:
            cache.fatal_error = error

        effective_aliases = self._aliases
        if self._aliases_path is not None:
            try:
                effective_aliases, _digest = index.read_aliases(self._aliases_path, required=True)
            except index.AliasesInvalid as error:
                cache.aliases_error = error
            except Exception as error:
                cache.fatal_error = error

        if cache.snapshot is not None and cache.lexicons is not None and cache.aliases_error is None:
            try:
                cache.records = index.build_memory_records(
                    catalog.filter_snapshot(cache.snapshot, self._scopes), effective_aliases, cache.lexicons
                )
            except Exception as error:
                cache.fatal_error = error
        return cache

    def _memory_cache(self) -> _MemoryCache:
        if self._immutable:
            if self._cache is None:
                self._cache = self._build_memory_cache(None)
            return self._cache

        try:
            fingerprint = _tree_fingerprint(self._root, self._lexicon_files, self._aliases_path)
        except catalog.LibraryUnavailable:
            self._cache = None
            return self._build_memory_cache(None)
        if self._cache is not None and self._cache.fingerprint == fingerprint:
            return self._cache
        cache = self._build_memory_cache(fingerprint)
        self._cache = cache if cache.catalog_error is None and cache.fatal_error is None else None
        return cache

    def _state_session(self) -> search.SearchSession:
        if self._search_session is None:
            self._search_session = search.SearchSession(
                self._lexicon_selections,
                state_root=self._state_root,
                neutral_diagnostics=True,
                scopes=self._scopes,
                aliases_path=self._aliases_path,
            )
        return self._search_session

    def refresh(self) -> None:
        """Drop memory caches; immutable mode rebuilds the catalog/index snapshot now, resource listings rewarm on first read_skill, live mode rebuilds on next use, state mode is a no-op."""
        if self._index_mode == "state":
            return
        with self._lock:
            self._cache = None
            self._listings_cache.clear()
            with self._reported_lock:
                self._reported_unrepresentable.clear()
            if self._immutable:
                self._cache = self._build_memory_cache(None)

    def _cached_memory_parts(self) -> tuple[_MemoryCache, catalog.Snapshot]:
        cache = self._memory_cache()
        if cache.snapshot is not None:
            return cache, cache.snapshot
        if cache.catalog_error is not None:
            raise cache.catalog_error
        assert cache.fatal_error is not None
        raise cache.fatal_error

    def _search_memory(self, arguments: dict) -> tuple[catalog.Snapshot, list[catalog.Skill]]:
        try:
            cache, snapshot = self._cached_memory_parts()
        except catalog.LibraryUnavailable as unavailable:
            tools._fail("search_skills", "library_unavailable", f"The library cannot be used: {unavailable.reason}")
        if cache.lexicon_error is not None:
            if isinstance(cache.lexicon_error, lexicon.BuiltinLexiconError):
                raise cache.lexicon_error
            tools._fail("search_skills", "library_unavailable", "An active language pack cannot be used")
        if cache.aliases_error is not None:
            tools._fail("search_skills", "library_unavailable", "The aliases file cannot be used")
        if cache.fatal_error is not None:
            raise cache.fatal_error
        assert cache.lexicons is not None and cache.records is not None
        limit = int(arguments.get("limit", tools.DEFAULT_SEARCH_LIMIT))
        scoped_snapshot = catalog.filter_snapshot(snapshot, self._scopes)
        found = search.search(
            scoped_snapshot,
            arguments["query"],
            limit,
            lexicons=cache.lexicons,
            fresh_records=cache.records,
        )
        return scoped_snapshot, found

    def _search_state(self, arguments: dict) -> tuple[catalog.Snapshot, list[catalog.Skill]]:
        snapshot = tools._scan("search_skills", self._root)
        limit = int(arguments.get("limit", tools.DEFAULT_SEARCH_LIMIT))
        try:
            found = self._state_session().find(
                self._root, snapshot, arguments["query"], limit, self._emit, require_valid_aliases=True
            )
        except StateError as refusal:
            tools._fail("search_skills", "library_unavailable", refusal.message)
        except lexicon.BuiltinLexiconError:
            raise
        except lexicon.LexiconLoadError:
            tools._fail("search_skills", "library_unavailable", "An active language pack cannot be used")
        except index.AliasesInvalid:
            tools._fail("search_skills", "library_unavailable", "The aliases file cannot be used")
        except index.IndexUnavailable as refusal:
            tools._fail("search_skills", "library_unavailable", f"The index cannot be used ({refusal.reason})")
        return catalog.filter_snapshot(snapshot, self._scopes), found

    def _search_payload(self, arguments: dict) -> dict:
        tool = "search_skills"
        raw_limit = arguments.get("limit", tools.DEFAULT_SEARCH_LIMIT)
        if not tools.SEARCH_LIMIT_MIN <= raw_limit <= tools.SEARCH_LIMIT_MAX:
            tools._fail(
                tool,
                "limit_out_of_range",
                f"limit must be a whole number from {tools.SEARCH_LIMIT_MIN} to {tools.SEARCH_LIMIT_MAX}",
            )
        if self._index_mode == "memory":
            snapshot, found = self._search_memory(arguments)
        else:
            snapshot, found = self._search_state(arguments)
        return {
            "skills": [
                {
                    "id": skill.id,
                    "name": skill.text.name,
                    "description": skill.text.description,
                    "skill_bytes": skill.text.skill_bytes,
                }
                for skill in found
            ],
            "unavailable_skill_ids": sorted(snapshot.unavailable),
        }

    def _listing_for(self, skill: catalog.Skill, *, cache_listing: bool) -> resources.Listing:
        if cache_listing and skill.id in self._listings_cache:
            return self._listings_cache[skill.id]
        listing = resources.list_resources(
            skill,
            self._emit,
            reported=self._reported_unrepresentable,
            reported_lock=self._reported_lock,
        )
        if cache_listing:
            self._listings_cache[skill.id] = listing
        return listing

    def _read_skill_parts(self, skill_id: str) -> tuple[catalog.Skill, Any, bool]:
        use_cache = self._index_mode == "memory" and self._immutable
        if use_cache:
            try:
                _, snapshot = self._cached_memory_parts()
            except catalog.LibraryUnavailable as unavailable:
                tools._fail("read_skill", "library_unavailable", f"The library cannot be used: {unavailable.reason}")
            if self._scopes is not None and not catalog.in_scopes(skill_id, self._scopes):
                tools._fail("read_skill", "unknown_skill", tools.UNKNOWN_SKILL_MESSAGE)
            skill = tools._find_skill("read_skill", snapshot, skill_id)
            return skill, skill.text, True
        snapshot = tools._scan("read_skill", self._root, target_skill_id=skill_id)
        if self._scopes is not None and not catalog.in_scopes(skill_id, self._scopes):
            tools._fail("read_skill", "unknown_skill", tools.UNKNOWN_SKILL_MESSAGE)
        skill = tools._find_skill("read_skill", snapshot, skill_id)
        return skill, tools._reread("read_skill", self._root, skill), False

    def _read_skill_payload(self, arguments: dict) -> dict:
        tool = "read_skill"
        tools._no_outline_with_section(tool, arguments)
        skill, text, use_cache = self._read_skill_parts(arguments["skill_id"])
        try:
            listing = self._listing_for(skill, cache_listing=use_cache)
        except resources.ResourceError as refusal:
            tools._fail(tool, refusal.code, refusal.message)
        mode = arguments.get("mode", "auto")
        section = arguments.get("section")
        if section is not None:
            content = tools._section(tool, text.body, section)
        elif mode == "outline":
            content = markdown.outline(text.body)
        elif mode == "full":
            content = text.body
        else:
            content = markdown.auto(text.body)
        result: dict[str, Any] = {
            "id": skill.id,
            "content": content,
            "skill_bytes": text.skill_bytes,
            "unavailable_paths": list(listing.unavailable_paths),
        }
        if section is None:
            result["resources"] = [{"relative_path": path, "size_bytes": size} for path, size in listing.resources]
            result["hidden_test_files"] = listing.hidden_test_files
        if self._expose_skill_root:
            result["skill_root"] = os.path.abspath(os.fspath(skill.directory))
        return result

    def _read_resource_parts(self, skill_id: str) -> tuple[catalog.Skill, bool]:
        use_cache = self._index_mode == "memory" and self._immutable
        if use_cache:
            try:
                _, snapshot = self._cached_memory_parts()
            except catalog.LibraryUnavailable as unavailable:
                tools._fail(
                    "read_skill_resource", "library_unavailable", f"The library cannot be used: {unavailable.reason}"
                )
            if self._scopes is not None and not catalog.in_scopes(skill_id, self._scopes):
                tools._fail("read_skill_resource", "unknown_skill", tools.UNKNOWN_SKILL_MESSAGE)
            return tools._find_skill("read_skill_resource", snapshot, skill_id), True
        snapshot = tools._scan("read_skill_resource", self._root, target_skill_id=skill_id)
        if self._scopes is not None and not catalog.in_scopes(skill_id, self._scopes):
            tools._fail("read_skill_resource", "unknown_skill", tools.UNKNOWN_SKILL_MESSAGE)
        skill = tools._find_skill("read_skill_resource", snapshot, skill_id)
        tools._reread("read_skill_resource", self._root, skill)
        return skill, False

    def _read_resource_payload(self, arguments: dict) -> dict:
        tool = "read_skill_resource"
        tools._no_outline_with_section(tool, arguments)
        skill, _use_cache = self._read_resource_parts(arguments["skill_id"])
        relative_path = arguments["relative_path"]
        try:
            text = resources.read_resource(skill, relative_path, max_bytes=self._max_resource_bytes)
        except resources.ResourceError as refusal:
            tools._fail(tool, refusal.code, refusal.message)
        mode = arguments.get("mode", "full")
        section = arguments.get("section")
        if mode == "full" and section is None:
            return {"content": text}
        try:
            file_name = resources.resolve_inside(skill, relative_path).name
        except resources.ResourceError as refusal:
            tools._fail(tool, refusal.code, refusal.message)
        if not markdown.is_markdown(file_name):
            tools._fail(tool, "resource_not_markdown", "An outline or a section can be read only from a Markdown file")
        if section is not None:
            return {"content": tools._section(tool, text, section)}
        return {"content": markdown.outline(text)}

    def call_tool(self, name: str, arguments: object) -> ToolCallResult:
        """Call one advertised tool by its public name."""
        canonical = self._public_to_canonical.get(name) if isinstance(name, str) else None
        if canonical is None:
            raise EmbedInvalidParams(tools.UNKNOWN_TOOL_MESSAGE)
        try:
            validated = tools._validated(canonical, arguments)
        except tools.InvalidParams:
            raise EmbedInvalidParams(tools.INVALID_PARAMS_MESSAGE) from None

        with self._lock:
            try:
                try:
                    if canonical == "search_skills":
                        payload = self._search_payload(validated)
                    elif canonical == "read_skill":
                        payload = self._read_skill_payload(validated)
                    else:
                        payload = self._read_resource_payload(validated)
                    is_error = False
                except tools._ToolError as refusal:
                    is_error = True
                    payload = {"code": refusal.code, "message": refusal.message}
                return ToolCallResult(is_error=is_error, payload=payload, text=_json_text(payload))
            except Exception as error:
                self._emit(f"the {name} call failed with an unexpected {tools.exception_name(error)}")
                payload = {"code": "internal_error", "message": tools.unexpected_failure_message(name, error)}
                return ToolCallResult(is_error=True, payload=payload, text=_json_text(payload))

    def startup_diagnostics(self) -> tuple[str, ...]:
        """Host-neutral start-up findings, without touching standard error."""
        with self._lock:
            lines: list[str] = []
            if self._index_mode == "memory":
                cache = self._memory_cache()
                if cache.fatal_error is not None:
                    raise cache.fatal_error
                if cache.catalog_error is not None:
                    lines.append(cache.catalog_error.diagnostic)
                elif cache.snapshot is not None:
                    lines.extend(cache.snapshot.diagnostics)
                if cache.lexicon_error is not None:
                    lines.extend(cache.lexicon_error.diagnostics)
                if cache.aliases_error is not None:
                    lines.append(_neutral_line(f"aliases-invalid: aliases.json: {cache.aliases_error.reason}"))
            else:
                try:
                    lines.extend(catalog.scan(self._root).diagnostics)
                except catalog.LibraryUnavailable as unavailable:
                    lines.append(unavailable.diagnostic)
                lines.extend(self._state_session().startup_diagnostics(self._root))
            return tuple(_neutral_line(line) for line in lines)
