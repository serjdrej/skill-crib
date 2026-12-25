"""Read-only diagnostics and lock-protected state cleanup through the CLI."""

import json
import os
import shutil
import stat
import subprocess
from contextlib import ExitStack, contextmanager
from pathlib import Path
from weakref import ref

import pytest

from library_builder import can_make_junctions, can_make_symlinks, make_junction, make_symlink

from skill_crib import catalog, cli, doctor, fetcher, index, journal, lexicon, rules, state
from skill_crib.library_lock import LibraryLock, LibraryLockHeld, acquire_library_lock, outer_lock_path
from test_catalog import fake_library
from test_cli import Watching, snapshot, writing_opens
from test_journal import OLD, entry_path, file_state, image_dir, plan, record, write_file
from test_lexicon import write_pack

EXAMPLES = Path(__file__).parents[1] / "contracts" / "examples"
REVISION = "a" * 40


@pytest.fixture
def library_state(tmp_path):
    library = tmp_path / "lib"
    skill = library / "one" / "SKILL.md"
    write_file(skill, b"---\nname: one\ndescription: a skill\n---\n# Body\n")
    return library, state.LibraryState(library)


def run(capsys, library=None, *args, expected):
    argv = ["doctor"]
    if library is not None:
        argv.extend(("--library", str(library)))
    assert cli.main([*argv, *args]) == expected
    return capsys.readouterr()


def assert_read_only(watch):
    assert writing_opens(watch["touched"]) == []
    assert {event for event, *_ in watch["touched"]} <= {"open", "os.scandir", "os.listdir"}


def test_read_only_missing_state_and_healthy_index(library_state, capsys):
    library, paths = library_state
    with Watching([library, paths.root]) as watch:
        result = run(capsys, library, expected=5)
    assert "index-missing" in result.out
    assert_read_only(watch)
    assert not paths.root.exists()

    index.build_index(library)
    before = snapshot(paths.root), snapshot(library)
    with Watching([library, paths.root]) as watch:
        result = run(capsys, library, expected=0)
    assert result.out == "skill-crib: doctor: healthy\n"
    assert_read_only(watch)
    assert (snapshot(paths.root), snapshot(library)) == before


@pytest.mark.parametrize(("change", "finding"), [
    ("modified", "index-stale"), ("added", "index-stale"), ("removed", "index-stale"),
    ("aliases", "index-stale"), ("lexicon", "index-stale"), ("invalid-index", "index-unavailable"),
    ("broken", "unavailable: one"), ("collision", "collision:"),
    ("unlisted", "unreadable-directory:"), ("grammar", "outside-grammar:"),
])
def test_catalog_and_index_findings(library_state, capsys, monkeypatch, change, finding):
    library, paths = library_state
    index.build_index(library)
    skill = library / "one" / "SKILL.md"
    args = ()
    if change == "modified":
        skill.write_bytes(skill.read_bytes() + b"\nnew body\n")
    elif change == "added":
        write_file(library / "two" / "SKILL.md", skill.read_bytes())
    elif change == "removed":
        skill.unlink()
    elif change == "aliases":
        paths.aliases_path.write_text('{"schema_version":1,"aliases":{"one":["extra name"]}}', encoding="utf-8")
    elif change == "lexicon":
        args = ("--lexicon", "en")
    elif change == "invalid-index":
        paths.index_path.write_bytes(b"invalid")
    elif change == "broken":
        skill.write_bytes(b"broken")
    elif change == "collision":
        content = skill.read_bytes()
        fake_library(
            monkeypatch,
            library,
            {
                "one": {"SKILL.md": content},
                "Straße": {"SKILL.md": content},
                "STRASSE": {"SKILL.md": content},
            },
        )
    elif change == "grammar":
        write_file(library / "SKILL.md", skill.read_bytes())
    else:
        blocked = library / "blocked"
        blocked.mkdir()
        scandir = catalog.os.scandir

        def cannot_list(path):
            if Path(path) == blocked:
                raise PermissionError
            return scandir(path)

        monkeypatch.setattr(catalog.os, "scandir", cannot_list)
    assert finding in run(capsys, library, *args, expected=5).out


def test_root_registry_and_pack_errors(library_state, capsys, monkeypatch):
    library, paths = library_state
    assert "library-unavailable" in run(capsys, library / "missing", expected=5).out
    assert "state path is inside the library" in run(capsys, paths.root.parent, expected=5).out
    assert "unknown language tag" in run(capsys, library, "--lexicon", "zz", expected=1).err
    index.build_index(library)
    paths.aliases_path.write_bytes(b"not JSON")
    assert "aliases-invalid" in run(capsys, library, expected=1).err
    paths.config_path.write_bytes(b"not JSON")
    assert "registry cannot be used" in run(capsys, expected=5).out
    assert "registry cannot be used" in run(capsys, library, expected=5).out
    paths.config_path.unlink()
    monkeypatch.setitem(lexicon._SHIPPED, "ru", "missing.json")
    result = run(capsys, library, expected=7)
    assert "internal error: BuiltinLexiconError" in result.err
    assert str(paths.root) not in result.err


def test_global_validates_custom_packs_even_with_a_selection(library_state, capsys):
    _, paths = library_state
    assert "healthy" in run(capsys, expected=0).out
    assert not paths.root.exists()
    write_file(paths.lexicons_dir / "xx.json", b"broken")
    assert "xx.json" in run(capsys, None, "--lexicon", "en", expected=1).err
    write_pack(paths.lexicons_dir / "xx.json", language="xx")
    assert "healthy" in run(capsys, None, "--lexicon", "xx", expected=0).out


def write_journal(paths, *, phase="writing", source="example", with_image=False):
    writes = [plan("one/SKILL.md", "delete", before=file_state(OLD))] if with_image else []
    document = record(*writes)
    document.update(phase=phase, source=source)
    journal.validate_journal(document)
    write_file(entry_path(paths, source), json.dumps(document).encode())
    if with_image:
        path = image_dir(paths, source) / file_state(OLD)["sha256"]
        write_file(path, OLD)
        return path


@pytest.mark.parametrize("held", [False, True], ids=["free", "held"])
def test_journal_status_matches_os_lock_without_recovery(library_state, capsys, held):
    library, paths = library_state
    index.build_index(library)
    write_journal(paths, with_image=True)

    def inspect():
        before = snapshot(paths.root), snapshot(library)
        with Watching([library, paths.root]) as watch:
            result = run(capsys, library, expected=5)
        line, = [line for line in result.out.splitlines() if "source=example" in line]
        assert "operation=build phase=writing" in line
        assert ("in-progress" if held else "interrupted") in line
        assert ("Named Case 1" in line) is not held
        assert "before-image damaged" not in result.out
        assert_read_only(watch)
        assert (snapshot(paths.root), snapshot(library)) == before

    if held:
        residue = review_dir(paths, ".fetch-active")
        with acquire_library_lock(paths, command="build"):
            inspect()
            before = snapshot(paths.root)
            assert "in-progress" in run(capsys, library, "--prune", expected=5).out
            assert residue.is_dir()
            assert snapshot(paths.root) == before
    else:
        inspect()


@pytest.mark.parametrize("damage", ["missing", "corrupt", "non-regular"])
def test_named_case_two(library_state, capsys, damage):
    library, paths = library_state
    index.build_index(library)
    image = write_journal(paths, with_image=True)
    if damage == "corrupt":
        image.write_bytes(b"wrong")
    else:
        image.unlink()
        if damage == "non-regular":
            image.mkdir()
    result = run(capsys, library, expected=5)
    assert "interrupted" in result.out
    assert "Named Case 2: before-image damaged for one/SKILL.md" in result.out


def test_corrupt_journal_and_unusable_lock(library_state, capsys):
    library, paths = library_state
    index.build_index(library)
    write_file(entry_path(paths), b"corrupt")
    assert "journal source=example: unusable" in run(capsys, library, expected=5).out
    lock = paths.library_dir / "library.lock"
    lock.unlink()
    lock.mkdir()
    residue = review_dir(paths, ".fetch-kept")
    result = run(capsys, library, "--prune", expected=5)
    assert "library.lock unusable" in result.out
    assert residue.exists() and entry_path(paths).exists()


def review_dir(paths, name, *, status=None, source="example", revision=REVISION):
    directory = paths.library_dir / "review" / name
    directory.mkdir(parents=True)
    if status is not None:
        document = {
            "schema_version": 1, "source": source, "revision": revision,
            "status": status, "started_at": "2026-10-01T00:00:00Z",
        }
        (directory / ".fetched.json").write_text(json.dumps(document), encoding="utf-8")
    return directory


def live_review(paths, *, source=None, gitlinks_only=False):
    source_file = EXAMPLES / "review-manifest" / "valid-unapproved.json"
    document = json.loads(source_file.read_bytes())
    if source is not None:
        document["source"] = source
    if gitlinks_only:
        document["entries"] = [entry for entry in document["entries"] if entry["mode"] == "160000"]
        document["selection"]["imported"] = []
        document["selection"]["omitted"] = [
            item for item in document["selection"]["omitted"] if item["path"] == "vendor/lib"
        ]
    source, revision = document["source"], document["revision"]
    manifest = paths.library_dir / "manifests" / f"src-{source}.json"
    directory = review_dir(paths, f"{source}@{revision}", source=source, revision=revision, status="complete")
    (directory / "blobs").mkdir()
    for entry in document["entries"]:
        matched = list(fetcher._metadata_matches(entry["path"], entry["mode"]))
        if "sha256" in entry:
            data = entry["path"].encode()
            entry.update(size=len(data), sha256=file_state(data)["sha256"])
            write_file(directory / "blobs" / entry["sha256"], data)
            if data.startswith(b"#!"):
                matched.append("shebang")
        entry["matched"] = matched
    document["manifest_id"] = rules.manifest_id(document)
    write_file(manifest, json.dumps(document).encode())
    return directory


def test_prune_removes_review_residue_and_completed_journal(library_state, capsys):
    library, paths = library_state
    index.build_index(library)
    protected = live_review(paths)
    source = protected.name.split("@")[0]
    removed = [review_dir(paths, ".fetch-old")]
    write_file(removed[0] / "readonly", b"must be removed", mode=stat.S_IREAD)
    for status in ("fetching", "failed", "complete", "missing", "corrupt"):
        removed.append(review_dir(paths, f"{status}@{REVISION}", source=status,
                                  status=None if status in ("missing", "corrupt") else status))
    write_file(removed[-1] / ".fetched.json", b"bad record")
    removed.append(review_dir(paths, f"{source}@{REVISION}", source=source, status="complete"))
    removed.append(review_dir(paths, f"example@{REVISION}", status="complete"))
    removed.append(review_dir(paths, ".previous-old", status="complete", source=source,
                              revision=protected.name.split("@")[1]))
    completed_image = write_journal(paths, phase="completed", with_image=True)
    forward = journal._ApplyFiles(paths, "example")
    write_file(forward.staging, b"completed staging residue")
    write_file(forward.staging_temporary, b"incomplete staging residue")
    assert "completed leftover" in run(capsys, library, expected=5).out
    before = snapshot(library)
    with Watching([library]) as watch:
        result = run(capsys, library, "--prune", expected=0)
    assert_read_only(watch)
    assert snapshot(library) == before
    assert "pruned completed leftover" in result.out
    assert not completed_image.exists() and not entry_path(paths).exists()
    assert not forward.staging.exists() and not forward.staging_temporary.exists()
    assert protected.is_dir() and all(not path.exists() for path in removed)
    assert "healthy" in run(capsys, library, expected=0).out


@pytest.mark.parametrize("unfinished", [False, True], ids=["missing-sibling", "unfinished-journal"])
def test_prune_protects_backups_and_journal(library_state, capsys, unfinished):
    library, paths = library_state
    index.build_index(library)
    backup = review_dir(paths, ".previous-old", status="complete")
    if unfinished:
        sibling = review_dir(paths, f"example@{REVISION}", status="complete")
        image = write_journal(paths, with_image=True)
    result = run(capsys, library, "--prune", expected=5)
    assert "backup residue kept" in result.out
    assert backup.is_dir()
    if unfinished:
        assert sibling.exists() and image.read_bytes() == OLD and entry_path(paths).is_file()


def test_prune_protects_complete_review_when_manifest_is_damaged(library_state, capsys):
    library, paths = library_state
    index.build_index(library)
    review = live_review(paths)
    source = review.name.split("@")[0]
    (paths.library_dir / "manifests" / f"src-{source}.json").write_bytes(b"broken")
    residue = review_dir(paths, ".fetch-residue")
    result = run(capsys, library, "--prune", expected=5)
    assert f"manifests/src-{source}.json: unusable" in result.out
    assert review.exists() and not residue.exists()


@pytest.mark.parametrize("damage", ["missing-blob", "changed-blob", "missing-manifest", "damaged-manifest"])
def test_prune_preserves_backup_without_verified_live_sibling(library_state, capsys, damage):
    library, paths = library_state
    index.build_index(library)
    sibling = live_review(paths)
    source, revision = sibling.name.split("@")
    backup = sibling.with_name(".previous-intact")
    shutil.copytree(sibling, backup)
    blob = next((sibling / "blobs").iterdir())
    manifest_path = paths.library_dir / "manifests" / f"src-{source}.json"
    if damage == "missing-blob":
        blob.unlink()
    elif damage == "changed-blob":
        blob.write_bytes(b"x" * blob.stat().st_size)
    elif damage == "missing-manifest":
        manifest_path.unlink()
    else:
        manifest_path.write_bytes(b"broken")
    before = snapshot(backup)
    result = run(capsys, library, "--prune", expected=5)
    assert "backup residue kept (no verified complete sibling)" in result.out
    assert sibling.is_dir() and snapshot(backup) == before


def test_prune_preserves_gitlink_backup_if_complete_sibling_has_no_blobs_directory(library_state, capsys):
    library, paths = library_state
    index.build_index(library)
    sibling = live_review(paths, gitlinks_only=True)
    backup = sibling.with_name(".previous-with-blobs")
    shutil.copytree(sibling, backup)
    (sibling / "blobs").rmdir()
    report = run(capsys, library, "--prune", expected=5).out
    assert "no verified complete sibling" in report
    assert (backup / "blobs").is_dir() and sibling.is_dir()


@pytest.mark.parametrize("disappears", [False, True])
def test_backup_check_rereads_only_one_live_manifest_and_releases_entries(library_state, capsys, monkeypatch, disappears):
    library, paths = library_state
    index.build_index(library)
    sibling = live_review(paths)
    live_review(paths, source="unrelated")
    source = sibling.name.split("@")[0]
    backups = [sibling.with_name(f".previous-{number}") for number in (1, 2)]
    for backup in backups:
        shutil.copytree(sibling, backup)
    original = doctor.manifest.read_manifest
    reads = []
    last_entries = None

    class Entries(list):
        pass

    def read(paths, source_id):
        nonlocal last_entries
        if last_entries is not None:
            assert last_entries() is None
        if disappears and source_id == source and source_id in reads:
            doctor.manifest.manifest_path(paths, source_id).unlink()
        reads.append(source_id)
        document = original(paths, source_id)
        if document is not None:
            document["entries"] = Entries(document["entries"])
            last_entries = ref(document["entries"])
        return document

    monkeypatch.setattr(doctor.manifest, "read_manifest", read)
    run(capsys, library, "--prune", expected=5 if disappears else 0)
    assert reads == [source, "unrelated", source]
    assert all(backup.exists() == disappears for backup in backups)


def test_prune_partial_failure_continues(library_state, capsys, monkeypatch):
    library, paths = library_state
    index.build_index(library)
    first = review_dir(paths, ".fetch-first")
    second = review_dir(paths, ".fetch-second")
    remove = doctor._remove_tree

    def fail_one(paths, directory):
        if directory == first:
            raise OSError("UPSTREAM SECRET")
        remove(paths, directory)

    monkeypatch.setattr(doctor, "_remove_tree", fail_one)
    result = run(capsys, library, "--prune", expected=5)
    assert ".fetch-first: prune failed" in result.out and ".fetch-second: pruned" in result.out
    assert first.exists() and not second.exists()
    assert "UPSTREAM SECRET" not in result.out + result.err


def test_completed_journal_cleanup_failure_does_not_block_an_eligible_backup(library_state, capsys, monkeypatch):
    library, paths = library_state
    index.build_index(library)
    write_journal(paths, phase="completed")
    sibling = live_review(paths)
    source, revision = sibling.name.split("@")
    backup = review_dir(paths, ".previous-leftover", status="complete", source=source, revision=revision)

    def fail_cleanup(*args):
        raise OSError

    monkeypatch.setattr(journal, "cleanup_completed", fail_cleanup)
    result = run(capsys, library, "--prune", expected=5)
    assert "phase=completed: prune failed" in result.out
    assert ".previous-leftover: pruned" in result.out
    assert not backup.exists() and sibling.exists()
    assert entry_path(paths).is_file()


def test_prune_refuses_link_inside_candidate(library_state, capsys):
    library, paths = library_state
    index.build_index(library)
    residue = review_dir(paths, ".fetch-with-link")
    linked = residue / "linked"
    if os.name == "nt":
        made = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(linked), str(library)], capture_output=True)
        if made.returncode:
            pytest.skip("junction creation unavailable")
    else:
        linked.symlink_to(library, target_is_directory=True)
    before = snapshot(library)
    with Watching([library]) as watch:
        result = run(capsys, library, "--prune", expected=5)
    assert ".fetch-with-link: prune failed" in result.out
    assert linked.exists() and snapshot(library) == before
    assert_read_only(watch)


def test_global_keeps_live_library_and_stray_state_and_removes_only_orphan(library_state, capsys, tmp_path):
    library, live = library_state
    index.build_index(library)
    old_library = tmp_path / "old"
    old_library.mkdir()
    index.build_index(old_library)
    orphan = state.LibraryState(old_library)
    old_library.rmdir()
    stray = live.library_dir.parent / "stray"
    write_file(stray / "keep", b"data")

    result = run(capsys, expected=5)
    assert f"{orphan.key}: orphaned" in result.out
    assert f"{live.key}: orphaned" not in result.out
    assert "libraries/stray: unregistered" in result.out
    result = run(capsys, None, "--prune", expected=5)
    assert f"{orphan.key}: orphaned library state pruned" in result.out
    assert not orphan.library_dir.exists() and (stray / "keep").read_bytes() == b"data"
    assert set(live.read_config()["libraries"]) == {live.key}


@pytest.mark.parametrize("unusable", [False, True], ids=["unfinished", "unusable"])
def test_global_keeps_orphans_with_unfinished_or_unreadable_journal(library_state, capsys, unusable):
    library, paths = library_state
    index.build_index(library)
    if unusable:
        write_file(paths.library_dir / "journal", b"not a directory")
    else:
        write_journal(paths, with_image=True)
    shutil.rmtree(library)
    assert "orphaned library state kept" in run(capsys, None, "--prune", expected=5).out
    assert paths.library_dir.is_dir() and paths.key in paths.read_config()["libraries"]


def test_global_uses_absolute_original_path_for_nfd_library(tmp_path, capsys):
    library = tmp_path / "cafe\u0301"
    library.mkdir()
    index.build_index(library)
    paths = state.LibraryState(library)
    assert os.fspath(library) != paths.canonical_identity
    assert "orphaned" not in run(capsys, expected=0).out


def test_global_finds_nfd_library_registered_by_relative_path(tmp_path, capsys, monkeypatch):
    library = tmp_path / "cafe\u0301"
    library.mkdir()
    monkeypatch.chdir(tmp_path)
    index.build_index(library.name)
    paths = state.LibraryState(library)
    record = paths.read_config()["libraries"][paths.key]
    assert record["original_path"] == library.name
    monkeypatch.chdir(library)
    for args in ((), ("--prune",)):
        assert "orphaned" not in run(capsys, None, *args, expected=0).out
        assert paths.index_path.is_file()
        assert paths.read_config()["libraries"][paths.key] == record


@pytest.mark.parametrize("failure", ["directory", "entry"])
def test_inaccessible_canonical_search_keeps_state(tmp_path, capsys, monkeypatch, failure):
    library = tmp_path / "gone"
    library.mkdir()
    monkeypatch.chdir(tmp_path)
    index.build_index(library.name)
    paths = state.LibraryState(library)
    library.rmdir()
    scandir = os.scandir

    class UnreadableEntry:
        name = library.name

        def is_dir(self):
            raise PermissionError("PRIVATE")

    @contextmanager
    def deny(path):
        if Path(path) == tmp_path:
            if failure == "directory":
                raise PermissionError("PRIVATE")
            yield iter([UnreadableEntry()])
        else:
            with scandir(path) as entries:
                yield entries

    monkeypatch.setattr(os, "scandir", deny)
    result = run(capsys, None, "--prune", expected=5)
    assert "registered library path or identity is unusable" in result.out
    assert "orphaned" not in result.out and "PRIVATE" not in result.out
    assert paths.index_path.is_file()


@pytest.mark.parametrize("damage", ["missing", "invalid", "inaccessible"])
def test_live_manifest_protects_review_with_unusable_fetch_record(library_state, capsys, monkeypatch, damage):
    library, paths = library_state
    index.build_index(library)
    review = live_review(paths)
    marker = review / ".fetched.json"
    if damage == "missing":
        marker.unlink()
    elif damage == "invalid":
        marker.write_bytes(b"malformed")
    else:
        open_regular = journal._open_regular

        @contextmanager
        def deny(entry):
            if Path(entry.name).name == marker.name:
                raise PermissionError("PRIVATE")
            with open_regular(entry) as handle:
                yield handle

        monkeypatch.setattr(journal, "_open_regular", deny)
    before = snapshot(review)
    result = run(capsys, library, "--prune", expected=5)
    assert review.name in result.out and "kept" in result.out
    assert "PRIVATE" not in result.out + result.err
    assert review.is_dir() and snapshot(review) == before


def test_backup_partial_failure_preserves_marker_and_sibling(library_state, capsys, monkeypatch):
    library, paths = library_state
    index.build_index(library)
    sibling = live_review(paths)
    source, revision = sibling.name.split("@")
    backup = review_dir(paths, ".previous-first", status="complete", source=source, revision=revision)
    write_file(backup / "a-first", b"removed")
    write_file(backup / "z-blocked", b"kept")
    marker = backup / ".fetched.json"
    before = snapshot(sibling)
    unlink = Path.unlink

    def fail_late(path, *args, **kwargs):
        if path.name == "z-blocked":
            raise PermissionError
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_late)
    for _ in range(2):
        assert ".previous-first: prune failed" in run(capsys, library, "--prune", expected=5).out
        assert not (backup / "a-first").exists() and marker.is_file()
        assert sibling.is_dir() and snapshot(sibling) == before
    marker.unlink()
    assert "no verified complete sibling" in run(capsys, library, "--prune", expected=5).out
    assert sibling.is_dir() and snapshot(sibling) == before


@pytest.mark.skipif(os.name != "nt", reason="Windows orphan lock handoff")
def test_outer_lock_blocks_writer_after_windows_inner_lock_closes(library_state, capsys, monkeypatch):
    library, paths = library_state
    index.build_index(library)
    shutil.rmtree(library)
    original = paths.index_path.read_bytes(), paths.config_path.read_bytes()

    close_inner = LibraryLock.close_inner
    attempts = []

    def release_then_race(lock):
        if lock._fd is not None:
            close_inner(lock)
            library.mkdir()
            with pytest.raises(LibraryLockHeld):
                with acquire_library_lock(paths, command="build", timeout=0):
                    write_journal(paths, with_image=True)
            attempts.append("blocked")

    monkeypatch.setattr(LibraryLock, "close_inner", release_then_race)
    result = run(capsys, None, "--prune", expected=5)
    assert attempts == ["blocked"]
    assert "cannot prune library state" in result.out
    assert (paths.index_path.read_bytes(), paths.config_path.read_bytes()) == original
    assert not entry_path(paths).exists()
    assert not list(paths.library_dir.parent.glob(".prune-*"))
    assert outer_lock_path(paths).read_bytes() == b""


def test_orphan_rename_failure_rolls_back_pending_record(library_state, capsys, monkeypatch):
    library, paths = library_state
    index.build_index(library)
    shutil.rmtree(library)
    original = paths.index_path.read_bytes(), paths.config_path.read_bytes()

    def fail_rename(source, target):
        assert doctor._read_pending(paths.root) == {Path(target).name: paths.key}
        with pytest.raises(LibraryLockHeld):
            with acquire_library_lock(paths, command="build", timeout=0):
                pytest.fail("writer entered before rename")
        raise PermissionError

    monkeypatch.setattr(os, "rename", fail_rename)
    assert "cannot prune library state" in run(capsys, None, "--prune", expected=5).out
    assert (paths.index_path.read_bytes(), paths.config_path.read_bytes()) == original
    assert not list(paths.library_dir.parent.glob(".prune-*"))


def test_global_prune_retries_detached_trash(library_state, capsys, monkeypatch):
    library, paths = library_state
    index.build_index(library)
    shutil.rmtree(library)
    remove = doctor.fetcher._rmtree

    def fail_trash(path):
        if path.name.startswith(".prune-"):
            raise OSError
        return remove(path)

    with monkeypatch.context() as patch:
        patch.setattr(doctor.fetcher, "_rmtree", fail_trash)
        assert "detached state prune failed" in run(capsys, None, "--prune", expected=5).out
    trash, = (path for path in paths.library_dir.parent.glob(".prune-*") if path.is_dir())
    assert doctor._read_pending(paths.root) == {trash.name: paths.key}
    assert not paths.library_dir.exists() and not paths.read_config()["libraries"]
    result = run(capsys, expected=5)
    assert "detached state left for pruning" in result.out and "unregistered" not in result.out
    assert "detached state pruned" in run(capsys, None, "--prune", expected=0).out
    assert not trash.exists()
    assert not (trash.parent / ".prune-pending.json").exists()
    assert not outer_lock_path(paths).exists()


@pytest.mark.parametrize("returns", [False, True], ids=["still-absent", "restored-library"])
def test_retry_after_registry_write_failure(library_state, capsys, monkeypatch, returns):
    library, paths = library_state
    aliases = b'{"schema_version":1,"aliases":{"one":["user data"]}}'
    write_file(paths.aliases_path, aliases)
    index.build_index(library)
    registered = paths.config_path.read_bytes()
    parked = library.rename(library.with_name("parked"))
    replace = os.replace

    def deny_registry_update(source, target):
        if Path(target) == paths.config_path:
            raise PermissionError
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", deny_registry_update)
        assert "cannot prune library state" in run(capsys, None, "--prune", expected=5).out
    name, = doctor._read_pending(paths.root)
    trash = paths.library_dir.with_name(name)
    assert not paths.library_dir.exists()
    assert (trash / "aliases.json").read_bytes() == aliases
    assert paths.config_path.read_bytes() == registered

    if returns:
        parked.rename(library)
        result = run(capsys, None, "--prune", expected=5)
        assert f"detached state for registered key {paths.key} kept for recovery" in result.out
        assert (trash / "aliases.json").read_bytes() == aliases
        assert doctor._read_pending(paths.root) == {name: paths.key}
        assert paths.config_path.read_bytes() == registered
    else:
        assert "detached state pruned" in run(capsys, None, "--prune", expected=0).out
        assert not trash.exists() and not doctor._read_pending(paths.root)
        assert paths.key not in paths.read_config()["libraries"]


def test_prune_clears_pending_record_if_rename_was_interrupted(library_state, capsys, monkeypatch):
    library, paths = library_state
    index.build_index(library)
    before = paths.index_path.read_bytes(), paths.config_path.read_bytes()
    parked = library.rename(library.with_name("parked"))

    def interrupt_rename(source, target):
        assert doctor._read_pending(paths.root) == {Path(target).name: paths.key}
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", interrupt_rename)
        run(capsys, None, "--prune", expected=130)
    name, = doctor._read_pending(paths.root)
    assert not paths.library_dir.with_name(name).exists()

    parked.rename(library)
    assert "healthy" in run(capsys, None, "--prune", expected=0).out
    assert library.is_dir()
    assert (paths.index_path.read_bytes(), paths.config_path.read_bytes()) == before
    assert not (paths.library_dir.parent / ".prune-pending.json").exists()


def test_prune_keeps_pending_record_when_trash_stat_is_denied(library_state, capsys, monkeypatch):
    _, paths = library_state
    trash = paths.library_dir.with_name(".prune-" + "a" * 32)
    write_file(trash / "aliases.json", b"retained state")
    pending = {trash.name: paths.key}
    with state._registry_lock(paths.root / "config.lock"):
        doctor._write_pending(paths.root, pending)
    entry_stat = journal._Entry.stat

    def deny_trash(entry):
        if Path(entry.name).name == trash.name:
            raise PermissionError
        return entry_stat(entry)

    monkeypatch.setattr(journal._Entry, "stat", deny_trash)
    result = run(capsys, None, "--prune", expected=5)
    assert f"libraries/{trash.name}: detached state inaccessible, kept" in result.out
    assert doctor._read_pending(paths.root) == pending
    assert (trash / "aliases.json").read_bytes() == b"retained state"


def test_global_preserves_unregistered_trash_without_pending_record(library_state, capsys):
    _, paths = library_state
    foreign = paths.library_dir.parent / (".prune-" + "a" * 32)
    write_file(foreign / "keep", b"foreign state")
    for args in ((), ("--prune",)):
        result = run(capsys, None, *args, expected=5)
        assert "unregistered state, kept" in result.out
        assert (foreign / "keep").read_bytes() == b"foreign state"


@pytest.mark.parametrize("payload", [
    pytest.param(b'{"not":"a list"}', id="shape"),
    pytest.param(b'[{"name":"../unsafe","key":"valid"}]', id="path"),
])
def test_corrupt_pending_record_refuses_all_cleanup(library_state, capsys, payload):
    library, paths = library_state
    index.build_index(library)
    residue = review_dir(paths, ".fetch-keep")
    pending = paths.library_dir.parent / ".prune-pending.json"
    pending.write_bytes(payload)
    before = snapshot(paths.root)
    for scope in (None, library):
        assert ".prune-pending.json cannot be used" in run(capsys, scope, "--prune", expected=5).out
        assert residue.is_dir() and snapshot(paths.root) == before


def test_global_removes_only_unused_empty_outer_lock_files(library_state, capsys):
    library, paths = library_state
    index.build_index(library)
    directory = paths.library_dir.parent
    spare = directory / ".lock-spare-0123456789abcdef"
    foreign = directory / ".lock-foreign-0123456789abcdef"
    unrelated = directory / ".lock-build"
    spare.touch()
    foreign.write_bytes(b"foreign bytes")
    unrelated.touch()
    before = unrelated.stat()
    result = run(capsys, expected=5)
    assert "unused outer lock" in result.out and spare.is_file()
    assert unrelated.name not in result.out
    result = run(capsys, None, "--prune", expected=5)
    assert not spare.exists() and foreign.read_bytes() == b"foreign bytes"
    assert outer_lock_path(paths).read_bytes() == b""
    assert f"{foreign.name}: outer lock unusable" in result.out
    assert unrelated.name not in result.out and unrelated.stat() == before


def test_registry_only_orphan_never_creates_library_lock(library_state, capsys):
    library, paths = library_state
    paths.register_library()
    assert not paths.library_dir.exists()
    shutil.rmtree(library)
    registry_lock = paths.root / "config.lock"
    registry_lock.unlink()
    registry_lock.mkdir()
    before = paths.config_path.read_bytes()
    assert "cannot prune library state" in run(capsys, None, "--prune", expected=5).out
    assert not paths.library_dir.exists()
    assert paths.config_path.read_bytes() == before
    registry_lock.rmdir()
    outer = outer_lock_path(paths)
    outer.parent.mkdir()
    outer.touch()
    assert "orphaned library state pruned" in run(capsys, None, "--prune", expected=0).out
    assert not paths.library_dir.exists() and not paths.read_config()["libraries"] and not outer.exists()


def test_read_only_holds_existing_lock_during_journal_scan(library_state, capsys, monkeypatch):
    library, paths = library_state
    index.build_index(library)
    listing = journal.list_journals

    def check_writer_blocked(paths):
        before = len(watch["touched"])
        with pytest.raises(LibraryLockHeld):
            with acquire_library_lock(paths, command="build", timeout=0):
                pytest.fail("writer entered during journal inspection")
        assert [Path(path).name for path, *_ in writing_opens(watch["touched"][before:])] == [
            outer_lock_path(paths).name,
        ]
        del watch["touched"][before:]
        return listing(paths)

    monkeypatch.setattr(journal, "list_journals", check_writer_blocked)
    with Watching([library, paths.root]) as watch:
        run(capsys, library, expected=0)
    assert_read_only(watch)


def test_read_only_reprobes_lock_appearing_during_journal_scan(library_state, capsys, monkeypatch):
    library, paths = library_state
    index.build_index(library)
    write_journal(paths, with_image=True)
    (paths.library_dir / "library.lock").unlink()
    outer_lock_path(paths).unlink()
    listing = journal.list_journals
    with ExitStack() as writer:
        def start_writer(paths):
            entries = listing(paths)
            writer.enter_context(acquire_library_lock(paths, command="build", timeout=0))
            return entries

        monkeypatch.setattr(journal, "list_journals", start_writer)
        result = run(capsys, library, expected=5)
        assert "phase=writing: in-progress" in result.out
        assert "interrupted" not in result.out


def test_lexicon_errors_take_precedence_over_corrupt_registry(library_state, capsys, monkeypatch):
    library, paths = library_state
    write_file(paths.config_path, b"corrupt")
    for scope in (None, library):
        assert "unknown language tag" in run(capsys, scope, "--lexicon", "zz", expected=1).err
    monkeypatch.setitem(lexicon._SHIPPED, "ru", "missing.json")
    for scope in (None, library):
        assert "BuiltinLexiconError" in run(capsys, scope, expected=7).err


def test_parse_mountinfo_includes_same_device_bind_mounts(monkeypatch):
    text = (
        "29 23 0:27 / / rw,relatime - ext4 /dev/test rw\n"
        r"30 29 0:27 /elsewhere /state/with\040spaces rw - ext4 /dev/test rw" "\n"
        r"31 29 0:27 / /state/tab\011newline\012slash\134040 rw - ext4 /dev/test rw" "\n"
    )
    mounts = doctor._parse_mountinfo(text)
    assert mounts == frozenset(map(os.path.normpath, ("/", "/state/with spaces", "/state/tab\tnewline\nslash\\040")))
    monkeypatch.setattr(Path, "is_mount", lambda self: False)
    assert doctor._is_mount_point(Path("/state/with spaces"), mounts)
    assert not doctor._is_mount_point(Path("/state"), mounts)


def test_read_only_reports_review_size_and_fetch_timestamps(library_state, capsys):
    library, paths = library_state
    index.build_index(library)
    residue = review_dir(paths, f"example@{REVISION}", status="failed")
    marker = residue / ".fetched.json"
    record = json.loads(marker.read_bytes())
    record["completed_at"] = "2026-10-02T00:00:00Z"
    marker.write_bytes(json.dumps(record).encode())
    write_file(residue / "item", b"abc")
    result = run(capsys, library, expected=5)
    assert f"size={marker.stat().st_size + 3} bytes" in result.out
    assert "started_at=2026-10-01T00:00:00Z, completed_at=2026-10-02T00:00:00Z" in result.out


def test_global_finds_library_renamed_from_absolute_nfc_to_nfd(tmp_path, capsys, monkeypatch):
    nfc = tmp_path / "caf\u00e9"
    nfd = tmp_path / "cafe\u0301"
    nfc.mkdir()
    index.build_index(nfc)
    paths = state.LibraryState(nfc)
    record = paths.read_config()["libraries"][paths.key]
    assert record["original_path"] == str(nfc)
    index_bytes = paths.index_path.read_bytes()
    if nfd.exists() and nfd.samefile(nfc):
        nfc.rename(tmp_path / "intermediate").rename(nfd)
    else:
        nfc.rename(nfd)
    assert nfd.is_dir()
    if os.name == "nt":
        assert not nfc.exists()
    scandir = os.scandir

    def deny_upper_listing(path):
        if Path(path) == tmp_path.parent:
            raise PermissionError("upper ancestor")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", deny_upper_listing)
    assert "orphaned" not in run(capsys, expected=0).out
    result = run(capsys, None, "--prune", expected=5)
    assert "registered library path or identity is unusable" in result.out
    assert paths.index_path.read_bytes() == index_bytes
    assert paths.read_config()["libraries"][paths.key] == record


def _link_directory(link, target):
    if os.name == "nt":
        if not can_make_junctions(link.parent):
            pytest.skip("needs can_make_junctions")
        make_junction(link, target)
        return
    if not can_make_symlinks(link.parent):
        pytest.skip("needs can_make_symlinks")
    make_symlink(link, target, directory=True)


def test_global_doctor_keeps_legacy_library_when_junction_is_retargeted(tmp_path, capsys):
    old = tmp_path / "old"
    (old / "skills").mkdir(parents=True)
    link = tmp_path / "link"
    linked = False
    try:
        _link_directory(link, old)
        linked = True
        via = link / "skills"
        index.build_index(via)
        paths = state.LibraryState(via)
        document = paths.read_config()
        del document["libraries"][paths.key]["resolved_path"]
        paths.config_path.write_bytes(json.dumps(document).encode())
        record = document["libraries"][paths.key]
        preserved = paths.index_path.read_bytes(), paths.config_path.read_bytes()
        assert state._canonicalize(os.path.realpath(via)) == record["canonical_identity"]

        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()
        linked = False
        moved = tmp_path / "moved"
        old.rename(moved)
        _link_directory(link, moved)
        linked = True
        assert via.is_dir()
        assert state._canonicalize(os.path.realpath(via)) != record["canonical_identity"]

        for args in ((), ("--prune",)):
            result = run(capsys, None, *args, expected=5)
            assert "registered library path or identity is unusable" in result.out
            assert "orphaned" not in result.out
            assert (paths.index_path.read_bytes(), paths.config_path.read_bytes()) == preserved
            assert json.loads(paths.config_path.read_bytes())["libraries"][paths.key] == record
    finally:
        if linked and os.name == "nt" and os.path.isjunction(link):
            os.rmdir(link)
        elif linked and link.is_symlink():
            link.unlink()


def test_global_prune_keeps_canonically_equivalent_move(tmp_path, capsys, monkeypatch):
    original_parent = tmp_path / "cafe"
    original = original_parent / "skills"
    original.mkdir(parents=True)
    index.build_index(original)
    paths = state.LibraryState(original)
    before = paths.index_path.read_bytes(), paths.config_path.read_bytes()
    moved_parent = tmp_path / "cafe-moved"
    moved_parent.mkdir()
    moved = moved_parent / "skills"
    original.rename(moved)
    assert original_parent.is_dir() and moved.is_dir()
    canonicalize = state._canonicalize

    def collide(path):
        text = os.fspath(path)
        if text == os.path.realpath(moved):
            text = os.path.realpath(original)
        elif text == moved_parent.name:
            text = original_parent.name
        return canonicalize(text)

    monkeypatch.setattr(state, "_canonicalize", collide)
    assert "orphaned" not in run(capsys, None, "--prune", expected=0).out
    assert (paths.index_path.read_bytes(), paths.config_path.read_bytes()) == before


def test_global_prune_keeps_library_moved_to_equivalent_parent(tmp_path, capsys):
    nfc = tmp_path / "café"
    nfd = tmp_path / "cafe\u0301"
    original = nfc / "skills"
    original.mkdir(parents=True)
    if nfd.exists():
        pytest.skip("filesystem cannot store both normalization forms")
    index.build_index(original)
    paths = state.LibraryState(original)
    before = paths.index_path.read_bytes(), paths.config_path.read_bytes()
    nfd.mkdir()
    original.rename(nfd / "skills")
    assert nfc.is_dir()

    assert "orphaned" not in run(capsys, None, "--prune", expected=0).out
    assert (paths.index_path.read_bytes(), paths.config_path.read_bytes()) == before


@pytest.mark.parametrize("mounted", ["review", "journal", "before"])
def test_prune_refuses_mounted_ancestor(library_state, capsys, monkeypatch, mounted):
    library, paths = library_state
    index.build_index(library)
    if mounted == "review":
        kept = review_dir(paths, ".fetch-keep")
        mount = kept.parent
    else:
        kept = write_journal(paths, phase="completed", with_image=True)
        mount = kept.parent if mounted == "before" else kept.parent.parent
    monkeypatch.setattr(doctor, "_is_mount_point", lambda path, mounts: path == mount)
    result = run(capsys, library, "--prune", expected=5)
    assert "prune failed" in result.out
    assert kept.exists()


@pytest.mark.parametrize("scope", ["explicit", "orphan"])
@pytest.mark.parametrize("mounted", ["inner", "outer"])
def test_prune_refuses_mounted_lock_files(library_state, capsys, monkeypatch, scope, mounted):
    library, paths = library_state
    index.build_index(library)
    residue = review_dir(paths, ".fetch-keep")
    inner = paths.library_dir / "library.lock"
    mounted_path = inner if mounted == "inner" else outer_lock_path(paths)
    if scope == "orphan":
        shutil.rmtree(library)
    before = snapshot(paths.root)
    monkeypatch.setattr(doctor, "_is_mount_point", lambda path, mounts: path == mounted_path)
    result = run(capsys, library if scope == "explicit" else None, "--prune", expected=5)
    assert "library.lock unusable" in result.out
    assert residue.is_dir() and snapshot(paths.root) == before


def test_prune_refuses_mounted_unused_outer_lock(library_state, capsys, monkeypatch):
    _, paths = library_state
    lock = outer_lock_path(paths)
    write_file(lock, b"")
    monkeypatch.setattr(doctor, "_is_mount_point", lambda path, mounts: path == lock)
    result = run(capsys, None, "--prune", expected=5)
    assert f"{lock.name}: outer lock unusable" in result.out
    assert lock.read_bytes() == b""
