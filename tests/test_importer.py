"""Stage 3 command integration using isolated state and local bare remotes."""

import json
import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import pytest
from test_conflicts import linked

from skill_crib import catalog, doctor, fetcher, importer, index, journal, library_lock, lockfile, manifest, resources, rules
from skill_crib.importer import BuildOptions, aggregate_exit_code, run_build, run_check
from skill_crib.state import LibraryState

ALPHA = {"id": "alpha", "url": "https://example.test/alpha.git", "destination": "vendor/alpha"}
BETA = {"id": "beta", "url": "https://example.test/beta.git", "destination": "vendor/beta"}
SKILL = b"---\nname: Example\ndescription: Example skill\n---\n"
DRY = BuildOptions(dry_run=True)
SKIP = BuildOptions(no_review=True)
KEEP = BuildOptions(no_review=True, keep=True)


def file_snapshot(root):
    if not root.exists():
        return None
    return {
        item.relative_to(root).as_posix(): None if item.is_dir() else (item.read_bytes(), item.stat().st_mtime_ns)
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


def diagnostics(result):
    return "\n".join([*result.stdout_lines, *result.stderr_lines])


@dataclass
class Workspace:
    library: Path
    declaration: Path

    @property
    def state(self):
        return LibraryState(self.library)

    def declare(self, *sources):
        self.declaration.write_text(json.dumps({"schema_version": 1, "sources": sources}), encoding="utf-8")

    def build(self, options=BuildOptions(), *, code=0):
        result = run_build(self.library, self.declaration, options)
        self.verify(result, code)
        return result

    def check(self, code=0):
        result = run_check(self.library, self.declaration)
        self.verify(result, code)
        return result

    def verify(self, result, code):
        message = diagnostics(result)
        assert str(self.library.parent) not in message and self.library.parent.as_posix() not in message
        assert "example.test" not in message
        assert result.exit_code == code, message

    def live(self, source=ALPHA):
        return manifest.read_manifest(self.state, source["id"])

    def approve(self, source=ALPHA, *, by=None, code=0):
        return self.build(BuildOptions(approve=(self.live(source)["manifest_id"],), by=by), code=code)

    def owned(self):
        lock = lockfile.read_lockfile(self.state)
        return {item["id"]: item for item in lock["sources"]} if lock is not None else {}

    def tree(self):
        return file_snapshot(self.library)

    def review(self, source=ALPHA):
        return fetcher.review_directory(self.state, source["id"], self.live(source)["revision"])


@pytest.fixture
def work(tmp_path):
    library = tmp_path / "lib"
    library.mkdir()
    work = Workspace(library, tmp_path / "sources.json")
    work.declare(ALPHA)
    return work


def git(repo, *args, input=None):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], input=input, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout.strip()


@pytest.fixture
def remote(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("Git is unavailable")
    repositories = {}
    original_url = fetcher._git_url

    def mapped(url, *, allow_local=False):
        path = repositories.get(url)
        return original_url(path.as_uri() if path is not None else url, allow_local=allow_local)

    monkeypatch.setattr(fetcher, "_git_url", mapped)
    for name in ("resolve_revision", "inventory", "fetch_review"):
        monkeypatch.setattr(fetcher, name, partial(getattr(fetcher, name), allow_local=True))

    def commit(files, source=ALPHA):
        url = source["url"]
        previous = None
        if url in repositories:
            repo = repositories[url]
            previous = git(repo, "rev-parse", "HEAD")
        else:
            repo = tmp_path / f"r{len(repositories)}"
            repo.mkdir()
            git(repo, "init", "--bare", "--initial-branch=main")
            git(repo, "config", "uploadpack.allowFilter", "true")
            repositories[url] = repo
        data = b"commit refs/heads/main\ncommitter Fixture <fixture@example.test> 1700000000 +0000\ndata 4\ntest\n"
        if previous:
            data += b"from " + previous + b"\n"
        data += b"deleteall\n"
        for path, content in sorted(files.items()):
            mode = "100644"
            if isinstance(content, tuple):
                mode, content = content
            data += f'M {mode} inline "{path}"\ndata {len(content)}\n'.encode() + content + b"\n"
        git(repo, "fast-import", "--quiet", input=data + b"\ndone\n")
        return git(repo, "rev-parse", "HEAD").decode()

    return commit


@pytest.mark.parametrize("options", [
    pytest.param(BuildOptions(dry_run=True, no_review=True), id="dry-no-review"),
    pytest.param(BuildOptions(dry_run=True, keep=True), id="dry-keep"),
    pytest.param(BuildOptions(dry_run=True, by="label"), id="dry-by"),
    pytest.param(BuildOptions(dry_run=True, approve=("a" * 64,)), id="dry-approve"),
    pytest.param(BuildOptions(approve=("a" * 64,), no_review=True), id="approve-no-review"),
    pytest.param(BuildOptions(approve=("a" * 64,), keep=True), id="approve-keep"),
    pytest.param(BuildOptions(approve=("a" * 64, "a" * 64)), id="repeat-approve"),
    pytest.param(BuildOptions(approve=("a" * 64,), by=""), id="empty-by"),
    pytest.param(BuildOptions(approve=("a" * 64,), by="a\nb"), id="control-by"),
    pytest.param(BuildOptions(approve=("a" * 64,), by="\ud800"), id="surrogate-by"),
    pytest.param(BuildOptions(by="label"), id="by-alone"),
    pytest.param(BuildOptions(approve=("bad id",)), id="bad-id"),
    *(pytest.param(BuildOptions(deferred=(flag,)), id=flag) for flag in (
        "discard", "replay", "adopt", "relocate", "release", "remove",
    )),
])
def test_invalid_flags_precede_reads_and_leave_no_state(work, options):
    work.declaration.unlink()
    result = work.build(options, code=1)
    assert "sources.json" not in diagnostics(result)
    assert not work.state.root.exists() and work.tree() == {}


@pytest.mark.parametrize("declarations", [
    pytest.param([ALPHA, ALPHA], id="duplicate-id"),
    pytest.param([ALPHA, {**BETA, "destination": "vendor/Alpha/child"}], id="C3"),
    pytest.param([{**ALPHA, "destination": "bad\ud800name"}], id="lone-surrogate"),
    pytest.param([{**ALPHA, "source_path": ".git"}, {**BETA, "url": "file:///private"}], id="schema-before-policy"),
    pytest.param([{**ALPHA, "source_path": ".."}], id="path-grammar-before-policy"),
])
def test_invalid_sources_precede_all_writes(work, declarations):
    work.declare(*declarations)
    assert work.build(code=1).outcomes == []
    assert work.check(code=1).outcomes == []
    assert not work.state.root.exists() and work.tree() == {}


def test_missing_review_id_is_read_only_but_damaged_state_is_five(work):
    approve = BuildOptions(approve=("a" * 64,))
    result = work.build(approve, code=1)
    assert "no live review manifest" in diagnostics(result)
    assert not work.state.root.exists()
    path = manifest.manifest_path(work.state, "alpha")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"damaged")
    before = file_snapshot(work.state.root)
    assert "persisted review manifest" in diagnostics(work.build(approve, code=5))
    assert file_snapshot(work.state.root) == before and work.tree() == {}


@pytest.mark.parametrize("damage", ["invalid-lock", "invalid-marker", "missing-lock"])
def test_c9_precedes_source_policy_and_dry_run_can_review(work, remote, monkeypatch, damage):
    remote({"SKILL.md": SKILL})
    work.declare(ALPHA, {**BETA, "source_path": ".git"})
    state = work.state
    state.library_dir.mkdir(parents=True)
    lock = state.library_dir / "sources.lock.json"
    marker = state.library_dir / "lock.published"
    if damage == "invalid-lock":
        lock.write_bytes(b"{}")
    else:
        marker.write_text(json.dumps(
            {"schema_version": 1, "first_published_at": "2026-10-01T00:00:00Z"} if damage == "missing-lock" else {}
        ), encoding="utf-8")
    before = file_snapshot(state.root)

    def policy_called(*args, **kwargs):
        pytest.fail("C9 must be checked before evaluating source policy")

    with monkeypatch.context() as patch:
        patch.setattr(rules, "check_source_path", policy_called)
        for result in (
            work.build(SKIP, code=5), work.build(BuildOptions(approve=("a" * 64,)), code=5), work.check(code=5),
        ):
            assert "C9" in diagnostics(result) and result.outcomes == []
    assert file_snapshot(state.root) == before and work.tree() == {}
    result = work.build(DRY, code=6)
    assert "C9" in result.stderr_lines[0]
    assert {outcome.status for outcome in result.outcomes} == {"review", "refused"}
    assert work.live() is not None and work.tree() == {}


@pytest.mark.parametrize("target,kind", [
    ("sources.lock.json", "symlink"), ("lock.published", "symlink"),
    ("sources.lock.json", "junction"), ("lock.published", "junction"), ("library", "junction"),
])
def test_c9_refuses_links_and_dry_run_uses_only_safe_state(work, remote, tmp_path, target, kind):
    remote({"SKILL.md": SKILL})
    state = work.state
    with library_lock.acquire_library_lock(state, command="build") as lock:
        lockfile.write_lockfile(lock, {"schema_version": 1, "sources": []})
    external = tmp_path / "outside-state"
    if target == "library":
        path = state.library_dir
        path.rename(external)
    else:
        path = state.library_dir / target
        if kind == "junction":
            external.mkdir()
            path.rename(external / target)
        else:
            path.rename(external)
    linked(path, external, kind)
    snapshot = file_snapshot(external) if external.is_dir() else external.read_bytes()
    assert "C9" in diagnostics(work.build(SKIP, code=5))
    assert "C9" in diagnostics(work.check(5))
    if target == "library":
        # A dry-run still needs a safe writer lock to publish its manifest.
        result = work.build(DRY, code=5)
        assert "library lock cannot be used" in diagnostics(result)
    else:
        result = work.build(DRY)
        assert work.live() is not None
    assert "warning: C9" in diagnostics(result)
    assert work.tree() == {}
    assert (file_snapshot(external) if external.is_dir() else external.read_bytes()) == snapshot


@pytest.mark.parametrize("change", ["sources", "root", "registry", "ownership", "manifest"])
def test_revalidation_after_acquiring_lock_stops_before_publication(work, remote, monkeypatch, change):
    options = SKIP
    if change == "manifest":
        remote({"SKILL.md": SKILL})
        work.build(DRY)
        options = BuildOptions(approve=(work.live()["manifest_id"],))
    original = library_lock.acquire_library_lock

    @contextmanager
    def acquire(state, **kwargs):
        with original(state, **kwargs) as held:
            if change == "sources":
                work.declaration.write_bytes(b"invalid concurrent edit")
            elif change == "root":
                work.library.rename(work.library.with_name("previous"))
                work.library.mkdir()
            elif change == "registry":
                state.config_path.write_bytes(b"invalid concurrent edit")
            elif change == "ownership":
                (state.library_dir / "sources.lock.json").write_bytes(b"invalid concurrent edit")
            else:
                manifest.manifest_path(state, "alpha").unlink()
            yield held

    monkeypatch.setattr(library_lock, "acquire_library_lock", acquire)
    result = work.build(options, code=5)
    assert result.outcomes == []
    assert work.tree() == {}
    if change not in {"registry", "manifest"}:
        assert not work.state.config_path.exists()


def test_revalidation_uses_canonical_ownership_digest(work, update, monkeypatch):
    tree = work.tree()
    original = library_lock.acquire_library_lock

    @contextmanager
    def acquire(state, **kwargs):
        with original(state, **kwargs) as held:
            document = lockfile.read_lockfile(state)
            entry, = document["sources"]
            assert type(entry["imported_skill_count"]) is int and entry["imported_skill_count"] == 1
            before = rules.lock_entry_sha256(entry)
            entry["imported_skill_count"] = 1.0
            assert before != rules.lock_entry_sha256(entry)
            lockfile.write_lockfile(held, document)
            yield held

    def prepare(*args, **kwargs):
        pytest.fail("ownership revalidation must happen before preparing a journal")

    monkeypatch.setattr(library_lock, "acquire_library_lock", acquire)
    monkeypatch.setattr(journal, "prepare_journal", prepare)
    result = work.build(SKIP, code=5)
    assert "preflight inputs changed" in diagnostics(result)
    assert work.tree() == tree and journal.list_journals(work.state) == {}
    assert type(work.owned()["alpha"]["imported_skill_count"]) is float


def test_missing_library_and_state_overlap_fail_read_only(work, monkeypatch):
    work.library.rmdir()
    assert work.build(code=5).outcomes == []
    assert not work.state.root.exists()
    work.library.mkdir()
    monkeypatch.setenv("SKILL_CRIB_HOME", str(work.library / "overlap"))
    assert work.check(code=5).outcomes == []
    assert work.tree() == {}


@pytest.mark.parametrize("by", [None, "release-team"])
def test_default_fetched_then_approve_and_apply_pinned_revision(work, remote, monkeypatch, by):
    first = remote({"SKILL.md": SKILL})
    result = work.build(code=2)
    live = work.live()
    assert live["manifest_id"] in diagnostics(result)
    assert "approval required" in diagnostics(result)
    assert "approval" not in live and work.tree() == {} and not work.owned()

    work.approve(by=by)
    approved = work.live()
    assert approved["approval"]["approved_by"] == (by or "local")
    path = manifest.manifest_path(work.state, "alpha")
    approval_bytes = path.read_bytes()
    work.approve(by="ignored-on-repeat")
    assert path.read_bytes() == approval_bytes
    remote({"SKILL.md": SKILL + b"new upstream revision"})

    def unexpected(*args, **kwargs):
        pytest.fail("build must use the pinned revision")

    monkeypatch.setattr(fetcher, "resolve_revision", unexpected)
    index = work.state.index_path
    index.write_bytes(b"existing index")
    work.build()
    assert (work.library / "vendor/alpha/SKILL.md").read_bytes() == SKILL
    assert work.owned()["alpha"]["revision"] == first
    assert work.owned()["alpha"]["review"] == {"manifest_id": approved["manifest_id"], "approval": "approved"}
    assert index.read_bytes() == b"existing index"
    assert not work.review().exists()
    work.approve(by="ignored-after-apply")
    assert path.read_bytes() == approval_bytes


@pytest.mark.parametrize("exclude_before,exclude_after", [
    (False, False), (False, True), (True, False),
], ids=["same-declaration", "add-empty-exclude", "omit-empty-exclude"])
def test_no_review_records_bypass_then_approval_updates_manifest_only(
    work, remote, monkeypatch, exclude_before, exclude_after,
):
    remote({"SKILL.md": SKILL})
    work.declare({**ALPHA, "exclude": []} if exclude_before else ALPHA)
    work.build(SKIP)
    entry = work.owned()["alpha"]
    live = work.live()
    assert entry["review"] == {"manifest_id": live["manifest_id"], "approval": "skipped"}
    lock_path = work.state.library_dir / "sources.lock.json"
    lock_bytes = lock_path.read_bytes()
    work.approve(by="team")
    assert work.live()["approval"]["approved_by"] == "team"
    assert work.owned()["alpha"] == entry
    work.declare({**ALPHA, "exclude": []} if exclude_after else ALPHA)

    def prepare(*args, **kwargs):
        pytest.fail("repeat build must not journal an approval-history change")

    monkeypatch.setattr(journal, "prepare_journal", prepare)
    assert work.build().outcomes[0].status == "up-to-date"
    assert lock_path.read_bytes() == lock_bytes
    assert journal.list_journals(work.state) == {}


@pytest.mark.parametrize("source_path,local_prefix", [
    ("skills/", ""), ("./skills", ""), ("skills/.", ""), ("skills//", ""), ("./.", "skills/"),
], ids=["trailing-slash", "leading-dot", "trailing-dot", "double-slash", "root-dots"])
def test_approved_build_preserves_filenames_for_equivalent_source_path_spellings(
    work, remote, source_path, local_prefix,
):
    work.declare({**ALPHA, "source_path": source_path})
    remote({"skills/SKILL.md": SKILL, "skills/notes.md": b"notes"})
    work.build(DRY)
    work.approve()
    work.build()
    expected = {local_prefix + "SKILL.md": SKILL, local_prefix + "notes.md": b"notes"}
    actual = content_snapshot(file_snapshot(work.library / ALPHA["destination"]))
    assert {path: content for path, content in actual.items() if content is not None} == expected
    assert [entry["path"] for entry in work.owned()["alpha"]["owned_paths"]] == sorted(expected)


def test_explicit_no_review_records_skip_on_first_apply_of_approved_manifest(work, remote):
    remote({"SKILL.md": SKILL})
    work.build(DRY)
    work.approve()
    approved = work.live()
    assert work.build(SKIP).outcomes[0].status == "imported"
    assert work.owned()["alpha"]["review"] == {"manifest_id": approved["manifest_id"], "approval": "skipped"}
    assert work.live() == approved


@pytest.mark.parametrize("backup", [False, True], ids=["complete", "restorable-backup"])
def test_dry_run_reuses_pinned_review_without_inventory_or_fetch(work, remote, monkeypatch, backup):
    revision = remote({"SKILL.md": SKILL, "extra.md": b"extra"})
    work.build(DRY)
    directory = work.review()
    original = file_snapshot(directory)
    if backup:
        directory.rename(directory.with_name(".previous-interrupted"))
    work.declare({**ALPHA, "ref": revision, "exclude": ["extra.md"]})

    def unexpected(*args, **kwargs):
        pytest.fail("a pinned review with verified bytes needs no remote data")

    monkeypatch.setattr(fetcher, "inventory", unexpected)
    monkeypatch.setattr(fetcher, "_fetch_entries", unexpected)
    assert work.build(DRY).outcomes[0].status == "review"
    live = work.live()
    assert live["revision"] == revision and live["declaration"]["ref"] == revision
    assert live["selection"]["imported"] == ["SKILL.md"]
    assert file_snapshot(directory) == original


def test_dry_run_summary_and_lock_reports_come_from_verified_bytes(work, remote, monkeypatch):
    work.declare({**ALPHA, "source_path": "skills", "exclude": ["skills/excluded"]})
    remote({
        "skills/selected/SKILL.md": SKILL + b"See [details](missing.md).\n",
        "skills/excluded/SKILL.md": SKILL,
        "skills/selected/payload.bin": b"\x00",
        "outside.sh": b"#!/bin/sh\nprintf example\n",
    })
    result = work.build(DRY)
    assert "matched files 1, imported 1, omitted 3, excluded skills 1, dangling references 1" in diagnostics(result)
    assert 'matched "outside.sh" (suffix, shebang)' in diagnostics(result)
    assert "skills/excluded" in diagnostics(result) and "skills/selected/SKILL.md" in diagnostics(result)

    def unexpected(*args, **kwargs):
        pytest.fail("complete review blobs should be reused")

    marker = work.review() / ".fetched.json"
    original = marker.read_bytes(), marker.stat().st_mtime_ns
    with monkeypatch.context() as patch:
        patch.setattr(fetcher, "_fetch_entries", unexpected)
        work.build(DRY)
    assert (marker.read_bytes(), marker.stat().st_mtime_ns) == original
    work.approve()
    work.build(BuildOptions(keep=True))
    entry = work.owned()["alpha"]
    live = work.live()
    assert entry["source_path"] == "skills" and entry["exclude"] == ["skills/excluded"]
    assert entry["imported_skill_count"] == 1
    assert [item["path"] for item in entry["owned_paths"]] == ["selected/SKILL.md"]
    assert entry["excluded_skills"] == ["skills/excluded"]
    assert entry["dangling_references"] == [{
        "skill": "skills/selected", "file": "skills/selected/SKILL.md", "reference": "missing.md",
    }]
    assert entry["omitted_paths"] == live["selection"]["omitted"]
    assert work.review().is_dir()


def test_invalidation_reports_hashed_fields_in_contract_order(work, remote, monkeypatch):
    remote({"SKILL.md": SKILL, "doc.md": b"one"})
    work.build(DRY)
    old = work.live()
    work.declare({**ALPHA, "destination": "other", "exclude": ["doc.md"]})
    monkeypatch.setattr(fetcher, "COPY_POLICY_REVISION", "other-copy-policy")
    blob = fetcher.review_blob_path(work.state, "alpha", old["revision"], old["entries"][0]["sha256"])
    blob.write_bytes(b"damaged")
    work.approve(code=2)
    refused = work.build(SKIP, code=2)
    fields = "entries, selection, copy_policy_revision, destination, declaration"
    assert fields in diagnostics(refused)
    assert work.live() == old and work.tree() == {}

    remote({"SKILL.md": SKILL + b"new", "doc.md": b"one"})
    result = work.build(DRY)
    assert f"revision, {fields}" in diagnostics(result)
    assert old["manifest_id"] != work.live()["manifest_id"]
    assert work.build(BuildOptions(approve=(old["manifest_id"],)), code=1).outcomes == []

    work.declare(BETA)
    removed = work.approve(code=2)
    assert "invalidated: source" in diagnostics(removed)


@pytest.mark.parametrize("same_revision", [False, True], ids=["new-revision", "same-revision"])
def test_remote_fetch_failure_preserves_previous_live_manifest_and_review(work, remote, monkeypatch, same_revision):
    remote({"SKILL.md": SKILL})
    work.build(DRY)
    work.approve()
    old = work.live()
    review_dir = work.review()
    previous = file_snapshot(review_dir)
    if same_revision:
        changed = {**ALPHA, "url": BETA["url"]}
        assert remote({"SKILL.md": SKILL}, changed) == old["revision"]
        work.declare(changed)
    else:
        remote({"SKILL.md": SKILL + b"new"})

    def fail(*args, **kwargs):
        raise fetcher.RemoteFetchError()

    monkeypatch.setattr(fetcher, "_fetch_entries", fail)
    assert work.build(DRY, code=4).outcomes[0].status == "remote-error"
    assert work.live() == old and file_snapshot(review_dir) == previous and work.tree() == {}


def test_inventory_policy_and_damaged_live_manifest_have_distinct_codes(work, remote, monkeypatch):
    remote({"SKILL.md": SKILL})
    with monkeypatch.context() as patch:
        def blocked(*args, **kwargs):
            raise fetcher.SourcePathRefused("source_path is blocked by the copy policy")

        patch.setattr(fetcher, "inventory", blocked)
        assert work.build(DRY, code=2).outcomes[0].status == "refused"
    work.build(DRY)
    manifest.manifest_path(work.state, "alpha").write_bytes(b"bad local manifest")
    for options in (DRY, SKIP):
        assert work.build(options, code=5).outcomes[0].status == "local-state-error"


def test_review_cleanup_failure_remains_success_and_registration_is_visible(work, remote, monkeypatch):
    remote({"SKILL.md": SKILL})

    def held(*args, **kwargs):
        raise PermissionError(5, "private diagnostic", work.library)

    with monkeypatch.context() as patch:
        patch.setattr(doctor, "_remove_tree", held)
        result = work.build(SKIP)
    assert "skill-crib doctor --prune" in result.stderr_lines[0]
    assert "private diagnostic" not in diagnostics(result)
    assert work.review().exists()
    assert work.state.key in work.state.read_config()["libraries"]
    assert all("orphan" not in line for line in doctor.inspect(None, [], prune=False).lines)
    work.build(SKIP)
    assert not work.review().exists()


def test_repeated_build_preserves_library_and_lock_bytes(work, remote):
    remote({"SKILL.md": SKILL, "doc.md": b"abc\n"})
    work.build(KEEP)
    state = work.state
    checks = [state.library_dir / filename for filename in ("sources.lock.json", "lock.published")]
    prior_lock = [(path.read_bytes(), path.stat().st_mtime_ns) for path in checks]
    tree = work.tree()
    review_tree = file_snapshot(work.review())
    result = work.build(KEEP)
    assert result.outcomes[0].status == "up-to-date"
    assert work.tree() == tree and file_snapshot(work.review()) == review_tree
    assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in checks] == prior_lock
    assert journal.list_journals(state) == {}


def test_clean_builds_publish_identical_content_and_portable_reports(work, remote):
    remote({"SKILL.md": SKILL, "doc.md": b"abc\n", "omitted.bin": b"\x00"})
    work.build(SKIP)
    other = work.library.with_name("second-library")
    other.mkdir()
    clone = Workspace(other, work.declaration)
    clone.build(SKIP)
    assert content_snapshot(work.tree()) == content_snapshot(clone.tree())
    first, second = work.owned()["alpha"], clone.owned()["alpha"]
    assert {**first, "imported_at": second["imported_at"]} == second


def test_empty_selection_publishes_ownership_without_creating_destination(work, remote):
    remote({"omitted.bin": b"\x00"})
    work.build(SKIP)
    entry = work.owned()["alpha"]
    assert entry["imported_skill_count"] == 0 and entry["owned_paths"] == []
    assert entry["omitted_paths"] == work.live()["selection"]["omitted"]
    assert work.tree() == {} and not work.review().exists()
    assert work.build(SKIP).outcomes[0].status == "up-to-date"


@pytest.mark.parametrize("approve", [False, True], ids=["build", "approve"])
def test_writing_build_backfills_marker_using_ownership_mtime(work, remote, approve):
    remote({"SKILL.md": SKILL})
    work.build(KEEP)
    paths = work.state.library_dir
    marker = paths / "lock.published"
    marker.unlink()
    previous = (paths / "sources.lock.json").read_bytes()
    work.check()
    work.build(DRY)
    assert not marker.exists()
    if approve:
        work.approve()
    else:
        work.build(KEEP)
    published = lockfile.read_lock_published_marker(work.state)
    assert published["first_published_at"] == library_lock._format_utc(
        lockfile._lock_mtime(lockfile._read_pair(work.state)[0])
    )
    assert (paths / "sources.lock.json").read_bytes() == previous


def test_c8_retains_ownership_even_if_tree_missing_and_reserves_destination(work, remote):
    remote({"SKILL.md": SKILL})
    remote({"SKILL.md": SKILL}, BETA)
    work.build(SKIP)
    old = work.owned()["alpha"]
    shutil.rmtree(work.library / "vendor/alpha")
    work.declare({**BETA, "destination": "vendor/alpha/child"})
    result = work.build(SKIP, code=6)
    assert "C8" in diagnostics(result) and "C2" in diagnostics(result)
    assert work.owned() == {"alpha": old}
    assert not (work.library / "vendor/alpha").exists()


def content_snapshot(tree):
    return {name: None if state is None else state[0] for name, state in tree.items()}


@pytest.fixture
def update(work, remote):
    remote({
        "SKILL.md": SKILL, "Slot.md": b"old file", "empty/child/old.md": b"remove",
        "local/old.md": b"remove this too",
    })
    work.build(KEEP)
    (work.library / "vendor/alpha/reuse").mkdir()
    (work.library / "vendor/alpha/local/unowned.md").write_bytes(b"user content")
    before = content_snapshot(work.tree())
    first = work.owned()["alpha"]
    remote({"SKILL.md": SKILL + b"update", "slot.md/deep/SKILL.md": SKILL, "reuse/new.md": b"new"})
    work.build(DRY)
    return before, first


def interrupt(work, monkeypatch, point):
    with monkeypatch.context() as patch:
        if point in ("prepared", "lock-replaced", "published"):
            original = journal.advance_phase
            stop = {"prepared": "writing", "lock-replaced": "published", "published": "completed"}[point]

            def advance(state, source, phase):
                if phase == stop:
                    raise KeyboardInterrupt
                return original(state, source, phase)

            patch.setattr(journal, "advance_phase", advance)
        elif point == "staged":
            original = journal._Entry.replace

            def replace(entry, target):
                # Windows entries carry full paths. POSIX entries are fd-relative.
                if Path(entry.name).name.startswith(".apply-") and Path(target.name).name == "SKILL.md":
                    if (work.library / "vendor/alpha/SKILL.md").read_bytes() == SKILL + b"update":
                        raise KeyboardInterrupt
                original(entry, target)

            patch.setattr(journal._Entry, "replace", replace)
        else:
            original = importer._publish_file

            def publish(tree, files, target, blob):
                original(tree, files, target, blob)
                raise KeyboardInterrupt

            patch.setattr(importer, "_publish_file", publish)
        work.build(SKIP, code=130)


def interrupt_lock_publication(work, monkeypatch):
    def write_lockfile(lock, document):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(lockfile, "write_lockfile", write_lockfile)
        work.build(SKIP, code=130)


def interrupt_recovery_checkpoint(work, monkeypatch):
    def checkpoint(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(journal, "_checkpoint", checkpoint)
        work.build(SKIP, code=130)


def prepare_dropped_file_update(work, remote, updated):
    remote({"SKILL.md": SKILL, "drop.md": b"drop", "changed.md": b"original"})
    work.build(SKIP)
    dropped = work.library / "vendor/alpha/drop.md"
    dropped.unlink()
    remote(updated)
    work.build(DRY)
    return dropped


def prepare_dropped_ancestor_update(work, remote, owned_directory, created_file):
    remote({"SKILL.md": SKILL, f"{owned_directory}/drop.md": b"drop"})
    work.build(SKIP)
    destination = work.library / "vendor/alpha"
    dropped = destination / owned_directory / "drop.md"
    dropped.unlink()
    directory = dropped.parent
    while directory != destination:
        directory.rmdir()
        directory = directory.parent
    remote({"SKILL.md": SKILL, created_file: b"created"})
    work.build(DRY)
    return destination / created_file


@pytest.mark.parametrize("point,phase", [
    ("prepared", "prepared"), ("writing", "writing"), ("lock-replaced", "writing"), ("published", "published"),
    ("rolling-back", "rolling_back"),
])
def test_c10_recovery_closes_or_rolls_back_before_build(work, update, monkeypatch, point, phase):
    before, first = update
    interrupt(work, monkeypatch, point)
    if point == "rolling-back":
        def interrupt_rollback(*args):
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(journal, "_checkpoint", interrupt_rollback)
            work.build(SKIP, code=130)
    assert journal.read_journal(work.state, "alpha")["phase"] == phase
    original = importer._build_source
    published = point in ("lock-replaced", "published")
    checked = []

    def verify_recovery(*args, **kwargs):
        checked.append(True)
        assert journal.read_journal(work.state, "alpha") is None
        if published:
            assert work.owned()["alpha"]["revision"] == work.live()["revision"]
            assert (work.library / "vendor/alpha/Slot.md/deep/SKILL.md").read_bytes() == SKILL
        else:
            assert work.owned()["alpha"] == first
            assert content_snapshot(work.tree()) == before
            assert (work.library / "vendor/alpha/Slot.md").is_file()
        return original(*args, **kwargs)

    monkeypatch.setattr(importer, "_build_source", verify_recovery)
    result = work.build(SKIP)
    assert checked == [True]
    assert ("closed published operation" if published else "restored prior state") in diagnostics(result)
    destination = work.library / "vendor/alpha"
    assert (destination / "empty/child").is_dir()
    assert (destination / "reuse/new.md").read_bytes() == b"new"
    assert (destination / "local/unowned.md").read_bytes() == b"user content"
    assert not (destination / "local/old.md").exists()
    assert "left in place" in diagnostics(result)
    assert journal.list_journals(work.state) == {}


def test_published_recovery_preserves_empty_directories(work, update, monkeypatch):
    interrupt(work, monkeypatch, "published")
    obsolete = work.library / "vendor/alpha/empty"
    assert journal.read_journal(work.state, "alpha")["phase"] == "published"
    assert (obsolete / "child").is_dir()

    result = work.build(SKIP)
    assert result.outcomes[0].status == "up-to-date"
    assert "closed published operation" in diagnostics(result)
    assert (obsolete / "child").is_dir() and journal.list_journals(work.state) == {}


def test_forward_build_deletes_only_owned_files_and_preserves_empty_directories(work, update):
    result = work.build(SKIP)
    assert result.outcomes[0].status == "imported"
    destination = work.library / "vendor/alpha"
    assert not (destination / "empty/child/old.md").exists()
    assert not (destination / "local/old.md").exists()
    assert (destination / "empty/child").is_dir()
    assert (destination / "local/unowned.md").read_bytes() == b"user content"
    assert journal.list_journals(work.state) == {}


def test_completed_journal_cleanup_preserves_a_new_user_directory(work, update, monkeypatch):
    def interrupt_cleanup(state, source_id):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(journal, "cleanup_completed", interrupt_cleanup)
        work.build(SKIP, code=130)
    assert journal.read_journal(work.state, "alpha")["phase"] == "completed"
    obsolete = work.library / "vendor/alpha/empty"
    user_directory = obsolete / "user"
    user_directory.mkdir()

    result = work.build(SKIP)
    assert result.outcomes[0].status == "up-to-date"
    assert 'left in place "vendor/alpha/empty"' in diagnostics(result)
    assert user_directory.is_dir() and journal.list_journals(work.state) == {}


def test_forward_delete_preserves_preexisting_empty_directory_after_published_recovery(
    work, remote, monkeypatch,
):
    remote({"SKILL.md": SKILL})
    work.build(SKIP)
    personal = work.library / "vendor/alpha/personal"
    personal.mkdir()
    notes = personal / "notes.md"

    for published in (False, True):
        remote({"SKILL.md": SKILL, "personal/notes.md": b"notes"})
        work.build(DRY)
        work.build(SKIP)
        assert notes.read_bytes() == b"notes"

        remote({"SKILL.md": SKILL})
        work.build(DRY)
        if published:
            interrupt(work, monkeypatch, "published")
            assert journal.read_journal(work.state, "alpha")["phase"] == "published"
            result = work.build(SKIP)
            assert "closed published operation" in diagnostics(result)
        else:
            result = work.build(SKIP)
        assert result.exit_code == 0
        assert not notes.exists()
        assert personal.is_dir() and list(personal.iterdir()) == []


def test_crash_before_forward_stage_rename_cleans_temporary_and_recovers(work, remote, monkeypatch):
    remote({"SKILL.md": SKILL})
    work.build(DRY)
    files = journal._ApplyFiles(work.state, "alpha")
    write_atomic = journal._atomic_write

    def interrupt_stage(path, temporary, write, *, mode):
        if path == files.staging:
            journal._write_new(journal._Entry(temporary), write, mode=mode)
            raise KeyboardInterrupt
        write_atomic(path, temporary, write, mode=mode)

    with monkeypatch.context() as patch:
        patch.setattr(journal, "_atomic_write", interrupt_stage)
        work.build(SKIP, code=130)
    assert journal.read_journal(work.state, "alpha")["phase"] == "writing"
    assert files.staging_temporary.is_file() and not files.staging.exists()

    assert "restored prior state" in diagnostics(work.build(SKIP))
    assert not list(files.directory.glob("*.apply*"))
    index.build_index(work.library)
    report = doctor.inspect(str(work.library), [], prune=False)
    assert not report.unhealthy and not report.input_errors, report.lines


def test_conversion_recovers_interrupted_sibling_stage_after_dry_run_replaces_manifest(
    work, update, remote, monkeypatch,
):
    before, first = update
    interrupt(work, monkeypatch, "staged")
    assert journal.read_journal(work.state, "alpha")["phase"] == "writing"
    staged = list((work.library / "vendor/alpha/Slot.md/deep").glob(".apply-*.tmp"))
    assert len(staged) == 1 and staged[0].read_bytes() == SKILL
    old_manifest = work.live()
    remote({"SKILL.md": SKILL + b"another change"})
    result = work.build(DRY)
    assert "unfinished journal (writing)" in diagnostics(result)
    assert work.live()["manifest_id"] != old_manifest["manifest_id"]
    assert staged[0].is_file()
    original = importer._build_source

    def verify_recovery(*args, **kwargs):
        assert work.owned()["alpha"] == first
        assert content_snapshot(work.tree()) == before
        return original(*args, **kwargs)

    monkeypatch.setattr(importer, "_build_source", verify_recovery)
    work.build(SKIP)
    assert journal.list_journals(work.state) == {}
    assert not list(work.library.rglob(".apply-*.tmp"))


def test_c10_validates_planned_tree_before_discarding_apply_stage(work, update, monkeypatch):
    interrupt(work, monkeypatch, "staged")
    temporary, = (work.library / "vendor/alpha/Slot.md/deep").glob(".apply-*.tmp")
    temporary_bytes = temporary.read_bytes()
    changed = work.library / "vendor/alpha/SKILL.md"
    changed.write_bytes(b"third party")
    journal_path = work.state.library_dir / "journal/src-alpha.json"
    journal_bytes = journal_path.read_bytes()

    result = work.build(SKIP, code=5)
    assert 'journal named case 1: unexpected tree or ownership state at "vendor/alpha/SKILL.md"' in diagnostics(result)
    assert changed.read_bytes() == b"third party"
    assert temporary.read_bytes() == temporary_bytes
    assert journal_path.read_bytes() == journal_bytes
    assert journal.read_journal(work.state, "alpha")["phase"] == "writing"


def test_c10_preserves_a_third_party_edit_to_the_sealed_sibling_stage(work, update, monkeypatch):
    interrupt(work, monkeypatch, "staged")
    temporary, = (work.library / "vendor/alpha/Slot.md/deep").glob(".apply-*.tmp")
    temporary.write_bytes(b"third party content")
    snapshot = work.tree()
    result = work.build(SKIP, code=5)
    assert "journal named case 1" in diagnostics(result)
    assert journal.read_journal(work.state, "alpha")["phase"] == "writing"
    assert work.tree() == snapshot


@pytest.mark.parametrize("damage,case", [
    ("tree", 1), ("lock", 1), ("missing-before-image", 2), ("damaged-before-image", 2),
])
def test_named_recovery_cases_fail_only_their_source(work, remote, update, monkeypatch, damage, case):
    interrupt(work, monkeypatch, "writing")
    interrupted = journal.read_journal(work.state, "alpha")
    changed = work.library / "vendor/alpha/SKILL.md"
    if damage == "tree":
        changed.write_bytes(b"third party")
    elif damage == "lock":
        ownership = lockfile.read_lockfile(work.state)
        ownership["sources"][0]["tool_version"] = "third-party"
        with library_lock.acquire_library_lock(work.state, command="build") as lock:
            lockfile.write_lockfile(lock, ownership)
    else:
        image = journal._JournalFiles(work.state, "alpha").before / interrupted["before_images"][0]["sha256"]
        if damage.startswith("missing"):
            image.unlink()
        else:
            image.write_bytes(b"damaged")
    before = file_snapshot(work.library / "vendor/alpha")
    record_before = work.owned()["alpha"]
    work.declare(ALPHA, BETA)
    remote({"SKILL.md": SKILL}, BETA)
    result = work.build(SKIP, code=6)
    assert f"journal named case {case}" in diagnostics(result)
    assert {outcome.source_id: outcome.exit_code for outcome in result.outcomes} == {"alpha": 5, "beta": 0}
    assert file_snapshot(work.library / "vendor/alpha") == before
    assert work.owned()["alpha"] == record_before
    assert (work.library / "vendor/beta/SKILL.md").read_bytes() == SKILL


def test_interrupted_removed_source_is_recovered_and_then_retained(work, remote, update, monkeypatch):
    before, first = update
    interrupt(work, monkeypatch, "writing")
    work.declare(BETA)
    remote({"SKILL.md": SKILL}, BETA)
    result = work.build(SKIP)
    assert "restored prior state" in diagnostics(result) and "C8" in diagnostics(result)
    assert work.owned()["alpha"] == first
    assert content_snapshot(file_snapshot(work.library / "vendor/alpha")) == {
        path.removeprefix("vendor/alpha/"): value for path, value in before.items() if path.startswith("vendor/alpha/")
    }


@pytest.mark.parametrize("point,before_phase,after_phase", [
    ("prepared", "prepared", "prepared"),
    ("writing", "writing", "writing"),
    ("staged", "writing", "writing"),
    ("lock-replaced", "writing", "writing"),
    ("published", "published", "published"),
])
def test_recovery_preserves_modified_unchanged_owned_path(work, remote, monkeypatch, point, before_phase, after_phase):
    files = {"SKILL.md": SKILL, "steady.md": b"steady", "changed.md": b"original"}
    remote(files)
    work.build(KEEP)
    remote({**files, "changed.md": b"updated"})
    work.build(DRY)
    destination = work.library / ALPHA["destination"]
    if point == "staged":
        replace = journal._Entry.replace

        def interrupt_replace(entry, target):
            if Path(entry.name).name.startswith(".apply-") and Path(target.name).name == "changed.md":
                raise KeyboardInterrupt
            return replace(entry, target)

        with monkeypatch.context() as patch:
            patch.setattr(journal._Entry, "replace", interrupt_replace)
            work.build(SKIP, code=130)
        assert len(list(destination.glob(".apply-*.tmp"))) == 1
    else:
        interrupt(work, monkeypatch, point)

    intent = journal.read_journal(work.state, "alpha")
    assert intent["phase"] == before_phase
    assert [write["path"] for write in intent["planned_writes"]] == ["changed.md"]
    record = work.owned()["alpha"]
    assert "steady.md" in {item["path"] for item in record["owned_paths"]}
    (destination / "steady.md").write_bytes(b"third party edit")
    before = file_snapshot(destination)

    if after_phase == "published":
        work.declare(BETA)
        remote({"SKILL.md": SKILL}, BETA)
        result = work.build(SKIP, code=6)
        assert (work.library / BETA["destination"] / "SKILL.md").read_bytes() == SKILL
        outcomes = {"alpha": 5, "beta": 0}
    else:
        result = work.build(SKIP, code=5)
        outcomes = {"alpha": 5}

    assert {outcome.source_id: outcome.exit_code for outcome in result.outcomes} == outcomes
    assert 'journal named case 1: unexpected tree or ownership state at "vendor/alpha/steady.md"' in diagnostics(result)
    assert journal.read_journal(work.state, "alpha") == {**intent, "phase": after_phase}
    assert file_snapshot(destination) == before
    assert work.owned()["alpha"] == record


@pytest.mark.parametrize("variant", [pytest.param("changed", id="changed-file"), pytest.param("empty", id="empty-plan")])
@pytest.mark.parametrize(
    "phase", [pytest.param(phase, id=phase) for phase in ("prepared", "writing", "rolling_back")]
)
def test_interrupted_build_recovers_user_deleted_upstream_dropped_path(work, remote, monkeypatch, variant, phase):
    updated = {"SKILL.md": SKILL, "changed.md": b"updated" if variant == "changed" else b"original"}
    dropped = prepare_dropped_file_update(work, remote, updated)
    if phase == "prepared":
        interrupt(work, monkeypatch, "prepared")
    else:
        interrupt_lock_publication(work, monkeypatch)
        if phase == "rolling_back":
            interrupt_recovery_checkpoint(work, monkeypatch)
    assert journal.read_journal(work.state, "alpha")["phase"] == phase

    result = work.build(SKIP)

    assert result.exit_code == 0
    assert "restored prior state" in diagnostics(result)
    assert not dropped.exists()
    paths = {item["path"] for item in work.owned()["alpha"]["owned_paths"]}
    assert "drop.md" not in paths
    if variant == "changed":
        assert (work.library / "vendor/alpha/changed.md").read_bytes() == b"updated"
    assert journal.list_journals(work.state) == {}


def test_interrupted_build_recovers_dropped_file_replaced_by_created_directory(work, remote, monkeypatch):
    dropped = prepare_dropped_file_update(work, remote, {
        "SKILL.md": SKILL,
        "changed.md": b"original",
        "drop.md/nested.md": b"nested",
    })
    interrupt_lock_publication(work, monkeypatch)
    assert journal.read_journal(work.state, "alpha")["phase"] == "writing"
    assert dropped.is_dir()
    assert (dropped / "nested.md").read_bytes() == b"nested"

    result = work.build(SKIP)

    assert result.exit_code == 0
    assert "restored prior state" in diagnostics(result)
    assert dropped.is_dir()
    assert (dropped / "nested.md").read_bytes() == b"nested"
    paths = {item["path"] for item in work.owned()["alpha"]["owned_paths"]}
    assert "drop.md" not in paths and "drop.md/nested.md" in paths
    assert journal.list_journals(work.state) == {}


@pytest.mark.parametrize(
    "phase", [pytest.param(phase, id=phase) for phase in ("prepared", "writing", "rolling_back")]
)
def test_interrupted_build_recovers_dropped_nested_path_replaced_by_created_file(
    work, remote, monkeypatch, phase,
):
    created = prepare_dropped_ancestor_update(work, remote, "sub.md", "sub.md")
    if phase == "prepared":
        interrupt(work, monkeypatch, "prepared")
    else:
        interrupt_lock_publication(work, monkeypatch)
        if phase == "rolling_back":
            interrupt_recovery_checkpoint(work, monkeypatch)
    assert journal.read_journal(work.state, "alpha")["phase"] == phase

    result = work.build(SKIP)

    assert result.exit_code == 0
    assert "restored prior state" in diagnostics(result)
    assert created.read_bytes() == b"created"
    paths = {item["path"] for item in work.owned()["alpha"]["owned_paths"]}
    assert "sub.md" in paths and "sub.md/drop.md" not in paths
    assert journal.list_journals(work.state) == {}


@pytest.mark.parametrize("owned_directory,created_file", [
    pytest.param("a/b.md", "a/b.md", id="deep"),
    pytest.param("Sub.md", "sub.md", id="case-alias"),
    pytest.param("ß.md", "ss.md", id="distinct-collision"),
])
def test_interrupted_build_recovers_created_file_ancestor_variants(
    work, remote, monkeypatch, owned_directory, created_file,
):
    created = prepare_dropped_ancestor_update(work, remote, owned_directory, created_file)
    interrupt_lock_publication(work, monkeypatch)
    assert journal.read_journal(work.state, "alpha")["phase"] == "writing"

    result = work.build(SKIP)

    assert result.exit_code == 0
    assert "restored prior state" in diagnostics(result)
    assert created.read_bytes() == b"created"
    paths = {item["path"] for item in work.owned()["alpha"]["owned_paths"]}
    assert created_file in paths and f"{owned_directory}/drop.md" not in paths
    assert journal.list_journals(work.state) == {}


@pytest.mark.parametrize(
    "replacement", [pytest.param("directory", id="directory"), pytest.param("symlink", id="symlink")]
)
def test_interrupted_build_rejects_replacement_of_created_file_ancestor(work, remote, monkeypatch, replacement):
    created = prepare_dropped_ancestor_update(work, remote, "sub.md", "sub.md")
    interrupt_lock_publication(work, monkeypatch)
    assert created.read_bytes() == b"created"
    created.unlink()
    if replacement == "directory":
        created.mkdir()
    else:
        target = work.library.parent / "elsewhere"
        target.write_bytes(b"target")
        linked(created, target, "symlink")
    destination = work.library / "vendor/alpha"
    before = file_snapshot(destination)
    journal_path = work.state.library_dir / "journal/src-alpha.json"
    journal_bytes = journal_path.read_bytes()

    result = work.build(SKIP, code=5)

    assert 'journal named case 1: unexpected tree or ownership state at "vendor/alpha/sub.md/drop.md"' in diagnostics(result)
    assert journal.read_journal(work.state, "alpha")["phase"] == "writing"
    assert journal_path.read_bytes() == journal_bytes
    assert file_snapshot(destination) == before


@pytest.mark.parametrize("replacement", [pytest.param("file", id="file"), pytest.param("directory", id="directory")])
def test_interrupted_build_rejects_distinct_collision_file_ancestor(work, remote, monkeypatch, replacement):
    owned, created_file = distinct_collision_pair(work.library.parent)
    created = prepare_dropped_ancestor_update(work, remote, owned, created_file)
    interrupt_lock_publication(work, monkeypatch)
    assert created.read_bytes() == b"created"
    distinct = work.library / "vendor/alpha" / owned
    if replacement == "file":
        distinct.write_bytes(b"third party")
    else:
        distinct.mkdir()
    destination = work.library / "vendor/alpha"
    before = file_snapshot(destination)
    journal_path = work.state.library_dir / "journal/src-alpha.json"
    journal_bytes = journal_path.read_bytes()

    result = work.build(SKIP, code=5)

    expected = f'journal named case 1: unexpected tree or ownership state at "vendor/alpha/{owned}/drop.md"'
    assert expected in diagnostics(result)
    assert journal.read_journal(work.state, "alpha")["phase"] == "writing"
    assert journal_path.read_bytes() == journal_bytes
    assert file_snapshot(destination) == before


@pytest.mark.parametrize(
    "replacement",
    [pytest.param("file", id="file"), pytest.param("directory", id="directory"), pytest.param("symlink", id="symlink")],
)
def test_interrupted_build_rejects_replacement_at_dropped_owned_path(work, remote, monkeypatch, replacement):
    dropped = prepare_dropped_file_update(work, remote, {"SKILL.md": SKILL, "changed.md": b"updated"})
    interrupt_lock_publication(work, monkeypatch)
    if replacement == "file":
        dropped.write_bytes(b"third party")
    elif replacement == "directory":
        dropped.mkdir()
    else:
        target = work.library.parent / "elsewhere"
        target.write_bytes(b"target")
        linked(dropped, target, "symlink")
    destination = work.library / "vendor/alpha"
    before = file_snapshot(destination)
    journal_bytes = (work.state.library_dir / "journal/src-alpha.json").read_bytes()

    result = work.build(SKIP, code=5)

    assert 'journal named case 1: unexpected tree or ownership state at "vendor/alpha/drop.md"' in diagnostics(result)
    assert journal.read_journal(work.state, "alpha")["phase"] == "writing"
    assert (work.state.library_dir / "journal/src-alpha.json").read_bytes() == journal_bytes
    assert file_snapshot(destination) == before


def test_published_recovery_rejects_deleted_unchanged_owned_path(work, remote, monkeypatch):
    files = {"SKILL.md": SKILL, "steady.md": b"steady", "changed.md": b"original"}
    remote(files)
    work.build(SKIP)
    remote({**files, "changed.md": b"updated"})
    work.build(DRY)
    interrupt(work, monkeypatch, "published")
    destination = work.library / ALPHA["destination"]
    (destination / "steady.md").unlink()
    intent = journal.read_journal(work.state, "alpha")
    record = work.owned()["alpha"]
    before = file_snapshot(destination)

    result = work.build(SKIP, code=5)

    assert 'journal named case 1: unexpected tree or ownership state at "vendor/alpha/steady.md"' in diagnostics(result)
    assert journal.read_journal(work.state, "alpha") == intent
    assert file_snapshot(destination) == before
    assert work.owned()["alpha"] == record


def test_recovery_preserves_a_new_owners_overlapping_path(work, remote, monkeypatch):
    remote({"SKILL.md": SKILL})
    interrupt(work, monkeypatch, "writing")
    assert work.owned() == {}
    before = work.tree()
    source = {**BETA, "destination": ALPHA["destination"]}
    adoption = {
        **source, "source_path": ".", "tool_version": "fixture", "provenance": "adopted",
        "owned_paths": [], "imported_skill_count": 0,
        "excluded_skills": [], "dangling_references": [], "omitted_paths": [],
    }
    with library_lock.acquire_library_lock(work.state, command="build") as lock:
        lockfile.write_lockfile(lock, {"schema_version": 1, "sources": [adoption]})
    work.declare({**ALPHA, "source_path": ".git"})
    result = work.build(SKIP, code=6)
    assert "journal named case 1" in diagnostics(result)
    assert work.tree() == before and work.owned() == {"beta": adoption}


def test_check_and_dry_run_report_unfinished_journal_without_recovery(work, update, monkeypatch):
    interrupt(work, monkeypatch, "writing")
    before = work.tree(), file_snapshot(work.state.root)
    result = work.check(3)
    assert result.outcomes[0].status == "drift"
    assert "unfinished journal (writing)" in diagnostics(result)
    assert (work.tree(), file_snapshot(work.state.root)) == before
    intent = journal.read_journal(work.state, "alpha")
    ownership = lockfile.read_lockfile(work.state)
    result = work.build(DRY)
    assert "unfinished journal (writing)" in diagnostics(result)
    assert journal.read_journal(work.state, "alpha") == intent
    assert work.tree() == before[0] and lockfile.read_lockfile(work.state) == ownership


def test_check_refreshes_ownership_when_writer_finishes_before_first_probe(work, update, monkeypatch):
    interrupt(work, monkeypatch, "writing")
    _, prior = update
    assert work.owned()["alpha"] == prior
    original = library_lock.probe_library_lock
    probes = []

    def probe(state):
        probes.append(None)
        work.build(SKIP)
        assert not original(state)
        return False

    monkeypatch.setattr(library_lock, "probe_library_lock", probe)
    result = work.check()
    assert len(probes) == 1
    assert result.outcomes[0].status == "up-to-date"
    assert work.owned()["alpha"]["revision"] == work.live()["revision"] != prior["revision"]


def test_check_refreshes_ownership_when_writer_finishes_before_journal_scan(work, update, monkeypatch):
    interrupt(work, monkeypatch, "writing")
    _, prior = update
    original = journal.list_journals

    def scan(state):
        assert work.owned()["alpha"] == prior
        with monkeypatch.context() as patch:
            patch.setattr(journal, "list_journals", original)
            work.build(SKIP)
        assert original(state) == {}
        return {}

    monkeypatch.setattr(journal, "list_journals", scan)
    assert work.check().outcomes[0].status == "up-to-date"
    assert work.owned()["alpha"]["revision"] == work.live()["revision"] != prior["revision"]


def test_build_preserves_origin_of_an_unchanged_adopted_path(work, remote):
    remote({"SKILL.md": SKILL, "changed.md": b"old"})
    work.build(SKIP)
    document = lockfile.read_lockfile(work.state)
    for item in document["sources"][0]["owned_paths"]:
        item["origin"] = "adopted"
    with library_lock.acquire_library_lock(work.state, command="build") as lock:
        lockfile.write_lockfile(lock, document)

    remote({"SKILL.md": SKILL, "changed.md": b"new", "created.md": b"created"})
    work.build(DRY)
    work.build(SKIP)
    updated = lockfile.read_lockfile(work.state)
    lockfile.validate_lockfile(updated)
    assert {item["path"]: item["origin"] for item in updated["sources"][0]["owned_paths"]} == {
        "SKILL.md": "adopted", "changed.md": "imported", "created.md": "imported",
    }


def test_corrupt_journal_is_local_state_error_in_all_observing_modes(work, remote):
    remote({"SKILL.md": SKILL})
    path = work.state.library_dir / "journal" / "src-alpha.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"corrupt")
    snapshot = file_snapshot(work.state.root)
    result = work.check(5)
    assert result.outcomes[0].status == "local-state-error" and "C10" in diagnostics(result)
    assert file_snapshot(work.state.root) == snapshot
    for mode in (DRY, SKIP):
        assert work.build(mode, code=5).outcomes[0].status == "local-state-error"
    assert work.live() is None and work.tree() == {}
    assert path.read_bytes() == b"corrupt"


@pytest.mark.skipif(os.name != "nt", reason="Windows restricts replacement of a held file")
def test_windows_held_file_leaves_writing_journal_for_next_build(work, update):
    target = work.library / "vendor/alpha/SKILL.md"
    with target.open("rb"):
        result = work.build(SKIP, code=5)
        assert result.outcomes[0].status == "local-state-error"
        assert target.read_bytes() == SKILL
        assert journal.read_journal(work.state, "alpha")["phase"] == "writing"
    result = work.build(SKIP)
    assert "restored prior state" in diagnostics(result)
    assert target.read_bytes() == SKILL + b"update"
    assert journal.list_journals(work.state) == {}


@pytest.mark.skipif(os.name != "nt", reason="only Windows uses WinError retry")
@pytest.mark.parametrize("error", [5, 32])
def test_windows_transient_sharing_errors_are_retried(work, update, monkeypatch, error):
    original = journal._Entry.replace
    retried = []

    def replace(entry, target):
        if Path(entry.name).name.startswith(".apply-") and len(retried) < 2:
            retried.append(True)
            raise OSError(0, "held", str(work.library), error)
        original(entry, target)

    monkeypatch.setattr(journal._Entry, "replace", replace)
    work.build(SKIP)
    assert retried == [True, True]


def test_check_no_state_when_never_imported_and_never_probes_without_journal(work, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("an unimported source needs no remote or lock probe")

    monkeypatch.setattr(fetcher, "resolve_revision", unexpected)
    monkeypatch.setattr(library_lock, "probe_library_lock", unexpected)
    assert work.check(3).outcomes[0].status == "not-imported"
    assert not work.state.root.exists() and work.tree() == {}


def test_check_reports_every_status_and_applies_precedence_without_writes(work, remote):
    first = remote({"SKILL.md": SKILL})
    same_remote = {"url": ALPHA["url"]}
    beta = {**BETA, **same_remote}
    remote_error = {**same_remote, "id": "offline", "destination": "vendor/offline"}
    bad_journal = {**same_remote, "id": "local-error", "destination": "vendor/local-error"}
    adopted = {**same_remote, "id": "adopted", "destination": "vendor/adopted"}
    blocked = {**same_remote, "id": "blocked", "destination": "vendor/blocked", "source_path": ".git"}
    work.declare(ALPHA, beta, remote_error, bad_journal)
    work.build(SKIP)
    existing = lockfile.read_lockfile(work.state)
    adoption = {
        **{field: deepcopy(value) for field, value in existing["sources"][0].items()
           if field not in {"revision", "resolved_from", "imported_at", "review", "copy_policy_revision"}},
        **adopted, "provenance": "adopted", "owned_paths": [], "imported_skill_count": 0,
    }
    with library_lock.acquire_library_lock(work.state, command="build") as lock:
        lockfile.write_lockfile(lock, {**existing, "sources": [*existing["sources"], adoption]})
    record = work.state.library_dir / "journal" / "src-local-error.json"
    record.write_bytes(b"{broken")
    remote({"SKILL.md": SKILL + b"new"})
    steady = {**ALPHA, "ref": first}
    unreachable = {**remote_error, "ref": "refs/heads/missing"}
    snapshot = work.tree(), file_snapshot(work.state.root)

    work.declare(steady, beta, adopted, blocked, unreachable, bad_journal)
    outcomes = work.check(5).outcomes
    assert [item.status for item in outcomes] == [
        "up-to-date", "drift", "not-imported", "refused-policy", "remote-error", "local-state-error",
    ]
    by_status = {item.status: item for item in outcomes}
    assert by_status["up-to-date"].locked_revision == first
    assert by_status["up-to-date"].remote_revision == first
    assert by_status["drift"].locked_revision == first
    assert by_status["drift"].remote_revision is not None
    assert by_status["drift"].remote_revision != first
    assert by_status["remote-error"].locked_revision == first
    assert by_status["remote-error"].remote_revision is None
    assert by_status["not-imported"].locked_revision is None
    assert by_status["not-imported"].remote_revision is None
    record.unlink()
    snapshot = snapshot[0], file_snapshot(work.state.root)
    for expected, inputs in (
        (2, (steady, beta, adopted, blocked, unreachable)), (4, (steady, beta, adopted, unreachable)),
        (3, (steady, beta, adopted)), (0, (steady,)),
    ):
        work.declare(*inputs)
        work.check(expected)
        assert (work.tree(), file_snapshot(work.state.root)) == snapshot


def test_busy_library_is_local_state_error_and_probe_never_changes_lock(work, update, monkeypatch):
    interrupt(work, monkeypatch, "prepared")
    real_acquire = library_lock.acquire_library_lock
    with real_acquire(work.state, command="build"):
        snapshot = work.tree(), file_snapshot(work.state.root)
        monkeypatch.setattr(library_lock, "acquire_library_lock", partial(real_acquire, timeout=0))
        result = work.build(SKIP, code=5)
        assert "held" in diagnostics(result)
        monkeypatch.setattr(library_lock, "DEFAULT_LOCK_TIMEOUT", 0)
        result = work.check(5)
        assert "held" in diagnostics(result)
        assert (work.tree(), file_snapshot(work.state.root)) == snapshot


@pytest.mark.parametrize("codes,build,check", [
    ([], 0, 0), ([0], 0, 0), ([3, 0], 0, 3), ([0, 4], 6, 4),
    ([0, 5, 2, 4], 6, 5), ([0, 7, 5], 7, 7), ([0, 7, 130], 130, 130),
    ([5, 2, 4], 5, 5), ([2, 4, 3], 2, 2), ([4, 3], 4, 4), ([1, 5, 2, 4], 1, 1),
])
def test_exit_code_aggregation(codes, build, check):
    assert aggregate_exit_code(iter(codes)) == build
    assert aggregate_exit_code(iter(codes), check=True) == check


@pytest.mark.parametrize("failure,code", [
    (fetcher.RemoteFetchError, 6), (fetcher.InternalError, 7), (KeyboardInterrupt, 130),
])
def test_build_preserves_precedence_after_first_source_succeeds(work, remote, monkeypatch, failure, code):
    remote({"SKILL.md": SKILL})
    work.declare(ALPHA, BETA)
    resolve = fetcher.resolve_revision

    def resolve_one(url, ref):
        if url == BETA["url"]:
            raise failure()
        return resolve(url, ref)

    monkeypatch.setattr(fetcher, "resolve_revision", resolve_one)
    result = work.build(SKIP, code=code)
    assert result.outcomes[0].source_id == "alpha" and result.outcomes[0].exit_code == 0
    assert set(work.owned()) == {"alpha"}


LAUNCHER = b"#!/bin/sh\nexit 0\n"
VERSION_TEXT = b"1.2.3\n"


def _rewrite_live_manifest(work, **changes):
    path = manifest.manifest_path(work.state, "alpha")
    document = json.loads(path.read_bytes())
    document.update(changes)
    document["manifest_id"] = rules.manifest_id(document)
    path.write_bytes((json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode())
    return document


def test_policy_v5_imports_extensionless_launcher_and_version(work, remote):
    remote({
        "SKILL.md": SKILL,
        "scripts/impeccable": ("100755", LAUNCHER),
        "scripts/VERSION": VERSION_TEXT,
    })
    review = work.build(DRY)
    report = diagnostics(review)
    assert 'matched "scripts/impeccable" (executable_bit, shebang)' in report
    live = work.live()
    assert live["copy_policy_revision"] == "policy-v5"
    assert live["selection"]["imported"] == ["SKILL.md", "scripts/VERSION", "scripts/impeccable"]
    matched = {entry["path"]: entry["matched"] for entry in live["entries"]}
    assert matched["scripts/impeccable"] == ["executable_bit", "shebang"]
    work.approve()
    work.build()
    owned = {item["path"]: item["mode"] for item in work.owned()["alpha"]["owned_paths"]}
    assert owned["scripts/impeccable"] == "100755"
    assert owned["scripts/VERSION"] == "100644"
    assert work.owned()["alpha"]["copy_policy_revision"] == "policy-v5"
    launcher = work.library / "vendor" / "alpha" / "scripts" / "impeccable"
    version = work.library / "vendor" / "alpha" / "scripts" / "VERSION"
    assert launcher.read_bytes() == LAUNCHER
    assert version.read_bytes() == VERSION_TEXT
    if os.name == "posix":
        assert launcher.stat().st_mode & 0o777 == 0o755
        assert version.stat().st_mode & 0o777 == 0o644
    skill = catalog.scan(work.library).skills["vendor/alpha"]
    assert resources.read_resource(skill, "scripts/impeccable") == LAUNCHER.decode()
    assert resources.read_resource(skill, "scripts/VERSION") == VERSION_TEXT.decode()


def test_policy_v4_manifest_invalidates_on_copy_policy_revision(work, remote):
    remote({"SKILL.md": SKILL})
    work.build(DRY)
    _rewrite_live_manifest(work, copy_policy_revision="policy-v4")
    result = work.build(DRY)
    assert "invalidated fields copy_policy_revision" in diagnostics(result)
    assert work.live()["copy_policy_revision"] == "policy-v5"


def test_policy_v4_manifest_invalidates_selection_when_suffixless_files_become_eligible(work, remote):
    remote({
        "SKILL.md": SKILL,
        "scripts/impeccable": ("100755", LAUNCHER),
        "scripts/VERSION": VERSION_TEXT,
    })
    work.build(DRY)
    live = work.live()
    omitted = [
        *live["selection"]["omitted"],
        {"path": "scripts/VERSION", "reason": "suffix is not allowed"},
        {"path": "scripts/impeccable", "reason": "suffix is not allowed"},
    ]
    _rewrite_live_manifest(
        work,
        copy_policy_revision="policy-v4",
        selection={
            "imported": ["SKILL.md"],
            "omitted": sorted(omitted, key=lambda item: item["path"]),
        },
    )
    result = work.build(DRY)
    assert "invalidated fields selection, copy_policy_revision" in diagnostics(result)
    assert work.live()["selection"]["imported"] == ["SKILL.md", "scripts/VERSION", "scripts/impeccable"]


NO_SHEBANG = b"echo no shebang\n"


def _entry_map(document):
    return {entry["path"]: entry for entry in document["entries"]}


def test_forged_shebang_matched_invalidates_entries_and_refuses_reuse(work, remote):
    remote({"SKILL.md": SKILL, "scripts/run": ("100755", NO_SHEBANG)})
    work.build(DRY)
    live = work.live()
    reasons = {item["path"]: item["reason"] for item in live["selection"]["omitted"]}
    assert reasons["scripts/run"] == "suffix is not allowed"
    entries = []
    for entry in live["entries"]:
        entries.append({**entry, "matched": ["executable_bit", "shebang"]} if entry["path"] == "scripts/run" else entry)
    omitted = [item for item in live["selection"]["omitted"] if item["path"] != "scripts/run"]
    _rewrite_live_manifest(
        work,
        entries=entries,
        selection={
            "imported": sorted([*live["selection"]["imported"], "scripts/run"]),
            "omitted": omitted,
        },
    )
    forged = work.live()
    assert "entries" in manifest.invalidation_fields(work.state, forged, ALPHA)
    refused_approve = work.approve(code=2)
    assert "entries" in diagnostics(refused_approve)
    refused_build = work.build(SKIP, code=2)
    assert "entries" in diagnostics(refused_build)
    assert not (work.library / "vendor" / "alpha" / "scripts" / "run").exists()
    assert work.tree() == {}
    result = work.build(DRY)
    report = diagnostics(result)
    assert "invalidated fields" in report and "entries" in report
    live = work.live()
    reasons = {item["path"]: item["reason"] for item in live["selection"]["omitted"]}
    assert reasons["scripts/run"] == "suffix is not allowed"
    assert "scripts/run" not in live["selection"]["imported"]
    assert _entry_map(live)["scripts/run"]["matched"] == ["executable_bit"]


@pytest.mark.parametrize("forged_matched", [
    pytest.param(["shebang"], id="missing-executable-bit"),
    pytest.param(["executable_bit", "shebang"], id="forged-on-100644"),
])
def test_inconsistent_executable_bit_invalidates_entries(work, remote, forged_matched):
    remote({
        "SKILL.md": SKILL,
        "scripts/impeccable": ("100755", LAUNCHER),
        "notes": b"plain\n",
    })
    work.build(DRY)
    live = work.live()
    target = "scripts/impeccable" if forged_matched == ["shebang"] else "notes"
    entries = [
        {**entry, "matched": forged_matched} if entry["path"] == target else entry
        for entry in live["entries"]
    ]
    _rewrite_live_manifest(work, entries=entries)
    assert "entries" in manifest.invalidation_fields(work.state, work.live(), ALPHA)


def test_missing_shebang_claim_invalidates_entries(work, remote):
    remote({"SKILL.md": SKILL, "scripts/impeccable": ("100755", LAUNCHER)})
    work.build(DRY)
    live = work.live()
    entries = [
        {**entry, "matched": ["executable_bit"]} if entry["path"] == "scripts/impeccable" else entry
        for entry in live["entries"]
    ]
    _rewrite_live_manifest(work, entries=entries)
    assert "entries" in manifest.invalidation_fields(work.state, work.live(), ALPHA)


def test_allow_applied_accepts_cleaned_policy_v5_review(work, remote):
    remote({
        "SKILL.md": SKILL,
        "scripts/impeccable": ("100755", LAUNCHER),
        "scripts/VERSION": VERSION_TEXT,
    })
    work.build(DRY)
    work.approve()
    work.build()
    assert not work.review().exists()
    assert manifest.invalidation_fields(work.state, work.live(), ALPHA, allow_applied=True) == []
    work.build()
    assert (work.library / "vendor" / "alpha" / "scripts" / "impeccable").read_bytes() == LAUNCHER
    assert (work.library / "vendor" / "alpha" / "scripts" / "VERSION").read_bytes() == VERSION_TEXT
