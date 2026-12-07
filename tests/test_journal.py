"""Tests for the on-disk intent journal and recovery under library.lock."""

import errno
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

from skill_crib import journal, rules
from skill_crib.journal import (
    JournalError,
    JournalNamedCaseError,
    advance_phase,
    cleanup_completed,
    list_journals,
    prepare_journal,
    read_journal,
    recover_journal,
    validate_journal,
)
from skill_crib.state import LibraryState

EXAMPLES = Path(__file__).parents[1] / "contracts" / "examples" / "intent-journal"
SOURCE = "example"
PREVIOUS = "a" * 64
EXPECTED = "b" * 64
EXTERNAL = "c" * 64
OLD = b"original content"
NEW = b"intended content"
THIRD_PARTY = b"third-party content"


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    return root, LibraryState(root, root=tmp_path / "state")


def file_state(data, mode="100644"):
    return {"mode": mode, "sha256": hashlib.sha256(data).hexdigest()}


def owned_entry(*items):
    entry = {
        "owned_paths": [
            {"path": path, **state, "origin": "imported"}
            for path, state in items
        ],
    }
    return entry, rules.lock_entry_sha256(entry)


def write_file(path, data, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


def tree_snapshot(root):
    if not root.exists():
        return None
    return {
        item.relative_to(root).as_posix(): None if item.is_dir() else item.read_bytes()
        for item in root.rglob("*")
    }


def distinct_collision_pair(directory: Path) -> tuple[str, str]:
    with tempfile.TemporaryDirectory(dir=directory) as probe_name:
        probe_dir = Path(probe_name)
        for owned, created in (
            ("Drop.md", "drop.md"),
            ("ß.md", "ss.md"),
            ("café.md", "cafe\u0301.md"),
        ):
            assert rules.collision_key(owned) == rules.collision_key(created)
            probe = probe_dir / created
            probe.write_bytes(b"probe")
            try:
                if not (probe_dir / owned).exists():
                    return owned, created
            finally:
                probe.unlink()
    pytest.skip("filesystem aliases collision-key pairs")


def plan(path, action, before=None, after=None):
    return {"path": path, "action": action, "expected_before": before, "expected_after": after}


def record(*writes, operation="build", directories=(), save_move=False):
    result = {
        "schema_version": 1,
        "operation": operation,
        "operation_id": uuid4().hex,
        "source": SOURCE,
        "destination": "vendor/new",
        "manifest_id": "d" * 64 if operation == "build" else None,
        "previous_lock_entry_sha256": PREVIOUS,
        "expected_lock_entry_sha256": None if operation == "remove" else EXPECTED,
        "phase": "prepared",
        "planned_writes": list(writes),
        "created_directories": list(directories),
        "before_images": [
            {"path": write["path"], **write["expected_before"]}
            for write in writes
            if write["action"] in ("delete", "replace") or (write["action"] == "move" and save_move)
        ],
    }
    if operation == "relocate":
        result["source_destination"] = "vendor/old"
    else:
        result["discard"] = False
    return result


def entry_path(state, source=SOURCE):
    return state.library_dir / "journal" / f"src-{source}.json"


def image_dir(state, source=SOURCE):
    return entry_path(state, source).with_suffix(".before")


def start(state, document):
    prepare_journal(state, document)
    advance_phase(state, document["source"], "writing")


def assert_clean(state, source=SOURCE):
    assert read_journal(state, source) is None
    assert not image_dir(state, source).exists()
    assert recover_journal(state, source, None) == "absent"


def assert_named_case(error, case, relative, workspace):
    root, state = workspace
    assert error.exit_code == 5
    assert error.case == case
    assert error.path == relative
    assert repr(relative) in str(error)
    assert str(root) not in str(error)
    assert str(state.root) not in str(error)


@pytest.mark.parametrize(
    "example",
    [pytest.param(path, id=path.stem) for path in sorted(EXAMPLES.rglob("*.json"))],
)
def test_every_contract_example(workspace, example):
    _, state = workspace
    data = example.read_bytes()
    document = json.loads(data)
    source = document["source"]
    write_file(entry_path(state, source), data)
    if example.name.startswith("valid-"):
        assert validate_journal(document) == document
        assert read_journal(state, source) == document
    else:
        assert example.name.startswith("invalid-")
        with pytest.raises(JournalError):
            validate_journal(document)
        with pytest.raises(JournalError):
            read_journal(state, source)


@pytest.mark.parametrize(
    "number,valid",
    [
        pytest.param(b"1", True, id="integer"),
        pytest.param(b"1.000", True, id="decimal"),
        pytest.param(b"10e-1", True, id="exponent"),
        pytest.param(b"1.00000000000000000000000001", False, id="rounded"),
        pytest.param(b"true", False, id="boolean"),
        pytest.param(b'"1"', False, id="string"),
        pytest.param(b"NaN", False, id="nan"),
    ],
)
def test_exact_schema_version(workspace, number, valid):
    _, state = workspace
    raw = json.dumps(record()).encode().replace(b'"schema_version": 1', b'"schema_version": ' + number)
    write_file(entry_path(state), raw)
    if valid:
        assert type(read_journal(state, SOURCE)["schema_version"]) is int
    else:
        with pytest.raises(JournalError):
            read_journal(state, SOURCE)


@pytest.mark.parametrize(
    "prefix",
    [
        pytest.param(b"\xef\xbb\xbf", id="bom"),
        pytest.param(b"\xff", id="utf8"),
        pytest.param(b'{"schema_version": 1, ', id="duplicate"),
    ],
)
def test_reader_rejects_invalid_encoding_or_duplicate_key(workspace, prefix):
    _, state = workspace
    raw = json.dumps(record()).encode()
    if prefix.startswith(b"{"):
        raw = raw[1:]
    write_file(entry_path(state), prefix + raw)
    with pytest.raises(JournalError, match="invalid intent journal"):
        read_journal(state, SOURCE)


def test_reader_size_limit_is_inclusive(workspace):
    _, state = workspace
    raw = json.dumps(record()).encode()
    path = entry_path(state)
    write_file(path, raw + b" " * (journal.MAX_JOURNAL_BYTES - len(raw)))
    assert read_journal(state, SOURCE) == json.loads(raw)
    with path.open("ab") as handle:
        handle.write(b" ")
    with pytest.raises(JournalError, match="invalid intent journal"):
        read_journal(state, SOURCE)


def test_writer_limit_refuses_before_writing_state(workspace, monkeypatch):
    _, state = workspace
    monkeypatch.setattr(journal, "MAX_JOURNAL_BYTES", 128)
    with pytest.raises(JournalError, match="too large"):
        prepare_journal(state, record())
    assert not state.root.exists()


@pytest.mark.parametrize(
    "timestamp",
    [
        pytest.param("2025-02-29T10:00:00Z", id="day"),
        pytest.param("2024-01-01T24:00:00Z", id="hour"),
        pytest.param("2024-01-01T10:00:00+00:00", id="offset"),
        pytest.param("2024-01-01T10:00:00Z\n", id="newline"),
    ],
)
def test_recovery_timestamp_format(timestamp):
    document = record()
    document["phase"] = "rolling_back"
    document["recovery"] = {"started_at": timestamp, "restored_paths": [], "removed_paths": []}
    with pytest.raises(JournalError):
        validate_journal(document)


def test_readonly_scan_independent_sources(workspace):
    _, state = workspace
    assert list_journals(state) == {}
    assert not state.root.exists()

    prepared = prepare_journal(state, record())
    other = {**record(), "source": "other"}
    prepare_journal(state, other)
    advance_phase(state, "other", "writing")
    advance_phase(state, "other", "published")
    completed = advance_phase(state, "other", "completed")
    write_file(entry_path(state, "bad"), json.dumps(other).encode())
    write_file(entry_path(state).parent / ".in-progress.tmp", b"partial")
    write_file(image_dir(state) / file_state(OLD)["sha256"], OLD)

    entries = list_journals(state)
    assert list(entries) == ["bad", SOURCE, "other"]
    assert isinstance(entries["bad"], JournalError)
    assert entries["bad"].exit_code == 5
    assert entries[SOURCE] == prepared
    assert entries["other"] == completed
    assert entry_path(state, "other").exists()
    assert image_dir(state).is_dir()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO")
def test_reader_refuses_non_regular_file_without_waiting(workspace):
    _, state = workspace
    path = entry_path(state)
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    with pytest.raises(JournalError, match="journal/src-example.json"):
        read_journal(state, SOURCE)


def make_link(path, target, *, directory=False):
    try:
        path.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError):
        pytest.skip("symlinks unavailable")


def test_checks_state_targets_before_using_journal(workspace):
    root, state = workspace
    target = root / "outside-journal"
    target.mkdir()
    entry_path(state).parent.parent.mkdir(parents=True)
    make_link(entry_path(state).parent, target, directory=True)

    for inspect in (lambda: read_journal(state, SOURCE), lambda: list_journals(state),
                    lambda: prepare_journal(state, record())):
        with pytest.raises(JournalError, match="state path is inside the library") as caught:
            inspect()
        assert str(root) not in str(caught.value)
    assert list(target.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_private_permissions_and_shared_before_image(workspace):
    root, state = workspace
    dest = root / "vendor/new"
    write_file(dest / "exec", OLD, 0o755)
    write_file(dest / "plain", OLD)
    document = record(
        plan("exec", "delete", file_state(OLD, "100755")),
        plan("plain", "replace", file_state(OLD), file_state(NEW)),
    )
    previous_mask = os.umask(0)
    try:
        start(state, document)
    finally:
        os.umask(previous_mask)
    assert stat.S_IMODE(entry_path(state).parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(entry_path(state).stat().st_mode) == 0o600
    assert stat.S_IMODE(image_dir(state).stat().st_mode) == 0o700
    image, = image_dir(state).iterdir()
    assert image.name == file_state(OLD)["sha256"]
    assert image.read_bytes() == OLD
    assert stat.S_IMODE(image.stat().st_mode) == 0o600
    (dest / "exec").unlink()
    write_file(dest / "plain", NEW)
    assert recover_journal(state, SOURCE, PREVIOUS) == "before"
    assert (dest / "exec").read_bytes() == (dest / "plain").read_bytes() == OLD
    assert stat.S_IMODE((dest / "exec").stat().st_mode) == 0o755
    assert stat.S_IMODE((dest / "plain").stat().st_mode) == 0o644


@pytest.mark.parametrize(
    "crash",
    [
        pytest.param("absent", id="before-intent"),
        pytest.param("prepared", id="prepared"),
        pytest.param("writing", id="before-tree"),
        pytest.param("completed", id="completed"),
    ],
)
def test_recovery_without_pending_tree_changes(workspace, crash):
    root, state = workspace
    path = root / "vendor/new/a"
    write_file(path, OLD)
    document = record(plan("a", "replace", file_state(OLD), file_state(NEW)))
    if crash == "absent":
        assert recover_journal(state, SOURCE, PREVIOUS) == "absent"
    else:
        prepare_journal(state, document)
        if crash in ("writing", "completed"):
            advance_phase(state, SOURCE, "writing")
        if crash == "completed":
            write_file(path, NEW)
            advance_phase(state, SOURCE, "published")
            advance_phase(state, SOURCE, "completed")
        assert recover_journal(state, SOURCE, EXTERNAL if crash == "completed" else PREVIOUS) == (
            "completed" if crash == "completed" else "before"
        )
    assert path.read_bytes() == (NEW if crash == "completed" else OLD)
    assert_clean(state)


def test_cleanup_only_completed(workspace):
    _, state = workspace
    prepare_journal(state, record())
    with pytest.raises(JournalError, match="unfinished"):
        cleanup_completed(state, SOURCE)
    with pytest.raises(JournalError, match="phase transition"):
        advance_phase(state, SOURCE, "completed")
    advance_phase(state, SOURCE, "writing")
    advance_phase(state, SOURCE, "published")
    completed = advance_phase(state, SOURCE, "completed")
    assert "recovery" not in completed
    assert cleanup_completed(state, SOURCE)
    assert not cleanup_completed(state, SOURCE)


@pytest.mark.parametrize(
    "point,current,outcome",
    [
        pytest.param("during", PREVIOUS, "before", id="during-writes"),
        pytest.param("writing", PREVIOUS, "before", id="pre-publish"),
        pytest.param("writing", EXPECTED, "intended", id="post-publish"),
        pytest.param("published", EXPECTED, "intended", id="published"),
    ],
)
def test_recovery_outcome_for_build(workspace, point, current, outcome):
    root, state = workspace
    dest = root / "vendor/new"
    write_file(dest / "replace", OLD)
    write_file(dest / "delete", OLD)
    (dest / "existing").mkdir()
    document = record(
        plan("replace", "replace", file_state(OLD), file_state(NEW)),
        plan("delete", "delete", file_state(OLD)),
        plan("existing/new", "create", after=file_state(NEW)),
        plan("made/nested/new", "create", after=file_state(NEW)),
        directories=("vendor/new/made", "vendor/new/made/nested"),
    )
    start(state, document)
    write_file(dest / "replace", NEW)
    write_file(dest / "made/nested/new", NEW)
    if point != "during":
        (dest / "delete").unlink()
        write_file(dest / "existing/new", NEW)
    if point == "published":
        advance_phase(state, SOURCE, "published")

    assert recover_journal(state, SOURCE, current) == outcome
    if outcome == "before":
        assert (dest / "replace").read_bytes() == (dest / "delete").read_bytes() == OLD
        assert list((dest / "existing").iterdir()) == []
        assert not (dest / "made").exists()
    else:
        assert (dest / "replace").read_bytes() == (dest / "made/nested/new").read_bytes() == NEW
        assert (dest / "existing/new").read_bytes() == NEW
        assert not (dest / "delete").exists()
    assert_clean(state)


def test_first_build_rollback_with_absent_lock_record(workspace):
    root, state = workspace
    path = root / "vendor/new/a"
    document = record(
        plan("a", "create", after=file_state(NEW)),
        directories=("vendor", "vendor/new"),
    )
    document["previous_lock_entry_sha256"] = None
    start(state, document)
    write_file(path, NEW)
    assert recover_journal(state, SOURCE, None) == "before"
    assert not (root / "vendor").exists()
    assert_clean(state)


@pytest.mark.parametrize("published", [pytest.param(False, id="before"), pytest.param(True, id="after")])
def test_remove_and_pruned_original_parents(workspace, published):
    root, state = workspace
    path = root / "vendor/new/parent/a"
    write_file(path, OLD)
    document = record(plan("parent/a", "delete", file_state(OLD)), operation="remove")
    start(state, document)
    path.unlink()
    path.parent.rmdir()
    assert recover_journal(state, SOURCE, None if published else PREVIOUS) == (
        "intended" if published else "before"
    )
    if published:
        assert not path.exists()
    else:
        assert path.read_bytes() == OLD
    assert_clean(state)


@pytest.mark.parametrize(
    "point",
    [
        pytest.param("old", id="old-only"),
        pytest.param("both", id="both"),
        pytest.param("new", id="new-only"),
        pytest.param("image", id="image-only"),
        pytest.param("published", id="published"),
    ],
)
def test_relocate_recovers_both_physical_sides(workspace, point):
    root, state = workspace
    old = root / "vendor/old/guide/a"
    new = root / "vendor/new/guide/a"
    write_file(old, OLD)
    write_file(old.parent / "unowned", THIRD_PARTY)
    original = file_state(OLD)
    document = record(
        plan("guide/a", "move", original, original),
        operation="relocate",
        directories=("vendor/new", "vendor/new/guide"),
        save_move=point == "image",
    )
    start(state, document)
    if point in ("both", "new", "published"):
        write_file(new, OLD)
    if point in ("new", "image", "published"):
        old.unlink()

    current = EXPECTED if point == "published" else PREVIOUS
    assert recover_journal(state, SOURCE, current) == ("intended" if point == "published" else "before")
    if point == "published":
        assert new.read_bytes() == OLD
        assert not old.exists()
    else:
        assert old.read_bytes() == OLD
        assert not new.parent.parent.exists()
    assert (old.parent / "unowned").read_bytes() == THIRD_PARTY
    assert_clean(state)


def test_published_relocate_ignores_build_only_owned_path_verification(workspace):
    root, state = workspace
    old = root / "vendor/old/guide/a"
    new = root / "vendor/new/guide/a"
    write_file(old, OLD)
    original = file_state(OLD)
    entry, digest = owned_entry(("missing.md", file_state(THIRD_PARTY)))
    document = record(plan("guide/a", "move", original, original), operation="relocate")
    document["expected_lock_entry_sha256"] = digest
    prepare_journal(state, document)
    advance_phase(state, SOURCE, "writing")
    write_file(new, OLD)
    old.unlink()
    advance_phase(state, SOURCE, "published")

    assert recover_journal(state, SOURCE, digest, current_lock_entry=entry) == "intended"
    assert new.read_bytes() == OLD
    assert not old.exists()
    assert_clean(state)


def convert_setup(workspace, *, prepared=False):
    root, state = workspace
    original = root / "vendor/new/a"
    child = original / "inner/child"
    write_file(original, OLD)
    document = record(
        plan("a", "delete", file_state(OLD)),
        plan("a/inner/child", "create", after=file_state(NEW)),
        directories=("vendor/new/a", "vendor/new/a/inner"),
    )
    prepare_journal(state, document)
    if not prepared:
        advance_phase(state, SOURCE, "writing")
    return original, child


@pytest.mark.parametrize(
    "point",
    [
        pytest.param("prepared", id="prepared"),
        pytest.param("original", id="original-file"),
        pytest.param("missing", id="deleted-file"),
        pytest.param("directory", id="empty-directory"),
        pytest.param("child", id="child-written"),
        pytest.param("published", id="published"),
    ],
)
def test_file_to_directory_recovery(workspace, point):
    _, state = workspace
    original, child = convert_setup(workspace, prepared=point == "prepared")
    if point not in ("prepared", "original"):
        original.unlink()
    if point == "directory":
        child.parent.mkdir(parents=True)
    if point in ("child", "published"):
        write_file(child, NEW)

    if point == "published":
        assert recover_journal(state, SOURCE, EXPECTED) == "intended"
        assert child.read_bytes() == NEW
    else:
        assert recover_journal(state, SOURCE, PREVIOUS) == "before"
        assert original.read_bytes() == OLD
    assert_clean(state)


def test_rollback_keeps_created_directory_with_unrelated_data(workspace):
    root, state = workspace
    dest = root / "vendor/new"
    (root / "vendor").mkdir()
    start(state, record(plan("a", "create", after=file_state(NEW)), directories=("vendor/new",)))
    write_file(dest / "a", NEW)
    write_file(dest / "unowned", THIRD_PARTY)
    assert recover_journal(state, SOURCE, PREVIOUS) == "before"
    assert not (dest / "a").exists()
    assert (dest / "unowned").read_bytes() == THIRD_PARTY
    assert_clean(state)


def test_third_party_file_blocks_directory_conversion_rollback(workspace):
    _, state = workspace
    original, child = convert_setup(workspace)
    original.unlink()
    write_file(child, NEW)
    write_file(original / "unowned", THIRD_PARTY)
    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, PREVIOUS)
    assert_named_case(caught.value, 1, "vendor/new/a/unowned", workspace)
    assert child.read_bytes() == NEW
    assert (original / "unowned").read_bytes() == THIRD_PARTY


def test_recovery_without_apply_discard_rejects_apply_temporary_before_transition(workspace):
    _, state = workspace
    original, child = convert_setup(workspace)
    original.unlink()
    child.parent.mkdir(parents=True)
    token = uuid4().hex
    temporary = child.parent / f".apply-{token}.tmp"
    write_file(temporary, NEW)
    document = read_journal(state, SOURCE)
    stage = journal._Stage("vendor/new/a/inner/child", token)
    journal._ApplyFiles(state, SOURCE).write_stage(document, stage)
    before = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, PREVIOUS, discard_apply_stage=None)

    assert_named_case(caught.value, 1, f"vendor/new/a/inner/.apply-{token}.tmp", workspace)
    assert entry_path(state).read_bytes() == before
    assert read_journal(state, SOURCE)["phase"] == "writing"
    assert temporary.read_bytes() == NEW
    assert not child.exists()


def test_recovery_refuses_ownership_entry_with_different_digest(workspace):
    root, state = workspace
    path = root / "vendor/new/a"
    write_file(path, OLD)
    document = record(plan("a", "replace", file_state(OLD), file_state(NEW)))
    prepare_journal(state, document)
    entry = {"owned_paths": [{"path": "a", **file_state(OLD), "origin": "imported"}]}

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, PREVIOUS, current_lock_entry=entry)

    assert_named_case(caught.value, 1, "sources.lock.json", workspace)
    assert read_journal(state, SOURCE) == document
    assert path.read_bytes() == OLD


@pytest.mark.parametrize("changed", [pytest.param(False, id="empty-plan"), pytest.param(True, id="replace")])
@pytest.mark.parametrize(
    "phase", [pytest.param(phase, id=phase) for phase in ("prepared", "writing", "rolling_back")]
)
def test_prepublish_recovery_allows_missing_owned_path_dropped_upstream(workspace, phase, changed):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    writes = []
    owned = [("drop.md", file_state(OLD))]
    if changed:
        write_file(dest / "changed.md", OLD)
        writes.append(plan("changed.md", "replace", file_state(OLD), file_state(NEW)))
        owned.append(("changed.md", file_state(OLD)))
    entry, digest = owned_entry(*owned)
    document = record(*writes)
    document["previous_lock_entry_sha256"] = digest
    prepare_journal(state, document)
    if phase != "prepared":
        advance_phase(state, SOURCE, "writing")
        if changed:
            write_file(dest / "changed.md", NEW)
    if phase == "rolling_back":
        advance_phase(state, SOURCE, "rolling_back")

    assert recover_journal(state, SOURCE, digest, current_lock_entry=entry) == "before"
    assert not (dest / "drop.md").exists()
    if changed:
        assert (dest / "changed.md").read_bytes() == OLD
    assert_clean(state)


def test_writing_recovery_allows_created_directory_at_dropped_owned_path(workspace):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry(("drop.md", file_state(OLD)))
    document = record(
        plan("drop.md/nested.md", "create", after=file_state(NEW)),
        directories=("vendor/new/drop.md",),
    )
    document["previous_lock_entry_sha256"] = digest
    prepare_journal(state, document)
    advance_phase(state, SOURCE, "writing")
    (dest / "drop.md").mkdir()

    assert recover_journal(state, SOURCE, digest, current_lock_entry=entry) == "before"
    assert not (dest / "drop.md").exists()
    assert_clean(state)


@pytest.mark.parametrize(
    "phase", [pytest.param(phase, id=phase) for phase in ("prepared", "writing", "rolling_back")]
)
def test_prepublish_recovery_allows_created_file_ancestor_of_dropped_owned_path(workspace, phase):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry(("sub.md/drop.md", file_state(OLD)))
    document = record(plan("sub.md", "create", after=file_state(NEW)))
    document["previous_lock_entry_sha256"] = digest
    prepare_journal(state, document)
    if phase != "prepared":
        advance_phase(state, SOURCE, "writing")
        write_file(dest / "sub.md", NEW)
    if phase == "rolling_back":
        advance_phase(state, SOURCE, "rolling_back")

    assert recover_journal(state, SOURCE, digest, current_lock_entry=entry) == "before"
    assert not (dest / "sub.md").exists()
    assert_clean(state)


def test_writing_recovery_allows_deep_created_file_ancestor_of_dropped_owned_path(workspace):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry(("a/b.md/drop.md", file_state(OLD)))
    document = record(
        plan("a/b.md", "create", after=file_state(NEW)),
        directories=("vendor/new/a",),
    )
    document["previous_lock_entry_sha256"] = digest
    start(state, document)
    write_file(dest / "a/b.md", NEW)

    assert recover_journal(state, SOURCE, digest, current_lock_entry=entry) == "before"
    assert not (dest / "a").exists()
    assert_clean(state)


def test_writing_recovery_allows_case_aliased_created_file_ancestor(workspace):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry(("Sub.md/drop.md", file_state(OLD)))
    document = record(plan("sub.md", "create", after=file_state(NEW)))
    document["previous_lock_entry_sha256"] = digest
    start(state, document)
    write_file(dest / "sub.md", NEW)

    assert recover_journal(state, SOURCE, digest, current_lock_entry=entry) == "before"
    assert not (dest / "sub.md").exists()
    assert_clean(state)


def test_writing_recovery_allows_distinct_collision_created_file_ancestor(workspace):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry(("ß.md/drop.md", file_state(OLD)))
    document = record(plan("ss.md", "create", after=file_state(NEW)))
    document["previous_lock_entry_sha256"] = digest
    start(state, document)
    write_file(dest / "ss.md", NEW)

    assert recover_journal(state, SOURCE, digest, current_lock_entry=entry) == "before"
    assert not (dest / "ss.md").exists()
    assert_clean(state)


@pytest.mark.parametrize("replacement", [pytest.param("directory", id="directory"), pytest.param("symlink", id="symlink")])
def test_writing_recovery_rejects_replacement_of_created_file_ancestor(workspace, replacement):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry(("sub.md/drop.md", file_state(OLD)))
    document = record(plan("sub.md", "create", after=file_state(NEW)))
    document["previous_lock_entry_sha256"] = digest
    start(state, document)
    blocked = dest / "sub.md"
    if replacement == "directory":
        blocked.mkdir()
    else:
        target = root.parent / "elsewhere"
        write_file(target, NEW)
        make_link(blocked, target)
    before = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, digest, current_lock_entry=entry)

    assert_named_case(caught.value, 1, "vendor/new/sub.md/drop.md", workspace)
    assert entry_path(state).read_bytes() == before
    assert read_journal(state, SOURCE)["phase"] == "writing"
    assert blocked.is_dir() or blocked.is_symlink()


@pytest.mark.parametrize("replacement", [pytest.param("file", id="file"), pytest.param("directory", id="directory")])
def test_writing_recovery_rejects_distinct_collision_file_ancestor(workspace, replacement):
    root, state = workspace
    owned, created = distinct_collision_pair(root.parent)
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry((f"{owned}/drop.md", file_state(OLD)))
    document = record(plan(created, "create", after=file_state(NEW)))
    document["previous_lock_entry_sha256"] = digest
    start(state, document)
    write_file(dest / created, NEW)
    distinct = dest / owned
    if replacement == "file":
        write_file(distinct, THIRD_PARTY)
    else:
        distinct.mkdir()
    before = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, digest, current_lock_entry=entry)

    assert_named_case(caught.value, 1, f"vendor/new/{owned}/drop.md", workspace)
    assert entry_path(state).read_bytes() == before
    assert read_journal(state, SOURCE)["phase"] == "writing"
    assert (dest / created).read_bytes() == NEW
    if replacement == "file":
        assert distinct.read_bytes() == THIRD_PARTY
    else:
        assert distinct.is_dir()


def test_writing_recovery_rejects_created_file_ancestor_when_samestat_is_false(workspace, monkeypatch):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry(("Sub.md/drop.md", file_state(OLD)))
    document = record(plan("sub.md", "create", after=file_state(NEW)))
    document["previous_lock_entry_sha256"] = digest
    start(state, document)
    write_file(dest / "sub.md", NEW)
    write_file(dest / "Sub.md", THIRD_PARTY)
    tree_before = tree_snapshot(root)
    journal_before = entry_path(state).read_bytes()
    monkeypatch.setattr(os.path, "samestat", lambda *_: False)

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, digest, current_lock_entry=entry)

    assert_named_case(caught.value, 1, "vendor/new/Sub.md/drop.md", workspace)
    assert tree_snapshot(root) == tree_before
    assert entry_path(state).read_bytes() == journal_before
    assert read_journal(state, SOURCE)["phase"] == "writing"


def test_writing_recovery_rejects_created_file_ancestor_when_created_file_is_absent(workspace, monkeypatch):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry(("Sub.md/drop.md", file_state(OLD)))
    document = record(plan("sub.md", "create", after=file_state(NEW)))
    document["previous_lock_entry_sha256"] = digest
    start(state, document)
    write_file(dest / "Sub.md", THIRD_PARTY)
    real_inspect = journal._Tree.inspect

    def inspect(tree, relative):
        if relative == "vendor/new/sub.md":
            return None
        return real_inspect(tree, relative)

    monkeypatch.setattr(journal._Tree, "inspect", inspect)
    with journal._Tree.open(root, document) as tree:
        assert tree.inspect("vendor/new/sub.md") is None
        info = tree.inspect("vendor/new/Sub.md")
        assert info is not None and stat.S_ISREG(info.st_mode)
    tree_before = tree_snapshot(root)
    journal_before = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, digest, current_lock_entry=entry)

    assert_named_case(caught.value, 1, "vendor/new/Sub.md/drop.md", workspace)
    assert tree_snapshot(root) == tree_before
    assert entry_path(state).read_bytes() == journal_before
    assert read_journal(state, SOURCE)["phase"] == "writing"


@pytest.mark.parametrize("owned,created", [
    pytest.param("ß.md", "ss.md", id="distinct-collision"),
    pytest.param("Drop.md", "drop.md", id="case-alias"),
])
def test_writing_recovery_allows_created_directory_alias_when_missing_or_same(workspace, owned, created):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry((owned, file_state(OLD)))
    document = record(
        plan(f"{created}/nested.md", "create", after=file_state(NEW)),
        directories=(f"vendor/new/{created}",),
    )
    document["previous_lock_entry_sha256"] = digest
    start(state, document)
    (dest / created).mkdir()

    assert recover_journal(state, SOURCE, digest, current_lock_entry=entry) == "before"
    assert not (dest / created).exists()
    assert_clean(state)


@pytest.mark.parametrize("phase", [pytest.param("writing", id="writing"), pytest.param("rolling_back", id="rolling-back")])
def test_writing_recovery_rejects_distinct_created_directory_collision_alias(workspace, phase):
    root, state = workspace
    owned, created = distinct_collision_pair(root.parent)
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry((owned, file_state(OLD)))
    document = record(
        plan(f"{created}/nested.md", "create", after=file_state(NEW)),
        directories=(f"vendor/new/{created}",),
    )
    document["previous_lock_entry_sha256"] = digest
    start(state, document)
    write_file(dest / created / "nested.md", NEW)
    if phase == "rolling_back":
        advance_phase(state, SOURCE, "rolling_back")
    (dest / owned).mkdir()
    before = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, digest, current_lock_entry=entry)

    assert_named_case(caught.value, 1, f"vendor/new/{owned}", workspace)
    assert entry_path(state).read_bytes() == before
    assert read_journal(state, SOURCE)["phase"] == phase
    assert (dest / created / "nested.md").read_bytes() == NEW
    assert (dest / owned).is_dir()


@pytest.mark.parametrize("phase", [pytest.param("writing", id="writing"), pytest.param("rolling_back", id="rolling-back")])
def test_writing_recovery_rejects_created_directory_alias_when_samestat_is_false(workspace, monkeypatch, phase):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry(("Drop.md", file_state(OLD)))
    document = record(
        plan("drop.md/nested.md", "create", after=file_state(NEW)),
        directories=("vendor/new/drop.md",),
    )
    document["previous_lock_entry_sha256"] = digest
    start(state, document)
    write_file(dest / "drop.md/nested.md", NEW)
    try:
        (dest / "Drop.md").mkdir()
    except FileExistsError:
        pass
    if phase == "rolling_back":
        advance_phase(state, SOURCE, "rolling_back")
    tree_before = tree_snapshot(root)
    journal_before = entry_path(state).read_bytes()
    monkeypatch.setattr(os.path, "samestat", lambda *_: False)

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, digest, current_lock_entry=entry)

    assert_named_case(caught.value, 1, "vendor/new/Drop.md", workspace)
    assert tree_snapshot(root) == tree_before
    assert entry_path(state).read_bytes() == journal_before
    assert read_journal(state, SOURCE)["phase"] == phase


@pytest.mark.parametrize("phase", [pytest.param("writing", id="writing"), pytest.param("rolling_back", id="rolling-back")])
def test_writing_recovery_rejects_created_directory_alias_when_created_directory_is_absent(
    workspace, monkeypatch, phase,
):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry(("Drop.md", file_state(OLD)))
    document = record(
        plan("drop.md/nested.md", "create", after=file_state(NEW)),
        directories=("vendor/new/drop.md",),
    )
    document["previous_lock_entry_sha256"] = digest
    start(state, document)
    (dest / "Drop.md").mkdir()
    if phase == "rolling_back":
        advance_phase(state, SOURCE, "rolling_back")
    real_inspect = journal._Tree.inspect

    def inspect(tree, relative):
        if relative == "vendor/new/drop.md":
            return None
        return real_inspect(tree, relative)

    monkeypatch.setattr(journal._Tree, "inspect", inspect)
    with journal._Tree.open(root, document) as tree:
        assert tree.inspect("vendor/new/drop.md") is None
        info = tree.inspect("vendor/new/Drop.md")
        assert info is not None and stat.S_ISDIR(info.st_mode)
    tree_before = tree_snapshot(root)
    journal_before = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, digest, current_lock_entry=entry)

    assert_named_case(caught.value, 1, "vendor/new/Drop.md", workspace)
    assert tree_snapshot(root) == tree_before
    assert entry_path(state).read_bytes() == journal_before
    assert read_journal(state, SOURCE)["phase"] == phase


@pytest.mark.parametrize(
    "replacement",
    [pytest.param("file", id="file"), pytest.param("directory", id="directory"), pytest.param("symlink", id="symlink")],
)
def test_prepublish_recovery_rejects_replacement_at_dropped_owned_path(workspace, replacement):
    root, state = workspace
    dest = root / "vendor/new"
    dest.mkdir(parents=True)
    entry, digest = owned_entry(("drop.md", file_state(OLD)))
    document = record()
    document["previous_lock_entry_sha256"] = digest
    prepare_journal(state, document)
    advance_phase(state, SOURCE, "writing")
    dropped = dest / "drop.md"
    if replacement == "file":
        write_file(dropped, THIRD_PARTY)
    elif replacement == "directory":
        dropped.mkdir()
    else:
        target = root.parent / "elsewhere"
        write_file(target, NEW)
        make_link(dropped, target)
    before = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, digest, current_lock_entry=entry)

    assert_named_case(caught.value, 1, "vendor/new/drop.md", workspace)
    assert entry_path(state).read_bytes() == before
    assert read_journal(state, SOURCE)["phase"] == "writing"


@pytest.mark.parametrize(
    "phase", [pytest.param(phase, id=phase) for phase in ("prepared", "writing", "published", "rolling_back")]
)
def test_named_case_one_external_lock_change_preserves_state(workspace, phase):
    root, state = workspace
    path = root / "vendor/new/a"
    write_file(path, OLD)
    prepare_journal(state, record(plan("a", "replace", file_state(OLD), file_state(NEW))))
    if phase != "prepared":
        advance_phase(state, SOURCE, "writing")
        write_file(path, NEW)
    if phase in ("published", "rolling_back"):
        advance_phase(state, SOURCE, phase)
    before = entry_path(state).read_bytes()
    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, EXTERNAL)
    assert_named_case(caught.value, 1, "sources.lock.json", workspace)
    assert entry_path(state).read_bytes() == before
    assert (image_dir(state) / file_state(OLD)["sha256"]).read_bytes() == OLD
    assert path.read_bytes() == (OLD if phase == "prepared" else NEW)


@pytest.mark.parametrize(
    "current", [pytest.param(PREVIOUS, id="rollback"), pytest.param(EXPECTED, id="forward")]
)
def test_named_case_one_external_tree_change_preserves_all_paths(workspace, current):
    root, state = workspace
    dest = root / "vendor/new"
    write_file(dest / "edit", OLD)
    start(state, record(
        plan("added", "create", after=file_state(NEW)),
        plan("edit", "replace", file_state(OLD), file_state(NEW)),
    ))
    write_file(dest / "added", NEW)
    write_file(dest / "edit", THIRD_PARTY)

    for _ in range(2):
        with pytest.raises(JournalNamedCaseError) as caught:
            recover_journal(state, SOURCE, current)
        assert_named_case(caught.value, 1, "vendor/new/edit", workspace)
        assert (dest / "added").read_bytes() == NEW
        assert (dest / "edit").read_bytes() == THIRD_PARTY
        assert entry_path(state).exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable bit")
def test_named_case_one_unexpected_executable_bit(workspace):
    root, state = workspace
    path = root / "vendor/new/a"
    write_file(path, OLD)
    start(state, record(plan("a", "replace", file_state(OLD), file_state(NEW))))
    write_file(path, NEW, 0o755)
    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, PREVIOUS)
    assert_named_case(caught.value, 1, "vendor/new/a", workspace)
    assert path.read_bytes() == NEW
    assert path.stat().st_mode & stat.S_IXUSR


def test_named_case_one_does_not_traverse_third_party_link(workspace):
    root, state = workspace
    dest = root / "vendor/new"
    first = dest / "nested/a"
    write_file(first, OLD)
    start(state, record(plan("nested/a", "replace", file_state(OLD), file_state(NEW))))
    elsewhere = root.parent / "elsewhere"
    first.parent.rename(elsewhere)
    link = dest / "nested"
    make_link(link, elsewhere, directory=True)
    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, PREVIOUS)
    assert_named_case(caught.value, 1, "vendor/new/nested/a", workspace)
    assert (elsewhere / "a").read_bytes() == OLD
    assert link.is_symlink()


@pytest.mark.parametrize(
    "damage", [pytest.param("missing", id="missing"), pytest.param("corrupt", id="corrupt")]
)
def test_named_case_two_checks_all_images_before_mutation(workspace, damage):
    root, state = workspace
    dest = root / "vendor/new"
    write_file(dest / "edit", OLD)
    write_file(dest / "delete", NEW)
    start(state, record(
        plan("added", "create", after=file_state(OLD)),
        plan("edit", "replace", file_state(OLD), file_state(NEW)),
        plan("delete", "delete", file_state(NEW)),
    ))
    write_file(dest / "added", OLD)
    write_file(dest / "edit", NEW)
    (dest / "delete").unlink()
    image = image_dir(state) / file_state(NEW)["sha256"]
    if damage == "missing":
        image.unlink()
    else:
        image.write_bytes(THIRD_PARTY)

    for _ in range(2):
        with pytest.raises(JournalNamedCaseError) as caught:
            recover_journal(state, SOURCE, PREVIOUS)
        assert_named_case(caught.value, 2, "vendor/new/delete", workspace)
        assert (dest / "edit").read_bytes() == NEW
        assert (dest / "added").read_bytes() == OLD
        assert not (dest / "delete").exists()
        assert read_journal(state, SOURCE)["phase"] == "writing"


def crash_during_rollback(workspace, original, staging):
    root, state = workspace
    code = """
import os
import sys
from pathlib import Path

from skill_crib import journal
from skill_crib.state import LibraryState

root, state_root, original, source, current, staging = sys.argv[1:]
replace = os.replace

def crash_before_tree_replace(staged, destination, **kwargs):
    if Path(destination) == Path(original) or (
        kwargs.get("dst_dir_fd") is not None and destination == Path(original).name
    ):
        if os.name == "posix":
            assert kwargs["src_dir_fd"] is not None
            assert kwargs["dst_dir_fd"] is not None
        os._exit(81)
    replace(staged, destination, **kwargs)

def crash_during_stage_copy(source, target, digest):
    target.write(source.read(4))
    target.flush()
    os._exit(81)

if staging == "partial":
    journal._copy = crash_during_stage_copy
else:
    journal.os.replace = crash_before_tree_replace
journal.recover_journal(LibraryState(root, root=state_root), source, current)
"""
    crash = subprocess.run(
        [sys.executable, "-c", code, str(root), str(state.root), str(original), SOURCE, PREVIOUS, staging],
        check=False,
    )
    assert crash.returncode == 81


@pytest.mark.parametrize("staging", [pytest.param("partial", id="partial"), pytest.param("ready", id="ready")])
def test_interrupted_rollback_restarts_after_staged_restore_and_completion(workspace, monkeypatch, staging):
    _, state = workspace
    original, child = convert_setup(workspace)
    original.unlink()
    write_file(child, NEW)
    crash_during_rollback(workspace, original, staging)
    assert not child.exists()
    assert not original.exists()
    scratch, = original.parent.iterdir()
    if staging == "partial":
        assert (scratch / "pending").read_bytes() == OLD[:4]
        assert not (scratch / "content").exists()
    else:
        assert (scratch / "content").read_bytes() == OLD
    document = read_journal(state, SOURCE)
    assert document["phase"] == "rolling_back"
    assert document["recovery"]["removed_paths"] == ["a/inner/child"]

    replace = os.replace

    def crash_before_completion(staged, destination, **kwargs):
        if Path(destination) == entry_path(state):
            persisted = json.loads(Path(staged).read_bytes())
            if persisted["phase"] == "completed":
                raise KeyboardInterrupt
        replace(staged, destination, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(journal.os, "replace", crash_before_completion)
        with pytest.raises(KeyboardInterrupt):
            recover_journal(state, SOURCE, PREVIOUS)
    assert list(original.parent.iterdir()) == [original]
    assert original.read_bytes() == OLD
    assert read_journal(state, SOURCE)["recovery"]["restored_paths"] == ["a"]

    assert recover_journal(state, SOURCE, PREVIOUS) == "before"
    assert original.read_bytes() == OLD
    assert_clean(state)


def test_rollback_preserves_modified_sealed_content_and_journal(workspace):
    _, state = workspace
    original, child = convert_setup(workspace)
    original.unlink()
    write_file(child, NEW)
    crash_during_rollback(workspace, original, "ready")
    scratch, = original.parent.iterdir()
    staged = scratch / "content"
    assert staged.read_bytes() == OLD
    # Even a valid prefix is evidence of an edit after content was sealed.
    staged.write_bytes(OLD[:4])
    before = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, PREVIOUS)

    assert_named_case(caught.value, 1, "vendor/new/a", workspace)
    assert staged.read_bytes() == OLD[:4]
    assert entry_path(state).read_bytes() == before
    assert not original.exists()


@pytest.mark.parametrize("operation", [pytest.param("build", id="image"), pytest.param("relocate", id="move")])
def test_rollback_preserves_pending_edited_in_place(workspace, operation):
    root, state = workspace
    if operation == "build":
        original, child = convert_setup(workspace)
        original.unlink()
        write_file(child, NEW)
        relative = "vendor/new/a"
    else:
        relative = "vendor/old/a"
        original = root / relative
        destination = root / "vendor/new/a"
        write_file(original, OLD)
        start(state, record(plan("a", "move", file_state(OLD), file_state(OLD)), operation="relocate"))
        write_file(destination, OLD)
        original.unlink()
    crash_during_rollback(workspace, original, "partial")
    scratch, = original.parent.iterdir()
    pending = scratch / "pending"
    identity = pending.stat()
    assert pending.read_bytes() == OLD[:4]
    edited = THIRD_PARTY[:4]
    with pending.open("r+b") as handle:
        handle.write(edited)
    assert os.path.samestat(identity, pending.stat())
    before = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, PREVIOUS)

    assert_named_case(caught.value, 1, relative, workspace)
    assert pending.read_bytes() == edited
    assert entry_path(state).read_bytes() == before
    assert not original.exists()

    pending.write_bytes(OLD[:4])
    assert recover_journal(state, SOURCE, PREVIOUS) == "before"
    assert original.read_bytes() == OLD
    assert_clean(state)


def test_refused_atomic_write_has_fixed_diagnostic_and_keeps_entry(workspace, monkeypatch):
    root, state = workspace
    prepare_journal(state, record())
    before = entry_path(state).read_bytes()

    def refuse(*_):
        raise PermissionError(f"private OS diagnostic at {root}")

    with monkeypatch.context() as patch:
        patch.setattr(journal.os, "replace", refuse)
        with pytest.raises(JournalError) as caught:
            advance_phase(state, SOURCE, "writing")
    assert caught.value.exit_code == 5
    assert "journal/src-example.json" in str(caught.value)
    assert str(root) not in str(caught.value)
    assert "private OS diagnostic" not in str(caught.value)
    assert entry_path(state).read_bytes() == before
    assert recover_journal(state, SOURCE, PREVIOUS) == "before"


@pytest.mark.parametrize(
    "phase", [pytest.param("writing", id="writing"), pytest.param("completed", id="completed")]
)
def test_recovery_refuses_retargeted_library_root(workspace, phase):
    root, state = workspace
    other = root.parent / "other-library"
    alias = root.parent / "library-alias"
    make_link(alias, root, directory=True)
    state = LibraryState(alias, root=state.root)
    relative = Path("vendor/new/a")
    write_file(root / relative, OLD)
    start(state, record(plan("a", "replace", file_state(OLD), file_state(NEW))))
    write_file(root / relative, NEW)
    if phase == "completed":
        advance_phase(state, SOURCE, "published")
        advance_phase(state, SOURCE, "completed")
    write_file(other / relative, NEW)
    alias.unlink()
    make_link(alias, other, directory=True)
    entry = entry_path(state).read_bytes()

    with pytest.raises(JournalError, match="library identity changed") as caught:
        recover_journal(state, SOURCE, PREVIOUS)

    assert caught.value.exit_code == 5
    assert str(alias) not in str(caught.value)
    assert (root / relative).read_bytes() == (other / relative).read_bytes() == NEW
    assert entry_path(state).read_bytes() == entry


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptors")
def test_ancestor_open_cannot_follow_link_swapped_in_after_stat(workspace, monkeypatch):
    root, state = workspace
    path = root / "vendor/new/nested/a"
    outside = root.parent / "outside"
    write_file(path, OLD)
    start(state, record(plan("nested/a", "replace", file_state(OLD), file_state(NEW))))
    write_file(path, NEW)
    write_file(outside / path.name, NEW)
    original_open = os.open
    swapped = False

    def swap_at_open(name, flags, *args, **kwargs):
        nonlocal swapped
        if name == "nested" and kwargs.get("dir_fd") is not None and not swapped:
            assert flags & os.O_DIRECTORY
            assert flags & os.O_NOFOLLOW
            swapped = True
            path.parent.rename(path.parent.with_name("detached"))
            make_link(path.parent, outside, directory=True)
        return original_open(name, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(journal.os, "open", swap_at_open)
        with pytest.raises(JournalError, match="vendor/new/nested/a"):
            recover_journal(state, SOURCE, PREVIOUS)
    assert swapped
    assert (outside / "a").read_bytes() == NEW
    assert entry_path(state).exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptors")
@pytest.mark.parametrize("action", [pytest.param("unlink", id="unlink"), pytest.param("rmdir", id="rmdir")])
def test_tree_removal_keeps_parent_descriptor_through_syscall(workspace, monkeypatch, action):
    root, state = workspace
    dest = root / "vendor/new"
    path = dest / "nested/a"
    dest.mkdir(parents=True)
    start(state, record(plan("nested/a", "create", after=file_state(NEW)),
                        directories=("vendor/new/nested",)))
    write_file(path, NEW)

    victim = path if action == "unlink" else path.parent
    outside = root.parent / "outside"
    if action == "unlink":
        write_file(outside / victim.name, NEW)
    else:
        (outside / victim.name).mkdir(parents=True)
    original_remove = getattr(os, action)
    swapped = False

    def swap_at_remove(name, *args, **kwargs):
        nonlocal swapped
        if Path(name).name == victim.name and not swapped:
            assert name == victim.name
            assert kwargs.get("dir_fd") is not None
            swapped = True
            victim.parent.rename(victim.parent.with_name("detached"))
            make_link(victim.parent, outside, directory=True)
        return original_remove(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(journal.os, action, swap_at_remove)
        with pytest.raises(JournalNamedCaseError, match="vendor/new/nested"):
            recover_journal(state, SOURCE, PREVIOUS)
    assert swapped
    assert (outside / victim.name).exists()
    assert entry_path(state).exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptors")
@pytest.mark.parametrize("operation", [pytest.param("open", id="open"), pytest.param("directory", id="directory")])
@pytest.mark.parametrize(
    "scenario",
    [pytest.param("before-close", id="before-close"), pytest.param("after-close", id="after-close"),
     pytest.param("after-close-reuse", id="after-close-reuse")],
)
def test_keyboard_interrupt_during_directory_fd_handoff(workspace, monkeypatch, operation, scenario):
    import fcntl

    root, _ = workspace
    write_file(root / "vendor/new/a", OLD)
    document = record()
    open_file, close = os.open, os.close
    reuse = root.parent / "reused-descriptor"
    reuse.write_bytes(b"reused")
    opened = []
    interrupted = False
    reused_fd = None

    def record_open(*args, **kwargs):
        fd = open_file(*args, **kwargs)
        opened.append(fd)
        return fd

    def interrupt_close(fd):
        nonlocal interrupted, reused_fd
        if len(opened) >= 2 and fd == opened[-2] and not interrupted:
            interrupted = True
            if scenario != "before-close":
                close(fd)
                if scenario == "after-close-reuse":
                    reused_fd = open_file(reuse, os.O_RDONLY)
                    assert reused_fd == fd
            raise KeyboardInterrupt
        close(fd)

    try:
        if operation == "open":
            with monkeypatch.context() as patch:
                patch.setattr(os, "open", record_open)
                patch.setattr(os, "close", interrupt_close)
                with pytest.raises(KeyboardInterrupt):
                    with journal._Tree.open(root, document):
                        pass
        else:
            with journal._Tree.open(root, document) as tree:
                with monkeypatch.context() as patch:
                    patch.setattr(os, "open", record_open)
                    patch.setattr(os, "close", interrupt_close)
                    with pytest.raises(KeyboardInterrupt):
                        with tree.directory("vendor/new"):
                            pass

        assert interrupted and len(opened) == 2
        if reused_fd is None:
            for fd in opened:
                with pytest.raises(OSError) as caught:
                    fcntl.fcntl(fd, fcntl.F_GETFD)
                assert caught.value.errno == errno.EBADF
        else:
            assert reused_fd == opened[0]
            assert fcntl.fcntl(reused_fd, fcntl.F_GETFD) >= 0
            assert stat.S_ISREG(os.fstat(reused_fd).st_mode)
            assert os.read(reused_fd, 1) == b"r"
            with pytest.raises(OSError) as caught:
                fcntl.fcntl(opened[1], fcntl.F_GETFD)
            assert caught.value.errno == errno.EBADF
    finally:
        if reused_fd is not None:
            try:
                close(reused_fd)
            except OSError:
                pass


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptors")
@pytest.mark.parametrize("relative", [pytest.param("vendor", id="one-part"), pytest.param("vendor/new", id="two-parts")])
def test_keyboard_interrupt_during_directory_constructor_closes_child_fds(workspace, monkeypatch, relative):
    import fcntl

    root, _ = workspace
    write_file(root / "vendor/new/a", OLD)
    with journal._Tree.open(root, record()) as tree:
        assert tree.root.fd is not None
        root_fd = tree.root.fd
        open_file = os.open
        opened = []

        def record_open(*args, **kwargs):
            fd = open_file(*args, **kwargs)
            opened.append(fd)
            return fd

        def interrupt_directory(path, fd):
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", record_open)
            patch.setattr(journal, "_Directory", interrupt_directory)
            with pytest.raises(KeyboardInterrupt):
                with tree.directory(relative):
                    pass

        assert len(opened) == len(relative.split("/"))
        for fd in opened:
            with pytest.raises(OSError) as caught:
                fcntl.fcntl(fd, fcntl.F_GETFD)
            assert caught.value.errno == errno.EBADF
        assert fcntl.fcntl(root_fd, fcntl.F_GETFD) >= 0


def test_prepared_requires_expected_before_even_when_tree_matches_expected_after(workspace):
    root, state = workspace
    path = root / "vendor/new/a"
    write_file(path, OLD)
    prepare_journal(state, record(plan("a", "replace", file_state(OLD), file_state(NEW))))
    write_file(path, NEW)
    entry = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, PREVIOUS)

    assert_named_case(caught.value, 1, "vendor/new/a", workspace)
    assert path.read_bytes() == NEW
    assert entry_path(state).read_bytes() == entry
    assert (image_dir(state) / file_state(OLD)["sha256"]).read_bytes() == OLD


def test_prepared_preserves_an_unexpected_planned_directory(workspace):
    root, state = workspace
    relative = "vendor/new/nested"
    directory = root / relative
    directory.parent.mkdir(parents=True)
    prepare_journal(state, record(
        plan("nested/a", "create", after=file_state(NEW)), directories=(relative,),
    ))
    directory.mkdir()
    before = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, PREVIOUS)

    assert_named_case(caught.value, 1, relative, workspace)
    assert directory.is_dir()
    assert list(directory.iterdir()) == []
    assert entry_path(state).read_bytes() == before


@pytest.mark.parametrize(
    "phase,digest",
    [
        pytest.param("prepared", PREVIOUS, id="prepared"),
        pytest.param("writing", EXPECTED, id="post-publish"),
        pytest.param("published", EXPECTED, id="published"),
        pytest.param("rolling_back", PREVIOUS, id="rolling-back"),
    ],
)
@pytest.mark.parametrize(
    "damage", [pytest.param("missing", id="missing"), pytest.param("corrupt", id="corrupt")]
)
def test_unfinished_recovery_requires_images_even_when_tree_already_agrees(workspace, phase, digest, damage):
    root, state = workspace
    path = root / "vendor/new/a"
    write_file(path, OLD)
    prepare_journal(state, record(plan("a", "replace", file_state(OLD), file_state(NEW))))
    if phase != "prepared":
        advance_phase(state, SOURCE, "writing")
    if phase in ("published", "rolling_back"):
        advance_phase(state, SOURCE, phase)
    content = NEW if digest == EXPECTED else OLD
    write_file(path, content)
    image = image_dir(state) / file_state(OLD)["sha256"]
    if damage == "missing":
        image.unlink()
    else:
        image.write_bytes(THIRD_PARTY)
    entry = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, digest)

    assert_named_case(caught.value, 2, "vendor/new/a", workspace)
    assert path.read_bytes() == content
    assert entry_path(state).read_bytes() == entry


@pytest.mark.parametrize(
    "operation,action,progress,location",
    [
        pytest.param("build", "create", "removed_paths", "new", id="created"),
        pytest.param("build", "replace", "restored_paths", "new", id="replaced"),
        pytest.param("relocate", "move", "removed_paths", "new", id="move-dest"),
        pytest.param("relocate", "move", "restored_paths", "old", id="move-source"),
    ],
)
def test_checkpoint_requires_recorded_paths_to_stay_rolled_back(workspace, operation, action, progress, location):
    root, state = workspace
    path = root / f"vendor/{location}/a"
    (root / "vendor/new").mkdir(parents=True)
    if action in ("replace", "move"):
        write_file(path if action == "replace" else root / "vendor/old/a", OLD)
    before = None if action == "create" else file_state(OLD)
    after = file_state(OLD if action == "move" else NEW)
    start(state, record(plan("a", action, before, after), operation=operation))
    rolled_back = advance_phase(state, SOURCE, "rolling_back")
    rolled_back["recovery"][progress] = ["a"]
    entry_path(state).write_text(json.dumps(rolled_back), encoding="utf-8")
    if action == "move" and location == "old":
        path.unlink()
        write_file(root / "vendor/new/a", OLD)
    else:
        write_file(path, OLD if action == "move" else NEW)
    entry = entry_path(state).read_bytes()

    with pytest.raises(JournalNamedCaseError) as caught:
        recover_journal(state, SOURCE, PREVIOUS)

    assert_named_case(caught.value, 1, f"vendor/{location}/a", workspace)
    assert entry_path(state).read_bytes() == entry
    if location == "old":
        assert not path.exists()
        assert (root / "vendor/new/a").read_bytes() == OLD
    else:
        assert path.read_bytes() == (OLD if action == "move" else NEW)


@pytest.mark.parametrize(
    "part",
    [pytest.param(part, id=part) for part in ("root", "libraries", "key", "journal", "before")],
)
def test_journal_refuses_symlinked_state_ancestors(workspace, part):
    root, state = workspace
    path = root / "vendor/new/a"
    write_file(path, OLD)
    start(state, record(plan("a", "replace", file_state(OLD), file_state(NEW))))
    ancestor = {
        "root": state.root,
        "libraries": state.library_dir.parent,
        "key": state.library_dir,
        "journal": entry_path(state).parent,
        "before": image_dir(state),
    }[part]
    relocated = root.parent / "relocated-state"
    entry = entry_path(state).read_bytes()
    ancestor.rename(relocated)
    make_link(ancestor, relocated, directory=True)

    if part != "before":
        with pytest.raises(JournalError):
            list_journals(state)
    with pytest.raises(JournalError):
        recover_journal(state, SOURCE, PREVIOUS)

    assert entry_path(state).read_bytes() == entry
    assert (image_dir(state) / file_state(OLD)["sha256"]).read_bytes() == OLD
    assert path.read_bytes() == OLD


def test_journal_refuses_redirection_above_state_root(workspace):
    root, _ = workspace
    parent = root.parent / "state-parent"
    state = LibraryState(root, root=parent / "state")
    path = root / "vendor/new/a"
    write_file(path, OLD)
    start(state, record(plan("a", "replace", file_state(OLD), file_state(NEW))))
    advance_phase(state, SOURCE, "published")
    advance_phase(state, SOURCE, "completed")
    entry = entry_path(state).read_bytes()
    relocated = parent.with_name("relocated-parent")
    parent.rename(relocated)
    make_link(parent, relocated, directory=True)
    assert not state.root.is_symlink()

    operations = (
        lambda: read_journal(state, SOURCE),
        lambda: list_journals(state),
        lambda: cleanup_completed(state, SOURCE),
        lambda: recover_journal(state, SOURCE, EXPECTED),
    )
    for operation in operations:
        with pytest.raises(JournalError, match="journal state root changed") as caught:
            operation()
        assert caught.value.exit_code == 5
        assert str(state.root) not in str(caught.value)
    assert entry_path(state).read_bytes() == entry
    assert (image_dir(state) / file_state(OLD)["sha256"]).read_bytes() == OLD


def test_completed_cleanup_only_deletes_recorded_images(workspace):
    root, state = workspace
    path = root / "vendor/new/a"
    write_file(path, OLD)
    start(state, record(plan("a", "replace", file_state(OLD), file_state(NEW))))
    write_file(path, NEW)
    advance_phase(state, SOURCE, "published")
    advance_phase(state, SOURCE, "completed")
    before = image_dir(state)
    unrelated = before / file_state(THIRD_PARTY)["sha256"]
    write_file(unrelated, THIRD_PARTY)
    write_file(before / "notes.txt", b"untracked data")

    assert cleanup_completed(state, SOURCE)
    assert sorted(child.name for child in before.iterdir()) == [unrelated.name, "notes.txt"]
    assert unrelated.read_bytes() == THIRD_PARTY
    assert (before / "notes.txt").read_bytes() == b"untracked data"
    assert read_journal(state, SOURCE) is None


def test_prepared_cleanup_can_resume_after_dropping_an_image(workspace, monkeypatch):
    root, state = workspace
    path = root / "vendor/new/a"
    write_file(path, OLD)
    prepare_journal(state, record(plan("a", "replace", file_state(OLD), file_state(NEW))))
    image = image_dir(state) / file_state(OLD)["sha256"]
    unlink = os.unlink

    def crash_after_image_unlink(name, *args, **kwargs):
        unlink(name, *args, **kwargs)
        if Path(name) == image:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(journal.os, "unlink", crash_after_image_unlink)
        with pytest.raises(KeyboardInterrupt):
            recover_journal(state, SOURCE, PREVIOUS)
    assert read_journal(state, SOURCE)["phase"] == "completed"
    assert recover_journal(state, SOURCE, PREVIOUS) == "completed"
    assert path.read_bytes() == OLD
    assert_clean(state)


def test_rollback_preserves_empty_third_party_file_at_legacy_staging_name(workspace):
    root, state = workspace
    path = root / "vendor/new/a"
    write_file(path, OLD)
    document = record(plan("a", "replace", file_state(OLD), file_state(NEW)))
    start(state, document)
    write_file(path, NEW)
    digest = hashlib.sha256(b"vendor/new/a").hexdigest()
    third_party = path.parent / f'.rollback-{document["operation_id"]}-{digest}.tmp'
    write_file(third_party, b"")

    assert recover_journal(state, SOURCE, PREVIOUS) == "before"
    assert path.read_bytes() == OLD
    assert third_party.read_bytes() == b""
    assert_clean(state)


def test_rolling_back_omits_optional_progress_at_byte_limit(workspace, monkeypatch):
    root, state = workspace
    path = root / "vendor/new/a"
    path.parent.mkdir(parents=True)
    document = record(plan("a", "create", after=file_state(NEW)))
    minimum = {**document, "phase": "rolling_back"}
    limit = len(json.dumps(minimum, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
    monkeypatch.setattr(journal, "MAX_JOURNAL_BYTES", limit)
    start(state, document)
    write_file(path, NEW)

    assert advance_phase(state, SOURCE, "rolling_back") == minimum
    assert len(entry_path(state).read_bytes()) == limit
    assert recover_journal(state, SOURCE, PREVIOUS) == "before"
    assert not path.exists()
    assert_clean(state)
