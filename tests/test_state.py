"""Stage 2 state placement, library identity (Gap 14), and config.json."""

import json
import os
import re
import subprocess
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier
from time import sleep
from uuid import UUID

import pytest
from library_builder import (
    can_deny_reading,
    can_make_junctions,
    can_make_symlinks,
    make_junction,
    make_symlink,
)

from skill_crib import index, rules, state

CONFIG_EXAMPLES = Path(__file__).resolve().parents[1] / "contracts" / "examples" / "config"
KEY_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


@pytest.fixture(autouse=True)
def isolate_state_root(tmp_path, monkeypatch):
    monkeypatch.setenv("SKILL_CRIB_HOME", str(tmp_path / "test-state"))


@pytest.fixture
def registry(tmp_path):
    paths = state.LibraryState(tmp_path / "library", root=tmp_path / "state")
    paths.root.mkdir()
    return paths


def test_state_imports_without_pyyaml():
    source = Path(state.__file__).resolve().parents[1]
    script = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from skill_crib import state\n"
        "assert 'yaml' not in sys.modules\n"
    )
    result = subprocess.run([sys.executable, "-I", "-S", "-c", script, str(source)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("override", "xdg", "expected"),
    [
        ("first/../chosen", "xdg", "chosen"),
        ("", "xdg", "xdg/skill-crib"),
        (None, "xdg", "xdg/skill-crib"),
        ("", "", "home/.skill-crib"),
        (None, None, "home/.skill-crib"),
        ("~/literal", None, "~/literal"),
    ],
)
def test_state_root_priority(tmp_path, monkeypatch, override, xdg, expected):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    for name, value in (("SKILL_CRIB_HOME", override), ("XDG_DATA_HOME", xdg)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert state.resolve_state_root() == tmp_path.resolve() / expected
    assert list(tmp_path.iterdir()) == []


def test_state_root_refuses_a_non_unicode_override(monkeypatch):
    monkeypatch.setattr(os, "environ", {"SKILL_CRIB_HOME": "/state\udcff", "XDG_DATA_HOME": "/xdg"})
    with pytest.raises(state.RegistryError, match=r"^the library registry cannot be used$"):
        state.resolve_state_root()


def test_state_paths(tmp_path, monkeypatch):
    root = tmp_path / "separate-state"
    monkeypatch.setenv("SKILL_CRIB_HOME", str(root))
    paths = state.LibraryState(tmp_path / "library")
    assert paths.root == root.resolve()
    assert paths.config_path == paths.root / "config.json"
    assert paths.library_dir == paths.root / "libraries" / paths.key
    assert paths.index_path == paths.library_dir / "index.json"
    assert paths.aliases_path == paths.library_dir / "aliases.json"
    assert paths.lexicons_dir == paths.root / "lexicons"
    assert not root.exists()


@contextmanager
def directory_link(link, target, *, junction=False):
    if junction:
        if not can_make_junctions(link.parent):
            pytest.skip("needs can_make_junctions")
        make_junction(link, target)
    else:
        if not can_make_symlinks(link.parent):
            pytest.skip("needs can_make_symlinks")
        make_symlink(link, target, directory=True)
    try:
        yield link
    finally:
        if junction:
            link.rmdir()
        else:
            link.unlink()


def test_gap_14_equivalent_spellings_of_a_real_directory(tmp_path):
    folder = tmp_path / "Café"
    child = folder / "child"
    child.mkdir(parents=True)
    pair = state.library_key(folder)
    assert KEY_PATTERN.fullmatch(pair[0])
    assert pair[0] == rules.library_key_from_identity(pair[1])

    assert state.library_key(str(folder) + os.sep) == pair
    assert state.library_key(child / "..") == pair
    nfd = tmp_path / unicodedata.normalize("NFD", folder.name)
    if nfd.is_dir():
        assert nfd.samefile(folder)
        assert state.library_key(nfd) == pair
    else:
        # Normalization-sensitive file systems can spell the same target through a link.
        with directory_link(nfd, folder, junction=os.name == "nt"):
            assert nfd.samefile(folder)
            assert state.library_key(nfd) == pair

    alternate_case = tmp_path / "CAFÉ"
    if os.name == "nt" or sys.platform == "darwin":
        assert state.library_key(alternate_case) == pair
    else:
        assert state.library_key(alternate_case) != pair


@pytest.mark.parametrize("junction", [False, True], ids=["symlink", "junction"])
def test_gap_14_directory_link_resolves_to_the_target(tmp_path, junction):
    folder = tmp_path / "library"
    folder.mkdir()
    with directory_link(tmp_path / "alias", folder, junction=junction) as link:
        assert state.library_key(link) == state.library_key(folder)


@pytest.mark.parametrize(
    ("platform", "resolved", "identity"),
    [
        ("win", r"C:\Skills\Café" + "\\", "c:/skills/café"),
        ("win", r"\\?\C:\Skills\LIBRARY", "c:/skills/library"),
        ("win", r"\\?\C:" + "\\", "c:/"),
        ("win", "C:////", "c:/"),
        ("win", r"\\?\UNC\Server\Share\Skills", "//server/share/skills"),
        ("win", r"\\?\unc\Server\Share" + "\\", "//server/share"),
        ("win", r"\\Server\Share\Skills", "//server/share/skills"),
        ("mac", "/Library/Straße/Café/", "/library/strasse/café"),
        ("mac", "/A/İ", "/a/i\u0307"),
        ("posix", "/Library/Straße/Café/", "/Library/Straße/Café"),
        ("posix", r"/Skills/C:\LIBRARY/", r"/Skills/C:\LIBRARY"),
        ("posix", "/c:/", "/c:"),
        ("posix", "/", "/"),
        ("posix", "///", "/"),
    ],
)
def test_canonicalization_on_each_platform(platform, resolved, identity):
    assert state.canonicalize_resolved_path(resolved, windows=platform == "win", macos=platform == "mac") == identity


@pytest.mark.parametrize("surrogate", ["\ud800", "\udcff", "\udfff"])
def test_library_path_surrogates_are_refused_after_realpath(tmp_path, monkeypatch, surrogate):
    library = tmp_path / "library"

    def realpath(path, *, strict):
        assert path == str(library)
        assert strict is False
        return str(library) + surrogate

    monkeypatch.setattr(os.path, "realpath", realpath)
    with pytest.raises(state.LibraryPathNotUnicode) as caught:
        state.library_key(library)
    assert str(caught.value) == "the library path is not Unicode text"


@pytest.mark.parametrize(("basename", "slug"), [("漢字", "lib"), ("A" * 70, "a" * 47), ("a" * 46 + " - b", "a" * 46)])
def test_slug_fallback_and_truncation(tmp_path, basename, slug):
    key, identity = state.library_key(tmp_path / basename)
    assert key == rules.library_key_from_identity(identity)
    assert key.rsplit("-", 1)[0] == slug
    assert KEY_PATTERN.fullmatch(key)


@pytest.mark.parametrize(
    ("root_parts", "library_parts"),
    [
        (("library", "state"), ("library",)),
        (("library",), ("library",)),
        (("state",), ("state", "libraries")),
        (("state",), ("state", "my-library")),
    ],
)
def test_overlapping_paths_are_refused_before_state_io(tmp_path, monkeypatch, root_parts, library_parts):
    root = tmp_path.joinpath(*root_parts)
    library = tmp_path.joinpath(*library_parts)
    library.mkdir(parents=True)
    monkeypatch.setenv("SKILL_CRIB_HOME", str(root))
    paths = state.LibraryState(library)
    monkeypatch.setattr(state, "open", unexpected_io, raising=False)
    monkeypatch.setattr(Path, "mkdir", unexpected_io)
    for action in (paths.read_config, paths.register_library):
        with pytest.raises(state.StatePathOverlap, match=r"^a state path is inside the library$"):
            action()


def unexpected_io(*args, **kwargs):
    pytest.fail("state I/O ran before the path guard")


@pytest.mark.parametrize("location", ["config_path", "library_dir", "index_path", "lexicons_dir", "aliases_path"])
def test_resolved_targets_that_point_into_library_are_refused(tmp_path, monkeypatch, location):
    library = tmp_path / "library"
    destination = library / "inner"
    destination.mkdir(parents=True)
    paths = state.LibraryState(library, root=tmp_path / "state")
    target = getattr(paths, location)
    target.parent.mkdir(parents=True)
    with directory_link(target, destination, junction=os.name == "nt"):
        monkeypatch.setattr(state, "open", unexpected_io, raising=False)
        with pytest.raises(state.StatePathOverlap, match=r"^a state path is inside the library$"):
            if location in {"lexicons_dir", "aliases_path"}:
                paths.check_paths(target)
            else:
                paths.read_config()


def test_a_state_root_link_into_the_library_is_refused(tmp_path):
    library = tmp_path / "library"
    destination = library / "inner"
    destination.mkdir(parents=True)
    with directory_link(tmp_path / "state", destination, junction=os.name == "nt") as link:
        paths = state.LibraryState(library, root=link)
        with pytest.raises(state.StatePathOverlap):
            paths.register_library()
        assert list(destination.iterdir()) == []


@pytest.mark.parametrize(("library", "root"), [("skills", "skills-backup"), ("skills-backup", "skills")])
def test_similar_prefix_is_allowed_in_either_direction(tmp_path, library, root):
    (tmp_path / library).mkdir()
    paths = state.LibraryState(tmp_path / library, root=tmp_path / root)
    assert paths.read_config() == {"schema_version": 1, "libraries": {}}
    assert not paths.config_path.exists()


def test_the_temporary_target_is_checked_before_any_state_io(tmp_path, monkeypatch):
    library = tmp_path / "library"
    library.mkdir()
    paths = state.LibraryState(library, root=tmp_path / "state")
    paths.root.mkdir()
    candidate = UUID(int=1)
    monkeypatch.setattr(state, "uuid4", lambda: candidate)
    temporary = paths.root / f".config-{candidate.hex}.tmp"
    with directory_link(temporary, library, junction=os.name == "nt"):
        monkeypatch.setattr(state, "open", unexpected_io, raising=False)
        monkeypatch.setattr(Path, "mkdir", unexpected_io)
        with pytest.raises(state.StatePathOverlap, match=r"^a state path is inside the library$"):
            paths.register_library()
    assert not paths.config_path.exists()


def test_the_registry_lock_target_is_checked_before_any_state_io(registry, tmp_path, monkeypatch):
    library = tmp_path / "library"
    library.mkdir()
    with directory_link(registry.root / "config.lock", library, junction=os.name == "nt"):
        monkeypatch.setattr(state, "open", unexpected_io, raising=False)
        monkeypatch.setattr(Path, "mkdir", unexpected_io)
        with pytest.raises(state.StatePathOverlap):
            registry.register_library()
        assert list(library.iterdir()) == []
        assert not registry.config_path.exists()


def test_registry_lock_refuses_a_symlink_to_config(registry, monkeypatch):
    if not can_make_symlinks(registry.root):
        pytest.skip("needs can_make_symlinks")
    contents = b'{"schema_version": 1, "libraries": {}}'
    registry.config_path.write_bytes(contents)
    lock = registry.root / "config.lock"
    make_symlink(lock, registry.config_path, directory=False)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", unexpected_io)
        with pytest.raises(state.RegistryError, match=r"^the library registry cannot be used$"):
            registry.register_library()

    assert lock.is_symlink()
    assert lock.samefile(registry.config_path)
    assert registry.config_path.read_bytes() == contents


def test_registry_lock_requires_a_regular_file(registry):
    (registry.root / "config.lock").mkdir()
    with pytest.raises(state.RegistryError, match=r"^the library registry cannot be used$"):
        registry.register_library()
    assert not registry.config_path.exists()


def test_identity_that_cannot_be_recorded_stops_before_state_access(tmp_path):
    unrecordable = (tmp_path / "library").as_posix() + "\x7f"
    with pytest.raises(state.LibraryIdentityError) as caught:
        state.LibraryState(unrecordable, root=tmp_path / "state")
    assert str(caught.value) == "the library path cannot be recorded in the registry"
    assert list(tmp_path.iterdir()) == []


def test_register_preserves_other_libraries_and_the_original_spelling(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "missing-parent" / "state"
    first = state.LibraryState("./first", root=root)
    second = state.LibraryState("second", root=root)
    assert first.read_config() == {"schema_version": 1, "libraries": {}}
    assert not root.exists()
    first.register_library()
    second.register_library()
    assert json.loads(first.config_path.read_bytes()) == {
        "schema_version": 1,
        "libraries": {
            first.key: {
                "canonical_identity": first.canonical_identity, "original_path": "./first",
                "resolved_path": os.path.realpath(tmp_path / "first"),
            },
            second.key: {
                "canonical_identity": second.canonical_identity, "original_path": "second",
                "resolved_path": os.path.realpath(tmp_path / "second"),
            },
        },
    }
    alternate = state.LibraryState("first" + os.sep, root=root)
    alternate.register_library()
    registry = second.read_config()
    assert len(registry["libraries"]) == 2
    assert registry["libraries"][first.key]["original_path"] == "first" + os.sep
    assert registry["libraries"][second.key]["original_path"] == "second"
    assert {path.name for path in root.iterdir()} == {"config.json", "config.lock"}


def test_parallel_registrations_preserve_every_record(tmp_path, monkeypatch):
    root = tmp_path / "state"
    libraries = [state.LibraryState(tmp_path / f"library-{index}", root=root) for index in range(8)]
    ready = Barrier(len(libraries), timeout=10)
    replace = os.replace

    def delayed_replace(source, target):
        # Widen the race between reading the registry and replacing it.
        sleep(0.05)
        replace(source, target)

    def register(library):
        ready.wait()
        library.register_library()

    monkeypatch.setattr(state.os, "replace", delayed_replace)
    with ThreadPoolExecutor(max_workers=len(libraries)) as workers:
        list(workers.map(register, libraries))

    config = libraries[0].read_config()
    assert set(config["libraries"]) == {library.key for library in libraries}


def test_registry_reads_valid_foreign_identities_without_resolving_them(registry):
    contents = (CONFIG_EXAMPLES / "valid-library-registry.json").read_bytes()
    registry.config_path.write_bytes(contents)
    assert registry.read_config() == json.loads(contents)
    assert not (registry.root / "config.lock").exists()


@pytest.mark.parametrize("spelling", ["1", "1.0", "1e0"])
def test_registry_normalizes_exact_numeric_schema_versions(registry, spelling):
    registry.config_path.write_text(f'{{"schema_version": {spelling}, "libraries": {{}}}}', encoding="utf-8")
    version = registry.read_config()["schema_version"]
    assert type(version) is int and version == 1

    registry.register_library()
    published = json.loads(registry.config_path.read_bytes())
    assert type(published["schema_version"]) is int and published["schema_version"] == 1


@pytest.mark.parametrize("example", sorted(CONFIG_EXAMPLES.rglob("invalid-*.json")), ids=lambda path: path.stem)
def test_registry_rejects_invalid_contract_examples(registry, example):
    contents = example.read_bytes()
    registry.config_path.write_bytes(contents)
    with pytest.raises(state.RegistryError, match=r"^the library registry cannot be used$"):
        registry.read_config()
    assert registry.config_path.read_bytes() == contents


@pytest.mark.parametrize(
    "contents",
    [
        b'{"schema_version": 1, "libraries":',
        b'{"schema_version": 1, "libraries": {}, "extra": null}',
        b'{"schema_version": true, "libraries": {}}',
        b'{"schema_version": 1.0000000000000001, "libraries": {}}',
        b'{"schema_version": 1e999999999999999999999, "libraries": {}}',
        b'{"schema_version": 2, "libraries": {}}',
        b'{"schema_version": 1, "libraries": []}',
        b'{"schema_version": 1, "libraries": {"x": [], "x": {}}}',
        b'{"schema_version": 1, "libraries": {"x": {"original_path": "x", "original_path": "y"}}}',
        b'{"schema_version": 1, "libraries": {}, "libraries": {}}',
        b'{"schema_version": 1, "libraries": {"x": NaN}}',
        b'{"schema_version": 1, "libraries": {"x": "\xff"}}',
        b'\xef\xbb\xbf{"schema_version": 1, "libraries": {}}',
        b"[]",
    ],
)
def test_broken_registry_is_never_replaced(registry, contents):
    registry.config_path.write_bytes(contents)
    for action in (registry.read_config, registry.register_library):
        with pytest.raises(state.RegistryError, match=r"^the library registry cannot be used$"):
            action()
    assert registry.config_path.read_bytes() == contents
    assert {path.name for path in registry.root.iterdir()} == {"config.json", "config.lock"}


def test_registry_read_size_limit_includes_the_exact_boundary(registry):
    contents = b'{"schema_version": 1, "libraries": {}}'.ljust(state.MAX_CONFIG_BYTES, b" ")
    registry.config_path.write_bytes(contents)
    assert registry.read_config() == {"schema_version": 1, "libraries": {}}

    registry.config_path.write_bytes(contents + b" ")
    with pytest.raises(state.RegistryError, match=r"^the library registry cannot be used$"):
        registry.read_config()


def test_register_does_not_publish_an_oversized_registry(registry, tmp_path, monkeypatch):
    registry.register_library()
    contents = registry.config_path.read_bytes()
    monkeypatch.setattr(state, "MAX_CONFIG_BYTES", len(contents))
    another = state.LibraryState(tmp_path / "another-library", root=registry.root)
    with pytest.raises(state.RegistryError, match=r"^the library registry cannot be used$"):
        another.register_library()
    assert registry.config_path.read_bytes() == contents
    assert {path.name for path in registry.root.iterdir()} == {"config.json", "config.lock"}


def test_registry_requires_a_readable_regular_file(registry):
    registry.config_path.mkdir()
    with pytest.raises(state.RegistryError, match=r"^the library registry cannot be used$"):
        registry.read_config()


def test_key_collision_preserves_registry_and_sidecars(tmp_path, monkeypatch):
    monkeypatch.setattr(rules, "library_key_from_identity", lambda identity: "collision-0000000000000000")
    root = tmp_path / "state"
    first = state.LibraryState(tmp_path / "first", root=root)
    second = state.LibraryState(tmp_path / "second", root=root)
    first.register_library()
    first.library_dir.mkdir(parents=True)
    first.index_path.write_bytes(b"old index")
    first.aliases_path.write_bytes(b"old aliases")
    registry = first.config_path.read_bytes()
    for action in (second.read_config, second.register_library):
        with pytest.raises(state.LibraryKeyCollision) as caught:
            action()
        assert str(caught.value) == "the library key is already registered for a different identity"
    assert first.config_path.read_bytes() == registry
    assert first.index_path.read_bytes() == b"old index"
    assert first.aliases_path.read_bytes() == b"old aliases"


def test_distinct_nfc_nfd_libraries_do_not_share_state(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    nfc = tmp_path / "café"
    nfd = tmp_path / "cafe\u0301"
    nfd.mkdir()
    if nfc.exists():
        pytest.skip("filesystem cannot store both normalization forms")
    nfc.mkdir()
    first = state.LibraryState(nfd.name)
    second = state.LibraryState(nfc)
    assert (first.key, first.canonical_identity) == (second.key, second.canonical_identity)
    for action in (
        first.register_library, second.register_library, first.read_config, second.read_config,
    ):
        with pytest.raises(state.LibraryKeyCollision):
            action()
    assert not first.config_path.exists()
    assert not first.index_path.exists()


def test_distinct_libraries_under_equivalent_parents_collide(tmp_path):
    nfc = tmp_path / "café"
    nfd = tmp_path / "cafe\u0301"
    nfc.mkdir()
    if nfd.exists():
        pytest.skip("filesystem cannot store both normalization forms")
    (nfc / "skills").mkdir()
    first = state.LibraryState(nfc / "skills")
    first.register_library()
    (nfd / "skills").mkdir(parents=True)
    second = state.LibraryState(nfd / "skills")
    assert first.key == second.key
    for view in (first, second):
        with pytest.raises(state.LibraryKeyCollision):
            view.read_config()


def _assert_unlistable_parent_publishes_nothing(library):
    recorded = state.LibraryState(library)
    for action in (
        recorded.read_config,
        recorded.register_library,
        lambda: index.build_index(library),
    ):
        with pytest.raises(state.RegistryError):
            action()
    assert not recorded.config_path.exists()
    assert not recorded.index_path.exists()


def test_unlistable_parent_refuses_first_registration(tmp_path, monkeypatch):
    parent = tmp_path / "library-parent"
    library = parent / "skills"
    library.mkdir(parents=True)
    scandir = os.scandir

    def deny(path):
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(parent)):
            raise PermissionError("unlistable parent")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", deny)
    _assert_unlistable_parent_publishes_nothing(library)


def test_execute_only_parent_refuses_first_registration(tmp_path):
    if not can_deny_reading(tmp_path):
        pytest.skip("needs can_deny_reading")
    parent = tmp_path / "library-parent"
    library = parent / "skills"
    library.mkdir(parents=True)
    mode = parent.stat().st_mode
    parent.chmod(0o111)
    try:
        _assert_unlistable_parent_publishes_nothing(library)
    finally:
        parent.chmod(mode)


def test_renamed_leaf_lookup_falls_back_only_above_parent(tmp_path, monkeypatch):
    nfc = tmp_path / "café"
    nfd = tmp_path / "cafe\u0301"
    nfc.mkdir()
    first = state.LibraryState(nfc)
    first.register_library()
    nfc.rename(tmp_path / "intermediate").rename(nfd)
    renamed = state.LibraryState(nfd)
    scandir = os.scandir
    blocked = tmp_path.parent

    def deny(path):
        if Path(path) == blocked:
            raise PermissionError("blocked listing")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", deny)
    assert renamed.key in renamed.read_config()["libraries"]
    blocked = tmp_path
    with pytest.raises(state.RegistryError):
        renamed.read_config()


@pytest.mark.parametrize("replacement", ["cafe\u0301", "unrelated"])
def test_tampered_resolved_path_refuses_both_library_views(tmp_path, replacement):
    nfc = tmp_path / "café"
    nfc.mkdir()
    alternate = tmp_path / replacement
    if alternate.exists():
        pytest.skip("filesystem cannot store both normalization forms")
    first = state.LibraryState(nfc)
    first.register_library()
    first.library_dir.mkdir(parents=True)
    first.index_path.write_bytes(b"original sidecar")
    document = first.read_config()
    alternate.mkdir()
    document["libraries"][first.key]["resolved_path"] = os.path.realpath(alternate)
    tampered = json.dumps(document).encode()
    first.config_path.write_bytes(tampered)

    second = state.LibraryState(alternate)
    if replacement != "unrelated":
        assert first.key == second.key
    for view in (first, second) if first.key == second.key else (first,):
        for action in (view.read_config, view.register_library):
            with pytest.raises(state.RegistryError):
                action()
    assert first.config_path.read_bytes() == tampered
    assert first.index_path.read_bytes() == b"original sidecar"


@pytest.mark.parametrize("legacy", [None, "absolute", "relative"])
def test_physical_collision_refuses_reads_and_registration(tmp_path, monkeypatch, legacy):
    monkeypatch.chdir(tmp_path)
    first_path = tmp_path / "first"
    second_path = tmp_path / "second"
    first_path.mkdir()
    canonicalize = state._canonicalize

    def collide(path):
        if path == os.path.realpath(second_path):
            path = os.path.realpath(first_path)
        elif path == second_path.name:
            path = first_path.name
        return canonicalize(path)

    monkeypatch.setattr(state, "_canonicalize", collide)
    first = state.LibraryState(first_path if legacy == "absolute" else first_path.name)
    second = state.LibraryState(second_path)
    assert (first.key, first.canonical_identity) == (second.key, second.canonical_identity)
    first.register_library()
    second_path.mkdir()
    if legacy:
        document = state.read_config(first.root)
        del document["libraries"][first.key]["resolved_path"]
        first.config_path.write_text(json.dumps(document), encoding="utf-8")
    first.library_dir.mkdir(parents=True)
    first.index_path.write_bytes(b"prior index")
    registry = first.config_path.read_bytes()

    for action in (second.read_config, second.register_library):
        with pytest.raises(state.LibraryKeyCollision):
            action()
    assert first.config_path.read_bytes() == registry
    assert first.index_path.read_bytes() == b"prior index"


def _collide_with(monkeypatch, first_path, second_path):
    canonicalize = state._canonicalize

    def collide(path):
        text = os.fspath(path)
        if text == os.path.realpath(second_path):
            text = os.path.realpath(first_path)
        elif text == second_path.name:
            text = first_path.name
        return canonicalize(text)

    monkeypatch.setattr(state, "_canonicalize", collide)


def _assert_first_registration_publishes_nothing(*libraries):
    for library in libraries:
        with pytest.raises(state.LibraryKeyCollision):
            index.build_index(library)
        with pytest.raises(state.LibraryKeyCollision):
            state.LibraryState(library).register_library()
    recorded = state.LibraryState(libraries[0])
    assert not recorded.config_path.exists()
    assert not recorded.index_path.exists()


def test_first_registration_refuses_canonical_physical_collision(tmp_path, monkeypatch):
    first_path = tmp_path / "first"
    second_path = tmp_path / "second"
    first_path.mkdir()
    second_path.mkdir()
    _collide_with(monkeypatch, first_path, second_path)
    first = state.LibraryState(first_path)
    second = state.LibraryState(second_path)
    assert (first.key, first.canonical_identity) == (second.key, second.canonical_identity)
    _assert_first_registration_publishes_nothing(first_path, second_path)


def test_first_registration_refuses_distinct_normalization_forms(tmp_path):
    nfc = tmp_path / "café" / "skills"
    nfd_root = tmp_path / "cafe\u0301"
    nfc.mkdir(parents=True)
    if nfd_root.exists():
        pytest.skip("filesystem cannot store both normalization forms")
    nfd = nfd_root / "skills"
    nfd.mkdir(parents=True)
    first = state.LibraryState(nfc)
    second = state.LibraryState(nfd)
    assert (first.key, first.canonical_identity) == (second.key, second.canonical_identity)
    _assert_first_registration_publishes_nothing(nfc, nfd)


def _link_directory(link, target):
    if os.name == "nt":
        if not can_make_junctions(link.parent):
            pytest.skip("needs can_make_junctions")
        make_junction(link, target)
        return
    if not can_make_symlinks(link.parent):
        pytest.skip("needs can_make_symlinks")
    make_symlink(link, target, directory=True)


def test_retargeted_legacy_anchor_is_not_a_missing_library(tmp_path):
    old = tmp_path / "old"
    (old / "skills").mkdir(parents=True)
    link = tmp_path / "link"
    linked = False
    try:
        _link_directory(link, old)
        linked = True
        via = link / "skills"
        registered = state.LibraryState(via)
        registered.register_library()
        document = registered.read_config()
        del document["libraries"][registered.key]["resolved_path"]
        payload = json.dumps(document).encode()
        registered.config_path.write_bytes(payload)
        record = document["libraries"][registered.key]
        assert state._canonicalize(os.path.realpath(via)) == record["canonical_identity"]
        found = state._registered_path(record, allow_partial=False)
        assert found is not None and found.samefile(via)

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
        for allow_partial in (False, True):
            with pytest.raises(state.RegistryError):
                state._registered_path(record, allow_partial=allow_partial)
        assert registered.config_path.read_bytes() == payload
    finally:
        if linked and os.name == "nt" and os.path.isjunction(link):
            os.rmdir(link)
        elif linked and link.is_symlink():
            link.unlink()


def test_atomic_registry_replacement_and_cleanup(tmp_path, monkeypatch):
    root = tmp_path / "state"
    first = state.LibraryState(tmp_path / "first", root=root)
    second = state.LibraryState(tmp_path / "second", root=root)
    first.register_library()
    previous = first.config_path.read_bytes()

    def fail_replace(source, target):
        assert source.parent == target.parent == second.root
        assert source != target
        assert set(json.loads(source.read_bytes())["libraries"]) == {first.key, second.key}
        assert target.read_bytes() == previous
        raise PermissionError("private OS detail", str(target))

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        with pytest.raises(state.RegistryError) as caught:
            second.register_library()
    assert str(caught.value) == "the library registry cannot be used"
    assert first.config_path.read_bytes() == previous
    assert {path.name for path in root.iterdir()} == {"config.json", "config.lock"}
    second.register_library()
    assert set(first.read_config()["libraries"]) == {first.key, second.key}
