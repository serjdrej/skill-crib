"""Stage 3 ownership checks and journal planning, with no filesystem writes."""

from __future__ import annotations

import hashlib
import os
import stat
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from skill_crib import __version__, journal, lockfile, rules
from skill_crib.catalog import escape_for_diagnostic as escape
from skill_crib.fetcher import DanglingReference, _long_path, _path_parts
from skill_crib.library_lock import _format_utc
from skill_crib.manifest import ReviewManifest
from skill_crib.sources import Source


@dataclass(frozen=True)
class BuildPlan:
    conflicts: tuple[str, ...]
    left_in_place: tuple[str, ...] = ()
    entry: dict[str, Any] | None = None
    intent: journal.Journal | None = None


def _parents(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:depth]) for depth in range(1, len(parts))]


def destinations_overlap(left: str, right: str) -> bool:
    left, right = rules.collision_key(left), rules.collision_key(right)
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def _directory(info: os.stat_result | None) -> bool:
    return info is not None and stat.S_ISDIR(info.st_mode) and not journal._is_link(info)


def _regular(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and not journal._is_link(info)


class _Disk:
    """Cache directory listings by physical spelling and look up portable aliases."""

    def __init__(self, root: Path) -> None:
        self.root = _long_path(root)
        self.listings: dict[str, dict[str, list[str]]] = {}

    def names(self, parent: str) -> dict[str, list[str]]:
        if parent not in self.listings:
            grouped: dict[str, list[str]] = defaultdict(list)
            with os.scandir(self.root / parent) as entries:
                for name in sorted(entry.name for entry in entries):
                    grouped[rules.collision_key(name)].append(name)
            self.listings[parent] = grouped
        return self.listings[parent]

    def lookup(self, parent: str, name: str) -> tuple[str, os.stat_result | None, list[str]]:
        aliases = self.names(parent).get(rules.collision_key(name), [])
        actual = name if name in aliases or not aliases else aliases[0]
        path = f"{parent}/{actual}" if parent else actual
        return path, journal._Entry(self.root / path).stat(), aliases

    def file(self, path: str) -> journal.FileState:
        with journal._open_regular(journal._Entry(self.root / path)) as handle:
            return {
                "mode": "100755" if os.fstat(handle.fileno()).st_mode & stat.S_IXUSR else "100644",
                "sha256": hashlib.file_digest(handle, "sha256").hexdigest(),
            }


@dataclass
class _Paths:
    """Resolve each prefix once. Missing prefixes retain the spelling of the plan."""

    disk: _Disk
    directories: dict[str, tuple[str, bool]] = field(default_factory=lambda: {"": ("", True)})
    created: set[str] = field(default_factory=set)

    def required(self, path: str) -> tuple[str, os.stat_result | None, list[str]]:
        parent, _, name = path.rpartition("/")
        actual, exists = self.directories[rules.collision_key(parent)]
        if exists:
            return self.disk.lookup(actual, name)
        return f"{actual}/{name}" if actual else name, None, []

    def owned(self, destination: str, relative: str) -> tuple[str, os.stat_result | None, bool]:
        current = destination
        components = relative.split("/")
        for index, component in enumerate(components):
            if os.name == "nt" and journal._WINDOWS_RESERVED.search(component):
                return relative, None, True
            prefix = f"{current}/{component}"
            known = self.directories.get(rules.collision_key(prefix))
            last = index == len(components) - 1
            if not last and known is not None and known[1]:
                current = known[0]
                continue
            current, info, aliases = self.disk.lookup(current, component)
            if last:
                return current, info, len(aliases) > 1 and component not in aliases
            if info is None:
                return current, None, bool(aliases)
            if not _directory(info) or len(aliases) > 1:
                return current, info, True
            self.directories[rules.collision_key(prefix)] = current, True
        raise AssertionError("an owned path must name a file")


def _entry(
    source: Source, review: ReviewManifest, owned: list[dict[str, str]],
    excluded: list[str], dangling: list[DanglingReference], *, no_review: bool,
) -> dict[str, Any]:
    entry = {
        "id": source["id"], "url": source["url"], "destination": source["destination"],
        "source_path": review["declaration"]["source_path"], "tool_version": __version__,
        "copy_policy_revision": review["copy_policy_revision"], "provenance": "imported",
        "revision": review["revision"], "resolved_from": source.get("ref") or "HEAD",
        "review": {"manifest_id": review["manifest_id"], "approval": "skipped" if no_review else "approved"},
        "imported_skill_count": sum(path.rsplit("/", 1)[-1] == "SKILL.md" for path in review["selection"]["imported"]),
        "owned_paths": owned, "excluded_skills": excluded, "dangling_references": dangling,
        "omitted_paths": review["selection"]["omitted"],
    }
    if "exclude" in source:
        entry["exclude"] = review["declaration"]["exclude"]
    return entry


def plan_build(
    root: Path, source: Source, review: ReviewManifest, ownership: dict[str, Any] | None, *,
    excluded_skills: list[str] | None = None, dangling_references: list[DanglingReference] | None = None,
    no_review: bool = False,
) -> BuildPlan:
    """Check a source and describe its complete write set.

    An empty ownership document denotes a new library. None denotes C9, when
    only independently provable conflicts can be reported.
    """
    destination = source["destination"]
    source_id = source["id"]
    key = rules.collision_key
    destination_key = key(destination)

    def refusal(code: str, path: str, reason: str) -> str:
        return f'refused: source {escape(source_id)}: {code} "{escape(path)}" {reason}'

    previous = None
    for entry in ownership["sources"] if ownership is not None else ():
        if entry["id"] == source_id:
            previous = entry
        elif destinations_overlap(destination, entry["destination"]):
            return BuildPlan((refusal("C2", destination, f'overlaps the destination of source {escape(entry["id"])}'),))

    old = {key(item["path"]): item for item in previous["owned_paths"]} if previous else {}
    old_prefix = key(previous["destination"]) + "/" if previous else ""
    depth = len(_path_parts(review["declaration"]["source_path"]))
    imported = set(review["selection"]["imported"])
    incoming: dict[str, journal.FileState] = {
        "/".join(_path_parts(item["path"])[depth:]): {"mode": item["mode"], "sha256": item["sha256"]}
        for item in review["entries"] if item["path"] in imported
    }
    required = {destination}
    for relative in incoming:
        required.update(_parents(f"{destination}/{relative}"))
    required.update(_parents(destination))
    paths = _Paths(_Disk(root))
    converted: dict[str, str] = {}
    exists = False
    try:
        for path in sorted(required, key=lambda path: (path.count("/"), path)):
            if os.name == "nt" and journal._WINDOWS_RESERVED.search(path.rsplit("/", 1)[-1]):
                return BuildPlan((refusal("C11", path, "is not a usable directory name"),))
            actual, info, aliases = paths.required(path)
            is_directory = _directory(info)
            if len(aliases) > 1:
                return BuildPlan((refusal("C11", actual, "has colliding directory names"),))
            if info is not None and not is_directory:
                if ownership is None and _regular(info):
                    paths.directories[key(path)] = actual, False
                    continue
                prior = old.get(key(path)[len(old_prefix):]) if old_prefix and key(path).startswith(old_prefix) else None
                if prior is None or not _regular(info):
                    return BuildPlan((refusal("C11", actual, "is not a real directory"),))
                if previous["destination"] != destination and not journal._same_state(
                    paths.disk.file(actual), {"mode": prior["mode"], "sha256": prior["sha256"]},
                ):
                    return BuildPlan((refusal("C11", actual, "is not a real directory"),))
                converted[key(prior["path"])] = actual
            paths.directories[key(path)] = actual, is_directory
            if not is_directory:
                paths.created.add(actual)
            if path == destination:
                exists = is_directory

        if ownership is None:
            return BuildPlan(())
        if previous and previous["destination"] != destination:
            return BuildPlan((refusal("C7", destination, f'differs from recorded destination "{escape(previous["destination"])}"'),))
        if exists and previous is None:
            return BuildPlan((refusal("C1", destination, "exists and is unowned"),))
        if not exists and old:
            return BuildPlan((refusal("C5", destination, "is a missing owned destination"),))

        actual_destination = paths.directories[destination_key][0]
        prefix_length = len(actual_destination) + 1
        wanted = {key(relative): (relative, state) for relative, state in incoming.items()}
        conflicts = []
        writes: list[journal._PlannedWrite] = []
        owned: list[dict[str, str]] = []
        known = set()

        def add_write(
            path: str, before: journal.FileState | None, after: journal.FileState | None, *,
            prior: dict[str, str] | None = None,
        ) -> None:
            relative = path[prefix_length:]
            unchanged = journal._same_state(before, after)
            if after is not None:
                if unchanged and prior is not None:
                    # The filesystem may list a different normalization.
                    relative, origin = prior["path"], prior["origin"]
                else:
                    origin = "imported"
                owned.append({"path": relative, **after, "origin": origin})
            if not unchanged:
                action = "create" if before is None else "delete" if after is None else "replace"
                writes.append({"path": relative, "action": action, "expected_before": before, "expected_after": after})

        for path_key, prior in sorted(old.items()):
            relative = prior["path"]
            after = wanted[path_key][1] if path_key in wanted else None
            expected = {"mode": prior["mode"], "sha256": prior["sha256"]}
            if path_key in converted:
                path = converted[path_key]
                observed = paths.disk.file(path)
            else:
                path, info, obstructed = paths.owned(actual_destination, relative)
                observed = None
                if obstructed or (info is not None and not _regular(info)):
                    conflicts.append(refusal("C4", f"{actual_destination}/{relative}", "is a modified owned path"))
                    continue
                if info is not None:
                    observed = paths.disk.file(path)
            known.add(path)
            if observed is None:
                if after is not None:
                    conflicts.append(refusal("C5", f"{actual_destination}/{relative}", "is a missing owned path"))
                continue
            if not journal._same_state(observed, expected):
                conflicts.append(refusal("C4", path, "is a modified owned path"))
                continue
            if after is not None:
                parent, _, name = path.rpartition("/")
                if len(paths.disk.lookup(parent, name)[2]) > 1:
                    conflicts.append(refusal("C6", path, "collides with an unowned entry"))
                    continue
            add_write(path, observed, after, prior=prior)

        for path_key in sorted(wanted.keys() - old.keys()):
            relative, after = wanted[path_key]
            path, info, aliases = paths.required(f"{destination}/{relative}")
            if info is not None or aliases:
                conflicts.append(refusal("C6", path, "collides with an unowned entry"))
            else:
                add_write(path, None, after)

        if conflicts:
            return BuildPlan(tuple(conflicts))
        # Report unowned entries at every managed directory. An unowned tree
        # is reported at its root and is never traversed.
        directories = {
            path for path, present in paths.directories.values() if present
            and (path == actual_destination or path.startswith(actual_destination + "/"))
        }
        left = sorted(
            path for parent in directories for names in paths.disk.names(parent).values() for name in names
            if (path := f"{parent}/{name}") not in known and path not in directories
        )
    except OSError:
        raise journal.JournalError(f'cannot inspect tree at "{escape(destination)}"') from None

    entry = _entry(source, review, sorted(owned, key=lambda item: item["path"]),
                   excluded_skills or [], dangling_references or [], no_review=no_review)
    old_time = previous.get("imported_at") if previous else None
    if not writes and previous is not None and previous["provenance"] == "imported":
        historical_review = {**entry["review"], "approval": previous["review"]["approval"]}
        prior = {**previous, "exclude": previous.get("exclude", [])}
        candidate = {
            **entry, "exclude": entry.get("exclude", []), "imported_at": old_time, "review": historical_review,
        }
        if prior == candidate:
            return BuildPlan((), tuple(left), previous)

    now = datetime.now(UTC)
    if old_time is not None:
        try:
            now = max(now, datetime.fromisoformat(old_time) + timedelta(microseconds=1))
        except (ValueError, OverflowError):
            raise journal.JournalError("cannot advance the recorded import timestamp") from None
    entry["imported_at"] = _format_utc(now)
    others = [item for item in ownership["sources"] if item["id"] != source_id]
    lockfile.validate_lockfile({"schema_version": 1, "sources": [*others, entry]})
    writes.sort(key=lambda write: (write["action"] != "delete", write["path"]))
    created = {
        parent for write in writes if write["expected_after"] is not None
        for parent in _parents(f'{actual_destination}/{write["path"]}') if parent in paths.created
    }
    intent: journal.Journal = {
        "schema_version": 1, "operation": "build", "operation_id": uuid4().hex,
        "source": source_id, "destination": actual_destination, "discard": False,
        "manifest_id": review["manifest_id"], "previous_lock_entry_sha256": rules.lock_entry_sha256(previous),
        "expected_lock_entry_sha256": rules.lock_entry_sha256(entry), "phase": "prepared",
        "planned_writes": writes,
        "created_directories": sorted(created, key=lambda path: (path.count("/"), path)),
        "before_images": [
            {"path": write["path"], **before} for write in writes if (before := write["expected_before"]) is not None
        ],
    }
    return BuildPlan((), tuple(left), entry, journal.validate_journal(intent))
