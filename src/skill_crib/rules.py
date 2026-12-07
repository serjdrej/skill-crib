"""The rules no JSON Schema can carry, enforced in code.

Standard library only: Stage 3 reuses this module at run time, where
``jsonschema`` is not available.  Every function assumes its input is already
valid against its schema and checks only what the schema cannot: comparisons
between parts of one document, and Unicode data a regular expression cannot
hold.

Every rule is one function that raises ``ValueError`` whose message begins with
a stable rule identifier followed by ``": "``.  Messages carry paths as they
appear in the document, never an absolute path.  ``violations(kind, document)``
runs every rule for a schema kind and returns the identifiers of all the rules
broken.

Rule 11 (every ``synonyms`` key of a language pack contains a character of the
pack's ``script``) needs the Unicode Script property, which ``unicodedata``
lacks.  It is read from ``unicode_scripts.py`` beside this file, generated from
the Unicode 15.1.0 data by ``tools/generate_unicode_scripts.py``; that is the
one local module this file loads (by path, not ``import``).
"""

from __future__ import annotations

import bisect
import hashlib
import importlib.util
import json
import re
import sys
import unicodedata
from collections import Counter
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any, Callable, Iterable

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _fail(rule: str, detail: str) -> ValueError:
    return ValueError(f"{rule}: {detail}")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _canonical_json_sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def collision_key(path: str) -> str:
    """The one collision key, used by the destination rule and the identifier rule.

    Two paths collide when their keys are equal: NFC of the case-folded NFC
    form.  It is deliberately stricter than any one file system (it merges
    "ss" with U+00DF, which NTFS does not): a refusal there is a policy error,
    never data loss.
    """
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


# ---------------------------------------------------------------------------
# Rule 1: lock ownership records
# ---------------------------------------------------------------------------

LOCK_DESTINATIONS_OVERLAP = "lock.destinations-overlap"
LOCK_SOURCE_ID_DUPLICATE = "lock.source-id-duplicate"
LOCK_OWNED_PATH_DUPLICATE = "lock.owned-path-duplicate"
LOCK_NOT_TEXT = "lock.not-text"
MAX_REVIEW_ENTRIES = 20_000


def check_destinations_disjoint(lock: dict[str, Any]) -> None:
    """No destination equals, contains, or lies inside another (by path
    component, under the collision key)."""
    seen: list[tuple[list[str], str, str]] = []
    for source in lock["sources"]:
        destination = source["destination"]
        parts = [collision_key(part) for part in destination.split("/")]
        for other_parts, other_destination, other_id in seen:
            shorter = min(len(parts), len(other_parts))
            if parts[:shorter] == other_parts[:shorter]:
                raise _fail(
                    LOCK_DESTINATIONS_OVERLAP,
                    f"overlapping destination: {destination!r} (source {source['id']!r}) "
                    f"and {other_destination!r} (source {other_id!r})",
                )
        seen.append((parts, destination, source["id"]))


def check_lock_source_ids_unique(lock: dict[str, Any]) -> None:
    sources = lock["sources"]
    if len({source["id"] for source in sources}) != len(sources):
        raise _fail(LOCK_SOURCE_ID_DUPLICATE, "a source id occurs more than once")


def check_owned_paths_unique(lock: dict[str, Any]) -> None:
    for source in lock["sources"]:
        keys = {
            tuple(map(collision_key, item["path"].split("/")))
            for item in source["owned_paths"]
        }
        if len(keys) != len(source["owned_paths"]):
            raise _fail(LOCK_OWNED_PATH_DUPLICATE, "owned paths collide within a source")


def check_lock_text(lock: dict[str, Any]) -> None:
    # All member names are fixed by the schema. Visit the string values,
    # including those in reports and owned paths, before hashing any entry.
    pending = list(lock["sources"])
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and _contains_surrogate(value):
            raise _fail(LOCK_NOT_TEXT, "a string field contains a lone surrogate")


# ---------------------------------------------------------------------------
# Rule 2: the source-path policy
# ---------------------------------------------------------------------------

SOURCE_PATH_POLICY = "source-path.policy"
SOURCES_DECLARATION_TEXT = "sources.declaration-not-text"

# The hard-blocked source roots.  The schema (sources.schema.json,
# source_path_policy) holds the same names inside a regular expression that
# code cannot read at run time, so they are written once here; a test proves
# that this code and the schema decide identically.
_BLOCKED_SOURCE_COMPONENTS = frozenset({".git", ".mcp", "agents", "commands", "external_plugins", "hooks"})


def check_source_path(path: str, *, dotted_source_path: bool) -> None:
    """A component that is a hard-blocked name is never a source root; a dotted
    component (starts with '.', at least one more character) needs the opt-in.
    Any component counts, not only the first.

    The path is assumed well-formed (valid against the repository-relative
    path grammar, so no '..' or backslash component): a value is judged against
    policy only once it is well-formed, and a malformed one is exit 1 before
    this function is reached.

    A violation is a policy refusal, exit 2, not invalid input, exit 1: the
    exit code follows the rule broken, not the mechanism that found it, so the
    schema's detection of the same rule gives 2 as well (docs/contracts.md,
    "Exit codes")."""
    components = path.split("/")
    for component in components:
        if component in _BLOCKED_SOURCE_COMPONENTS:
            raise _fail(SOURCE_PATH_POLICY, f"{component!r} in {path!r} is never a source root")
    if not dotted_source_path:
        for component in components:
            if len(component) > 1 and component.startswith("."):
                raise _fail(
                    SOURCE_PATH_POLICY,
                    f"{component!r} in {path!r} is a dotted component and requires dotted_source_path to be true",
                )


def check_sources_source_paths(sources_document: dict[str, Any]) -> None:
    for source in sources_document["sources"]:
        if "source_path" in source:
            check_source_path(source["source_path"], dotted_source_path=source.get("dotted_source_path", False))


def check_sources_declaration_text(sources_document: dict[str, Any]) -> None:
    for index, source in enumerate(sources_document["sources"]):
        for field in ("id", "url", "ref", "source_path", "destination"):
            if _contains_surrogate(source.get(field, "")):
                raise _fail(SOURCES_DECLARATION_TEXT, f"sources[{index}].{field} contains a lone surrogate")
        for item, pattern in enumerate(source.get("exclude", ())):
            if _contains_surrogate(pattern):
                raise _fail(SOURCES_DECLARATION_TEXT, f"sources[{index}].exclude[{item}] contains a lone surrogate")


def check_declaration_source_path(manifest: dict[str, Any]) -> None:
    declaration = manifest["declaration"]
    check_source_path(declaration["source_path"], dotted_source_path=declaration["dotted_source_path"])


# ---------------------------------------------------------------------------
# Rules 3 to 8: the review manifest
# ---------------------------------------------------------------------------

MANIFEST_ID = "review-manifest.manifest-id"
ENTRIES_ORDER = "review-manifest.entries-order"
SELECTION_ORDER = "review-manifest.selection-order"
SELECTION_PARTITION = "review-manifest.selection-partition"
IMPORTED_NOT_REGULAR = "review-manifest.imported-not-regular"
EXCLUDE_ORDER = "review-manifest.exclude-order"

# The seven keys the manifest_id hashes, as the manifest_id description names them.
_MANIFEST_SCOPE_KEYS = (
    "source",
    "revision",
    "entries",
    "selection",
    "copy_policy_revision",
    "destination",
    "declaration",
)


def manifest_id(manifest: dict[str, Any]) -> str:
    """SHA-256, lowercase hex, of the canonical JSON of the seven scope keys."""
    scope = {key: manifest[key] for key in _MANIFEST_SCOPE_KEYS}
    try:
        return _canonical_json_sha256(scope)
    except UnicodeEncodeError as error:  # a lone surrogate cannot be written as UTF-8
        raise _fail(MANIFEST_ID, f"the scope cannot be encoded as UTF-8: {error.reason}") from error


def check_manifest_id(manifest: dict[str, Any]) -> None:
    computed = manifest_id(manifest)
    if manifest["manifest_id"] != computed:
        raise _fail(MANIFEST_ID, f"manifest_id {manifest['manifest_id']!r} is not the hash of its scope, {computed!r}")


def _first_not_increasing(values: list[str], *, strict: bool) -> tuple[str, str] | None:
    for before, after in zip(values, values[1:]):
        if (before >= after) if strict else (before > after):
            return before, after
    return None


def check_entries_order(manifest: dict[str, Any]) -> None:
    paths = [entry["path"] for entry in manifest["entries"]]
    bad = _first_not_increasing(paths, strict=True)
    if bad:
        raise _fail(ENTRIES_ORDER, f"entries not strictly increasing by path: {bad[0]!r} then {bad[1]!r}")


def check_selection_order(manifest: dict[str, Any]) -> None:
    selection = manifest["selection"]
    for name, paths in (
        ("imported", list(selection["imported"])),
        ("omitted", [item["path"] for item in selection["omitted"]]),
    ):
        bad = _first_not_increasing(paths, strict=True)
        if bad:
            raise _fail(SELECTION_ORDER, f"selection.{name} not strictly increasing by path: {bad[0]!r} then {bad[1]!r}")


def check_selection_partition(manifest: dict[str, Any]) -> None:
    entry_paths = {entry["path"] for entry in manifest["entries"]}
    selection = manifest["selection"]
    named = Counter(list(selection["imported"]) + [item["path"] for item in selection["omitted"]])
    for path in sorted(named):
        if path not in entry_paths:
            raise _fail(SELECTION_PARTITION, f"selection names {path!r}, which is not an entry")
    for path in sorted(entry_paths):
        if named[path] != 1:
            raise _fail(SELECTION_PARTITION, f"entry {path!r} appears {named[path]} times in the selection, not once")


_REGULAR_FILE_MODES = frozenset({"100644", "100755"})


def check_imported_regular(manifest: dict[str, Any]) -> None:
    modes = {entry["path"]: entry["mode"] for entry in manifest["entries"]}
    for path in manifest["selection"]["imported"]:
        if path in modes and modes[path] not in _REGULAR_FILE_MODES:
            raise _fail(IMPORTED_NOT_REGULAR, f"imported {path!r} has mode {modes[path]}, not 100644 or 100755")


def check_exclude_sorted(manifest: dict[str, Any]) -> None:
    bad = _first_not_increasing(list(manifest["declaration"]["exclude"]), strict=False)
    if bad:
        raise _fail(EXCLUDE_ORDER, f"declaration.exclude not sorted by code point: {bad[0]!r} then {bad[1]!r}")


# ---------------------------------------------------------------------------
# Rules 9 and 10: the export archive
# ---------------------------------------------------------------------------

EXPORT_LIBRARY_KEY = "export.library-key-duplicate"
EXPORT_LEXICON_LANGUAGE = "export.lexicon-language-duplicate"


def check_library_keys_unique(export: dict[str, Any]) -> None:
    seen: set[str] = set()
    for library in export["libraries"]:
        key = library["key"]
        if key in seen:
            raise _fail(EXPORT_LIBRARY_KEY, f"library key {key!r} appears more than once")
        seen.add(key)


def check_lexicon_languages_unique(export: dict[str, Any]) -> None:
    _check_lexicon_languages_unique(export["lexicons"], EXPORT_LEXICON_LANGUAGE)


def _check_lexicon_languages_unique(lexicons: Iterable[dict[str, Any]], rule: str) -> None:
    """Languages are compared case-insensitively with str.lower().

    The case mapping is exact here, not an approximation: the schema's tag
    grammar admits only the ASCII characters A-Z, a-z, 0-9 and '-', and on
    ASCII lower(), casefold() and the Unicode simple case fold all agree (no
    locale or special-casing rule applies, which is where 'I' and 'ss' go
    wrong for non-ASCII text).  BCP 47 (RFC 5646 section 2.1.1) makes tags
    case-insensitive and recommends lower case for comparison.
    """
    seen: dict[str, str] = {}
    for lexicon in lexicons:
        language = lexicon["language"]
        folded = language.lower()
        if folded in seen:
            raise _fail(
                rule,
                f"lexicon language {language!r} repeats {seen[folded]!r} (tags compare case-insensitively)",
            )
        seen[folded] = language


# ---------------------------------------------------------------------------
# Rule 11: a synonyms key contains a character of the pack's script
# ---------------------------------------------------------------------------

LANGUAGE_PACK_SCRIPT_UNKNOWN = "language-pack.script-unknown"
LANGUAGE_PACK_SYNONYMS_SCRIPT = "language-pack.synonyms-key-script"


def _load_unicode_scripts() -> Any:
    """Load the generated table that sits beside this file.  contracts/ is not a
    package and this file is itself loaded by path, so the sibling is loaded by
    a path relative to __file__."""
    path = Path(__file__).resolve().with_name("unicode_scripts.py")
    spec = importlib.util.spec_from_file_location("skill_crib_unicode_scripts", path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


_UNICODE_SCRIPTS = _load_unicode_scripts()
_SCRIPT_SPANS = sorted((first, last, code) for code, spans in _UNICODE_SCRIPTS.SCRIPT_RANGES.items() for first, last in spans)
_SCRIPT_STARTS = [span[0] for span in _SCRIPT_SPANS]

# Common, Inherited and Unknown belong to no language: no character of them
# counts for any pack, and none of them is a pack's script.
_SCRIPTLESS = frozenset({"Zyyy", "Zinh", "Zzzz"})

# Named exception to "a code is its own set": ISO 15924 composite codes, expanded
# by ISO's own definitions (ISO 15924 code list).  Unicode lists Hrkt but
# assigns it no character; the others are not Unicode Script values at all.
_ISO_15924_COMPOSITES = {
    "Jpan": frozenset({"Hani", "Hira", "Kana"}),
    "Kore": frozenset({"Hang", "Hani"}),
    "Hans": frozenset({"Hani"}),
    "Hant": frozenset({"Hani"}),
    "Hanb": frozenset({"Hani", "Bopo"}),
    "Hrkt": frozenset({"Hira", "Kana"}),
    "Jamo": frozenset({"Hang"}),
}


def script_of(character: str) -> str:
    """The Unicode 15.1.0 Script property (not Script_Extensions) of a character,
    as its four-letter code; Zzzz (Unknown) when it has no assigned script."""
    code_point = ord(character)
    index = bisect.bisect_right(_SCRIPT_STARTS, code_point) - 1
    if index >= 0:
        first, last, code = _SCRIPT_SPANS[index]
        if first <= code_point <= last:
            return code
    return "Zzzz"


def pack_scripts(script: str) -> frozenset[str] | None:
    """The set of Script values a pack's ``script`` code stands for, or None when
    it stands for none (unknown to Unicode 15.1.0, Common, Inherited, Unknown, or
    any other special code)."""
    if script in _ISO_15924_COMPOSITES:
        return _ISO_15924_COMPOSITES[script]
    if script in _UNICODE_SCRIPTS.SCRIPT_CODES and script not in _SCRIPTLESS:
        return frozenset({script})
    return None


def check_script_known(pack: dict[str, Any]) -> None:
    if pack_scripts(pack["script"]) is None:
        raise _fail(LANGUAGE_PACK_SCRIPT_UNKNOWN, f"script {pack['script']!r} names no script of Unicode 15.1.0")


def check_synonyms_script(pack: dict[str, Any]) -> None:
    scripts = pack_scripts(pack["script"])
    if scripts is None:
        return  # reported once, by script-unknown; this rule has nothing to compare
    for key in pack["synonyms"]:
        if not any(script_of(character) in scripts for character in key):
            raise _fail(LANGUAGE_PACK_SYNONYMS_SCRIPT, f"synonyms key {key!r} has no character of script {pack['script']!r}")


# ---------------------------------------------------------------------------
# Rule 12: the MCP exchange
# ---------------------------------------------------------------------------

# Controller ruling: the schema says "Stage 1 tests that" about these two
# checks.  rules.py is the code Stage 1 will call, so the two functions below
# are the implementation of that test, not a second definition of the rule.
MCP_RESULT_ID = "mcp-tools.result-id-differs-from-request"
MCP_SEARCH_LIMIT = "mcp-tools.search-result-over-limit"

# The default of search_skills_arguments.limit in mcp-tools.schema.json; a test
# proves the two agree.
_SEARCH_DEFAULT_LIMIT = 10


def check_result_id_matches_request(exchange: dict[str, Any]) -> None:
    """Every result that carries an id (read_skill's) equals the skill_id asked for."""
    result = exchange.get("result")
    if isinstance(result, dict) and "id" in result:
        requested = exchange["arguments"].get("skill_id")
        if result["id"] != requested:
            raise _fail(MCP_RESULT_ID, f"result id {result['id']!r} differs from the requested {requested!r}")


def check_search_result_within_limit(exchange: dict[str, Any]) -> None:
    result = exchange.get("result")
    if exchange["tool"] == "search_skills" and isinstance(result, dict):
        limit = exchange["arguments"].get("limit", _SEARCH_DEFAULT_LIMIT)
        if len(result["skills"]) > limit:
            raise _fail(MCP_SEARCH_LIMIT, f"{len(result['skills'])} skills returned for a limit of {limit}")


# ---------------------------------------------------------------------------
# Rule 13: skill identifiers
# ---------------------------------------------------------------------------

LIBRARY_SKILL_ID_NFC = "library.skill-id-not-nfc"
LIBRARY_SKILL_ID_COLLISION = "library.skill-id-collision"


def check_skill_identifier_nfc(identifier: str) -> None:
    if not unicodedata.is_normalized("NFC", identifier):
        raise _fail(LIBRARY_SKILL_ID_NFC, f"skill identifier {identifier!r} is not NFC-normalised")


def check_skill_identifier_collisions(relative_paths: Iterable[str]) -> None:
    """No two skill directories (paths relative to the library root, as the
    Stage 1 catalog supplies them) may share a collision key.  The error names
    both paths."""
    seen: dict[str, str] = {}
    for path in relative_paths:
        key = collision_key(path)
        if key in seen:
            raise _fail(LIBRARY_SKILL_ID_COLLISION, f"skill directories {seen[key]!r} and {path!r} collide under the collision key")
        seen[key] = path


def _mcp_skill_ids(exchange: dict[str, Any]) -> list[str]:
    """Every skill id in the exchange's RESULT: result.id, result.skills[].id and
    result.unavailable_skill_ids.  Never arguments: the schema says the skill_id
    grammar "applies to results only; a skill_id in arguments is any nonempty
    string", so a request for a non-NFC id is a well-formed request answered by
    unknown_skill."""
    ids: list[str] = []
    result = exchange.get("result")
    if isinstance(result, dict):
        if isinstance(result.get("id"), str):
            ids.append(result["id"])
        for skill in result.get("skills", []):
            ids.append(skill["id"])
        ids.extend(result.get("unavailable_skill_ids", []))
    return ids


def check_mcp_skill_ids_nfc(exchange: dict[str, Any]) -> None:
    for identifier in _mcp_skill_ids(exchange):
        check_skill_identifier_nfc(identifier)


# ---------------------------------------------------------------------------
# Stage 2: search files and the local library registry
# ---------------------------------------------------------------------------

INDEX_LEXICON_LANGUAGE = "index.lexicon-language-duplicate"
SEARCH_SKILL_ID = "library.skill-id-not-canonical"
ALIAS_PHRASE_NOT_TEXT = "aliases.phrase-not-text"
EVAL_QUERY_NOT_TEXT = "eval-queries.query-not-text"
CONFIG_CANONICAL_IDENTITY = "config.canonical-identity"
CONFIG_LIBRARY_KEY = "config.library-key-mismatch"


def check_index_lexicon_languages_unique(index: dict[str, Any]) -> None:
    _check_lexicon_languages_unique(index["lexicons"], INDEX_LEXICON_LANGUAGE)


def _contains_surrogate(value: str) -> bool:
    return any(0xD800 <= ord(character) <= 0xDFFF for character in value)


def _is_nfc_text(value: str) -> bool:
    return unicodedata.is_normalized("NFC", value) and not _contains_surrogate(value)


def _check_search_skill_ids(identifiers: Iterable[str]) -> None:
    for identifier in identifiers:
        if not _is_nfc_text(identifier):
            raise _fail(SEARCH_SKILL_ID, "a skill identifier must be NFC text")


def check_index_skill_ids(index: dict[str, Any]) -> None:
    _check_search_skill_ids(index["skills"])


def check_alias_skill_ids(aliases: dict[str, Any]) -> None:
    _check_search_skill_ids(aliases["aliases"])


def check_alias_phrases_text(aliases: dict[str, Any]) -> None:
    for phrases in aliases["aliases"].values():
        if any(_contains_surrogate(phrase) for phrase in phrases):
            raise _fail(ALIAS_PHRASE_NOT_TEXT, "an alias phrase contains a lone surrogate")


def check_eval_skill_ids(queries: dict[str, Any]) -> None:
    _check_search_skill_ids(
        identifier for case in queries["queries"] for identifier in case["expected_skill_ids"]
    )


def check_eval_queries_text(queries: dict[str, Any]) -> None:
    for case in queries["queries"]:
        if _contains_surrogate(case["query"]):
            raise _fail(EVAL_QUERY_NOT_TEXT, "an evaluation query contains a lone surrogate")


def check_config_canonical_identities(config: dict[str, Any]) -> None:
    for record in config["libraries"].values():
        identity = record["canonical_identity"]
        if not _is_nfc_text(identity):
            raise _fail(CONFIG_CANONICAL_IDENTITY, "a canonical library identity must be NFC text")
        if re.match(r"^(?:[A-Za-z]:/|//)", identity) and (
            "\\" in identity or identity != collision_key(identity)
        ):
            raise _fail(
                CONFIG_CANONICAL_IDENTITY,
                "a Windows library identity must be casefolded and use forward slashes",
            )


def library_key_from_identity(identity: str) -> str:
    """Project a canonical identity into a key without consulting the host or disk."""
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    basename = identity.rstrip("/").rsplit("/", 1)[-1]
    slug = re.sub(r"[^a-z0-9]+", "-", basename.lower()).strip("-")
    slug = slug[:47].rstrip("-")
    return f"{slug or 'lib'}-{digest}"


def check_config_library_keys(config: dict[str, Any]) -> None:
    for key, record in config["libraries"].items():
        identity = record["canonical_identity"]
        # The identity rule reports inputs outside the key projection's domain.
        if not _is_nfc_text(identity):
            continue
        if key != library_key_from_identity(identity):
            raise _fail(CONFIG_LIBRARY_KEY, "a registered library key does not match its identity")


# ---------------------------------------------------------------------------
# Stage 3: the per-source intent journal
# ---------------------------------------------------------------------------

JOURNAL_PLANNED_PATHS = "intent-journal.planned-path-duplicate"
JOURNAL_FILE_DIRECTORY = "intent-journal.file-directory-conflict"
JOURNAL_CREATED_DIRECTORIES = "intent-journal.created-directories"
JOURNAL_BEFORE_IMAGES = "intent-journal.before-images"
JOURNAL_DESTINATIONS = "intent-journal.destinations-overlap"
JOURNAL_PATH_TEXT = "intent-journal.path-not-text"
JOURNAL_OPERATION = "intent-journal.operation-fields"
JOURNAL_LOCK_DIGESTS = "intent-journal.lock-digests"
JOURNAL_RECOVERY = "intent-journal.recovery-phase"
JOURNAL_RECOVERY_PATHS = "intent-journal.recovery-paths"

_JOURNAL_ACTIONS = {
    "build": frozenset({"create", "replace", "delete"}),
    "relocate": frozenset({"move"}),
    "remove": frozenset({"delete"}),
}


def check_journal_planned_paths(journal: dict[str, Any]) -> None:
    seen: set[str] = set()
    for write in journal["planned_writes"]:
        path = write["path"]
        key = collision_key(path)
        if key in seen:
            raise _fail(JOURNAL_PLANNED_PATHS, f"planned path {path!r} collides with another planned path")
        seen.add(key)


def check_journal_file_directory_conflicts(journal: dict[str, Any]) -> None:
    for state in ("expected_before", "expected_after"):
        # Including the separator places the first descendant immediately after its parent.
        files = {
            collision_key(write["path"]) + "/": write["path"]
            for write in journal["planned_writes"]
            if write[state] is not None
        }
        for parent, child in pairwise(sorted(files)):
            if child.startswith(parent):
                raise _fail(
                    JOURNAL_FILE_DIRECTORY,
                    f"{files[parent]!r} and {files[child]!r} cannot both be files in {state}",
                )


def check_journal_created_directories(journal: dict[str, Any]) -> None:
    directories = journal["created_directories"]
    if journal["operation"] == "remove":
        if directories:
            raise _fail(JOURNAL_CREATED_DIRECTORIES, "remove cannot create directories")
        return

    destination = journal["destination"] + "/"
    planned_files = sorted(
        destination + write["path"]
        for write in journal["planned_writes"]
        if write["action"] in {"create", "replace", "move"}
    )
    positions: dict[str, int] = {}
    for index, path in enumerate(directories):
        prefix = path + "/"
        key = collision_key(prefix)
        if key in positions:
            raise _fail(JOURNAL_CREATED_DIRECTORIES, f"created directory {path!r} collides with another")
        first = bisect.bisect_left(planned_files, prefix)
        if first == len(planned_files) or not planned_files[first].startswith(prefix):
            raise _fail(JOURNAL_CREATED_DIRECTORIES, f"created directory {path!r} has no planned file beneath it")
        positions[key] = index
    parents: list[tuple[str, int]] = []
    for key, index in sorted(positions.items()):
        while parents and not key.startswith(parents[-1][0]):
            parents.pop()
        if parents and parents[-1][1] > index:
            raise _fail(JOURNAL_CREATED_DIRECTORIES, "created directories must list parents before descendants")
        parents.append((key, index))

    deleted_files = [
        destination + write["path"] for write in journal["planned_writes"] if write["action"] == "delete"
    ]
    if deleted_files:
        _check_journal_converted_directories(deleted_files, planned_files, set(directories))


def _check_journal_converted_directories(
    deleted_files: list[str], planned_files: list[str], directories: set[str]
) -> None:
    # A deleted file can obstruct an incoming path on a case-insensitive filesystem too.
    files_by_key = sorted((collision_key(path), path) for path in planned_files)
    for deleted in deleted_files:
        prefix = deleted + "/"
        key_prefix = collision_key(prefix)
        first = bisect.bisect_left(files_by_key, (key_prefix, ""))
        verified: set[str] = set()
        for index in range(first, len(files_by_key)):
            key, file_path = files_by_key[index]
            if not key.startswith(key_prefix):
                break
            if not file_path.startswith(prefix):
                raise _fail(
                    JOURNAL_CREATED_DIRECTORIES,
                    f"{file_path!r} must use the deleted file's exact spelling {deleted!r}",
                )
            parent = file_path.rsplit("/", 1)[0]
            while parent not in verified:
                if parent not in directories:
                    raise _fail(JOURNAL_CREATED_DIRECTORIES, f"missing created directory {parent!r}")
                verified.add(parent)
                if parent == deleted:
                    break
                parent = parent.rsplit("/", 1)[0]


def check_journal_before_images(journal: dict[str, Any]) -> None:
    writes = {write["path"]: write for write in journal["planned_writes"]}
    saved: set[str] = set()
    for image in journal["before_images"]:
        path = image["path"]
        if path in saved:
            raise _fail(JOURNAL_BEFORE_IMAGES, f"more than one before-image for {path!r}")
        write = writes.get(path)
        if write is None or write["expected_before"] != {"mode": image["mode"], "sha256": image["sha256"]}:
            raise _fail(JOURNAL_BEFORE_IMAGES, f"before-image for {path!r} does not match its planned write")
        saved.add(path)
    for write in journal["planned_writes"]:
        path = write["path"]
        if write["action"] in {"replace", "delete"} and path not in saved:
            raise _fail(JOURNAL_BEFORE_IMAGES, f"missing before-image for {path!r}")


def check_journal_destinations(journal: dict[str, Any]) -> None:
    if journal["operation"] != "relocate" or "source_destination" not in journal:
        return
    old = collision_key(journal["source_destination"])
    new = collision_key(journal["destination"])
    if old == new or old.startswith(new + "/") or new.startswith(old + "/"):
        raise _fail(JOURNAL_DESTINATIONS, "relocation destinations overlap")


def check_journal_path_text(journal: dict[str, Any]) -> None:
    # Every other field is closed by the schema or uses an ASCII grammar.
    paths = [journal["destination"], journal.get("source_destination", "")]
    paths.extend(write["path"] for write in journal["planned_writes"])
    paths.extend(image["path"] for image in journal["before_images"])
    paths.extend(journal["created_directories"])
    if "recovery" in journal:
        paths.extend(journal["recovery"]["restored_paths"])
        paths.extend(journal["recovery"]["removed_paths"])
    if any(_contains_surrogate(path) for path in paths):
        raise _fail(JOURNAL_PATH_TEXT, "a journal path contains a lone surrogate")


def check_journal_operation(journal: dict[str, Any]) -> None:
    operation = journal["operation"]
    if (journal["manifest_id"] is not None) != (operation == "build"):
        raise _fail(JOURNAL_OPERATION, "manifest_id must be a digest for build and null otherwise")
    if ("source_destination" in journal) != (operation == "relocate"):
        raise _fail(JOURNAL_OPERATION, "source_destination is required only for relocate")
    if ("discard" in journal) != (operation in {"build", "remove"}):
        raise _fail(JOURNAL_OPERATION, "discard is required only for build and remove")
    for write in journal["planned_writes"]:
        action = write["action"]
        if action not in _JOURNAL_ACTIONS[operation]:
            raise _fail(JOURNAL_OPERATION, f"{action} is invalid for {operation}")
        if action == "move" and write["expected_before"] != write["expected_after"]:
            raise _fail(JOURNAL_OPERATION, "a move must preserve the file's bytes and mode")


def _canonical_lock_entry(entry: dict[str, Any]) -> str:
    count = entry.get("imported_skill_count")
    if isinstance(count, Decimal):
        # Preserve the JSON float spelling used by existing journal digests.
        entry = {**entry, "imported_skill_count": float(count)}
    return _canonical_json(entry)


def lock_entry_sha256(entry: dict[str, Any] | None) -> str | None:
    """Hash one source's canonical ownership record; None represents an absent record."""
    if entry is None:
        return None
    return hashlib.sha256(_canonical_lock_entry(entry).encode("utf-8")).hexdigest()


def check_journal_lock_digests(journal: dict[str, Any]) -> None:
    operation = journal["operation"]
    previous = journal["previous_lock_entry_sha256"]
    expected = journal["expected_lock_entry_sha256"]
    if previous is None and operation in {"remove", "relocate"}:
        raise _fail(JOURNAL_LOCK_DIGESTS, f"{operation} requires a previous lock entry")
    if (expected is None) != (operation == "remove"):
        raise _fail(JOURNAL_LOCK_DIGESTS, "expected lock entry must be absent only for remove")
    if previous == expected:
        raise _fail(JOURNAL_LOCK_DIGESTS, "previous and expected lock entry digests must differ")


def check_journal_recovery(journal: dict[str, Any]) -> None:
    if "recovery" in journal and journal["phase"] != "rolling_back":
        raise _fail(JOURNAL_RECOVERY, "recovery progress is only permitted in rolling_back")


def check_journal_recovery_paths(journal: dict[str, Any]) -> None:
    if "recovery" not in journal:
        return
    actions = {write["path"]: write["action"] for write in journal["planned_writes"]}
    for field, allowed in (
        ("restored_paths", {"replace", "delete", "move"}),
        ("removed_paths", {"create", "move"}),
    ):
        paths = journal["recovery"][field]
        if len({collision_key(path) for path in paths}) != len(paths):
            raise _fail(JOURNAL_RECOVERY_PATHS, f"{field} contains colliding paths")
        for path in paths:
            if actions.get(path) not in allowed:
                raise _fail(JOURNAL_RECOVERY_PATHS, f"{path!r} has no matching planned action for {field}")


# ---------------------------------------------------------------------------
# Rule 14: a visible name and description
# ---------------------------------------------------------------------------

FRONT_MATTER_NAME = "front-matter.name-blank"
FRONT_MATTER_DESCRIPTION = "front-matter.description-blank"

# ECMA-262 \s is WhiteSpace plus LineTerminator.  The explicit members, with
# where each comes from in the standard (ECMA-262, 'Lexical Grammar'):
#   WhiteSpace: U+0009 CHARACTER TABULATION (<TAB>), U+000B LINE TABULATION
#   (<VT>), U+000C FORM FEED (<FF>), U+0020 SPACE (<SP>), U+00A0 NO-BREAK SPACE
#   (<NBSP>), U+FEFF ZERO WIDTH NO-BREAK SPACE (<ZWNBSP>), and <USP>: any code
#   point whose general category is Zs (Space_Separator), taken below from
#   unicodedata.
#   LineTerminator: U+000A LINE FEED (<LF>), U+000D CARRIAGE RETURN (<CR>),
#   U+2028 LINE SEPARATOR (<LS>), U+2029 PARAGRAPH SEPARATOR (<PS>).
_ECMA_262_EXPLICIT_SPACE = frozenset("\u0009\u000b\u000c  ﻿\u000a\u000d  ")


def _is_ecma_262_space(character: str) -> bool:
    return character in _ECMA_262_EXPLICIT_SPACE or unicodedata.category(character) == "Zs"


def _is_python_re_space(character: str) -> bool:
    # Python's re \s for str patterns is defined as str.isspace() on the
    # character (it includes U+001C-U+001F and U+0085, which ECMA-262 lacks).
    return character.isspace()


def is_visible(character: str) -> bool:
    """Visible: none of whitespace in either dialect, a control character (Cc)
    or a format character (Cf), over all planes."""
    return not (
        _is_ecma_262_space(character)
        or _is_python_re_space(character)
        or unicodedata.category(character) in ("Cc", "Cf")
    )


def _has_visible_character(text: str) -> bool:
    return any(is_visible(character) for character in text)


def check_front_matter_name(front_matter: dict[str, Any]) -> None:
    if not _has_visible_character(front_matter["name"]):
        raise _fail(FRONT_MATTER_NAME, "name has no visible character")


def check_front_matter_description(front_matter: dict[str, Any]) -> None:
    if not _has_visible_character(front_matter["description"]):
        raise _fail(FRONT_MATTER_DESCRIPTION, "description has no visible character")


# ---------------------------------------------------------------------------
# The entry point
# ---------------------------------------------------------------------------

_Rule = tuple[str, Callable[[Any], None]]

_RULES: dict[str, list[_Rule]] = {
    "lock": [
        (LOCK_DESTINATIONS_OVERLAP, check_destinations_disjoint),
        (LOCK_SOURCE_ID_DUPLICATE, check_lock_source_ids_unique),
        (LOCK_OWNED_PATH_DUPLICATE, check_owned_paths_unique),
        (LOCK_NOT_TEXT, check_lock_text),
    ],
    "sources": [
        (SOURCES_DECLARATION_TEXT, check_sources_declaration_text),
        (SOURCE_PATH_POLICY, check_sources_source_paths),
    ],
    "review-manifest": [
        (SOURCE_PATH_POLICY, check_declaration_source_path),
        (MANIFEST_ID, check_manifest_id),
        (ENTRIES_ORDER, check_entries_order),
        (SELECTION_ORDER, check_selection_order),
        (SELECTION_PARTITION, check_selection_partition),
        (IMPORTED_NOT_REGULAR, check_imported_regular),
        (EXCLUDE_ORDER, check_exclude_sorted),
    ],
    "export": [
        (EXPORT_LIBRARY_KEY, check_library_keys_unique),
        (EXPORT_LEXICON_LANGUAGE, check_lexicon_languages_unique),
    ],
    "language-pack": [
        (LANGUAGE_PACK_SCRIPT_UNKNOWN, check_script_known),
        (LANGUAGE_PACK_SYNONYMS_SCRIPT, check_synonyms_script),
    ],
    "mcp-tools": [
        (MCP_RESULT_ID, check_result_id_matches_request),
        (MCP_SEARCH_LIMIT, check_search_result_within_limit),
        (LIBRARY_SKILL_ID_NFC, check_mcp_skill_ids_nfc),
    ],
    "front-matter": [
        (FRONT_MATTER_NAME, check_front_matter_name),
        (FRONT_MATTER_DESCRIPTION, check_front_matter_description),
    ],
    "index": [
        (INDEX_LEXICON_LANGUAGE, check_index_lexicon_languages_unique),
        (SEARCH_SKILL_ID, check_index_skill_ids),
    ],
    "aliases": [
        (SEARCH_SKILL_ID, check_alias_skill_ids),
        (ALIAS_PHRASE_NOT_TEXT, check_alias_phrases_text),
    ],
    "eval-queries": [
        (SEARCH_SKILL_ID, check_eval_skill_ids),
        (EVAL_QUERY_NOT_TEXT, check_eval_queries_text),
    ],
    "config": [
        (CONFIG_CANONICAL_IDENTITY, check_config_canonical_identities),
        (CONFIG_LIBRARY_KEY, check_config_library_keys),
    ],
    "intent-journal": [
        (JOURNAL_PLANNED_PATHS, check_journal_planned_paths),
        (JOURNAL_FILE_DIRECTORY, check_journal_file_directory_conflicts),
        (JOURNAL_CREATED_DIRECTORIES, check_journal_created_directories),
        (JOURNAL_BEFORE_IMAGES, check_journal_before_images),
        (JOURNAL_DESTINATIONS, check_journal_destinations),
        (JOURNAL_PATH_TEXT, check_journal_path_text),
        (JOURNAL_OPERATION, check_journal_operation),
        (JOURNAL_LOCK_DIGESTS, check_journal_lock_digests),
        (JOURNAL_RECOVERY, check_journal_recovery),
        (JOURNAL_RECOVERY_PATHS, check_journal_recovery_paths),
    ],
    "lock-published": [],
    "fetch-record": [],
    "library-lock": [],
}


def violations(kind: str, document: Any) -> list[str]:
    """Run every rule for ``kind`` (a schema's base name) and return the
    identifiers of every rule broken, in rule order.  ``document`` must already
    be valid against the schema."""
    if kind not in _RULES:
        raise ValueError(f"unknown kind {kind!r}; expected one of {sorted(_RULES)}")
    broken: list[str] = []
    for identifier, rule in _RULES[kind]:
        try:
            rule(document)
        except ValueError as error:
            if not str(error).startswith(identifier + ": "):
                raise
            broken.append(identifier)
    return broken
