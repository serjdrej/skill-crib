"""Ownership refusals and the exact pre-write journal plan."""

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from skill_crib import journal, lockfile, manifest, rules
from skill_crib.conflicts import plan_build
from skill_crib.fetcher import FetchResult, select_entries

SOURCE = {"id": "alpha", "url": "https://example.test/alpha.git", "destination": "vendor/alpha"}
EMPTY = {"schema_version": 1, "sources": []}


def review(files, source=SOURCE, *, revision="a" * 40, modes=None):
    entries = [
        {
            "path": path, "mode": (modes or {}).get(path, "100644"), "matched": [],
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        }
        for path, data in sorted((files or {"ignored.bin": b"omitted"}).items())
    ]
    selection = select_entries(
        entries, source_path=source.get("source_path", "."), exclude=source.get("exclude", []), text_files={},
    )
    return manifest.create_manifest(source, revision, FetchResult(Path(), entries, selection, [], []))


def write(root, filename, content):
    path = root / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def seed(root, files, source=SOURCE, *, modes=None):
    plan = plan_build(root, source, review(files, source, modes=modes), EMPTY)
    assert not plan.conflicts
    base = source.get("source_path", ".")
    for path, content in files.items():
        relative = path if base == "." else path.removeprefix(base + "/")
        write(root, f'{source["destination"]}/{relative}', content)
    return {"schema_version": 1, "sources": [plan.entry]}


def linked(path, target, kind):
    if kind == "junction":
        if os.name != "nt":
            pytest.skip("junctions require Windows")
        process = subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(target)], capture_output=True)
        assert process.returncode == 0, process.stderr
    else:
        try:
            path.symlink_to(target, target_is_directory=target.is_dir())
        except (NotImplementedError, OSError):
            pytest.skip("symlinks are unavailable")


def test_c1_unowned_destination_and_unknown_ownership(tmp_path):
    (tmp_path / "vendor/alpha").mkdir(parents=True)
    live = review({"SKILL.md": b"one"})
    plan = plan_build(tmp_path, SOURCE, live, EMPTY)
    assert plan.conflicts == ('refused: source alpha: C1 "vendor/alpha" exists and is unowned',)
    assert plan.intent is plan.entry is None
    assert not plan_build(tmp_path, SOURCE, live, None).conflicts


@pytest.mark.parametrize("destination", ["vendor/ALPHA", "vendor/alpha/child", "vendor"])
def test_c2_overlap_on_names_even_if_retained_destination_missing(tmp_path, destination):
    current = plan_build(tmp_path, SOURCE, review({"SKILL.md": b"one"}), EMPTY)
    source = {**SOURCE, "id": "beta", "destination": destination}
    plan = plan_build(tmp_path, source, review({"SKILL.md": b"two"}, source), {"sources": [current.entry]})
    assert len(plan.conflicts) == 1
    assert "C2" in plan.conflicts[0] and "source alpha" in plan.conflicts[0]


def test_c2_precedes_c7_for_both_swapped_destinations(tmp_path):
    other = {**SOURCE, "id": "beta", "destination": "vendor/beta"}
    entries = [plan_build(tmp_path, source, review({}, source), EMPTY).entry for source in (SOURCE, other)]
    for source, opposite in ((SOURCE, other), (other, SOURCE)):
        swapped = {**source, "destination": opposite["destination"]}
        plan = plan_build(tmp_path, swapped, review({}, swapped), {"sources": entries})
        assert "C2" in plan.conflicts[0]
        assert "C7" not in plan.conflicts[0]


def test_c7_precedes_unowned_destination(tmp_path):
    owned = seed(tmp_path, {"SKILL.md": b"one"})
    moved = {**SOURCE, "destination": "new"}
    (tmp_path / "new").mkdir()
    plan = plan_build(tmp_path, moved, review({}, moved), owned)
    assert plan.conflicts == ('refused: source alpha: C7 "new" differs from recorded destination "vendor/alpha"',)
    assert (tmp_path / "vendor/alpha/SKILL.md").read_bytes() == b"one"


def test_c11_runs_before_c7_and_recognizes_the_same_sources_owned_file(tmp_path):
    ownership = seed(tmp_path, {"slot.md": b"owned"})
    moved = {**SOURCE, "destination": "vendor/alpha/slot.md"}
    live = review({"SKILL.md": b"incoming"}, moved)
    assert "C7" in plan_build(tmp_path, moved, live, ownership).conflicts[0]
    (tmp_path / moved["destination"]).write_bytes(b"modified")
    assert "C11" in plan_build(tmp_path, moved, live, ownership).conflicts[0]


@pytest.mark.parametrize("place", ["vendor", "vendor/alpha", "vendor/alpha/required"])
@pytest.mark.parametrize("kind", ["regular", "symlink", "junction"])
def test_c11_never_walks_an_obstruction(tmp_path, place, kind):
    location = tmp_path / place
    location.parent.mkdir(parents=True, exist_ok=True)
    sentinel = write(tmp_path, "outside/sentinel", b"private").parent
    if kind == "regular":
        location.write_bytes(b"obstruction")
    else:
        linked(location, sentinel, kind)
    live = review({"required/SKILL.md": b"one"})
    plan = plan_build(tmp_path, SOURCE, live, EMPTY)
    assert len(plan.conflicts) == 1 and f'C11 "{place}"' in plan.conflicts[0]
    assert plan.intent is None
    assert list(sentinel.iterdir()) == [sentinel / "sentinel"]


@pytest.mark.parametrize("old,new", [
    pytest.param("Slot.md", "Slot.md", id="same"),
    pytest.param("Slot.md", "slot.md", id="case"),
    pytest.param("Café.md", "Cafe\u0301.md", id="nfc"),
])
def test_c11_owned_file_conversion_uses_exact_spelling(tmp_path, old, new):
    ownership = seed(tmp_path, {old: b"before"})
    plan = plan_build(tmp_path, SOURCE, review({f"{new}/child/SKILL.md": b"after"}), ownership)
    assert plan.conflicts == ()
    assert plan.intent["created_directories"] == [f"vendor/alpha/{old}", f"vendor/alpha/{old}/child"]
    deletion, creation = plan.intent["planned_writes"]
    assert (deletion["action"], deletion["path"], creation["action"], creation["path"]) == (
        "delete", old, "create", f"{old}/child/SKILL.md",
    )
    assert plan.intent["before_images"] == [{"path": old, **deletion["expected_before"]}]
    assert plan.entry["owned_paths"][0]["path"] == creation["path"]
    assert journal.validate_journal(plan.intent) == plan.intent
    assert (tmp_path / "vendor/alpha" / old).read_bytes() == b"before"


@pytest.mark.parametrize("kind,code", [("modified", "C4"), ("linked", "C11")])
def test_c11_exception_requires_unchanged_real_regular_file(tmp_path, kind, code):
    ownership = seed(tmp_path, {"slot.md": b"before"})
    path = tmp_path / "vendor/alpha/slot.md"
    if kind == "modified":
        path.write_bytes(b"changed")
    else:
        path.unlink()
        linked(path, write(tmp_path, "target", b"before"), "symlink")
    plan = plan_build(tmp_path, SOURCE, review({"slot.md/SKILL.md": b"new"}), ownership)
    assert f'{code} "vendor/alpha/slot.md"' in plan.conflicts[0]
    assert plan.intent is None


@pytest.mark.parametrize("kind", ["bytes", "exec", "directory", "link"])
@pytest.mark.parametrize("incoming", ["same", "changed", "dropped"])
def test_c4_detects_edits_even_when_upstream_drops_the_path(tmp_path, kind, incoming):
    ownership = seed(tmp_path, {"SKILL.md": b"old"})
    path = tmp_path / "vendor/alpha/SKILL.md"
    if kind == "bytes":
        path.write_bytes(b"local")
    elif kind == "exec":
        path.chmod(0o755)
    elif kind == "directory":
        path.unlink()
        path.mkdir()
    else:
        path.unlink()
        linked(path, write(tmp_path, "target", b"old"), "symlink")
    files = {} if incoming == "dropped" else {"SKILL.md": b"new" if incoming == "changed" else b"old"}
    plan = plan_build(tmp_path, SOURCE, review(files), ownership)
    if kind == "exec" and os.name == "nt":
        assert not plan.conflicts
    else:
        assert len(plan.conflicts) == 1 and 'C4 "vendor/alpha/SKILL.md"' in plan.conflicts[0]
        assert plan.intent is None


def test_c5_individual_drop_and_wholly_deleted_destination(tmp_path):
    owned = seed(tmp_path, {"drop.md": b"one", "SKILL.md": b"two"})
    (tmp_path / "vendor/alpha/drop.md").unlink()
    still_needed = plan_build(tmp_path, SOURCE, review({"drop.md": b"one", "SKILL.md": b"two"}), owned)
    assert 'C5 "vendor/alpha/drop.md"' in still_needed.conflicts[0]
    dropped = plan_build(tmp_path, SOURCE, review({"SKILL.md": b"two"}), owned)
    assert not dropped.conflicts and not dropped.intent["planned_writes"]
    assert [item["path"] for item in dropped.entry["owned_paths"]] == ["SKILL.md"]
    (tmp_path / "vendor/alpha/SKILL.md").unlink()
    (tmp_path / "vendor/alpha").rmdir()
    wholly = plan_build(tmp_path, SOURCE, review({}), owned)
    assert wholly.conflicts == ('refused: source alpha: C5 "vendor/alpha" is a missing owned destination',)


@pytest.mark.parametrize("kind", ["file", "dir", "link", "junction"])
def test_c6_portable_path_collision_with_user_added_entry(tmp_path, kind):
    ownership = seed(tmp_path, {"SKILL.md": b"one"})
    local = tmp_path / "vendor/alpha/Café.md"
    if kind == "file":
        local.write_bytes(b"mine")
    elif kind == "dir":
        local.mkdir()
    else:
        linked(local, write(tmp_path, "outside/sentinel", b"mine").parent, kind)
    plan = plan_build(tmp_path, SOURCE, review({"cafe\u0301.md": b"theirs"}), ownership)
    assert 'C6 "vendor/alpha/' in plan.conflicts[0]
    assert plan.intent is None


def test_collects_all_c4_c5_c6_without_changing_tree(tmp_path):
    ownership = seed(tmp_path, {"edit.md": b"x", "keep.md": b"y", "gone.md": b"z", "slot.md": b"old"})
    (tmp_path / "vendor/alpha/edit.md").write_bytes(b"mine")
    (tmp_path / "vendor/alpha/slot.md").write_bytes(b"altered slot")
    (tmp_path / "vendor/alpha/gone.md").unlink()
    write(tmp_path, "vendor/alpha/local.md", b"mine too")
    live = review({
        "local.md": b"upstream", "gone.md": b"same", "keep.md": b"new", "slot.md/child/SKILL.md": b"new",
    })
    plan = plan_build(tmp_path, SOURCE, live, ownership)
    assert {tuple(line.split(": ")[2].split()[:2]) for line in plan.conflicts} == {
        ("C4", '"vendor/alpha/edit.md"'), ("C4", '"vendor/alpha/slot.md"'),
        ("C5", '"vendor/alpha/gone.md"'), ("C6", '"vendor/alpha/local.md"'),
    }
    assert plan.intent is None
    assert sorted((p.name, p.read_bytes()) for p in (tmp_path / "vendor/alpha").iterdir()) == [
        ("edit.md", b"mine"), ("keep.md", b"y"), ("local.md", b"mine too"), ("slot.md", b"altered slot"),
    ]


def test_required_directory_obstruction_precedes_modified_conversion(tmp_path):
    ownership = seed(tmp_path, {"slot.md": b"owned"})
    write(tmp_path, "vendor/alpha/slot.md", b"altered")
    write(tmp_path, "vendor/alpha/zzz", b"unowned")
    live = review({"slot.md/child/SKILL.md": b"new", "zzz/SKILL.md": b"new"})
    plan = plan_build(tmp_path, SOURCE, live, ownership)
    assert len(plan.conflicts) == 1 and 'C11 "vendor/alpha/zzz"' in plan.conflicts[0]
    assert plan.intent is None


def test_plan_tracks_reports_and_actual_spellings_without_duplicate_writes(tmp_path):
    source = {**SOURCE, "source_path": "project/skills", "exclude": ["z", "a"], "ref": "main"}
    ownership = seed(tmp_path, {"project/skills/Café.md": b"old"}, source)
    write(tmp_path, "vendor/alpha/personal.md", b"local")
    live = review({"project/skills/cafe\u0301.md": b"new", "project/skills/sub/SKILL.md": b"skill"}, source)
    plan = plan_build(tmp_path, source, live, ownership, excluded_skills=["a"], dangling_references=[
        {"skill": "project/skills/sub", "file": "project/skills/sub/SKILL.md", "reference": "missing.md"},
    ])
    lockfile.validate_lockfile({"schema_version": 1, "sources": [plan.entry]})
    assert plan.left_in_place == ("vendor/alpha/personal.md",)
    assert plan.entry["source_path"] == "project/skills"
    assert plan.entry["exclude"] == ["a", "z"]
    assert plan.entry["resolved_from"] == "main"
    assert plan.entry["imported_skill_count"] == 1
    assert plan.intent["created_directories"] == ["vendor/alpha/sub"]
    assert [(item["path"], item["action"]) for item in plan.intent["planned_writes"]] == [
        ("Café.md", "replace"), ("sub/SKILL.md", "create"),
    ]
    assert plan.intent["expected_lock_entry_sha256"] == rules.lock_entry_sha256(plan.entry)
    assert plan.intent["previous_lock_entry_sha256"] == rules.lock_entry_sha256(ownership["sources"][0])


@pytest.mark.parametrize("source_path,local_prefix", [
    ("skills/", ""), ("./skills", ""), ("skills/.", ""), ("skills//", ""), ("./.", "skills/"),
], ids=["trailing-slash", "leading-dot", "trailing-dot", "double-slash", "root-dots"])
def test_plan_maps_source_path_components_without_truncating_names(tmp_path, source_path, local_prefix):
    source = {**SOURCE, "source_path": source_path}
    live = review({"skills/SKILL.md": b"skill", "skills/notes.md": b"notes"}, source)
    plan = plan_build(tmp_path, source, live, EMPTY)
    expected = [local_prefix + name for name in ("SKILL.md", "notes.md")]
    assert plan.conflicts == ()
    assert [write["path"] for write in plan.intent["planned_writes"]] == expected
    assert [entry["path"] for entry in plan.entry["owned_paths"]] == expected


def test_timestamp_advances_when_clock_is_behind_and_noop_preserves_entry(tmp_path):
    ownership = seed(tmp_path, {"SKILL.md": b"one"})
    old = ownership["sources"][0]
    old["imported_at"] = "2099-01-01T00:00:00.1234567Z"
    same = plan_build(tmp_path, SOURCE, review({"SKILL.md": b"one"}), ownership)
    assert same.entry == old and same.intent is None
    updated = plan_build(tmp_path, SOURCE, review({"SKILL.md": b"one"}, revision="b" * 40), ownership)
    assert updated.entry["imported_at"] == "2099-01-01T00:00:00.123457Z"
    assert not updated.intent["planned_writes"]
    assert updated.intent["previous_lock_entry_sha256"] != updated.intent["expected_lock_entry_sha256"]
