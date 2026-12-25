"""Contract examples, Git isolation and on-disk review material."""

import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from skill_crib import fetcher, manifest
from skill_crib.fetcher import (
    MAX_FETCH_RECORD_BYTES,
    FetchRecordUnusable,
    InternalError,
    RemoteFetchError,
    SourcePathRefused,
    fetch_review,
    inventory,
    read_fetch_record,
    resolve_revision,
    review_blob_path,
    review_directory,
    validate_fetch_record,
)
from skill_crib.library_lock import acquire_library_lock
from skill_crib.state import LibraryState

EXAMPLES = Path(__file__).parents[1] / "contracts" / "examples" / "fetch-record"
SOURCE = "example"
REVISION = "a" * 40


@pytest.mark.parametrize(
    "example", [pytest.param(path, id=f"record-{index}") for index, path in enumerate(sorted(EXAMPLES.rglob("*.json")))]
)
def test_fetch_record_contract_example(tmp_path, example):
    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    data = json.loads(example.read_bytes())
    valid = example.name.startswith("valid-")
    if valid:
        assert validate_fetch_record(data) == data
    else:
        with pytest.raises(FetchRecordUnusable):
            validate_fetch_record(data)

    # Use the record's actual identity when the schema allows it.
    source_id = data.get("source", SOURCE)
    revision = data.get("revision", REVISION)
    if not fetcher._matches(fetcher._REVISION, revision):
        revision = REVISION
    directory = review_directory(state, source_id, revision)
    directory.mkdir(parents=True)
    (directory / ".fetched.json").write_bytes(example.read_bytes())
    if valid:
        assert read_fetch_record(state, source_id, revision) == data
    else:
        with pytest.raises(FetchRecordUnusable):
            read_fetch_record(state, source_id, revision)


@pytest.mark.parametrize("literal,valid", [
    pytest.param("1.0", True, id="decimal-one"),
    pytest.param("1e0", True, id="exponent-one"),
    pytest.param("1.0000000000000000001", False, id="above-one"),
    pytest.param("true", False, id="boolean"),
])
def test_fetch_record_version_is_compared_exactly(tmp_path, literal, valid):
    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    directory = review_directory(state, SOURCE, REVISION)
    directory.mkdir(parents=True)
    document = _record_bytes()
    (directory / ".fetched.json").write_bytes(document.replace(b'"schema_version": 1', b'"schema_version": ' + literal.encode()))
    if valid:
        assert read_fetch_record(state, SOURCE, REVISION)["schema_version"] == 1
    else:
        with pytest.raises(FetchRecordUnusable):
            read_fetch_record(state, SOURCE, REVISION)


def _record_bytes():
    return json.dumps({
        "schema_version": 1, "source": SOURCE, "revision": REVISION,
        "status": "complete", "started_at": "2026-10-01T00:00:00Z",
    }).encode()


@pytest.mark.parametrize("kind", [
    pytest.param("bom", id="bom"),
    pytest.param("oversized", id="large"),
    pytest.param("surrogate", id="surrogate"),
    pytest.param("invalid-hour", id="hour"),
    pytest.param("fifo", id="fifo"),
    pytest.param("unreadable", id="io"),
])
def test_unusable_fetch_record_is_path_free(tmp_path, monkeypatch, kind):
    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    directory = review_directory(state, SOURCE, REVISION)
    directory.mkdir(parents=True)
    path = directory / ".fetched.json"
    data = _record_bytes()
    if kind == "bom":
        path.write_bytes(b"\xef\xbb\xbf" + data)
    elif kind == "oversized":
        path.write_bytes(data.ljust(MAX_FETCH_RECORD_BYTES + 1))
    elif kind == "surrogate":
        path.write_bytes(data.replace(b'"example"', br'"\ud800"'))
    elif kind == "invalid-hour":
        path.write_bytes(data.replace(b"T00:", b"T24:"))
    elif kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFOs are unavailable")
        os.mkfifo(path)
    else:
        path.write_bytes(data)

        def fail(*args, **kwargs):
            raise PermissionError(f"OSError with private path {tmp_path}")

        monkeypatch.setattr(fetcher, "_read_json_file", fail)
    with pytest.raises(FetchRecordUnusable) as failure:
        read_fetch_record(state, SOURCE, REVISION)
    assert failure.value.exit_code == 5
    assert str(tmp_path) not in str(failure.value)
    assert "OSError" not in str(failure.value)


def git(cwd, *args, input=None):
    return subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
         "-c", "core.autocrlf=false", "-c", "core.protectNTFS=false",
         "-c", "core.ignoreCase=false", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, input=input, capture_output=True, check=True,
    ).stdout.decode().strip()


@pytest.fixture
def remote(tmp_path):
    checkout = tmp_path / "upstream"
    checkout.mkdir()
    git(checkout, "init", "--initial-branch=main", "--template=")
    files = {
        ".claude/skills/bot/SKILL.md": (
            b"---\nname: Bot\ndescription: Bot fixture\n---\n"
            b"[runner](run.sh) [existing](doc.md#topic) [one](gone.md) [two](gone.md)\n"
            b"![asset](missing.png) [outside](../../../outside.md) [escape](../../../../README.md)\n"
            b"[relative](<space name.md> \"title\") [url](https://example.test/x) [anchor](#topic)\n"
            b"[![badge](badge.svg)](missing.md)\n"
            b"`[code](inline.md)`\n```md\n[fence](fenced.md)\n```\n"
        ),
        ".claude/skills/bot/doc.md": b"[ref]: omitted.txt\n",
        ".claude/skills/bot/space name.md": b"text\n",
        ".claude/skills/bot/run.sh": b"#!/bin/sh\r\nexit 0\r\n",
        ".claude/skills/bot/binary.py": b"binary\0",
        ".claude/skills/bot/raw.txt": b"\xff",
        ".claude/skills/bot/fixture.zip": b"printable but outside the suffix allowlist",
        ".claude/skills/bot/.hidden/file.md": b"hidden",
        ".claude/skills/bot/hooks/file.md": b"hook",
        ".claude/skills/bot/connector.json": b"{}",
        ".claude/skills/bot/License": b"license",
        ".claude/skills/skip/SKILL.md": b"excluded",
        ".claude/skills/skip/doc.md": b"excluded",
        "outside.md": b"outside",
    }
    for name, data in files.items():
        path = checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    git(checkout, "add", "--all")
    git(checkout, "update-index", "--chmod=+x", ".claude/skills/bot/run.sh")
    git(checkout, "commit", "-qm", "base")
    base = git(checkout, "rev-parse", "HEAD")
    link = git(checkout, "hash-object", "-w", "--stdin", input=b"doc.md")
    git(checkout, "update-index", "--add", "--cacheinfo", f"120000,{link},.claude/skills/bot/link.md")
    git(checkout, "update-index", "--add", "--cacheinfo", f"160000,{base},.claude/skills/bot/vendor")
    for unsafe in ("AUX.txt", "Case.md", "case.md"):
        git(checkout, "update-index", "--add", "--cacheinfo", f"100644,{link},.claude/skills/bot/{unsafe}")
    git(checkout, "commit", "-qm", "special modes")
    git(checkout, "tag", "light")
    git(checkout, "tag", "-am", "annotated", "annotated")
    git(checkout, "tag", "blob", link)
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", "--", str(checkout), str(bare))
    git(bare, "config", "uploadpack.allowFilter", "false")
    return bare, git(checkout, "rev-parse", "HEAD"), files


def test_resolve_inventory_and_fetch_local_bare_repository(tmp_path, remote, monkeypatch):
    bare, revision, files = remote
    assert resolve_revision(str(bare), allow_local=True) == (revision, "HEAD")
    assert resolve_revision(bare.as_uri(), allow_local=True) == (revision, "HEAD")
    for ref in ("main", "refs/heads/main", "light", "annotated", "refs/tags/annotated", revision):
        assert resolve_revision(str(bare), ref, allow_local=True) == (revision, ref)
    with pytest.raises(RemoteFetchError):
        resolve_revision(str(bare), "blob", allow_local=True)
    with pytest.raises(RemoteFetchError):
        resolve_revision(str(bare), "--upload-pack=bad", allow_local=True)

    git_temps = tmp_path / "git-temp"
    git_temps.mkdir()
    monkeypatch.setattr(fetcher.tempfile, "tempdir", str(git_temps))
    entries = inventory(
        str(bare), revision, source_path=".claude/skills", dotted_source_path=True, allow_local=True,
    )
    assert not list(git_temps.iterdir())
    assert [item.path for item in entries] == sorted(item.path for item in entries)
    metadata = {item.path: item for item in entries}
    root = ".claude/skills/bot"
    script = f"{root}/run.sh"
    assert metadata[script].matched == ("suffix", "executable_bit")
    assert metadata[script].size == len(files[script])
    assert metadata[f"{root}/vendor"].size is None
    assert metadata[f"{root}/link.md"].matched == ("git_mode",)

    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    source = {
        "id": SOURCE, "url": str(bare), "destination": "vendor/bot",
        "source_path": ".claude/skills", "dotted_source_path": True,
        "exclude": [".claude/skills/skip"],
    }
    with acquire_library_lock(state, command="build") as lock:
        result = fetch_review(lock, source, revision, allow_local=True)
    record = read_fetch_record(state, SOURCE, revision)
    assert record["status"] == "complete"
    assert record["completed_at"]
    assert result.directory == review_directory(state, SOURCE, revision)
    assert {path.name for path in result.directory.iterdir()} == {".fetched.json", "blobs"}
    if os.name == "posix":
        assert stat.S_IMODE(result.directory.stat().st_mode) == 0o700
        assert all(not (path.stat().st_mode & 0o111) for path in (result.directory / "blobs").iterdir())
    fetched = {entry["path"]: entry for entry in result.entries}
    assert fetched[script]["matched"] == ["suffix", "executable_bit", "shebang"]
    assert fetched[script]["sha256"] == hashlib.sha256(files[script]).hexdigest()
    assert fetched[f"{root}/vendor"] == {
        "path": f"{root}/vendor", "mode": "160000", "commit": metadata[f"{root}/vendor"].object_id, "matched": ["git_mode"],
    }
    for path, data in {**files, f"{root}/link.md": b"doc.md"}.items():
        blob = review_blob_path(state, SOURCE, revision, fetched[path]["sha256"])
        assert not blob.is_symlink()
        assert blob.read_bytes() == data
    assert result.selection["imported"] == sorted(
        f"{root}/{name}" for name in ("License", "SKILL.md", "doc.md", "run.sh", "space name.md")
    )
    reasons = {item["path"]: item["reason"] for item in result.selection["omitted"]}
    assert reasons[f"{root}/link.md"] == "symlink entries are never imported"
    assert reasons[f"{root}/vendor"] == "gitlink entries are never imported"
    assert reasons[f"{root}/Case.md"] == reasons[f"{root}/case.md"] == "portable path collision"
    assert reasons[f"{root}/AUX.txt"] == "nonportable path"
    assert reasons[f"{root}/.hidden/file.md"] == "leading-dot component below source_path"
    assert reasons[f"{root}/connector.json"] == "connector configuration"
    assert reasons["outside.md"] == "outside source_path"
    assert reasons[".claude/skills/skip/SKILL.md"] == "excluded"
    assert result.excluded_skills == [".claude/skills/skip"]
    assert result.dangling_references == [
        {"skill": root, "file": f"{root}/SKILL.md", "reference": ref}
        for ref in ("../../../../README.md", "../../../outside.md", "badge.svg", "gone.md", "missing.md", "missing.png")
    ] + [{"skill": root, "file": f"{root}/doc.md", "reference": "omitted.txt"}]


def test_fetch_review_long_path(tmp_path_factory, remote, monkeypatch):
    bare, revision, files = remote
    base = tmp_path_factory.mktemp("lp")
    root = base / ("s" * max(1, 165 - len(str(base)) - 1))
    state = LibraryState(base / "lib", root=root)
    source = {"id": SOURCE, "url": str(bare), "destination": "vendor"}
    review = review_directory(state, SOURCE, revision).parent
    object_directory = fetcher._object_directory

    @contextmanager
    def check_repository(*, parent):
        assert parent.parent == review
        assert json.loads((parent / ".fetched.json").read_bytes())["status"] == "fetching"
        with object_directory(parent=parent) as repository:
            assert repository.is_relative_to(parent)
            cwd = Path(fetcher._git_cwd(repository))
            keep = cwd / "objects" / "pack" / f"pack-{'0' * 40}.keep"
            assert len(str(keep)) > 290
            yield repository

    monkeypatch.setattr(fetcher, "_object_directory", check_repository)
    with acquire_library_lock(state, command="build") as lock:
        result = fetch_review(lock, source, revision, allow_local=True)
    assert read_fetch_record(state, SOURCE, revision)["status"] == "complete"
    entry = next(entry for entry in result.entries if entry["path"] == "outside.md")
    blob = review_blob_path(state, SOURCE, revision, entry["sha256"])
    assert blob.read_bytes() == files["outside.md"]
    assert {path.name for path in result.directory.iterdir()} == {".fetched.json", "blobs"}
    assert list(review.iterdir()) == [result.directory]
    assert {path.name for path in state.root.iterdir()} == {"libraries"}


@pytest.mark.skipif(os.name != "nt", reason="Windows Git working directory limit")
def test_fetch_review_refuses_oversized_git_directory(tmp_path, remote):
    bare, revision, _ = remote
    root = tmp_path / ("s" * max(1, 275 - len(str(tmp_path)) - 1))
    state = LibraryState(tmp_path / "lib", root=fetcher._long_path(root))
    source = {"id": SOURCE, "url": str(bare), "destination": "vendor"}
    with acquire_library_lock(state, command="build") as lock:
        with pytest.raises(FetchRecordUnusable) as failure:
            fetch_review(lock, source, revision, allow_local=True)
    assert failure.value.exit_code == 5
    assert str(tmp_path) not in str(failure.value)
    review = review_directory(state, SOURCE, revision).parent
    assert not list(review.iterdir())
    assert {path.name for path in state.root.iterdir()} == {"libraries"}


def test_complete_review_survives_remote_failure_and_reuses_verified_bytes(tmp_path, remote):
    bare, revision, _ = remote
    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    source = {"id": SOURCE, "url": str(bare), "destination": "vendor"}
    with acquire_library_lock(state, command="build") as lock:
        original = fetch_review(lock, source, revision, allow_local=True)
        record = original.directory / ".fetched.json"
        record_before = record.read_bytes()
        moved = bare.with_name("offline.git")
        bare.rename(moved)

        with pytest.raises(RemoteFetchError) as failure:
            fetch_review(lock, source, revision, allow_local=True)
        assert failure.value.exit_code == 4
        assert str(tmp_path) not in str(failure.value)
        assert record.read_bytes() == record_before
        assert list(original.directory.parent.iterdir()) == [original.directory]

        previous = {"source": SOURCE, "revision": revision, "declaration": {"url": str(bare)}, "entries": original.entries}
        reused = fetch_review(
            lock, {**source, "exclude": ["outside.md"]}, revision, previous_manifest=previous, allow_local=True,
        )
        assert reused.entries == original.entries
        assert {"path": "outside.md", "reason": "excluded"} in reused.selection["omitted"]
        assert record.read_bytes() == record_before

        entry = next(entry for entry in original.entries if entry["path"] == "outside.md")
        review_blob_path(state, SOURCE, revision, entry["sha256"]).write_bytes(b"wrong")
        with pytest.raises(RemoteFetchError):
            fetch_review(lock, source, revision, previous_manifest=previous, allow_local=True)
        assert record.read_bytes() == record_before

        moved.rename(bare)
        assert fetch_review(
            lock, source, revision, previous_manifest=previous, allow_local=True,
        ).entries == original.entries
        assert review_blob_path(state, SOURCE, revision, entry["sha256"]).read_bytes() == b"outside"


@pytest.mark.parametrize("other", ["incomplete", "ambiguous", "stale-manifest"])
def test_review_swap_recovers_verified_backup_offline(tmp_path, remote, monkeypatch, other):
    bare, revision, _ = remote
    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    source = {"id": SOURCE, "url": "https://example.test/skills.git", "destination": "vendor"}
    directory = review_directory(state, SOURCE, revision)
    fetch_entries = fetcher._fetch_entries
    replace = os.replace

    def fetch_local(state, url, revision, directory, *, allow_local):
        return fetch_entries(state, str(bare), revision, directory, allow_local=True)

    def power_loss(path, target):
        replace(path, target)
        if path == directory and target.name.startswith(".previous-"):
            raise SystemExit("stop after moving the old review")

    with monkeypatch.context() as patch:
        patch.setattr(fetcher, "_fetch_entries", fetch_local)
        with acquire_library_lock(state, command="build") as lock:
            original = fetch_review(lock, source, revision)
            previous = manifest.write_manifest(lock, manifest.create_manifest(source, revision, original))
            patch.setattr(os, "replace", power_loss)
            with pytest.raises(SystemExit):
                fetch_review(lock, source, revision)

    assert not directory.exists()
    backup, = directory.parent.glob(".previous-*")
    original_bytes = {p.relative_to(backup): p.read_bytes() for p in backup.rglob("*") if p.is_file()}
    extra = directory.parent / ".previous-extra"
    if other == "stale-manifest":
        manifest.manifest_path(state, SOURCE).unlink()
    else:
        shutil.copytree(backup, extra)
    if other == "incomplete":
        next((extra / "blobs").iterdir()).unlink()
    remote_calls = []

    def offline(*args, **kwargs):
        remote_calls.append(True)
        raise RemoteFetchError()

    monkeypatch.setattr(fetcher, "_fetch_entries", offline)
    with acquire_library_lock(state, command="build") as lock:
        if other != "incomplete":
            with pytest.raises(RemoteFetchError):
                fetch_review(lock, source, revision, previous_manifest=previous)
            assert not directory.exists()
            assert backup.is_dir()
            assert extra.is_dir() == (other == "ambiguous")
            assert remote_calls == [True]
        else:
            reused = fetch_review(lock, source, revision)
            assert reused == original
            assert not remote_calls
            assert not backup.exists() and extra.is_dir()
            assert {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*") if p.is_file()} == original_bytes


@pytest.mark.parametrize("cleanup_fails", [pytest.param(False, id="removed"), pytest.param(True, id="retry")])
def test_incomplete_attempt_cleanup_and_retry(tmp_path, remote, monkeypatch, cleanup_fails):
    bare, revision, _ = remote
    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    source = {"id": SOURCE, "url": str(bare), "destination": "vendor"}
    directory = review_directory(state, SOURCE, revision)
    real_rmtree = fetcher.shutil.rmtree

    def rmtree(path, *args, **kwargs):
        if cleanup_fails and path.parent == directory.parent:
            (path / ".fetched.json").unlink()
            raise OSError("a private path should stay private")
        return real_rmtree(path, *args, **kwargs)

    with acquire_library_lock(state, command="build") as lock:
        with monkeypatch.context() as patches:
            patches.setattr(fetcher.shutil, "rmtree", rmtree)
            failed = {**source, "url": str(tmp_path / "absent.git")}
            with pytest.raises(RemoteFetchError):
                fetch_review(lock, failed, revision, allow_local=True)
        attempts = list(directory.parent.iterdir())
        assert len(attempts) == int(cleanup_fails)
        if cleanup_fails:
            assert json.loads((attempts[0] / ".fetched.json").read_bytes())["status"] == "failed"
        fetch_review(lock, source, revision, allow_local=True)
    assert read_fetch_record(state, SOURCE, revision)["status"] == "complete"


def test_inventory_removes_its_git_directory_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(fetcher.tempfile, "tempdir", str(tmp_path))
    with pytest.raises(RemoteFetchError):
        inventory(str(tmp_path / "absent.git"), REVISION, allow_local=True)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("fails", [pytest.param(False, id="ok"), pytest.param(True, id="error")])
def test_object_directory_removes_read_only_files(tmp_path, fails):
    with pytest.raises(RuntimeError, match="original failure") if fails else nullcontext():
        with fetcher._object_directory(parent=tmp_path) as repository:
            paths = (repository / "objects" / "pack" / "pack-test.pack", repository / "objects" / "ab" / "object")
            for path in paths:
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(b"fixture")
                path.chmod(stat.S_IREAD)
            if fails:
                raise RuntimeError("original failure")
    assert not repository.exists()


@pytest.mark.parametrize("kind", [
    pytest.param("path", id="path"),
    pytest.param("file", id="file-uri"),
    pytest.param("scp", id="scp-backslash"),
])
def test_network_default_refuses_local_and_ambiguous_locators(tmp_path, remote, monkeypatch, kind):
    bare, revision, _ = remote
    urls = {"path": str(bare), "file": bare.as_uri(), "scp": r"host\alias:remote.git"}
    url = urls[kind]
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")

    def unexpected_git(*args, **kwargs):
        pytest.fail("a refused locator reached Git")

    monkeypatch.setattr(fetcher, "_object_directory", unexpected_git)
    with pytest.raises(RemoteFetchError):
        resolve_revision(url)
    with pytest.raises(RemoteFetchError):
        inventory(url, revision)
    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    source = {"id": SOURCE, "url": url, "destination": "vendor"}
    with acquire_library_lock(state, command="build") as lock:
        with pytest.raises(RemoteFetchError):
            fetch_review(lock, source, revision)
    assert not review_directory(state, SOURCE, revision).exists()


def test_scp_host_named_file_uses_network_transport(tmp_path, monkeypatch):
    url = "file:team/skills.git"
    popen = subprocess.Popen

    def ls_remote(args, **kwargs):
        args = args[len(fetcher._GIT):]
        assert args == ["ls-remote", "--", url, "HEAD"]
        assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == "https:ssh"
        return popen([sys.executable, "-c", f"print({REVISION!r} + '\tHEAD')"], **kwargs)

    monkeypatch.setattr(fetcher, "_object_directory", lambda: nullcontext(tmp_path))
    monkeypatch.setattr(fetcher.subprocess, "Popen", ls_remote)
    assert resolve_revision(url) == (REVISION, "HEAD")


@pytest.mark.parametrize("filtering", [pytest.param("true", id="filter"), pytest.param("false", id="fallback")])
def test_inventory_keeps_exact_blob_sizes(remote, filtering):
    bare, revision, files = remote
    git(bare, "config", "uploadpack.allowFilter", filtering)
    entries = inventory(str(bare), revision, allow_local=True)
    sizes = {entry.path: entry.size for entry in entries}
    assert {path: sizes[path] for path in files} == {path: len(data) for path, data in files.items()}
    assert all(type(entry.size) is int for entry in entries if entry.mode != "160000")


def test_inventory_falls_back_when_server_refuses_blob_limit(remote):
    bare, revision, files = remote
    git(bare, "config", "uploadpack.allowFilter", "true")
    git(bare, "config", "uploadpackfilter.blob:limit.allow", "false")
    git(bare, "config", "uploadpackfilter.blob:none.allow", "true")

    entries = inventory(str(bare), revision, allow_local=True)
    sizes = {entry.path: entry.size for entry in entries}
    assert {path: sizes[path] for path in files} == {path: len(data) for path, data in files.items()}
    assert all(type(entry.size) is int for entry in entries if entry.mode != "160000")


def test_inventory_reports_fallback_cleanup_failure(tmp_path, remote, monkeypatch):
    bare, revision, _ = remote
    git(bare, "config", "uploadpack.allowFilter", "true")
    git(bare, "config", "uploadpackfilter.blob:limit.allow", "false")
    monkeypatch.setattr(fetcher.tempfile, "tempdir", str(tmp_path))
    removed = []
    real_rmtree = fetcher._rmtree

    def rmtree(path):
        removed.append(path)
        if len(removed) == 2:
            raise PermissionError(str(path))
        real_rmtree(path)

    monkeypatch.setattr(fetcher, "_rmtree", rmtree)
    try:
        with pytest.raises(FetchRecordUnusable) as failure:
            inventory(str(bare), revision, allow_local=True)
        assert len(removed) == 2
        assert str(tmp_path) not in str(failure.value)
    finally:
        if len(removed) == 2:
            real_rmtree(removed[1])


def test_inventory_rejects_blob_above_filter_limit(remote, monkeypatch):
    bare, revision, files = remote
    git(bare, "config", "uploadpack.allowFilter", "true")
    largest = max(map(len, files.values()))
    monkeypatch.setattr(fetcher, "_MAX_BLOB_BYTES", largest)
    assert max(entry.size for entry in inventory(str(bare), revision, allow_local=True) if entry.size is not None) == largest
    monkeypatch.setattr(fetcher, "_MAX_BLOB_BYTES", largest - 1)
    with pytest.raises(SourcePathRefused, match="entry exceeds the review size limit"):
        inventory(str(bare), revision, allow_local=True)


@pytest.mark.parametrize("filtering", [pytest.param("true", id="filter"), pytest.param("false", id="fallback")])
def test_inventory_refuses_over_budget_pack(tmp_path, remote, monkeypatch, filtering):
    bare, revision, _ = remote
    git(bare, "config", "uploadpack.allowFilter", filtering)
    git_temps = tmp_path / "git-temp"
    git_temps.mkdir()
    monkeypatch.setattr(fetcher.tempfile, "tempdir", str(git_temps))
    monkeypatch.setattr(fetcher, "_MAX_PACK_BYTES", 64)
    with pytest.raises(RemoteFetchError) as failure:
        inventory(str(bare), revision, allow_local=True)
    assert failure.value.exit_code == 4
    assert str(tmp_path) not in str(failure.value)
    assert not list(git_temps.iterdir())


def test_pack_limit_stops_active_fetch(tmp_path, monkeypatch):
    pack = tmp_path / "objects" / "pack"
    pack.mkdir(parents=True)
    script = (
        "from pathlib import Path; from time import sleep; "
        "Path('objects/pack/tmp_pack_test').write_bytes(bytes(128)); "
        "sleep(3); Path('finished').touch()"
    )
    monkeypatch.setattr(fetcher, "_GIT", (sys.executable, "-c", script))
    monkeypatch.setattr(fetcher, "_MAX_PACK_BYTES", 64)
    with pytest.raises(RemoteFetchError):
        fetcher._bounded_fetch(tmp_path, [], allow_local=False)
    assert not (tmp_path / "finished").exists()


@pytest.mark.parametrize("operation", ["ls-remote", "fetch"])
def test_remote_timeout_stops_a_silent_process(tmp_path, monkeypatch, operation):
    (tmp_path / "objects" / "pack").mkdir(parents=True)
    monkeypatch.setattr(fetcher, "_object_directory", lambda: nullcontext(tmp_path))
    monkeypatch.setattr(fetcher, "_GIT", (sys.executable, "-c", "from time import sleep; sleep(30)"))
    monkeypatch.setattr(fetcher, "_REMOTE_TIMEOUT_SECONDS", 0.2)
    stop_fetch = fetcher._stop_fetch
    stopped = []

    def stop(process, job):
        stopped.append(process)
        stop_fetch(process, job)

    monkeypatch.setattr(fetcher, "_stop_fetch", stop)
    with pytest.raises(RemoteFetchError) as failure:
        if operation == "ls-remote":
            resolve_revision("https://example.test/skills.git")
        else:
            fetcher._bounded_fetch(tmp_path, [], allow_local=False)
    assert failure.value.exit_code == 4
    process, = stopped
    assert process.poll() is not None


@pytest.mark.parametrize("stream,limit", [
    ("stdout", "_MAX_REMOTE_STDOUT_BYTES"), ("stderr", "_MAX_FETCH_DIAGNOSTIC_BYTES"),
])
def test_ls_remote_stops_oversized_output_before_timeout(tmp_path, monkeypatch, stream, limit):
    script = f"import sys, time; sys.{stream}.buffer.write(bytes(4096)); sys.{stream}.flush(); time.sleep(30)"
    monkeypatch.setattr(fetcher, "_object_directory", lambda: nullcontext(tmp_path))
    monkeypatch.setattr(fetcher, "_GIT", (sys.executable, "-c", script))
    monkeypatch.setattr(fetcher, limit, 128)
    monkeypatch.setattr(fetcher, "_REMOTE_TIMEOUT_SECONDS", 15)
    started = monotonic()
    with pytest.raises(RemoteFetchError) as failure:
        resolve_revision("https://example.test/skills.git")
    assert failure.value.exit_code == 4
    assert monotonic() - started < 8


def test_remote_budget_error_stops_group_even_after_parent_exit(tmp_path, monkeypatch):
    process = SimpleNamespace(returncode=0)
    stops = []
    process.wait = lambda *, timeout: stops.append(("wait", timeout))
    monkeypatch.setattr(fetcher, "_stop_fetch", lambda process, job: stops.append(("stop", process)))
    with (tmp_path / "output").open("w+b") as output:
        output.write(b"helper output")
        output.flush()
        with pytest.raises(RemoteFetchError):
            fetcher._wait_remote(process, (output, 1))
    assert stops == [("stop", process), ("wait", 5)]


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_remote_job_stops_writer_after_git_parent_exits(tmp_path, monkeypatch):
    import _winapi

    child_script = (
        "from pathlib import Path; import sys, time\n"
        "while not Path('write').exists(): time.sleep(0.01)\n"
        "sys.stdout.buffer.write(bytes(4096)); sys.stdout.flush(); Path('written').touch(); time.sleep(30)"
    )
    parent_script = (
        "from pathlib import Path; import subprocess, sys\n"
        f"child = subprocess.Popen([sys.executable, '-c', {child_script!r}]); "
        "Path('pid').write_text(str(child.pid))"
    )
    monkeypatch.setattr(fetcher, "_GIT", (sys.executable, "-c", parent_script))
    with (tmp_path / "output").open("w+b") as output, fetcher._remote_process(
        (), tmp_path, allow_local=False, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
    ) as (process, job):
        assert process.wait(timeout=10) == 0
        child = _winapi.OpenProcess(0x00100001, False, int((tmp_path / "pid").read_text()))
        try:
            assert job is not None
            (tmp_path / "write").touch()
            deadline = monotonic() + 5
            while not (tmp_path / "written").exists() and monotonic() < deadline:
                sleep(0.01)
            assert (tmp_path / "written").exists()
            with pytest.raises(RemoteFetchError):
                fetcher._wait_remote(process, (output, 128), job=job)
            assert _winapi.WaitForSingleObject(child, 5000) == _winapi.WAIT_OBJECT_0
        finally:
            if _winapi.WaitForSingleObject(child, 0) != _winapi.WAIT_OBJECT_0:
                _winapi.TerminateProcess(child, 1)
            _winapi.CloseHandle(child)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
@pytest.mark.parametrize("failure", ["missing", "oserror"])
def test_remote_process_does_not_start_git_without_a_job(tmp_path, monkeypatch, failure):
    started = []

    def no_job():
        if failure == "oserror":
            raise OSError("job")
        return None

    def popen(*args, **kwargs):
        started.append(args)
        raise AssertionError("Git started without a job")

    monkeypatch.setattr(fetcher, "_create_fetch_job", no_job)
    monkeypatch.setattr(fetcher.subprocess, "Popen", popen)
    with pytest.raises(InternalError) as caught:
        with fetcher._remote_process(
            (), tmp_path, allow_local=False,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ):
            pytest.fail("Git was started")
    assert caught.value.exit_code == 7
    assert started == []


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
@pytest.mark.parametrize("failure", ["false", "oserror", "no-handle"])
def test_remote_process_does_not_resume_when_job_assignment_fails(tmp_path, monkeypatch, failure):
    marker = tmp_path / "ran"
    resumed = []
    script = f"from pathlib import Path; Path({str(marker)!r}).touch()"
    monkeypatch.setattr(fetcher, "_GIT", (sys.executable, "-c", script))
    original_resume = fetcher._resume_process

    def resume(handle):
        resumed.append(handle)
        return original_resume(handle)

    monkeypatch.setattr(fetcher, "_resume_process", resume)
    fake = None
    if failure == "false":
        monkeypatch.setattr(fetcher._kernel32, "AssignProcessToJobObject", lambda *args: 0)
    elif failure == "oserror":
        def boom(*_args):
            raise OSError("assign")

        monkeypatch.setattr(fetcher._kernel32, "AssignProcessToJobObject", boom)
    else:
        class Fake:
            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.waited = timeout
                return 0

        fake = Fake()
        monkeypatch.setattr(fetcher.subprocess, "Popen", lambda *_args, **_kwargs: fake)

    with pytest.raises(InternalError) as caught:
        with fetcher._remote_process(
            (), tmp_path, allow_local=False,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ):
            pytest.fail("suspended Git was resumed")
    assert caught.value.exit_code == 7
    assert resumed == []
    assert not marker.exists()
    if fake is not None:
        assert fake.killed and fake.waited == 5


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_wait_job_empty_polls_until_no_active_processes(monkeypatch):
    import ctypes

    remaining = iter([2, 1, 0])
    kinds = []
    sleeps = []

    def query(_job, kind, pointer, size, _returned):
        kinds.append(kind)
        assert size == ctypes.sizeof(fetcher._JobBasicAccounting) == 48
        ctypes.cast(pointer, ctypes.POINTER(fetcher._JobBasicAccounting)).contents.ActiveProcesses = next(remaining)
        return 1

    monkeypatch.setattr(fetcher._kernel32, "QueryInformationJobObject", query)
    monkeypatch.setattr(fetcher.time, "sleep", lambda delay: sleeps.append(delay))
    fetcher._wait_job_empty(7, timeout=5)
    assert kinds == [fetcher._JOB_BASIC_ACCOUNTING_INFORMATION] * 3
    assert sleeps == [fetcher._FETCH_POLL_SECONDS, fetcher._FETCH_POLL_SECONDS]


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
@pytest.mark.parametrize("failure", ["false", "oserror"])
def test_wait_job_empty_returns_when_the_query_fails(monkeypatch, failure):
    calls = []

    def query(*_args):
        calls.append(1)
        if failure == "oserror":
            raise OSError("query")
        return 0

    monkeypatch.setattr(fetcher._kernel32, "QueryInformationJobObject", query)
    started = monotonic()
    fetcher._wait_job_empty(1, timeout=5)
    assert calls == [1]
    assert monotonic() - started < 1


def _held_directory_child(tmp_path, monkeypatch):
    held = tmp_path / "held"
    held.mkdir()
    ready = tmp_path / "ready"
    child_script = (
        "import os, sys, time\n"
        "os.chdir(sys.argv[1])\n"
        "os.open('locked', os.O_CREAT | os.O_RDWR)\n"
        "open(sys.argv[2], 'w', encoding='ascii').write('ready')\n"
        "time.sleep(60)\n"
    )
    parent_script = (
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {child_script!r}, sys.argv[1], sys.argv[2]])\n"
    )
    monkeypatch.setattr(fetcher, "_GIT", (sys.executable, "-c", parent_script, str(held), str(ready)))
    return held, ready


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_stop_fetch_drops_helpers_before_the_directory_is_removed(tmp_path, monkeypatch):
    held, ready = _held_directory_child(tmp_path, monkeypatch)
    waits = []
    real_wait = fetcher._wait_job_empty

    def wait(job, timeout=5.0):
        waits.append(job)
        real_wait(job, timeout=timeout)

    monkeypatch.setattr(fetcher, "_wait_job_empty", wait)
    with fetcher._remote_process(
        (), tmp_path, allow_local=False,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as (process, job):
        assert process.wait(timeout=10) == 0
        deadline = monotonic() + 5
        while not ready.exists() and monotonic() < deadline:
            sleep(0.01)
        assert ready.exists()
        assert fetcher._job_active_processes(job) > 0
        fetcher._stop_fetch(process, job)
        assert waits == [job]
        assert fetcher._job_active_processes(job) == 0
        fetcher._rmtree(held)
    assert not held.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_remote_process_drains_a_surviving_helper_before_close(tmp_path, monkeypatch):
    held, ready = _held_directory_child(tmp_path, monkeypatch)
    terminated = []
    real_terminate = fetcher._kernel32.TerminateJobObject

    def terminate(job, code):
        terminated.append((job, code))
        return real_terminate(job, code)

    waits = []
    real_wait = fetcher._wait_job_empty

    def wait(job, timeout=5.0):
        waits.append(job)
        real_wait(job, timeout=timeout)
        assert fetcher._job_active_processes(job) == 0

    monkeypatch.setattr(fetcher._kernel32, "TerminateJobObject", terminate)
    monkeypatch.setattr(fetcher, "_wait_job_empty", wait)
    with fetcher._remote_process(
        (), tmp_path, allow_local=False,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as (process, job):
        assert process.wait(timeout=10) == 0
        deadline = monotonic() + 5
        while not ready.exists() and monotonic() < deadline:
            sleep(0.01)
        assert ready.exists() and fetcher._job_active_processes(job) > 0
    assert terminated == [(job, 1)]
    assert waits == [job]
    # The process is gone; a sharing violation can still outlive it for a moment.
    fetcher._rmtree(held)
    assert not held.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows delete-pending")
def test_rmtree_retries_delete_pending_and_nonempty_directory(tmp_path, monkeypatch):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "readonly").write_bytes(b"r")
    os.chmod(tree / "readonly", stat.S_IREAD)
    (tree / "pending").write_bytes(b"p")
    (tree / "sharing").write_bytes(b"s")
    real_unlink = os.unlink
    real_rmdir = os.rmdir
    real_lstat = os.lstat
    state = {"pending": True, "stat": False, "sharing": True, "dir": True}
    sleeps = []

    def unlink(path, *args, **kwargs):
        name = Path(path).name
        if name == "pending" and state["pending"]:
            state["pending"] = False
            state["stat"] = True
            raise PermissionError(13, "Access is denied", path, 5)
        if name == "sharing" and state["sharing"]:
            state["sharing"] = False
            raise PermissionError(13, "Access is denied", path, 5)
        return real_unlink(path, *args, **kwargs)

    def lstat(path, *args, **kwargs):
        if state["stat"] and Path(path).name == "pending":
            state["stat"] = False
            raise PermissionError(13, "Access is denied", path, 5)
        return real_lstat(path, *args, **kwargs)

    def rmdir(path, *args, **kwargs):
        if state["dir"] and Path(path).name == "tree":
            state["dir"] = False
            raise OSError(41, "The directory is not empty", path, 145)
        return real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "rmdir", rmdir)
    monkeypatch.setattr(fetcher.time, "sleep", lambda delay: sleeps.append(delay))
    fetcher._rmtree(tree)
    assert not tree.exists()
    assert sleeps == [fetcher._FETCH_POLL_SECONDS] * 3


@pytest.mark.skipif(os.name != "nt", reason="Windows links")
@pytest.mark.parametrize("kind", ["junction", "symlink"])
def test_rmtree_refuses_a_link_without_retry(tmp_path, monkeypatch, kind):
    from library_builder import can_make_junctions, can_make_symlinks, make_junction, make_symlink

    tree = tmp_path / "tree"
    tree.mkdir()
    target = tmp_path / "target"
    link = tree / "link"
    if kind == "junction":
        if not can_make_junctions(tmp_path):
            pytest.skip("needs can_make_junctions")
        target.mkdir()
        (target / "secret").write_text("keep")
        make_junction(link, target)
    else:
        if not can_make_symlinks(tmp_path):
            pytest.skip("needs can_make_symlinks")
        target.write_text("keep")
        make_symlink(link, target, directory=False)
    real_unlink = os.unlink
    real_rmdir = os.rmdir
    real_chmod = os.chmod
    attempts = []
    sleeps = []
    chmods = []

    def deny(path, *args, **kwargs):
        if Path(path).name == "link":
            attempts.append(path)
            raise PermissionError(13, "Access is denied", path, 5)
        if deny.which == "unlink":
            return real_unlink(path, *args, **kwargs)
        return real_rmdir(path, *args, **kwargs)

    def unlink(path, *args, **kwargs):
        deny.which = "unlink"
        return deny(path, *args, **kwargs)

    def rmdir(path, *args, **kwargs):
        deny.which = "rmdir"
        return deny(path, *args, **kwargs)

    def chmod(path, mode):
        chmods.append(Path(path).name)
        return real_chmod(path, mode)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "rmdir", rmdir)
    monkeypatch.setattr(os, "chmod", chmod)
    monkeypatch.setattr(fetcher.time, "sleep", lambda delay: sleeps.append(delay))
    with pytest.raises(PermissionError) as caught:
        fetcher._rmtree(tree)
    assert caught.value.winerror == 5
    assert len(attempts) == 1
    assert sleeps == [] and "link" not in chmods
    assert os.path.lexists(link)
    if kind == "junction":
        assert (target / "secret").read_text() == "keep"
    else:
        assert target.read_text() == "keep"


def test_ls_remote_temporary_output_enospc_is_unusable_state(tmp_path, monkeypatch):
    def disk_full():
        raise OSError(errno.ENOSPC, "no space", str(tmp_path))

    monkeypatch.setattr(fetcher, "_object_directory", lambda: nullcontext(tmp_path))
    monkeypatch.setattr(fetcher.tempfile, "TemporaryFile", disk_full)
    with pytest.raises(FetchRecordUnusable) as failure:
        resolve_revision("https://example.test/skills.git")
    assert failure.value.exit_code == 5
    assert str(tmp_path) not in str(failure.value)


def test_markdown_link_label_cannot_cross_paragraph_break():
    markdown = "A stray [\n    \n](manual.md)\n\n[A real\nlink](guide.md)\n"
    assert list(fetcher._markdown_references(markdown)) == ["guide.md"]


def test_markdown_code_spans_use_equal_backtick_runs_within_one_paragraph():
    markdown = "Start ``code `\n[fake](missing.md)\n`` and [real](guide.md)\n\n"
    markdown += "`unmatched\n\n[other](other.md) `"
    assert list(fetcher._markdown_references(markdown)) == ["guide.md", "other.md"]


def test_markdown_destination_retains_nested_parentheses():
    markdown = '[link](dir/a(b(c)d)e.md "title") and [other](one.md) [broken](a(b.md)'
    assert list(fetcher._markdown_references(markdown)) == ["dir/a(b(c)d)e.md", "one.md"]


def test_markdown_many_open_destinations_have_bounded_parse_time():
    markdown = "[x](" * 4000 + "[valid](dir/a(b(c)d)e.md)"
    started = monotonic()
    assert list(fetcher._markdown_references(markdown)) == ["dir/a(b(c)d)e.md"]
    assert monotonic() - started < 2


@pytest.mark.parametrize("text, targets", [
    pytest.param("- " * 50_000 + "[x](a.md)", ["a.md"], id="one-line"),
    pytest.param("- " * 50_000 + "a-", [], id="tail-marker"),
    pytest.param("- " * 50_000 + "[x](a.md) -", ["a.md"], id="link-then-marker"),
    pytest.param(("- " * 100 + "x\n") * 50 + "[x](a.md)", ["a.md"], id="many-lines"),
])
def test_markdown_nested_markers_stay_linear(text, targets):
    started = monotonic()
    assert list(fetcher._markdown_references(text)) == targets
    assert monotonic() - started < 1


@pytest.mark.parametrize("text, target", [
    (r'[x](guide.md "a \"quote\"")', "guide.md"),
    (r"[x](<guide\>part.md>)", r"guide\>part.md"),
    (r"\` [x](guide.md) `", "guide.md"),
    ("[a\n    b](guide.md)", "guide.md"),
    ("Paragraph\n    [x](guide.md)", "guide.md"),
])
def test_markdown_accepts_escapes_and_paragraph_continuations(text, target):
    assert list(fetcher._markdown_references(text)) == [target]


@pytest.mark.parametrize("text, targets", [
    ("# Heading\n    [sample](missing.md)", []),
    ("# Heading `\n[real](guide.md) `", ["guide.md"]),
    ("# [h](ok.md)\n    [sample](missing.md)", ["ok.md"]),
    ("paragraph\n---\n    [sample](missing.md)", []),
    ("paragraph\n- - -\n    [sample](missing.md)", []),
    ("=\n    [real](guide.md)", ["guide.md"]),
    ("--\n    [real](guide.md)", ["guide.md"]),
    ("paragraph\n=\n    [sample](missing.md)", []),
    ("paragraph\n--\n    [sample](missing.md)", []),
    ("- Example\n    ~~~text\n    [sample](missing.md)\n    ~~~", []),
    ("1. Example\n    ```\n    [sample](missing.md)\n    ```", []),
    ("- Example\n    ~~~\n    [sample](missing.md)\n    ~~~\n    [real](guide.md)", ["guide.md"]),
    ("- Example\n\n" + (" " * 4) + "[real](guide.md)", ["guide.md"]),
    ("- Example\n\n" + (" " * 6) + "[sample](missing.md)", []),
    ("- Example\n\n  \t[sample](missing.md)", []),
    ("- [real](guide.md)", ["guide.md"]),
    ("- [a\nb](guide.md)", ["guide.md"]),
    ("- ```\n  [x](missing.md)\n  ```", []),
    ("- ~~~\n  [x](missing.md)\n  ~~~", []),
    ("> - ```\n>   [x](missing.md)\n>   ```", []),
    ("-" + (" " * 5) + "[code](missing.md)", []),
    ("- > ```\n  > [x](missing.md)\n  > ```", []),
    ("- - ```\n    [x](missing.md)\n    ```", []),
    ("- ```\n  [x](missing.md)\n[real](guide.md)", ["guide.md"]),
    ("- # [h](ok.md)\n" + (" " * 6) + "[sample](missing.md)", ["ok.md"]),
    ("-\t[real](guide.md)", ["guide.md"]),
    ("-\t\t[code](missing.md)", []),
    ("Title `\n===\n[real](guide.md) `", ["guide.md"]),
    ("> quote `\n[real](guide.md) `", ["guide.md"]),
    ("> quote `\n>\n> [real](guide.md) `", ["guide.md"]),
    ("> para\n>\n>     [sample](missing.md)", []),
    ("> ```\n> [sample](missing.md)\n\n> [real](guide.md)", ["guide.md"]),
    (">```\n>> [sample](missing.md)\n>```\n[real](guide.md)", ["guide.md"]),
    ("```\n> [sample](missing.md)\n```\n[real](guide.md)", ["guide.md"]),
    pytest.param("- " * 99 + "~~~\n" + "  " * 99 + "[x](inside.md)\n", [], id="depth-99"),
    pytest.param("- " * 100 + "~~~\n" + "  " * 100 + "[x](capped.md)\n", ["capped.md"], id="depth-100"),
])
def test_markdown_scans_each_block_independently(text, targets):
    assert list(fetcher._markdown_references(text)) == targets


@pytest.mark.parametrize("limit,value", [
    pytest.param("_MAX_ENTRIES", 1, id="records"),
    pytest.param("_MAX_TREE_OUTPUT_BYTES", 32, id="bytes"),
])
def test_inventory_stops_at_streaming_limit(tmp_path, remote, monkeypatch, limit, value):
    bare, revision, _ = remote
    git(bare, "config", "uploadpack.allowFilter", "true")
    git_temps = tmp_path / "git-temp"
    git_temps.mkdir()
    monkeypatch.setattr(fetcher.tempfile, "tempdir", str(git_temps))
    monkeypatch.setattr(fetcher, limit, value)
    with pytest.raises(SourcePathRefused, match="exceeds the review limits"):
        inventory(str(bare), revision, allow_local=True)
    assert not list(git_temps.iterdir())


def test_copy_policy_refuses_entry_that_normalizes_to_root():
    with pytest.raises(FetchRecordUnusable):
        fetcher.select_entries([{"path": "./", "mode": "100644"}], text_files={})


def test_copy_policy_v4_imports_markdown_below_agents_and_extended_notices():
    assert fetcher.COPY_POLICY_REVISION == "policy-v5"
    paths = [
        "src/agents/researcher.md",
        "src/agents/sub/verifier.markdown",
        "src/agents/README",
        "src/agents/tool.py",
        "src/agents/data.json",
        "src/agents/run.sh",
        "src/agents/readme.txt",
        "src/agents/hooks/x.md",
        "src/agents/.hidden.md",
        "src/agents/mcp.json",
        "src/THIRD-PARTY-NOTICES",
        "src/THIRD-PARTY-LICENSES",
        "src/THIRD_PARTY_NOTICES",
        "src/THIRDPARTYNOTICES",
        "src/NOTICES",
        "src/LICENSES",
        "src/README",
    ]
    entries = [{"path": path, "mode": "100644"} for path in paths]
    selection = fetcher.select_entries(entries, source_path="src", text_files=dict.fromkeys(paths, True))
    assert selection["imported"] == [
        "src/LICENSES",
        "src/NOTICES",
        "src/THIRD-PARTY-LICENSES",
        "src/THIRD-PARTY-NOTICES",
        "src/THIRD_PARTY_NOTICES",
        "src/agents/researcher.md",
        "src/agents/sub/verifier.markdown",
    ]
    reasons = {item["path"]: item["reason"] for item in selection["omitted"]}
    assert reasons["src/agents/README"] == "blocked directory below source_path"
    assert reasons["src/agents/tool.py"] == "blocked directory below source_path"
    assert reasons["src/agents/data.json"] == "blocked directory below source_path"
    assert reasons["src/agents/run.sh"] == "blocked directory below source_path"
    assert reasons["src/agents/readme.txt"] == "blocked directory below source_path"
    assert reasons["src/agents/hooks/x.md"] == "blocked directory below source_path"
    assert reasons["src/agents/.hidden.md"] == "leading-dot component below source_path"
    assert reasons["src/agents/mcp.json"] == "connector configuration"
    assert reasons["src/README"] == "suffix is not allowed"
    assert reasons["src/THIRDPARTYNOTICES"] == "suffix is not allowed"


@pytest.mark.parametrize("source_path", ["agents", "skills/agents"])
def test_copy_policy_v4_still_refuses_agents_as_source_path(source_path):
    entries = [{"path": f"{source_path}/researcher.md", "mode": "100644"}]
    with pytest.raises(SourcePathRefused) as refusal:
        fetcher.select_entries(entries, source_path=source_path, text_files={entries[0]["path"]: True})
    assert refusal.value.exit_code == 2
    with pytest.raises(ValueError):
        fetcher.rules.check_source_path(source_path, dotted_source_path=False)


def _policy_entry(path, mode="100644", matched=()):
    return {"path": path, "mode": mode, "matched": list(matched)}


def test_copy_policy_v5_admits_suffixless_scripts_and_version_files():
    assert fetcher.COPY_POLICY_REVISION == "policy-v5"
    imported = [
        _policy_entry("scripts/impeccable", "100755", ("executable_bit", "shebang")),
        _policy_entry("scripts/VERSION"),
        _policy_entry("meta/version"),
        _policy_entry("docs/Version"),
        _policy_entry("src/agents/researcher.md"),
        _policy_entry("src/agents/sub/verifier.markdown"),
        _policy_entry("src/THIRD-PARTY-NOTICES"),
        _policy_entry("src/run.sh", "100755", ("suffix", "executable_bit", "shebang")),
    ]
    omitted = [
        (_policy_entry("scripts/plain", "100755", ("executable_bit",)), "suffix is not allowed"),
        (_policy_entry("scripts/noted", "100644", ("shebang",)), "suffix is not allowed"),
        (_policy_entry("scripts/tool.bin", "100755", ("executable_bit", "shebang")), "suffix is not allowed"),
        (_policy_entry("scripts/tool.exe", "100755", ("executable_bit", "shebang")), "suffix is not allowed"),
        (_policy_entry("bin/impeccable", "100755", ("executable_bit", "shebang")), "content is not UTF-8 text without NUL or BOM"),
        (_policy_entry("bom/impeccable", "100755", ("executable_bit", "shebang")), "content is not UTF-8 text without NUL or BOM"),
        (_policy_entry("nulbytes/VERSION"), "content is not UTF-8 text without NUL or BOM"),
        (_policy_entry("bom/VERSION"), "content is not UTF-8 text without NUL or BOM"),
        (_policy_entry("latin/VERSION"), "content is not UTF-8 text without NUL or BOM"),
        (_policy_entry("agents/run", "100755", ("executable_bit", "shebang")), "blocked directory below source_path"),
        (_policy_entry("agents/VERSION"), "blocked directory below source_path"),
        (_policy_entry("hooks/run", "100755", ("executable_bit", "shebang")), "blocked directory below source_path"),
        (_policy_entry("commands/VERSION"), "blocked directory below source_path"),
        (_policy_entry(".hidden", "100755", ("executable_bit", "shebang")), "leading-dot component below source_path"),
        (_policy_entry(".version"), "leading-dot component below source_path"),
        (_policy_entry("VERSION", "120000"), "symlink entries are never imported"),
        (_policy_entry("impeccable", "120000"), "symlink entries are never imported"),
        (_policy_entry("collide/VERSION"), "portable path collision"),
        (_policy_entry("collide/version"), "portable path collision"),
        (_policy_entry("README"), "suffix is not allowed"),
        (_policy_entry("Makefile"), "suffix is not allowed"),
        (_policy_entry("Dockerfile"), "suffix is not allowed"),
        (_policy_entry("VERSIONS"), "suffix is not allowed"),
        (_policy_entry("THIRD-PARTY-VERSION"), "suffix is not allowed"),
        (_policy_entry("src/agents/README"), "blocked directory below source_path"),
        (_policy_entry("src/README"), "suffix is not allowed"),
    ]
    entries = [*imported, *(entry for entry, _ in omitted)]
    text_files = {entry["path"]: True for entry in entries}
    text_files["bin/impeccable"] = False
    text_files["bom/impeccable"] = False
    text_files["nulbytes/VERSION"] = False
    text_files["bom/VERSION"] = False
    text_files["latin/VERSION"] = False
    selection = fetcher.select_entries(entries, text_files=text_files)
    assert selection["imported"] == sorted(entry["path"] for entry in imported)
    reasons = {item["path"]: item["reason"] for item in selection["omitted"]}
    for entry, reason in omitted:
        assert reasons[entry["path"]] == reason


@pytest.mark.parametrize("source_path,dotted", [
    pytest.param(".claude/skills", False, id="dotted"),
    pytest.param("skills/.git/sub", True, id="blocked"),
    pytest.param("skills/hooks", True, id="hook"),
])
def test_inventory_refuses_path_before_remote_access(source_path, dotted):
    with pytest.raises(SourcePathRefused) as failure:
        inventory("unused.git", REVISION, source_path=source_path, dotted_source_path=dotted)
    assert failure.value.exit_code == 2


@pytest.mark.parametrize("broken", [pytest.param(True, id="missing"), pytest.param(False, id="usage")])
def test_git_executable_error_is_internal_and_path_free(tmp_path, monkeypatch, broken):
    url = "https://example.test/skills.git"
    popen = subprocess.Popen

    def defect(args, **kwargs):
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
        assert kwargs["env"]["GIT_CONFIG_GLOBAL"] == os.devnull
        assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == "https:ssh"
        if broken:
            raise FileNotFoundError(f"OSError: {tmp_path}")
        args = args[len(fetcher._GIT):]
        if args[0] == "init":
            return subprocess.CompletedProcess(args, 0, b"", b"")
        assert args[:3] == ["ls-remote", "--", url]
        assert args[3:] == ["refs/heads/--upload-pack=evil", "refs/tags/--upload-pack=evil"]
        return popen([sys.executable, "-c", "import sys; sys.exit(129)"], **kwargs)

    monkeypatch.setattr(fetcher.subprocess, "run", defect)
    monkeypatch.setattr(fetcher.subprocess, "Popen", defect)
    with pytest.raises(InternalError) as failure:
        resolve_revision(url, "--upload-pack=evil")
    assert failure.value.exit_code == 7
    assert str(tmp_path) not in str(failure.value)
    assert "OSError" not in str(failure.value)


def test_fetch_checks_state_paths_before_review_writes(tmp_path, monkeypatch):
    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    source = {"id": SOURCE, "url": "https://example.test/skills.git", "destination": "vendor"}
    with acquire_library_lock(state, command="build") as lock:
        original = LibraryState.check_paths

        def fail_on_review(self, *paths):
            assert any("review" in Path(path).parts for path in paths)
            original(self, *paths)
            raise OSError(f"OSError: {tmp_path}")

        monkeypatch.setattr(LibraryState, "check_paths", fail_on_review)
        with pytest.raises(FetchRecordUnusable) as failure:
            fetch_review(lock, source, REVISION)
    assert str(tmp_path) not in str(failure.value)
    assert "OSError" not in str(failure.value)
    assert not (state.library_dir / "review").exists()


def test_fetch_diagnostic_creation_enospc_is_unusable_state(tmp_path, remote, monkeypatch):
    bare, revision, _ = remote
    state = LibraryState(tmp_path / "library", root=tmp_path / "state")
    source = {"id": SOURCE, "url": str(bare), "destination": "vendor"}

    def disk_full(*, dir):
        assert any(parent.samefile(state.root) for parent in dir.parents)
        raise OSError(errno.ENOSPC, "no space for diagnostic", str(dir))

    monkeypatch.setattr(fetcher.tempfile, "TemporaryFile", disk_full)
    with acquire_library_lock(state, command="build") as lock:
        with pytest.raises(FetchRecordUnusable) as failure:
            fetch_review(lock, source, revision, allow_local=True)
    assert failure.value.exit_code == 5
    assert str(state.root) not in str(failure.value)
    assert "no space for diagnostic" not in str(failure.value)
    assert not review_directory(state, SOURCE, revision).exists()
