"""Inspect local library state and prune eligible residue under its writer lock."""

import json
import os
import re
import stat
import sys
from contextlib import ExitStack
from dataclasses import dataclass, field
from decimal import DecimalException
from pathlib import Path
from uuid import uuid4

from skill_crib import catalog, fetcher, index, journal, lexicon, library_lock, manifest, search, state
from skill_crib.library_lock import (
    LibraryLock, LibraryLockError, LibraryLockHeld, _hold_outer, _linux_mounts, _lock_file_status,
    _parse_mountinfo as _parse_mountinfo,
    acquire_library_lock, hold_probe_lock, outer_lock_path,
)
from skill_crib.lockfile import LockFileUnusable, _REVISION, _atomic_replace
from skill_crib.sources import _SOURCE_ID, _decode_json

_escape = catalog.escape_for_diagnostic
_TRASH = re.compile(r"\.prune-[0-9a-f]{32}")
_PENDING = ".prune-pending.json"
_GENERATED_KEY = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*-[0-9a-f]{16}")


class _PendingUnusable(state.StateError):
    message = "libraries/.prune-pending.json cannot be used"


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    input_errors: list[str] = field(default_factory=list)
    unhealthy: bool = False

    def issue(self, line: str) -> None:
        self.lines.append(line)
        self.unhealthy = True


def _entries(paths: state.LibraryState, directory: Path) -> list[Path]:
    if not fetcher._check_state_paths(paths, directory):
        return []
    names = sorted(path.name for path in fetcher._long_path(directory).iterdir())
    return [directory / name for name in names]


def _is_mount_point(path: Path, linux_mounts: frozenset[str] | None) -> bool:
    return library_lock._is_mount_point(path if linux_mounts is not None else fetcher._long_path(path), linux_mounts)


def _check_no_mounts_along_prefix(root: Path, directory: Path, linux_mounts: frozenset[str] | None) -> None:
    path = root
    for part in directory.relative_to(root).parts:
        path /= part
        info = journal._Entry(fetcher._long_path(path)).stat()
        if info is None:
            return
        if journal._is_link(info) or not stat.S_ISDIR(info.st_mode) or _is_mount_point(path, linux_mounts):
            raise OSError("linked, mounted or non-directory state path")


def _tree_size(directory: Path, *, state_root: Path) -> int:
    linux_mounts = _linux_mounts()
    _check_no_mounts_along_prefix(state_root, directory, linux_mounts)
    pending = [fetcher._long_path(directory)]
    total = 0
    while pending:
        path = pending.pop()
        info = path.lstat()
        if journal._is_link(info):
            raise OSError("linked state entry")
        if stat.S_ISDIR(info.st_mode):
            if _is_mount_point(path, linux_mounts):
                raise OSError("mounted state entry")
            pending.extend(path.iterdir())
        elif not stat.S_ISREG(info.st_mode) or (
            info.st_nlink > 1
            and getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_READONLY
        ):
            raise OSError("unsafe state entry")
        else:
            total += info.st_size
    return total


def _clear_readonly(path: Path) -> None:
    if os.name == "nt":
        info = path.lstat()
        if journal._is_link(info) or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
            raise OSError("unsafe state entry")
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
            path.chmod(stat.S_IWRITE)


def _remove_tree(paths: state.LibraryState, directory: Path) -> None:
    if not fetcher._check_state_paths(paths, directory):
        return
    _tree_size(directory, state_root=paths.root)
    _check_no_mounts_along_prefix(paths.root, directory, _linux_mounts())
    directory = fetcher._long_path(directory)
    _clear_readonly(directory)
    # Keep the fetch record until all other contents have been removed.
    for child in sorted(directory.iterdir(), key=lambda child: (child.name.casefold() == ".fetched.json", child.name)):
        info = child.lstat()
        if journal._is_link(info):
            raise OSError("linked state entry")
        if stat.S_ISDIR(info.st_mode):
            fetcher._rmtree(child)
        else:
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_READONLY:
                _clear_readonly(child)
            child.unlink()
    directory.rmdir()


def _prune_review(paths: state.LibraryState, path: Path, details: str, report: Report) -> bool:
    label = f"{paths.key}: review/{_escape(path.name)}"
    try:
        _remove_tree(paths, path)
    except (OSError, fetcher.FetchRecordUnusable):
        report.issue(f"{label}: prune failed{details}")
        return False
    report.lines.append(f"{label}: pruned{details}")
    return True


def _list_journals(paths: state.LibraryState, report: Report) -> dict[str, journal.Journal | journal.JournalError] | None:
    try:
        return journal.list_journals(paths)
    except journal.JournalError:
        report.issue(f"{paths.key}: journal directory is unusable")
        return None


def _inspect_journals(
    paths: state.LibraryState, report: Report, entries: dict[str, journal.Journal | journal.JournalError] | None,
    *, held: bool | None, prune: bool,
) -> tuple[bool, bool]:
    if entries is None:
        return True, False

    unfinished = False
    cleanup_failed = False
    for source, document in entries.items():
        label = f"{paths.key}: journal source={_escape(source)}"
        if isinstance(document, journal.JournalError):
            report.issue(f"{label}: unusable")
            unfinished = True
            continue
        phase = document["phase"]
        label += f" operation={document['operation']} phase={phase}"
        if phase == "completed":
            if prune:
                try:
                    files = journal._JournalFiles(paths, source)
                    mounts = _linux_mounts()
                    _check_no_mounts_along_prefix(paths.root, files.before, mounts)
                    journal.cleanup_completed(paths, source)
                except (OSError, journal.JournalError):
                    report.issue(f"{label}: prune failed")
                    cleanup_failed = True
                else:
                    report.lines.append(f"{label}: pruned completed leftover")
            else:
                report.issue(f"{label}: completed leftover")
            continue
        unfinished = True
        if held is None:
            status = "lock status unknown"
        elif held:
            status = "in-progress"
        else:
            status = "interrupted (recovery checks tree and ownership state, Named Case 1)"
        report.issue(f"{label}: {status}")
        files = journal._JournalFiles(paths, source)
        for image in document["before_images"]:
            try:
                files.image(image["sha256"], image["path"])
            except journal.JournalNamedCaseError:
                report.issue(f"{label}: Named Case 2: before-image damaged for {_escape(image['path'])}")
    return unfinished, cleanup_failed


def _live_manifests(
    paths: state.LibraryState, report: Report, sources: set[str],
) -> dict[str, str | None] | None:
    manifests = {}
    try:
        entries = _entries(paths, paths.library_dir / "manifests")
    except (OSError, fetcher.FetchRecordUnusable):
        report.issue(f"{paths.key}: manifests directory is unusable")
        return None
    sources.update(
        path.name[4:-5] for path in entries if path.name.startswith("src-") and path.name.endswith(".json")
    )
    for source in sorted(sources):
        try:
            document = manifest.read_manifest(paths, source)
        except (manifest.ManifestInputError, manifest.ManifestUnusable):
            manifests[source] = None
            report.issue(f"{paths.key}: manifests/src-{_escape(source)}.json: unusable")
        else:
            if document is not None:
                manifests[source] = document["revision"]
            del document
    return manifests


def _review_record(paths: state.LibraryState, directory: Path) -> fetcher.FetchRecord | None:
    marker = directory / ".fetched.json"
    paths.check_paths(marker)
    path = fetcher._long_path(marker)
    try:
        info = path.lstat()
        if journal._is_link(info):
            raise OSError("linked fetch record")
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("non-regular fetch record")
        with journal._open_regular(journal._Entry(path)) as handle:
            data = handle.read(fetcher.MAX_FETCH_RECORD_BYTES + 1)
    except FileNotFoundError:
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        raise
    try:
        if len(data) > fetcher.MAX_FETCH_RECORD_BYTES:
            raise ValueError
        return fetcher.validate_fetch_record(_decode_json(data))
    except (ValueError, DecimalException, RecursionError, fetcher.FetchRecordUnusable, OverflowError):
        raise ValueError("invalid fetch record") from None


def _review_details(paths: state.LibraryState, path: Path, record: fetcher.FetchRecord | None) -> str:
    try:
        size = f"{_tree_size(path, state_root=paths.root)} bytes"
    except OSError:
        size = "unknown"
    details = f"size={size}"
    if record is not None:
        details += f", started_at={record['started_at']}"
        if "completed_at" in record:
            details += f", completed_at={record['completed_at']}"
    return f" [{details}]"


def _verified_sibling(paths: state.LibraryState, directory: Path, source: str, revision: str) -> bool:
    try:
        document = manifest.read_manifest(paths, source)
    except (manifest.ManifestInputError, manifest.ManifestUnusable):
        return False
    return (
        document is not None and document["revision"] == revision
        and fetcher._verified_review(paths, directory, source, revision, document["entries"]) is not None
    )


def _inspect_review(paths: state.LibraryState, report: Report, *, unfinished: bool, prune: bool) -> bool:
    """Report residue and return whether anything must stay in an orphan's state."""
    try:
        entries = _entries(paths, paths.library_dir / "review")
    except (OSError, fetcher.FetchRecordUnusable):
        report.issue(f"{paths.key}: review directory is unusable")
        _live_manifests(paths, report, set())
        return True

    pairs = {}
    for path in entries:
        source, _, revision = path.name.partition("@")
        if _SOURCE_ID.fullmatch(source) and _REVISION.fullmatch(revision):
            pairs[path] = (source, revision)
    manifests = _live_manifests(paths, report, {source for source, _ in pairs.values()})
    keep = manifests is None or None in manifests.values()

    complete = {}
    backups = []
    residue = []
    unknown_backup = False
    for path in entries:
        name = path.name
        pair = pairs.get(path)
        attempt = name.startswith(".fetch-")
        backup = name.startswith(".previous-")
        if not (attempt or backup or pair is not None):
            continue
        label = f"{paths.key}: review/{_escape(name)}"
        try:
            if not fetcher._check_state_paths(paths, path):
                continue
        except fetcher.FetchRecordUnusable:
            report.issue(f"{label}: unusable directory, kept [size=unknown]")
            keep = True
            unknown_backup |= backup
            continue
        try:
            record = _review_record(paths, path)
            if record is not None and pair is not None and (record["source"], record["revision"]) != pair:
                raise ValueError("fetch record names different material")
            status = "missing fetch record" if record is None else record["status"]
        except ValueError:
            status = "corrupt fetch record"
            record = None
        except (OSError, state.StateError):
            report.issue(f"{label}: inaccessible fetch record, kept{_review_details(paths, path, None)}")
            keep = True
            unknown_backup |= backup
            continue
        details = _review_details(paths, path, record)
        if attempt:
            residue.append((path, "interrupted fetch attempt", details))
        elif backup:
            backups.append((path, record, details))
            unknown_backup |= record is None
        else:
            source, revision = pair
            protected = manifests is None or (source in manifests and manifests[source] in (None, revision))
            if status == "complete":
                complete[pair] = (path, details, protected)
            elif protected:
                report.issue(f"{label}: fetch residue ({status}), kept for manifest protection{details}")
                keep = True
            else:
                residue.append((path, f"fetch residue ({status})", details))

    # Keep the evidence of a successful swap until its backup is removed.
    needed_siblings = set()
    verified_siblings = {}
    for path, record, details in backups:
        pair = (record["source"], record["revision"]) if record is not None else None
        sibling = pair in complete
        if sibling and not unfinished and pair not in verified_siblings:
            source, revision = pair
            verified_siblings[pair] = (
                manifests is not None and manifests.get(source) == revision
                and _verified_sibling(paths, complete[pair][0], source, revision)
            )
        if verified_siblings.get(pair):
            if prune:
                if _prune_review(paths, path, details, report):
                    continue
            else:
                report.issue(f"{paths.key}: review/{_escape(path.name)}: backup residue with complete sibling{details}")
        else:
            reason = "unfinished or unusable journal" if sibling and unfinished else "no verified complete sibling"
            report.issue(f"{paths.key}: review/{_escape(path.name)}: backup residue kept ({reason}){details}")
        if sibling:
            needed_siblings.add(pair)
        keep = True

    for pair, (path, details, protected) in complete.items():
        if protected:
            keep = True
        elif unknown_backup or pair in needed_siblings:
            keep = True
            report.issue(f"{paths.key}: review/{_escape(path.name)}: kept as evidence for backup residue{details}")
        else:
            residue.append((path, "unreferenced or superseded complete review material", details))
    for path, reason, details in residue:
        if prune:
            if not _prune_review(paths, path, details, report):
                keep = True
        else:
            report.issue(f"{paths.key}: review/{_escape(path.name)}: {reason}{details}")
    return keep


def _inspect_index(
    paths: state.LibraryState,
    library: Path,
    packs: lexicon.LexiconSet,
    report: Report,
    *,
    aliases_path: str | os.PathLike[str] | None = None,
) -> None:
    try:
        snapshot = catalog.scan(library, include_digests=True)
    except catalog.LibraryUnavailable as error:
        report.issue(f"{paths.key}: {error.diagnostic}")
        snapshot = None
    if snapshot is not None:
        for line in snapshot.diagnostics:
            report.issue(f"{paths.key}: {line}")
    try:
        if aliases_path is None:
            paths.check_paths(paths.aliases_path)
            index.read_aliases(paths.aliases_path)
        else:
            index.read_aliases(aliases_path, required=True)
    except index.AliasesInvalid as error:
        report.input_errors.append(f"{paths.key}: aliases-invalid: aliases.json: {error.reason}")
    try:
        document = index.read_index(paths.index_path, expected_key=paths.key)
    except index.IndexUnavailable as error:
        report.issue(f"{paths.key}: index-unavailable: {error.reason}")
        return
    if document is None:
        report.issue(f"{paths.key}: index-missing: index.json")
    elif not search.index_inputs_match(paths, document, packs, aliases_path=aliases_path) or (
        snapshot is not None
        and len(search.fresh_index_records(snapshot, document)) != len(document["skills"].keys() | snapshot.skills.keys())
    ):
        report.issue(f"{paths.key}: index-stale: rebuild with skill-crib index")


def _inspect_read_only(paths: state.LibraryState, report: Report) -> None:
    with ExitStack() as probes:
        try:
            held = probes.enter_context(hold_probe_lock(paths))
        except LibraryLockError as error:
            report.issue(f"{paths.key}: library.lock unusable ({error.message})")
            held = None
            entries = _list_journals(paths, report)
        else:
            entries = _list_journals(paths, report)
            if held is None and entries and any(
                not isinstance(entry, journal.JournalError) and entry["phase"] != "completed"
                for entry in entries.values()
            ):
                try:
                    held = probes.enter_context(hold_probe_lock(paths))
                    if held is False:
                        entries = _list_journals(paths, report)
                except LibraryLockError as error:
                    report.issue(f"{paths.key}: library.lock unusable ({error.message})")
                    held = None
                else:
                    held = held is True
            else:
                held = held is True
        if held:
            report.issue(f"{paths.key}: library.lock in-progress (held by another process)")
        unfinished, _ = _inspect_journals(paths, report, entries, held=held, prune=False)
        _inspect_review(paths, report, unfinished=unfinished, prune=False)


def _read_pending(root: Path) -> dict[str, str]:
    path = root / "libraries" / _PENDING
    try:
        if not journal._directory_exists(fetcher._long_path(path.parent)):
            return {}
        try:
            with journal._open_regular(journal._Entry(fetcher._long_path(path))) as handle:
                data = handle.read(state.MAX_CONFIG_BYTES + 1)
        except FileNotFoundError:
            return {}
        if len(data) > state.MAX_CONFIG_BYTES:
            raise ValueError
        document = _decode_json(data)
        if not isinstance(document, list):
            raise ValueError
        result = {}
        for record in document:
            if not isinstance(record, dict) or record.keys() != {"name", "key"}:
                raise ValueError
            name, key = record["name"], record["key"]
            if (
                not isinstance(name, str) or not _TRASH.fullmatch(name) or name in result
                or not isinstance(key, str) or not state._KEY.fullmatch(key)
            ):
                raise ValueError
            result[name] = key
        return result
    except (OSError, ValueError, DecimalException, RecursionError):
        raise _PendingUnusable() from None


def _write_pending(root: Path, pending: dict[str, str]) -> None:
    path = fetcher._long_path(root / "libraries" / _PENDING)
    _check_no_mounts_along_prefix(root, root / "libraries", _linux_mounts())
    if not pending:
        path.unlink(missing_ok=True)
        return
    records = [{"name": name, "key": key} for name, key in sorted(pending.items())]
    data = (json.dumps(records) + "\n").encode("ascii")
    if len(data) > state.MAX_CONFIG_BYTES:
        raise state.RegistryError()
    _atomic_replace(path.with_name(f".pending-{uuid4().hex}.tmp"), path, data)


def _prune_trash(root: Path, directory: Path, report: Report) -> bool:
    label = f"libraries/{_escape(directory.name)}"
    try:
        if not journal._directory_exists(fetcher._long_path(directory)):
            return True
        _tree_size(directory, state_root=root)
        _check_no_mounts_along_prefix(root, directory, _linux_mounts())
        fetcher._rmtree(directory)
    except OSError:
        report.issue(f"{label}: detached state prune failed")
        return False
    report.lines.append(f"{label}: detached state pruned")
    return True


def _prune_orphan(
    paths: state.LibraryState, orphan: state.LibraryRecord, report: Report, lock: LibraryLock | None,
) -> None:
    with paths.remove_registry_record(orphan) as remove_record:
        if state._registered_path(orphan) is not None:
            raise state.RegistryError()
        if lock is None:
            if fetcher._check_state_paths(paths, paths.library_dir):
                raise state.RegistryError()
            remove_record()
        else:
            pending = _read_pending(paths.root)
            entries = _list_journals(paths, report)
            unfinished, cleanup_failed = _inspect_journals(paths, report, entries, held=False, prune=True)
            keep = _inspect_review(paths, report, unfinished=unfinished, prune=True)
            if unfinished or cleanup_failed or keep:
                report.issue(f"{paths.key}: orphaned library state kept")
                return
            _tree_size(paths.library_dir, state_root=paths.root)
            trash = paths.library_dir.with_name(f".prune-{uuid4().hex}")
            paths.check_paths(trash)
            if trash.name in pending or journal._Entry(fetcher._long_path(trash)).stat() is not None:
                raise state.RegistryError()
            pending[trash.name] = paths.key
            _write_pending(paths.root, pending)
            try:
                if os.name == "nt":
                    lock.close_inner()
                if state._registered_path(orphan) is not None:
                    raise state.RegistryError()
                _check_no_mounts_along_prefix(paths.root, paths.library_dir, _linux_mounts())
                if os.name == "nt":
                    os.unlink(fetcher._long_path(paths.library_dir / "library.lock"))
                os.rename(fetcher._long_path(paths.library_dir), fetcher._long_path(trash))
            except (OSError, ValueError, state.StateError):
                del pending[trash.name]
                _write_pending(paths.root, pending)
                raise
            remove_record()
            cleaned = _prune_trash(paths.root, trash, report)
            lock.retire_outer()
            if not cleaned:
                return
            del pending[trash.name]
            _write_pending(paths.root, pending)
    report.lines.append(f"{paths.key}: orphaned library state pruned")
    if lock is None:
        _inspect_stale_lock(paths.root, outer_lock_path(paths), paths.key, {}, report, prune=True)


def _inspect_library(
    paths: state.LibraryState,
    library: Path | None,
    packs: lexicon.LexiconSet,
    report: Report,
    *,
    prune: bool,
    orphan: state.LibraryRecord | None = None,
    aliases_path: str | os.PathLike[str] | None = None,
) -> None:
    label = paths.key
    try:
        paths.check_paths(paths.library_dir.parent, paths.library_dir / "library.lock")
        exists = fetcher._check_state_paths(paths, paths.library_dir)
        if library is not None:
            _inspect_index(paths, library, packs, report, aliases_path=aliases_path)
    except state.StateError as error:
        report.issue(f"{label}: {error.message}")
        return
    if prune and (exists or orphan is not None):
        try:
            with ExitStack() as locks:
                lock = None
                if exists:
                    mounts = _linux_mounts()
                    _check_no_mounts_along_prefix(paths.root, paths.library_dir, mounts)
                    for path in (outer_lock_path(paths), paths.library_dir / "library.lock"):
                        if journal._Entry(fetcher._long_path(path)).stat() is not None and _is_mount_point(path, mounts):
                            raise LibraryLockError()
                    lock = locks.enter_context(acquire_library_lock(paths, command="doctor", timeout=0))
                if orphan is not None:
                    _prune_orphan(paths, orphan, report, lock)
                else:
                    entries = _list_journals(paths, report)
                    unfinished, _ = _inspect_journals(paths, report, entries, held=False, prune=True)
                    _inspect_review(paths, report, unfinished=unfinished, prune=True)
            return
        except LibraryLockHeld:
            report.issue(f"{label}: library.lock in-progress, cannot prune")
        except LibraryLockError as error:
            report.issue(f"{label}: library.lock unusable ({error.message})")
        except (OSError, ValueError, state.StateError):
            report.issue(f"{label}: cannot prune library state")
            return
    _inspect_read_only(paths, report)
    if orphan is not None:
        report.issue(f"{label}: orphaned library state")


def _inspect_stale_lock(
    root: Path, path: Path, key: str, records: dict[str, state.LibraryRecord], report: Report, *, prune: bool,
) -> None:
    label = f"libraries/{path.name}"
    directory = path.with_name(key)
    try:
        if _lock_file_status(path, empty=True) is None:
            return
        if key in records or journal._Entry(directory).stat() is not None:
            return
        if not prune:
            report.issue(f"{label}: unused outer lock")
            return
        mounts = _linux_mounts()
        _check_no_mounts_along_prefix(root, path.parent, mounts)
        if _is_mount_point(path, mounts):
            raise LibraryLockError()
        with _hold_outer(path, create=False, deadline=0) as lock:
            if lock is None:
                return
            with state._registry_lock(root / "config.lock"):
                if key in state.read_config(root)["libraries"] or journal._Entry(directory).stat() is not None:
                    return
                lock.retire()
        if _lock_file_status(path, empty=True) is None:
            report.lines.append(f"{label}: unused outer lock pruned")
        else:
            report.issue(f"{label}: unused outer lock could not be removed")
    except (OSError, state.StateError):
        report.issue(f"{label}: outer lock unusable or held, kept")


def _inspect_global_residue(root: Path, records: dict[str, state.LibraryRecord], report: Report, *, prune: bool) -> bool:
    pending = _read_pending(root)
    directory = root / "libraries"
    if not prune:
        for name in sorted(pending):
            report.issue(f"libraries/{name}: detached state left for pruning")
    if journal._directory_exists(directory):
        for path in sorted(directory.iterdir(), key=lambda path: path.name):
            key = path.name.removeprefix(".lock-")
            if path.name.startswith(".lock-") and len(key) <= 64 and _GENERATED_KEY.fullmatch(key):
                _inspect_stale_lock(root, path, key, records, report, prune=prune)
            elif path.name not in pending and path.name not in records and (
                path.is_symlink() or path.is_junction() or path.is_dir()
            ):
                report.issue(f"libraries/{_escape(path.name)}: unregistered state, kept")
    return bool(pending)


def _prune_pending(root: Path, report: Report) -> None:
    directory = root / "libraries"
    try:
        _check_no_mounts_along_prefix(root, directory, _linux_mounts())
        with state._registry_lock(root / "config.lock"):
            records = state.read_config(root)["libraries"]
            pending = _read_pending(root)
            remaining = {}
            for name, key in sorted(pending.items()):
                trash = directory / name
                try:
                    trash_stat = journal._Entry(fetcher._long_path(trash)).stat()
                except OSError:
                    report.issue(f"libraries/{name}: detached state inaccessible, kept")
                    remaining[name] = key
                    continue
                if trash_stat is None:
                    continue
                if key in records or journal._Entry(fetcher._long_path(directory / key)).stat() is not None:
                    report.issue(f"libraries/{name}: detached state for registered key {key} kept for recovery")
                    remaining[name] = key
                elif not _prune_trash(root, trash, report):
                    remaining[name] = key
            if remaining != pending:
                _write_pending(root, remaining)
    except (OSError, state.RegistryError, LockFileUnusable):
        report.issue("libraries: cannot update pending prune records")


def inspect(
    library: str | None,
    selections: list[str],
    *,
    prune: bool,
    aliases_path: str | os.PathLike[str] | None = None,
) -> Report:
    if aliases_path is not None and library is None:
        raise ValueError("--aliases requires --library")
    report = Report()
    if library is not None:
        paths = state.LibraryState(library)
        paths.check_paths(paths.lexicons_dir)
        packs = lexicon.load_lexicons(paths.lexicons_dir, selections)
        paths.read_config()
        if prune:
            _read_pending(paths.root)
        _inspect_library(paths, Path(library), packs, report, prune=prune, aliases_path=aliases_path)
        return report

    root = state.resolve_state_root()
    packs = lexicon.load_lexicons(root / "lexicons")
    if selections:
        packs = lexicon.load_lexicons(root / "lexicons", selections)
    records = state.read_config(root)["libraries"]
    try:
        has_pending = _inspect_global_residue(root, records, report, prune=prune)
    except OSError:
        report.issue("libraries directory is unusable")
        return report

    for key, record in sorted(records.items()):
        try:
            library_path = state._registered_path(record, allow_partial=not prune)
            paths = state.LibraryState(library_path or record["canonical_identity"], root=root)
            if (paths.key, paths.canonical_identity) != (key, record["canonical_identity"]):
                raise state.LibraryKeyCollision()
        except (OSError, ValueError, state.StateError):
            report.issue(f"{key}: registered library path or identity is unusable")
            continue
        _inspect_library(paths, library_path, packs, report, prune=prune, orphan=record if library_path is None else None)

    if prune and has_pending:
        _prune_pending(root, report)
    return report
