"""Stage 3 importer commands. CLI parsing and stream output belong to the caller."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO
from uuid import uuid4

from skill_crib import doctor, fetcher, journal, library_lock, lockfile, manifest, rules, sources
from skill_crib.catalog import escape_for_diagnostic as escape
from skill_crib.conflicts import destinations_overlap, plan_build
from skill_crib.library_lock import LibraryLock
from skill_crib.state import LibraryState, StateError


@dataclass(frozen=True)
class BuildOptions:
    dry_run: bool = False
    approve: tuple[str, ...] = ()
    by: str | None = None
    no_review: bool = False
    keep: bool = False
    deferred: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceOutcome:
    source_id: str
    status: str
    exit_code: int
    detail: str = ""
    locked_revision: str | None = None
    remote_revision: str | None = None


@dataclass
class CommandResult:
    exit_code: int = 0
    stdout_lines: list[str] = field(default_factory=list)
    stderr_lines: list[str] = field(default_factory=list)
    outcomes: list[SourceOutcome] = field(default_factory=list)

    def add(
        self,
        source: str,
        status: str,
        code: int,
        detail: str = "",
        *,
        locked_revision: str | None = None,
        remote_revision: str | None = None,
    ) -> None:
        self.outcomes.append(SourceOutcome(source, status, code, detail, locked_revision, remote_revision))
        suffix = f": {detail}" if detail else ""
        self.stdout_lines.append(f"{status}: source {escape(source)}{suffix}")


class _PreflightChanged(StateError):
    message = "preflight inputs changed while waiting for the library lock"


def validate_build_options(options: BuildOptions) -> None:
    """Raise a usage error on invalid combinations. Keep all approve occurrences."""
    if options.deferred:
        raise manifest.ManifestInputError("the requested build flag is deferred")
    if options.dry_run and (options.approve or options.no_review or options.keep or options.by is not None):
        raise manifest.ManifestInputError("--dry-run takes no modifiers")
    if len(options.approve) > 1 or (options.approve and (options.no_review or options.keep)):
        raise manifest.ManifestInputError("--approve can be given once, with optional --by")
    if options.by is not None and not options.approve:
        raise manifest.ManifestInputError("--by requires --approve")
    if options.approve:
        manifest.validate_approver(options.by)
        manifest._check_manifest_id(options.approve[0])


def aggregate_exit_code(codes: Iterable[int], *, check: bool = False) -> int:
    observed = set(codes)
    for code in (130, 7, 1, 5, 2, 4):
        if code in observed:
            return 6 if not check and code not in (130, 7) and 0 in observed else code
    return 3 if check and 3 in observed else 0


def _finish(result: CommandResult, *, check: bool = False, extra: Iterable[int] = ()) -> CommandResult:
    result.exit_code = aggregate_exit_code([*(item.exit_code for item in result.outcomes), *extra], check=check)
    return result


def _library(library: str | os.PathLike[str]) -> tuple[LibraryState, os.stat_result]:
    state = LibraryState(library)
    state.check_paths()
    state.read_config()
    try:
        root = fetcher._long_path(Path(state.resolved_path))
        info = root.lstat()
        if journal._is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise OSError
        with os.scandir(root) as entries:
            next(entries, None)
    except OSError:
        raise journal.JournalError("the library root is not a readable directory") from None
    return state, info


def _read_declarations(
    library: str | os.PathLike[str], sources_path: str | os.PathLike[str],
) -> sources.SourcesPreflight:
    if not os.fspath(library) or not os.fspath(sources_path):
        raise sources.SourcesInvalid("--library and --sources require paths")
    return sources.read_sources(sources_path, check_policy=False)


def _ownership(state: LibraryState, *, dry_run: bool = False) -> dict[str, Any] | None:
    try:
        return lockfile.read_lockfile(state) or {"schema_version": 1, "sources": []}
    except lockfile.LockFileUnusable:
        if dry_run:
            return None
        raise


def _ownership_snapshot(ownership: dict[str, Any] | None) -> bytes | None:
    return lockfile._serialize_lockfile(ownership) if ownership is not None else None


def _journal_detail(error: journal.JournalError) -> str:
    if isinstance(error, journal.JournalNamedCaseError):
        reason = "unexpected tree or ownership state" if error.case == 1 else "before-image is missing or damaged"
        return f'C10 journal named case {error.case}: {reason} at "{escape(error.path)}"'
    return f"C10 {error}"


def _error(
    result: CommandResult, source_id: str, error: Exception, *, check: bool = False,
    locked_revision: str | None = None,
) -> None:
    if isinstance(error, (manifest.ManifestInvalidated, fetcher.SourcePathRefused)):
        result.add(source_id, "refused-policy" if check else "refused", 2, str(error))
    elif isinstance(error, fetcher.RemoteFetchError):
        result.add(source_id, "remote-error", 4, str(error), locked_revision=locked_revision)
    elif isinstance(error, fetcher.InternalError):
        result.add(source_id, "internal-error", 7, str(error))
    elif isinstance(error, (journal.JournalError, StateError, OSError)):
        if isinstance(error, journal.JournalError):
            detail = _journal_detail(error)
        else:
            detail = str(error) if isinstance(error, StateError) else "cannot access local importer state"
        result.add(source_id, "local-state-error", 5, detail)
    else:
        raise error


_SOURCE_ERRORS = (
    manifest.ManifestInvalidated, fetcher.SourcePathRefused, fetcher.RemoteFetchError, fetcher.InternalError,
    journal.JournalError, StateError, OSError,
)


def _apply_stage(entry: journal._Entry, stage: journal._Stage) -> journal._Entry:
    return entry.sibling(f".apply-{stage.token}.tmp")


def _discard_apply_stage(state: LibraryState, tree: journal._Tree, prior_digest: str | None) -> None:
    intent = tree.document
    files = journal._ApplyFiles(state, intent["source"])
    stage = files.read_stage(intent)
    if stage is None:
        files.clear_stage()
        return
    if prior_digest != intent["previous_lock_entry_sha256"]:
        raise journal.JournalNamedCaseError(1, "sources.lock.json")
    target = next((target for target, _ in journal._targets(intent) if target.relative == stage.path), None)
    if target is None or target.after is None:
        raise journal.JournalError("cannot identify the interrupted publication's target")
    with tree.entry(target.relative) as entry:
        if entry is not None:
            _remove_stage(_apply_stage(entry, stage), stage, target.after["sha256"])
    files.clear_stage()


def _remove_stage(temporary: journal._Entry, stage: journal._Stage, digest: str) -> None:
    """Remove only the allocated scratch, even if dry-run has replaced the review."""
    if temporary.stat() is None:
        return
    try:
        with journal._open_regular(temporary) as handle:
            info = os.fstat(handle.fileno())
            if stage.identity is None:
                if info.st_size:
                    raise journal.JournalNamedCaseError(1, stage.path)
            elif (info.st_dev, info.st_ino) != stage.identity:
                raise journal.JournalNamedCaseError(1, stage.path)
            if stage.copy_identity is not None and hashlib.file_digest(handle, "sha256").hexdigest() != digest:
                raise journal.JournalNamedCaseError(1, stage.path)
    except OSError:
        raise journal.JournalNamedCaseError(1, stage.path) from None
    _retry_write(temporary.unlink)
    temporary.sync_parent()


def _retry_write(mutate: Callable[[], None]) -> None:
    for delay in (0.05, 0.1, 0.2, 0):
        try:
            mutate()
            return
        except OSError as error:
            if not delay or os.name != "nt" or getattr(error, "winerror", None) not in (5, 32):
                raise
            time.sleep(delay)


def _publish_file(
    tree: journal._Tree, files: journal._ApplyFiles, target: journal._Target, blob: journal._Entry,
) -> None:
    assert target.after is not None
    with tree.entry(target.relative) as entry:
        if entry is None or not journal._same_state(tree._file_state(entry, target.relative), target.before):
            raise journal.JournalNamedCaseError(1, target.relative)
        stage = journal._Stage(target.relative, uuid4().hex)
        temporary = _apply_stage(entry, stage)
        if temporary.stat() is not None:
            raise journal.JournalNamedCaseError(1, target.relative)
        files.write_stage(tree.document, stage)
        mode = 0o755 if target.after["mode"] == "100755" else 0o644
        digest = target.after["sha256"]

        def copy(handle: BinaryIO) -> None:
            nonlocal stage
            info = os.fstat(handle.fileno())
            stage = journal._Stage(stage.path, stage.token, (info.st_dev, info.st_ino))
            files.write_stage(tree.document, stage)
            with journal._open_regular(blob) as source:
                journal._copy(source, handle, digest)

        try:
            journal._write_new(temporary, copy, mode=mode)
        except FileExistsError:
            files.clear_stage()
            raise
        # Record when the file is sealed so recovery can also verify its bytes.
        files.write_stage(tree.document, journal._Stage(stage.path, stage.token, stage.identity, stage.identity))
        if not journal._same_state(tree._file_state(entry, target.relative), target.before):
            raise journal.JournalNamedCaseError(1, target.relative)
        _retry_write(lambda: temporary.replace(entry))
        entry.sync_parent()
        files.clear_stage()


def _apply(lock: LibraryLock, intent: journal.Journal, revision: str, updated: dict[str, Any]) -> None:
    state = lock.state
    source_id = intent["source"]
    journal.prepare_journal(state, intent)
    journal.advance_phase(state, source_id, "writing")
    root = journal._library_root(state, intent["destination"])
    files = journal._ApplyFiles(state, source_id)
    with journal._Tree.open(root, intent) as tree:
        for target, _ in journal._targets(intent):
            if target.action == "delete":
                with tree.entry(target.relative) as entry:
                    if entry is None or not journal._same_state(tree._file_state(entry, target.relative), target.before):
                        raise journal.JournalNamedCaseError(1, target.relative)
                    _retry_write(entry.unlink)
                    entry.sync_parent()
        for relative in intent["created_directories"]:
            with tree.entry(relative) as entry:
                if entry is None or entry.stat() is not None:
                    raise journal.JournalNamedCaseError(1, relative)
                entry.mkdir()
                entry.sync_parent()
        for target, _ in journal._targets(intent):
            if target.after is not None:
                blob = fetcher.review_blob_path(state, source_id, revision, target.after["sha256"])
                _publish_file(tree, files, target, journal._Entry(blob))

        lockfile.write_lockfile(lock, updated)
        journal.advance_phase(state, source_id, "published")
        journal.advance_phase(state, source_id, "completed")
        journal.cleanup_completed(state, source_id)


def _review(
    lock: LibraryLock, source: sources.Source, previous: manifest.ReviewManifest | None,
) -> tuple[manifest.ReviewManifest, fetcher.FetchResult]:
    source_path = source.get("source_path", ".")
    dotted = source.get("dotted_source_path", False)
    fetcher._check_source_path(source_path, dotted)
    revision, _ = fetcher.resolve_revision(source["url"], source.get("ref"))
    fetched = None
    source_id = source["id"]
    if previous is not None and (
        previous["source"], previous["revision"], previous["declaration"]["url"]
    ) == (source_id, revision, source["url"]):
        state = lock.state
        directory = fetcher.review_directory(state, source_id, revision)
        # The current manifest was read under this same library lock.
        verify = fetcher._verified_review if fetcher._check_state_paths(state, directory) else fetcher._restore_review
        entries = previous["entries"]
        text_files = verify(state, directory, source_id, revision, entries)
        if text_files is not None:
            fetched = fetcher._finish_fetch(directory, entries, text_files, source)
    if fetched is None:
        fetcher.inventory(source["url"], revision, source_path=source_path, dotted_source_path=dotted)
        fetched = fetcher.fetch_review(lock, source, revision, previous_manifest=previous)
    live = manifest.write_manifest(lock, manifest.create_manifest(source, revision, fetched))
    return live, fetched


def _cleanup(result: CommandResult, state: LibraryState, live: manifest.ReviewManifest) -> None:
    source_id, revision = live["source"], live["revision"]
    try:
        record = fetcher.read_fetch_record(state, source_id, revision)
        if record and record["status"] == "complete":
            # The doctor helper expects a path in the same form as state.root.
            directory = state.library_dir / "review" / f"{source_id}@{revision}"
            doctor._remove_tree(state, directory)
    except (OSError, StateError):
        result.stderr_lines.append(
            f"warning: source {escape(source_id)}: review cleanup failed. Run skill-crib doctor --prune."
        )


def _build_source(
    result: CommandResult, lock: LibraryLock, source: sources.Source, options: BuildOptions,
    ownership: dict[str, Any] | None,
) -> dict[str, Any] | None:
    source_id = source["id"]
    state = lock.state
    root = Path(state.resolved_path)
    previous = manifest.read_manifest(state, source_id)
    if options.dry_run:
        live, fetched = _review(lock, source, previous)
        changed = manifest.changed_manifest_fields(previous, live) if previous is not None else []
        if changed:
            result.stdout_lines.append(f"source {escape(source_id)}: invalidated fields {', '.join(changed)}")
        plan = plan_build(
            root, source, live, ownership,
            excluded_skills=fetched.excluded_skills, dangling_references=fetched.dangling_references,
        )
        result.stdout_lines.extend(plan.conflicts)
        _report_left(result, source_id, plan.left_in_place)
        selection = live["selection"]
        matched = [entry for entry in live["entries"] if entry["matched"]]
        summary = (
            f'{live["manifest_id"]}, matched files {len(matched)}, '
            f'imported {len(selection["imported"])}, omitted {len(selection["omitted"])}, '
            f'excluded skills {len(fetched.excluded_skills)}, dangling references {len(fetched.dangling_references)}'
        )
        result.add(source_id, "review", 0, summary)
        for entry in matched:
            checks = ", ".join(entry["matched"])
            result.stdout_lines.append(f'source {escape(source_id)}: matched "{escape(entry["path"])}" ({checks})')
        for path in fetched.excluded_skills:
            result.stdout_lines.append(f'source {escape(source_id)}: excluded skill "{escape(path)}"')
        for path in sorted({reference["file"] for reference in fetched.dangling_references}):
            result.stdout_lines.append(f'source {escape(source_id)}: dangling references in "{escape(path)}"')
        return ownership

    assert ownership is not None
    if previous is None:
        live, _ = _review(lock, source, None)
    else:
        live = previous
        changed = manifest.invalidation_fields(state, live, source, allow_applied=True)
        if changed:
            raise manifest.ManifestInvalidated(changed)
    if "approval" not in live and not options.no_review:
        result.add(source_id, "refused", 2, f'approval required for review {live["manifest_id"]}')
        return ownership

    old = next((entry for entry in ownership["sources"] if entry["id"] == source_id), {})
    revision = live["revision"]
    directory = fetcher.review_directory(state, source_id, revision)
    complete = fetcher._verified_review(state, directory, source_id, revision, live["entries"]) is not None
    if complete:
        excluded, dangling = fetcher._reports(live["entries"], live["selection"], source, directory)
    else:
        excluded, dangling = old.get("excluded_skills", []), old.get("dangling_references", [])
    plan = plan_build(
        root, source, live, ownership, excluded_skills=excluded, dangling_references=dangling,
        no_review=options.no_review,
    )
    if plan.conflicts:
        result.outcomes.append(SourceOutcome(source_id, "refused", 2))
        result.stdout_lines.extend(plan.conflicts)
        return ownership

    if plan.intent is not None:
        assert plan.entry is not None
        if not complete and (
            old.get("review", {}).get("manifest_id") != live["manifest_id"]
            or any(write["expected_after"] is not None for write in plan.intent["planned_writes"])
        ):
            raise manifest.ManifestUnusable(source_id)
        updated = {"schema_version": 1, "sources": sorted(
            [*(entry for entry in ownership["sources"] if entry["id"] != source_id), plan.entry],
            key=lambda entry: entry["id"],
        )}
        _apply(lock, plan.intent, revision, updated)
        ownership = updated

    _report_left(result, source_id, plan.left_in_place)
    if not options.keep:
        _cleanup(result, state, live)
    result.add(source_id, "imported" if plan.intent else "up-to-date", 0, f'review {live["manifest_id"]}')
    return ownership


def _report_left(result: CommandResult, source_id: str, paths: Iterable[str]) -> None:
    for path in paths:
        result.stdout_lines.append(f'source {escape(source_id)}: left in place "{escape(path)}"')


def _observe_journals(
    result: CommandResult, entries: dict[str, journal.Journal | journal.JournalError],
) -> dict[str, journal.JournalError]:
    errors = {}
    for source_id, entry in entries.items():
        if isinstance(entry, journal.JournalError):
            errors[source_id] = entry
        elif entry["phase"] != "completed":
            result.stdout_lines.append(f'source {escape(source_id)}: C10 unfinished journal ({entry["phase"]})')
    return errors


def _recover(
    result: CommandResult, state: LibraryState, entries: dict[str, journal.Journal | journal.JournalError],
    ownership: dict[str, Any],
) -> set[str]:
    locked = {entry["id"]: entry for entry in ownership["sources"]}
    failed = set()
    for source_id, entry in entries.items():
        try:
            if isinstance(entry, journal.JournalError):
                raise entry
            # An unpublished first import may lack an ownership record. A
            # later claim by another source still makes rollback unsafe.
            if entry["phase"] != "completed" and any(
                other_id != source_id and destinations_overlap(entry["destination"], other["destination"])
                for other_id, other in locked.items()
            ):
                raise journal.JournalNamedCaseError(1, "sources.lock.json")
            record = locked.get(source_id)
            digest = rules.lock_entry_sha256(record)
            build = entry["operation"] == "build"
            recovered = journal.recover_journal(
                state, source_id, digest, current_lock_entry=record,
                discard_apply_stage=(lambda tree: _discard_apply_stage(state, tree, digest)) if build else None,
            )
            details = {"before": "restored prior state", "intended": "closed published operation",
                       "completed": "cleaned completed journal"}
            if recovered in details:
                result.stdout_lines.append(f"source {escape(source_id)}: C10 {details[recovered]}")
        except (journal.JournalError, StateError, OSError) as error:
            _error(result, source_id, error)
            failed.add(source_id)
    return failed


def _run_locked(
    result: CommandResult, lock: LibraryLock, declarations: sources.SourcesPreflight, options: BuildOptions,
    ownership: dict[str, Any] | None,
) -> CommandResult:
    state = lock.state
    entries = journal.list_journals(state)
    if options.dry_run:
        failed = set()
        for source_id, error in _observe_journals(result, entries).items():
            _error(result, source_id, error)
            failed.add(source_id)
    else:
        assert ownership is not None
        failed = _recover(result, state, entries, ownership)
        declared = {source["id"] for source in declarations.sources}
        for entry in ownership["sources"]:
            if entry["id"] not in declared and entry["id"] not in failed:
                destination = escape(entry["destination"])
                result.add(entry["id"], "retained", 0, f'C8 ownership retained at "{destination}"')

    for source in declarations.sources:
        source_id = source["id"]
        if source_id in failed:
            continue
        refusal = declarations.policy_refusals.get(source_id)
        if refusal is not None:
            result.add(source_id, "refused", 2, refusal.reason)
            continue
        try:
            ownership = _build_source(result, lock, source, options, ownership)
        except _SOURCE_ERRORS as error:
            _error(result, source_id, error)
            # Lock replacement may have succeeded before a marker or journal step failed.
            if not options.dry_run:
                ownership = _ownership(state)
    return _finish(result)


def run_build(
    library: str | os.PathLike[str], sources_path: str | os.PathLike[str], options: BuildOptions = BuildOptions(),
) -> CommandResult:
    """Run a build mode, returning diagnostics without writing to caller streams."""
    result = CommandResult()
    try:
        validate_build_options(options)
        declarations = _read_declarations(library, sources_path)
        state, root_stat = _library(library)
        ownership = _ownership(state, dry_run=options.dry_run)
        ownership_snapshot = _ownership_snapshot(ownership)
        if ownership is None:
            result.stderr_lines.append("warning: C9 ownership lock is unusable")
        found = manifest.find_manifest(state, options.approve[0]) if options.approve else None
        temporary = state.prepare_registry_update()
    except (sources.SourcesInvalid, manifest.ManifestInputError) as error:
        return CommandResult(1, stderr_lines=[str(error)])
    except (StateError, journal.JournalError, OSError) as error:
        return _local_failure(result, error)
    except KeyboardInterrupt:
        return _interrupted(result)

    try:
        with library_lock.acquire_library_lock(state, command="build") as lock:
            current, current_stat = _library(library)
            if (current.canonical_identity != state.canonical_identity or current.root != state.root
                    or not os.path.samestat(root_stat, current_stat)
                    or _read_declarations(library, sources_path) != declarations):
                raise _PreflightChanged()
            ownership = _ownership(state, dry_run=options.dry_run)
            if _ownership_snapshot(ownership) != ownership_snapshot:
                raise _PreflightChanged()
            if found is not None:
                current_manifest = manifest.read_manifest(state, found["source"])
                if current_manifest is None or current_manifest["manifest_id"] != found["manifest_id"]:
                    raise manifest.ManifestUnusable(found["source"])
            state.register_library(temporary=temporary)
            if not options.dry_run:
                lockfile.ensure_lock_published_marker(lock)
            declarations = sources.SourcesPreflight(
                declarations.sources, sources.check_source_policies(declarations.sources),
            )
            if found is None:
                return _run_locked(result, lock, declarations, options, ownership)
            try:
                refusal = declarations.policy_refusals.get(found["source"])
                if refusal is not None:
                    result.add(found["source"], "refused", 2, refusal.reason)
                else:
                    approved = manifest.approve_manifest(
                        lock, options.approve[0], declarations.sources, by=options.by, expected_source=found["source"]
                    )
                    result.add(approved["source"], "approved", 0, approved["manifest_id"])
            except _SOURCE_ERRORS as error:
                _error(result, found["source"], error)
            return _finish(result)
    except (sources.SourcesInvalid, manifest.ManifestInputError):
        return _local_failure(result, _PreflightChanged())
    except (StateError, journal.JournalError, OSError) as error:
        return _local_failure(result, error)
    except KeyboardInterrupt:
        return _interrupted(result)


def _local_failure(result: CommandResult, error: Exception, *, check: bool = False) -> CommandResult:
    if isinstance(error, lockfile.LockFileUnusable):
        detail = f"C9 {error}"
    elif isinstance(error, StateError):
        detail = str(error)
    elif isinstance(error, journal.JournalError):
        detail = str(error)
    else:
        detail = "cannot access local importer state"
    result.stderr_lines.append(f"local-state-error: {detail}")
    return _finish(result, check=check, extra=(5,))


def _interrupted(result: CommandResult) -> CommandResult:
    result.exit_code = 130
    result.stderr_lines.append("interrupted")
    return result


def _check_journals(
    state: LibraryState, result: CommandResult,
) -> dict[str, journal.JournalError]:
    entries = journal.list_journals(state)
    unfinished = any(not isinstance(entry, journal.JournalError) and entry["phase"] != "completed"
                     for entry in entries.values())
    lock_path = state.library_dir / "library.lock"
    if unfinished and journal._Entry(lock_path).stat() is not None:
        deadline = time.monotonic() + library_lock.DEFAULT_LOCK_TIMEOUT
        delay = 0.05
        while library_lock.probe_library_lock(state):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _observe_journals(result, entries)
                raise library_lock.LibraryLockHeld()
            time.sleep(min(remaining, delay))
            delay = min(delay * 2, 0.25)
        entries = journal.list_journals(state)
    return _observe_journals(result, entries)


def run_check(library: str | os.PathLike[str], sources_path: str | os.PathLike[str]) -> CommandResult:
    """Check the declared remote revisions without writing library or importer state."""
    result = CommandResult()
    try:
        declarations = _read_declarations(library, sources_path)
        state, _ = _library(library)
        _ownership(state)  # Refuse C9 before inspecting journals.
        errors = _check_journals(state, result)
        ownership = _ownership(state)  # A writer may have finished before the journal scan.
        assert ownership is not None
        policy_refusals = sources.check_source_policies(declarations.sources)
        locked = {entry["id"]: entry for entry in ownership["sources"]}
        for source in declarations.sources:
            source_id = source["id"]
            record = locked.get(source_id)
            if source_id in errors:
                _error(result, source_id, errors.pop(source_id), check=True)
            elif source_id in policy_refusals:
                result.add(source_id, "refused-policy", 2, policy_refusals[source_id].reason)
            elif record is None or record["provenance"] != "imported":
                result.add(source_id, "not-imported", 3)
            else:
                try:
                    revision, _ = fetcher.resolve_revision(source["url"], source.get("ref"))
                except _SOURCE_ERRORS as error:
                    _error(result, source_id, error, check=True, locked_revision=record["revision"])
                else:
                    if revision == record["revision"]:
                        result.add(source_id, "up-to-date", 0, locked_revision=record["revision"], remote_revision=revision)
                    else:
                        result.add(source_id, "drift", 3, locked_revision=record["revision"], remote_revision=revision)
        for source_id, error in errors.items():
            result.stderr_lines.append(f"local-state-error: source {escape(source_id)}: {_journal_detail(error)}")
        return _finish(result, check=True, extra=(error.exit_code for error in errors.values()))
    except sources.SourcesInvalid as error:
        return CommandResult(1, stderr_lines=[str(error)])
    except (StateError, journal.JournalError, OSError) as error:
        return _local_failure(result, error, check=True)
    except KeyboardInterrupt:
        return _interrupted(result)
