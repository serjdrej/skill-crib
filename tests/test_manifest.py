"""Schema examples, live manifest persistence, invalidation and approval."""

import hashlib
import json
import os
import shutil
from copy import deepcopy
from pathlib import Path

import pytest

from skill_crib import fetcher, manifest, rules
from skill_crib.fetcher import FetchResult, SourcePathRefused, review_blob_path, review_directory, select_entries
from skill_crib.library_lock import acquire_library_lock
from skill_crib.lockfile import read_lockfile, write_lockfile
from skill_crib.manifest import (
    MAX_MANIFEST_BYTES,
    ManifestInputError,
    ManifestInvalidated,
    ManifestNotFound,
    ManifestUnusable,
    approve_manifest,
    changed_manifest_fields,
    create_manifest,
    find_manifest,
    invalidation_fields,
    manifest_path,
    read_manifest,
    validate_approver,
    validate_review_manifest,
    write_manifest,
)
from skill_crib.state import LibraryState

EXAMPLES = Path(__file__).parents[1] / "contracts" / "examples"
MANIFEST_EXAMPLES = EXAMPLES / "review-manifest"
REVISION = "a" * 40
SOURCE = {"id": "example-source", "url": "https://example.test/skills.git", "destination": "vendor/example"}
CONTENT = b"---\nname: Example\ndescription: Example skill\n---\n"
SKILL_PATH = "skill/SKILL.md"
DIGEST = hashlib.sha256(CONTENT).hexdigest()
ORDER = ["source", "revision", "entries", "selection", "copy_policy_revision", "destination", "declaration"]


@pytest.mark.parametrize(
    "example", [pytest.param(path, id=f"manifest-{index}")
                for index, path in enumerate(sorted(MANIFEST_EXAMPLES.rglob("*.json")))]
)
def test_review_manifest_contract_example(tmp_path, example):
    data = json.loads(example.read_bytes())
    good = example.name.startswith("valid-")
    if good:
        assert validate_review_manifest(data) == data
    else:
        with pytest.raises((ManifestInputError, SourcePathRefused)):
            validate_review_manifest(data)

    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    source_id = data["source"] if isinstance(data, dict) and good else SOURCE["id"]
    path = manifest_path(state, source_id)
    path.parent.mkdir(parents=True)
    path.write_bytes(example.read_bytes())
    if good:
        assert read_manifest(state, source_id) == data
    else:
        with pytest.raises(ManifestUnusable):
            read_manifest(state, source_id)


def _material(state, source=SOURCE, revision=REVISION, content=CONTENT):
    path = review_directory(state, source["id"], revision)
    digest = hashlib.sha256(content).hexdigest()
    blob = review_blob_path(state, source["id"], revision, digest)
    blob.parent.mkdir(parents=True)
    blob.write_bytes(content)
    (path / ".fetched.json").write_text(json.dumps({
        "schema_version": 1, "source": source["id"], "revision": revision,
        "status": "complete", "started_at": "2026-10-01T00:00:00Z",
    }), encoding="utf-8")
    entries = [{"path": SKILL_PATH, "mode": "100644", "matched": [], "size": len(content), "sha256": digest}]
    selection = select_entries(entries, exclude=source.get("exclude", []), text_files={SKILL_PATH: True})
    return FetchResult(path, entries, selection, [], [])


@pytest.fixture
def live(tmp_path):
    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    with acquire_library_lock(state, command="build") as lock:
        fetched = _material(state)
        document = create_manifest(SOURCE, REVISION, fetched)
        assert write_manifest(lock, document) == document
    return state, document


@pytest.mark.parametrize("literal,valid", [
    pytest.param("1.00", True, id="decimal-one"),
    pytest.param("1e0", True, id="exponent-one"),
    pytest.param("1.00000000000000000001", False, id="not-rounded"),
    pytest.param("true", False, id="boolean"),
])
def test_manifest_version_is_compared_exactly(live, literal, valid):
    state, document = live
    path = manifest_path(state, SOURCE["id"])
    path.write_bytes(path.read_bytes().replace(b'"schema_version":1', b'"schema_version":' + literal.encode()))
    if valid:
        assert read_manifest(state, SOURCE["id"]) == document
    else:
        with pytest.raises(ManifestUnusable):
            read_manifest(state, SOURCE["id"])


def test_manifest_entry_sizes_are_validated_without_rounding(live):
    state, document = live
    path = manifest_path(state, SOURCE["id"])
    updated = deepcopy(document)
    updated["entries"][0]["size"] = float(len(CONTENT))
    updated["manifest_id"] = rules.manifest_id(updated)
    data = json.dumps(updated)
    path.write_text(data, encoding="utf-8")
    assert read_manifest(state, SOURCE["id"])["entries"][0]["size"] == len(CONTENT)
    assert changed_manifest_fields(document, updated) == ["entries"]
    path.write_text(data.replace(f'"size": {len(CONTENT)}.0', f'"size": {len(CONTENT)}.00000000000000001'),
                    encoding="utf-8")
    with pytest.raises(ManifestUnusable):
        read_manifest(state, SOURCE["id"])


def test_manifest_keeps_large_float_in_canonical_hash(live):
    state, document = live
    size = 1000000000000000128.0
    document["entries"][0]["size"] = size
    document["manifest_id"] = rules.manifest_id(document)
    contents = json.dumps(document).replace(f'"size": {json.dumps(size)}', '"size": 1000000000000000128.0')
    manifest_path(state, SOURCE["id"]).write_text(contents, encoding="utf-8")
    current = read_manifest(state, SOURCE["id"])
    assert type(current["entries"][0]["size"]) is float
    assert rules.manifest_id(current) == document["manifest_id"]


def test_manifest_refuses_entry_that_normalizes_to_root(live):
    state, document = live
    document["entries"][0]["path"] = "./"
    document["selection"]["imported"] = ["./"]
    document["manifest_id"] = rules.manifest_id(document)
    manifest_path(state, SOURCE["id"]).write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ManifestUnusable) as failure:
        read_manifest(state, SOURCE["id"])
    assert failure.value.exit_code == 5


@pytest.mark.parametrize("kind", [
    pytest.param("bom", id="bom"),
    pytest.param("oversized", id="large"),
    pytest.param("surrogate", id="surrogate"),
    pytest.param("invalid-hour", id="hour"),
    pytest.param("fifo", id="fifo"),
    pytest.param("unreadable", id="io"),
    pytest.param("identity", id="wrong-source"),
])
def test_unusable_manifest_is_per_source_and_path_free(live, tmp_path, monkeypatch, kind):
    state, document = live
    path = manifest_path(state, SOURCE["id"])
    if kind == "bom":
        path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    elif kind == "oversized":
        with path.open("ab") as stream:
            stream.truncate(MAX_MANIFEST_BYTES + 1)
    elif kind in ("surrogate", "invalid-hour"):
        document["approval"] = {
            "approved_by": "\ud800" if kind == "surrogate" else "local",
            "approved_at": "2026-10-01T24:00:00Z" if kind == "invalid-hour" else "2026-10-01T00:00:00Z",
            "scope": ["blobs", "selection", "copy_policy", "destination"],
        }
        path.write_text(json.dumps(document), encoding="utf-8")
    elif kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFOs are unavailable")
        path.unlink()
        os.mkfifo(path)
    elif kind == "identity":
        document["source"] = "another"
        document["manifest_id"] = rules.manifest_id(document)
        path.write_text(json.dumps(document), encoding="utf-8")
    else:
        def fail(*args, **kwargs):
            raise OSError(f"OSError with private path {tmp_path}")

        monkeypatch.setattr(manifest, "_read_json_file", fail)
    with pytest.raises(ManifestUnusable) as failure:
        find_manifest(state, document["manifest_id"])
    assert failure.value.exit_code == 5
    assert failure.value.source_id == SOURCE["id"]
    assert str(tmp_path) not in str(failure.value)
    assert "OSError" not in str(failure.value)


def test_manifest_validation_checks_nonpolicy_rules_before_path_policy(live):
    _, document = live
    document["declaration"]["source_path"] = ".git"
    with pytest.raises(ManifestInputError):
        validate_review_manifest(document)
    document["manifest_id"] = rules.manifest_id(document)
    with pytest.raises(SourcePathRefused):
        validate_review_manifest(document)


@pytest.mark.parametrize("component", [
    pytest.param("file", id="file-link"),
    pytest.param("directory", id="dir-link"),
])
def test_manifest_refuses_symlinks_on_read_and_write(live, tmp_path, component):
    state, document = live
    path = manifest_path(state, SOURCE["id"])
    external = tmp_path / "external"
    link = path if component == "file" else path.parent
    link.rename(external)
    try:
        link.symlink_to(external, target_is_directory=component == "directory")
    except OSError:
        pytest.skip("symlinks are unavailable")
    actual = external if component == "file" else external / path.name
    before = actual.read_bytes()
    with acquire_library_lock(state, command="build") as lock:
        with pytest.raises(ManifestUnusable):
            read_manifest(state, SOURCE["id"])
        with pytest.raises(ManifestUnusable):
            write_manifest(lock, document)
    assert actual.read_bytes() == before
    assert link.is_symlink()


def test_approval_write_checks_state_paths_and_leaves_live_file_on_failure(live, tmp_path, monkeypatch):
    state, document = live
    path = manifest_path(state, SOURCE["id"])
    before = path.read_bytes()
    original = LibraryState.check_paths

    def reject_temp(self, *paths):
        if any(Path(path).name.startswith(".manifest-") for path in paths):
            raise OSError(f"OSError: {tmp_path}")
        original(self, *paths)

    with acquire_library_lock(state, command="build") as lock:
        monkeypatch.setattr(LibraryState, "check_paths", reject_temp)
        with pytest.raises(ManifestUnusable) as failure:
            approve_manifest(lock, document["manifest_id"], [SOURCE])
    assert path.read_bytes() == before
    assert list(path.parent.iterdir()) == [path]
    assert str(tmp_path) not in str(failure.value)
    assert "OSError" not in str(failure.value)


@pytest.mark.parametrize("field", [pytest.param(field, id=field) for field in ORDER])
def test_each_hashed_field_invalidates_in_contract_order(live, field):
    _, previous = live
    alternatives = {
        "source": "another",
        "revision": "b" * 40,
        "entries": [{**previous["entries"][0], "sha256": "f" * 64}],
        "selection": {"imported": [], "omitted": [{"path": SKILL_PATH, "reason": "excluded"}]},
        "copy_policy_revision": "policy-v-next",
        "destination": "elsewhere",
        "declaration": {**previous["declaration"], "ref": "main"},
    }
    current = {**previous, field: alternatives[field]}
    assert rules.manifest_id(current) != previous["manifest_id"]
    assert changed_manifest_fields(previous, current) == [field]
    assert changed_manifest_fields(previous, {**previous, **alternatives}) == ORDER


def test_current_inputs_and_byte_tampering_invalidate_in_contract_order(live, monkeypatch):
    state, document = live
    assert invalidation_fields(state, document, SOURCE) == []
    assert invalidation_fields(state, document, None) == ["source"]
    assert invalidation_fields(state, document, {**SOURCE, "ref": "main"}) == ["declaration"]
    blob = review_blob_path(state, SOURCE["id"], REVISION, DIGEST)
    blob.write_bytes(b"*" * len(CONTENT))
    assert invalidation_fields(state, document, SOURCE) == ["entries"]
    monkeypatch.setattr(fetcher, "COPY_POLICY_REVISION", "policy-next")
    source = {**SOURCE, "id": "renamed", "destination": "elsewhere", "exclude": ["skill"]}
    assert invalidation_fields(state, document, source) == [
        "source", "entries", "selection", "copy_policy_revision", "destination", "declaration",
    ]


def test_declaration_sets_and_defaults_are_canonical(live):
    state, original = live
    assert invalidation_fields(state, original, {**SOURCE, "ref": None, "source_path": ".", "exclude": [],
                                                 "dotted_source_path": False}) == []
    entries = original["entries"]
    fetched = FetchResult(review_directory(state, SOURCE["id"], REVISION), entries, original["selection"], [], [])
    first = create_manifest({**SOURCE, "exclude": ["z", "a", "z"]}, REVISION, fetched)
    second = create_manifest({**SOURCE, "exclude": ["a", "z"]}, REVISION, fetched)
    assert first["declaration"]["exclude"] == ["a", "z"]
    assert first["manifest_id"] == second["manifest_id"]


@pytest.mark.parametrize("label,expected", [
    pytest.param(None, "local", id="default"),
    pytest.param("Рецензент", "Рецензент", id="label"),
])
def test_approve_persists_and_repeated_approval_leaves_live_file(live, monkeypatch, label, expected):
    state, document = live
    for var in ("USER", "USERNAME", "LOGNAME"):
        monkeypatch.setenv(var, "os-user")
    path = manifest_path(state, SOURCE["id"])
    preflight = find_manifest(state, document["manifest_id"])
    assert preflight == document
    with acquire_library_lock(state, command="build") as lock:
        approved = approve_manifest(lock, document["manifest_id"], [SOURCE], by=label, expected_source=preflight["source"])
    assert approved["approval"]["approved_by"] == expected
    assert approved["approval"]["approved_at"]
    assert approved["approval"]["scope"] == ["blobs", "selection", "copy_policy", "destination"]
    assert approved["manifest_id"] == document["manifest_id"]
    assert read_manifest(state, SOURCE["id"]) == approved
    saved = (path.read_bytes(), path.stat().st_mtime_ns)
    with acquire_library_lock(state, command="build") as lock:
        assert approve_manifest(lock, document["manifest_id"], [SOURCE], by="another label") == approved
        assert write_manifest(lock, document) == approved
    assert (path.read_bytes(), path.stat().st_mtime_ns) == saved


@pytest.mark.parametrize("label", [
    pytest.param("", id="empty"),
    pytest.param("\ud800", id="surrogate"),
    pytest.param("name\x00", id="nul"),
    pytest.param("name\u0085", id="control"),
])
def test_approve_rejects_bad_label_during_read_only_preflight(tmp_path, label):
    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    with pytest.raises(ManifestInputError) as failure:
        validate_approver(label)
    assert failure.value.exit_code == 1
    assert not state.root.exists()


def test_approve_refuses_unknown_and_replaced_ids_with_same_diagnostic(live):
    state, previous = live
    with pytest.raises(ManifestNotFound) as unknown:
        find_manifest(state, "0" * 64)
    with acquire_library_lock(state, command="build") as lock:
        revision = "b" * 40
        fetched = _material(state, revision=revision)
        current = create_manifest(SOURCE, revision, fetched)
        write_manifest(lock, current)
        with pytest.raises(ManifestNotFound) as replaced:
            approve_manifest(lock, previous["manifest_id"], [SOURCE])
        assert find_manifest(state, current["manifest_id"]) == current
    assert str(unknown.value) == str(replaced.value)
    assert replaced.value.exit_code == 1


def test_approval_rechecks_preflight_id_after_lock(live):
    state, previous = live
    expected = find_manifest(state, previous["manifest_id"])["source"]
    with acquire_library_lock(state, command="build") as lock:
        revision = "b" * 40
        write_manifest(lock, create_manifest(SOURCE, revision, _material(state, revision=revision)))
        with pytest.raises(ManifestUnusable) as failure:
            approve_manifest(lock, previous["manifest_id"], [SOURCE], expected_source=expected)
    assert failure.value.exit_code == 5


def test_approve_refuses_invalidated_or_unusable_manifest(live):
    state, document = live
    review_blob_path(state, SOURCE["id"], REVISION, DIGEST).write_bytes(b"replaced")
    source = {**SOURCE, "destination": "changed", "exclude": ["skill"]}
    with acquire_library_lock(state, command="build") as lock:
        with pytest.raises(ManifestInvalidated) as invalidated:
            approve_manifest(lock, document["manifest_id"], [source])
        assert invalidated.value.exit_code == 2
        assert invalidated.value.fields == ["entries", "selection", "destination", "declaration"]
        assert read_manifest(state, SOURCE["id"]) == document
        manifest_path(state, SOURCE["id"]).write_bytes(b"{corrupt\x00")
        with pytest.raises(ManifestUnusable) as unusable:
            approve_manifest(lock, document["manifest_id"], [source])
        assert unusable.value.exit_code == 5


def test_unrelated_damage_cannot_hide_a_known_live_id(live):
    state, document = live
    manifest_path(state, "aaa").write_text("{", encoding="utf-8")
    assert find_manifest(state, document["manifest_id"]) == document
    with pytest.raises(ManifestUnusable) as failure:
        find_manifest(state, "b" * 64)
    assert failure.value.source_id == "aaa"


@pytest.fixture
def applied_without_review(live):
    state, document = live
    ownership = json.loads((EXAMPLES / "lock" / "valid-single-git-source.json").read_bytes())
    record = ownership["sources"][0]
    record.update(
        id=SOURCE["id"], destination=SOURCE["destination"], revision=REVISION,
        review={"manifest_id": document["manifest_id"], "approval": "skipped"},
    )
    with acquire_library_lock(state, command="build") as lock:
        write_lockfile(lock, ownership)
    return state, document


@pytest.mark.parametrize("removed", [
    pytest.param("all", id="full"),
    pytest.param("record", id="drop-record"),
    pytest.param("blob", id="drop-blob"),
])
def test_approve_after_no_review_import_and_cleanup(applied_without_review, removed):
    state, document = applied_without_review
    with acquire_library_lock(state, command="build") as lock:
        directory = review_directory(state, SOURCE["id"], REVISION)
        if removed == "record":
            (directory / ".fetched.json").unlink()
            assert directory.is_dir()
        elif removed == "blob":
            review_blob_path(state, SOURCE["id"], REVISION, DIGEST).unlink()
            assert (directory / ".fetched.json").is_file()
        else:
            shutil.rmtree(directory)
        approved = approve_manifest(lock, document["manifest_id"], [SOURCE])
        assert approved["approval"]["approved_by"] == "local"
        assert approve_manifest(lock, document["manifest_id"], [SOURCE], by="later") == approved
    assert read_lockfile(state)["sources"][0]["review"]["approval"] == "skipped"


def test_approve_refuses_changed_blob_after_applied_fetch_record_removed(applied_without_review):
    state, document = applied_without_review
    with acquire_library_lock(state, command="build") as lock:
        directory = review_directory(state, SOURCE["id"], REVISION)
        (directory / ".fetched.json").unlink()
        review_blob_path(state, SOURCE["id"], REVISION, DIGEST).write_bytes(b"*" * len(CONTENT))
        with pytest.raises(ManifestInvalidated) as failure:
            approve_manifest(lock, document["manifest_id"], [SOURCE])
        assert failure.value.exit_code == 2
        assert failure.value.fields == ["entries"]
    assert read_manifest(state, SOURCE["id"]) == document
