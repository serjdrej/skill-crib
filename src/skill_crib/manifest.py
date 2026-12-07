"""Validate, persist and approve the live review manifest for each source."""

from __future__ import annotations

import json
import math
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Any, NotRequired, TypedDict
from uuid import uuid4

from skill_crib import fetcher, rules
from skill_crib.fetcher import Entry, FetchRecordUnusable, FetchResult, Selection, SourcePathRefused
from skill_crib.library_lock import LibraryLock, _format_utc, _utc_timestamp
from skill_crib.lockfile import (
    LockFileUnusable, _atomic_replace, _nonempty_string, _REVISION, _SHA256, read_lockfile,
)
from skill_crib.rules import manifest_id as compute_manifest_id
from skill_crib.sources import (
    Source, _DESTINATION, _fields, _is_current_version, _is_json_integer, _matches,
    _read_json_file, _REMOTE_URL, _REPOSITORY_PATH, _SOURCE_ID,
)
from skill_crib.state import LibraryState, StateError, _has_surrogate

MAX_MANIFEST_BYTES = 16 * 1024 * 1024
INVALIDATION_FIELDS = rules._MANIFEST_SCOPE_KEYS
_APPROVAL_SCOPE = ("blobs", "selection", "copy_policy", "destination")
_CHECKS = ("suffix", "executable_bit", "git_mode", "shebang")


class ManifestInputError(ValueError):
    exit_code = 1


class ManifestNotFound(ManifestInputError):
    def __init__(self) -> None:
        super().__init__("no live review manifest has that id")


class ManifestUnusable(StateError):
    message = "the persisted review manifest or its review state cannot be used"
    exit_code = 5

    def __init__(self, source_id: str | None = None) -> None:
        super().__init__()
        self.source_id = source_id


class ManifestInvalidated(ValueError):
    exit_code = 2

    def __init__(self, fields: Iterable[str]) -> None:
        self.fields = list(fields)
        super().__init__("the review manifest is invalidated: " + ", ".join(self.fields))


class Declaration(TypedDict):
    url: str
    ref: str | None
    source_path: str
    exclude: list[str]
    dotted_source_path: bool


class Approval(TypedDict):
    approved_at: str
    approved_by: str
    scope: list[str]


class ReviewManifest(TypedDict):
    schema_version: int
    manifest_id: str
    source: str
    revision: str
    copy_policy_revision: str
    destination: str
    declaration: Declaration
    entries: list[Entry]
    selection: Selection
    approval: NotRequired[Approval]


def _nonempty_text(value: object) -> bool:
    return _nonempty_string(value) and not _has_surrogate(value)


def _valid_declaration(declaration: Any) -> bool:
    return (
        _fields(declaration, {"url", "ref", "source_path", "exclude", "dotted_source_path"})
        and _matches(_REMOTE_URL, declaration["url"])
        and not _has_surrogate(declaration["url"])
        and (declaration["ref"] is None or _nonempty_text(declaration["ref"]))
        and _matches(_REPOSITORY_PATH, declaration["source_path"])
        and not _has_surrogate(declaration["source_path"])
        and isinstance(declaration["exclude"], list)
        and all(_matches(_REPOSITORY_PATH, path) and not _has_surrogate(path) for path in declaration["exclude"])
        and len(set(declaration["exclude"])) == len(declaration["exclude"])
        and type(declaration["dotted_source_path"]) is bool
    )


def _enum_list(value: Any, choices: tuple[str, ...]) -> bool:
    return isinstance(value, list) and all(item in choices for item in value) and len(set(value)) == len(value)


def _valid_entry(entry: Any) -> bool:
    common = {"path", "mode", "matched"}
    if not (
        _fields(entry, common, {"size", "sha256", "commit"})
        and fetcher._tree_entry_path(entry["path"])
        and not _has_surrogate(entry["path"])
        and entry["mode"] in ("100644", "100755", "120000", "160000")
        and _enum_list(entry["matched"], _CHECKS)
    ):
        return False
    if entry["mode"] == "160000":
        return _fields(entry, common | {"commit"}) and _matches(_REVISION, entry["commit"])
    return (
        _fields(entry, common | {"size", "sha256"})
        and _is_json_integer(entry["size"])
        and entry["size"] >= 0
        and _matches(_SHA256, entry["sha256"])
    )


def _valid_selection(selection: Any) -> bool:
    return (
        _fields(selection, {"imported", "omitted"})
        and isinstance(selection["imported"], list)
        and all(fetcher._tree_entry_path(path) and not _has_surrogate(path) for path in selection["imported"])
        and isinstance(selection["omitted"], list)
        and all(
            _fields(item, {"path", "reason"})
            and fetcher._tree_entry_path(item["path"])
            and not _has_surrogate(item["path"])
            and _nonempty_text(item["reason"])
            for item in selection["omitted"]
        )
    )


def _valid_approval(approval: Any) -> bool:
    return (
        _fields(approval, {"approved_at", "approved_by", "scope"})
        and _utc_timestamp(approval["approved_at"])
        and _nonempty_text(approval["approved_by"])
        and _enum_list(approval["scope"], _APPROVAL_SCOPE)
        and len(approval["scope"]) == len(_APPROVAL_SCOPE)
    )


def _json_size(entry: Entry) -> Entry:
    """Use Decimal for exact validation and Python JSON numbers for the canonical hash."""
    size = entry.get("size")
    if not isinstance(size, Decimal):
        return entry
    as_float = float(size)
    if not math.isfinite(as_float):
        raise ValueError("size cannot be represented by canonical JSON")
    return {**entry, "size": as_float}


def validate_review_manifest(document: Any) -> ReviewManifest:
    """Validate the schema and every review-manifest rule as input."""
    required = set(INVALIDATION_FIELDS) | {"schema_version", "manifest_id"}
    if not (
        _fields(document, required, {"approval"})
        and _is_current_version(document["schema_version"])
        and _matches(_SHA256, document["manifest_id"])
        and _matches(_SOURCE_ID, document["source"])
        and _matches(_REVISION, document["revision"])
        and _nonempty_text(document["copy_policy_revision"])
        and _matches(_DESTINATION, document["destination"])
        and not _has_surrogate(document["destination"])
        and _valid_declaration(document["declaration"])
        and isinstance(document["entries"], list)
        and bool(document["entries"])
        and all(map(_valid_entry, document["entries"]))
        and _valid_selection(document["selection"])
        and ("approval" not in document or _valid_approval(document["approval"]))
    ):
        raise ManifestInputError("invalid review manifest")
    try:
        normalized = {
            **document, "schema_version": 1,
            "entries": [_json_size(entry) for entry in document["entries"]],
        }
        broken = rules.violations("review-manifest", normalized)
    except (ValueError, DecimalException, OverflowError):
        raise ManifestInputError("invalid review manifest") from None
    if any(rule != rules.SOURCE_PATH_POLICY for rule in broken):
        raise ManifestInputError("invalid review manifest")
    if broken:
        raise SourcePathRefused("source_path is blocked by the copy policy")
    return normalized


def _declaration(source: Source) -> Declaration:
    return {
        "url": source["url"],
        "ref": source.get("ref"),
        "source_path": source.get("source_path", "."),
        "exclude": sorted(set(source.get("exclude", ()))),
        "dotted_source_path": source.get("dotted_source_path", False),
    }


def create_manifest(source: Source, revision: str, fetched: FetchResult) -> ReviewManifest:
    """Compose the canonical manifest from fetched and hashed review material."""
    document = {
        "schema_version": 1,
        "source": source["id"],
        "revision": revision,
        "copy_policy_revision": fetcher.COPY_POLICY_REVISION,
        "destination": source["destination"],
        "declaration": _declaration(source),
        "entries": fetched.entries,
        "selection": fetched.selection,
    }
    try:
        document["manifest_id"] = compute_manifest_id(document)
    except ValueError:
        raise ManifestInputError("invalid review manifest") from None
    return validate_review_manifest(document)


def manifest_path(state: LibraryState, source_id: str) -> Path:
    """Return the unique live manifest path for this source."""
    if not _matches(_SOURCE_ID, source_id):
        raise ManifestInputError("invalid source id")
    return state.library_dir / "manifests" / f"src-{source_id}.json"


def read_manifest(state: LibraryState, source_id: str) -> ReviewManifest | None:
    """Read and validate a source's live manifest, if one has been published."""
    path = manifest_path(state, source_id)
    try:
        if not fetcher._check_state_paths(state, path.parent, path):
            return None
        result = _read_json_file(path, limit=MAX_MANIFEST_BYTES)
        if result is None:
            return None
        manifest = validate_review_manifest(result[0])
        if manifest["source"] == source_id:
            return manifest
    except (StateError, OSError, ValueError, DecimalException, RecursionError, OverflowError):
        pass
    raise ManifestUnusable(source_id)


def _check_manifest_id(manifest_id: str) -> None:
    if not _matches(_SHA256, manifest_id):
        raise ManifestNotFound()


def find_manifest(state: LibraryState, manifest_id: str) -> ReviewManifest:
    """Find a live id during read-only preflight, retaining uncertainty due to damage."""
    _check_manifest_id(manifest_id)
    directory = state.library_dir / "manifests"
    try:
        if not fetcher._check_state_paths(state, directory):
            raise ManifestNotFound()
        names = sorted(
            name[4:-5] for path in directory.iterdir()
            if (name := path.name).startswith("src-") and name.endswith(".json")
        )
    except (StateError, OSError):
        raise ManifestUnusable() from None
    damaged = None
    for source_id in names:
        try:
            if not _matches(_SOURCE_ID, source_id):
                raise ManifestUnusable()
            current = read_manifest(state, source_id)
        except ManifestUnusable as error:
            if damaged is None:
                damaged = error
        else:
            if current is not None and current["manifest_id"] == manifest_id:
                return current
    if damaged is not None:
        raise damaged
    raise ManifestNotFound()


def _store_manifest(state: LibraryState, document: ReviewManifest) -> None:
    source_id = document["source"]
    path = manifest_path(state, source_id)
    temporary = path.with_name(f".manifest-{uuid4().hex}.tmp")
    try:
        data = (json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(data) > MAX_MANIFEST_BYTES:
            raise ManifestUnusable(source_id)
        fetcher._check_state_paths(state, path.parent, path, temporary)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _atomic_replace(temporary, path, data)
    except (OSError, ValueError, FetchRecordUnusable, LockFileUnusable):
        raise ManifestUnusable(source_id) from None


def write_manifest(lock: LibraryLock, document: ReviewManifest) -> ReviewManifest:
    """Publish after a complete fetch. A same-id publish preserves the live file."""
    document = validate_review_manifest(document)
    state = lock.state
    source_id = document["source"]
    previous = read_manifest(state, source_id)
    intact, _ = _verified_material(state, document)
    if not intact:
        raise ManifestInvalidated(["entries"])
    if previous and previous["manifest_id"] == document["manifest_id"]:
        return previous
    _store_manifest(state, document)
    return document


def changed_manifest_fields(previous: ReviewManifest, current: Mapping[str, Any]) -> list[str]:
    """Compare the seven hashed fields in the contract's reporting order."""
    changed = [field for field in INVALIDATION_FIELDS if previous[field] != current[field]]
    # JSON integer spellings such as 1 and 1.0 compare equal in Python but
    # produce different manifest IDs under the canonical JSON rule.
    if previous["entries"] is not current["entries"] and "entries" not in changed and (
        rules._canonical_json_sha256(previous["entries"]) != rules._canonical_json_sha256(current["entries"])
    ):
        changed.append("entries")
    return [field for field in INVALIDATION_FIELDS if field in changed]


def _verified_material(
    state: LibraryState, document: ReviewManifest, *, allow_applied: bool = False
) -> tuple[bool, dict[str, bool]]:
    source_id, revision = document["source"], document["revision"]
    try:
        record = fetcher.read_fetch_record(state, source_id, revision)
        complete = record is not None and record["status"] == "complete"
        if not complete and (not allow_applied or record is not None):
            raise ManifestUnusable(source_id)

        directory = fetcher.review_directory(state, source_id, revision)
        inspection = fetcher._inspect_review_material(state, directory, document["entries"])
        if complete and (inspection.changed or not inspection.missing):
            return not inspection.changed, inspection.text_files
        if allow_applied:
            # The ownership lock accounts for material removed by cleanup.
            # Every blob still present must pass verification.
            ownership = read_lockfile(state)
            if ownership and any(
                entry["id"] == source_id
                and entry.get("review", {}).get("manifest_id") == document["manifest_id"]
                for entry in ownership["sources"]
            ):
                return not inspection.changed, inspection.text_files
        if complete:
            return False, inspection.text_files
    except StateError:
        raise ManifestUnusable(source_id) from None
    raise ManifestUnusable(source_id)


def invalidation_fields(
    state: LibraryState, document: ReviewManifest, source: Source | None, *, allow_applied: bool = False,
) -> list[str]:
    """Compare current declarations and copy policy, and verify the pinned bytes without Git."""
    intact, text_files = _verified_material(state, document, allow_applied=allow_applied)
    # For an omitted blob with unavailable original bytes, retain the last
    # known text classification. A present but changed blob invalidates entries.
    for omission in document["selection"]["omitted"]:
        if omission["reason"] == fetcher._TEXT_OMISSION:
            text_files.setdefault(omission["path"], False)
    current: dict[str, Any] = {**document, "copy_policy_revision": fetcher.COPY_POLICY_REVISION}
    if source is None:
        current["source"] = None
    else:
        declaration = _declaration(source)
        current.update(
            source=source["id"], destination=source["destination"], declaration=declaration,
            selection=fetcher.select_entries(
                document["entries"], source_path=declaration["source_path"], exclude=declaration["exclude"],
                dotted_source_path=declaration["dotted_source_path"], text_files=text_files,
            ),
        )
    if not intact:
        current["entries"] = None
    return changed_manifest_fields(document, current)


def validate_approver(by: str | None = None) -> str:
    """Validate the optional approval label before acquiring a writer lock."""
    if by is None:
        return "local"
    if not isinstance(by, str) or not by or any(unicodedata.category(char) in {"Cc", "Cs"} for char in by):
        raise ManifestInputError("the approval label must be nonempty text without control characters")
    return by


def approve_manifest(
    lock: LibraryLock, manifest_id: str, sources: Iterable[Source], *,
    by: str | None = None, expected_source: str | None = None,
) -> ReviewManifest:
    """Approve a current manifest under the writer lock after read-only preflight."""
    label = validate_approver(by)
    _check_manifest_id(manifest_id)
    state = lock.state
    if expected_source is None:
        document = find_manifest(state, manifest_id)
    else:
        document = read_manifest(state, expected_source)
        if document is None or document["manifest_id"] != manifest_id:
            raise ManifestUnusable(expected_source)
    source = next((entry for entry in sources if entry["id"] == document["source"]), None)
    changed = invalidation_fields(state, document, source, allow_applied=True)
    if changed:
        raise ManifestInvalidated(changed)
    if "approval" in document:
        return document
    updated: ReviewManifest = {
        **document,
        "approval": {"approved_at": _format_utc(datetime.now(UTC)), "approved_by": label, "scope": list(_APPROVAL_SCOPE)},
    }
    _store_manifest(state, updated)
    return updated
