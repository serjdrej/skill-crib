"""Runtime sidecar readers and the index writer against the Stage 2 contracts."""

import json
import os
from contextlib import contextmanager
from decimal import Decimal
from functools import partial
from hashlib import sha256
from importlib import resources

import pytest
from library_builder import can_make_symlinks, make_symlink, write_skill
from test_contracts import CONTRACTS, validator

from skill_crib import __version__, catalog, index, rules, state
from skill_crib.library_lock import acquire_library_lock, probe_library_lock
from skill_crib.state import LibraryState

EXAMPLES = CONTRACTS / "examples"
INDEX_BYTES = (EXAMPLES / "index" / "valid-indexed-skills.json").read_bytes()
ALIAS_BYTES = b'{"schema_version": 1, "aliases": {"alpha": ["Caf\\u00e9"]}}\r\n'
KEY = json.loads(INDEX_BYTES)["library_key"]


@pytest.mark.parametrize(
    "example",
    sorted(path for kind in ("index", "aliases") for path in (EXAMPLES / kind).rglob("*.json")),
    ids=lambda path: path.stem[:32],
)
def test_runtime_readers_agree_with_the_entire_contract_corpus(example, tmp_path):
    kind = example.relative_to(EXAMPLES).parts[0]
    data = example.read_bytes()
    document = json.loads(data)
    is_valid = validator(CONTRACTS / f"{kind}.schema.json").is_valid(document) and not rules.violations(kind, document)
    assert is_valid == example.name.startswith("valid-")
    sidecar = tmp_path / f"{kind}.json"
    sidecar.write_bytes(data)
    if kind == "index":
        if is_valid:
            assert index.read_index(sidecar, expected_key=document["library_key"]) == document
        else:
            with pytest.raises(index.IndexUnavailable):
                index.read_index(sidecar, expected_key=document["library_key"])
    elif is_valid:
        assert index.read_aliases(sidecar) == (document["aliases"], sha256(data).hexdigest())
    else:
        with pytest.raises(index.AliasesInvalid):
            index.read_aliases(sidecar)


def read_index(path):
    return index.read_index(path, expected_key=KEY)


@pytest.fixture(params=[(read_index, index.IndexUnavailable), (index.read_aliases, index.AliasesInvalid)])
def reader_and_error(request):
    return request.param


@pytest.mark.parametrize(("data", "reason"), [
    (b"\xef\xbb\xbf{}", "has a byte-order mark"),
    (b'"\xff"', "is not valid UTF-8"),
    (b"{", "is not valid JSON"),
    (b'{"schema_version": NaN}', "is not valid JSON"),
    (b'{"schema_version": Infinity}', "is not valid JSON"),
    (b"[]", "is not a JSON object"),
    (b"{}", None),
], ids=["bom", "utf8", "malformed", "nan", "infinity", "array", "empty-object"])
def test_invalid_sidecar_bytes_have_fixed_reasons(reader_and_error, data, reason, tmp_path):
    reader, error = reader_and_error
    path = tmp_path / "sidecar.json"
    path.write_bytes(data)
    with pytest.raises(error) as caught:
        reader(path)
    if reason is None:
        reason = "fails the index contract" if error is index.IndexUnavailable else "fails the aliases contract"
    assert str(caught.value) == caught.value.reason == reason


def test_missing_sidecars_and_missing_state_directory(tmp_path):
    for path in (tmp_path / "missing.json", tmp_path / "missing-dir" / "missing.json"):
        assert read_index(path) is None
        assert index.read_aliases(path) == ({}, None)


@pytest.mark.parametrize("kind", ["directory", "fifo", "dangling-symlink"])
def test_present_unusable_paths_are_distinct_from_absence(reader_and_error, kind, tmp_path):
    reader, error = reader_and_error
    path = tmp_path / "sidecar.json"
    reason = "not a regular file"
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("requires FIFO support")
        os.mkfifo(path)
    else:
        if not can_make_symlinks(tmp_path):
            pytest.skip("requires symlink support")
        make_symlink(path, tmp_path / "missing", directory=False)
        reason = "cannot be read"
    with pytest.raises(error) as caught:
        reader(path)
    assert caught.value.reason == reason


def test_symlinks_to_regular_files_are_read(tmp_path):
    if not can_make_symlinks(tmp_path):
        pytest.skip("requires symlink support")
    for name, data, reader in (("index", INDEX_BYTES, read_index), ("aliases", ALIAS_BYTES, index.read_aliases)):
        target = tmp_path / f"{name}-target.json"
        target.write_bytes(data)
        link = tmp_path / f"{name}.json"
        make_symlink(link, target, directory=False)
        assert reader(link) == reader(target)


def test_os_error_text_is_never_used(reader_and_error, tmp_path, monkeypatch):
    reader, error = reader_and_error
    path = tmp_path / "sidecar.json"
    path.write_bytes(b"{}")

    def refuse(*args, **kwargs):
        raise PermissionError(f"private OS detail at {path}")

    monkeypatch.setattr(index, "open", refuse, raising=False)
    with pytest.raises(error) as caught:
        reader(path)
    assert str(caught.value) == caught.value.reason == "cannot be read"


@pytest.mark.parametrize(("reader", "error", "limit_name", "data"), [
    (read_index, index.IndexUnavailable, "MAX_INDEX_BYTES", INDEX_BYTES),
    (index.read_aliases, index.AliasesInvalid, "MAX_ALIASES_BYTES", ALIAS_BYTES),
], ids=["index", "aliases"])
def test_reader_accepts_exactly_the_byte_limit(reader, error, limit_name, data, tmp_path, monkeypatch):
    path = tmp_path / "sidecar.json"
    monkeypatch.setattr(index, limit_name, len(data))
    path.write_bytes(data)
    assert reader(path) is not None
    path.write_bytes(data + b" ")
    with pytest.raises(error, match="^exceeds the size limit$"):
        reader(path)


@pytest.mark.parametrize(("version", "valid"), [
    pytest.param(b"1.0", True, id="decimal"),
    pytest.param(b"100e-2", True, id="exponent"),
    pytest.param(b"100e-" + b"0" * 5000 + b"2", True, id="exponent-leading-zeros"),
    pytest.param(b"1e1000000000000000000", False, id="huge-exponent"),
    pytest.param(b"1e-1000000000000000000", False, id="huge-negative-exponent"),
    pytest.param(b"1.000000000000000000000000000001", False, id="just-above-one"),
    pytest.param(b"0.999999999999999999999999999999", False, id="just-below-one"),
    pytest.param(b"true", False, id="boolean"),
    pytest.param(b'"1"', False, id="string"),
])
def test_schema_versions_compare_as_exact_json_numbers(version, valid, tmp_path):
    path = tmp_path / "sidecar.json"
    for data, reader, error, reason in (
        (INDEX_BYTES, read_index, index.IndexUnavailable, "unsupported schema version"),
        (ALIAS_BYTES, index.read_aliases, index.AliasesInvalid, "fails the aliases contract"),
    ):
        path.write_bytes(data.replace(b'"schema_version": 1', b'"schema_version": ' + version))
        if valid:
            assert reader(path) is not None
        else:
            with pytest.raises(error) as caught:
                reader(path)
            assert caught.value.reason == reason


@pytest.mark.parametrize(("count", "valid"), [
    (b"2.00", True), (b"2e1", True), (b"1e5000", True), (b"1" + b"0" * 5000, True),
    (b"true", False), (b"0", False), (b"1.00000000000000000000000000001", False),
    (b"-1", False),
], ids=["decimal", "exponent", "large-exponent", "large-int", "boolean", "zero", "fractional", "negative"])
def test_term_counts_are_exact_positive_integers(count, valid, tmp_path):
    path = tmp_path / "index.json"
    path.write_bytes(INDEX_BYTES.replace(b'"coffee": 1', b'"coffee": ' + count, 1))
    if valid:
        assert read_index(path)["skills"]["examples/café"]["terms"]["name"]["coffee"] == Decimal(count.decode())
    else:
        with pytest.raises(index.IndexUnavailable, match="^fails the index contract$"):
            read_index(path)


@pytest.mark.parametrize("count", [
    pytest.param(b"1e1000000000000000000", id="beyond-decimal"),
    pytest.param(b"0.001E+" + b"1" * 5000, id="thousands-of-exponent-digits"),
])
def test_term_counts_with_huge_exponents_preserve_the_exact_literal(count, tmp_path):
    path = tmp_path / "index.json"
    path.write_bytes(INDEX_BYTES.replace(b'"coffee": 1', b'"coffee": ' + count, 1))
    assert read_index(path)["skills"]["examples/café"]["terms"]["name"]["coffee"].literal == count.decode()


@pytest.mark.parametrize("count", [
    pytest.param(b"1e-1000000000000000000", id="fraction"),
    pytest.param(b"-1e1000000000000000000", id="negative"),
    pytest.param(b"0.000e1000000000000000000", id="zero"),
])
def test_huge_exponents_do_not_turn_nonpositive_or_fractional_counts_into_integers(count, tmp_path):
    path = tmp_path / "index.json"
    path.write_bytes(INDEX_BYTES.replace(b'"coffee": 1', b'"coffee": ' + count, 1))
    with pytest.raises(index.IndexUnavailable, match="^fails the index contract$"):
        read_index(path)


def test_index_refuses_the_wrong_library_key(tmp_path):
    path = tmp_path / "index.json"
    path.write_bytes(INDEX_BYTES)
    with pytest.raises(index.IndexUnavailable, match="^library key mismatch$"):
        index.read_index(path, expected_key="another-library")


def test_index_refuses_hour_24(tmp_path):
    path = tmp_path / "index.json"
    document = json.loads(INDEX_BYTES)
    document["built_at"] = "2026-11-30T24:00:00Z"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(index.IndexUnavailable, match="^fails the index contract$"):
        read_index(path)


def test_built_index_obeys_schema_and_uses_the_exact_bytes_it_analyzed(tmp_path, monkeypatch):
    library = tmp_path / "library"
    monkeypatch.setenv("SKILL_CRIB_HOME", str(tmp_path / "state"))
    paths = LibraryState(library)
    other = LibraryState(tmp_path / "other-library")
    other.register_library()
    other_record = paths.read_config()["libraries"][other.key]
    original = (
        "---\r\nname: Coffee\r\ndescription: Filter filter\r\n---\r\n"
        "# Guide\r\ncoffee coffee\r\n```\r\n# brew\r\n```\r\n"
    ).encode("utf-8")
    skill = write_skill(library, "alpha", raw=original)
    alias_bytes = '{"schema_version":1,"aliases":{"alpha":["filter","the filter","кофе"],"gone":["coffee"]}}\n'.encode()
    paths.library_dir.mkdir(parents=True)
    paths.aliases_path.write_bytes(alias_bytes)
    pack_bytes = resources.files("skill_crib").joinpath("lexicons", "ru.json").read_bytes()
    scan = catalog.scan

    def edit_after_scan(*args, **kwargs):
        snapshot = scan(*args, **kwargs)
        if probe_library_lock(paths):
            skill.write_bytes(original + b"a later edit")
        return snapshot

    monkeypatch.setattr(catalog, "scan", edit_after_scan)
    assert index.build_index(library) == ()
    assert skill.read_bytes() == original + b"a later edit"
    document = json.loads(paths.index_path.read_bytes())
    validator(CONTRACTS / "index.schema.json").validate(document)
    assert rules.violations("index", document) == []
    assert index.read_index(paths.index_path, expected_key=paths.key) == document
    assert document["tool_version"] == __version__
    assert document["lexicons"] == [{"language": "ru", "sha256": sha256(pack_bytes).hexdigest()}]
    assert document["aliases_sha256"] == sha256(alias_bytes).hexdigest()
    assert document["skills"] == {"alpha": {
        "skill_md_sha256": sha256(original).hexdigest(),
        "terms": {
            "name": {"coffee": 1},
            "description": {"filter": 2},
            "body": {"guide": 1, "coffee": 2, "brew": 1},
            "aliases": {"filter": 2, "коф": 1},
        },
    }}
    assert paths.read_config()["libraries"] == {
        other.key: other_record,
        paths.key: {
            "canonical_identity": paths.canonical_identity, "original_path": str(library),
            "resolved_path": os.path.realpath(library),
        },
    }


def test_index_reloads_aliases_and_lexicons_after_acquiring_the_lock(tmp_path, monkeypatch):
    library = tmp_path / "library"
    write_skill(library, "alpha", body="зерно\n")
    monkeypatch.setenv("SKILL_CRIB_HOME", str(tmp_path / "state"))
    paths = LibraryState(library)
    paths.library_dir.mkdir(parents=True)
    paths.aliases_path.write_bytes(ALIAS_BYTES)
    updated_aliases = b'{"schema_version":1,"aliases":{"alpha":["needle"]}}\n'
    pack_path = tmp_path / "ru.json"
    pack = json.loads(resources.files("skill_crib").joinpath("lexicons", "ru.json").read_bytes())
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    pack["stopwords"].append("зерно")
    updated_pack = json.dumps(pack).encode("utf-8")

    def update_before_lock(state, *, command):
        paths.aliases_path.write_bytes(updated_aliases)
        pack_path.write_bytes(updated_pack)
        return acquire_library_lock(state, command=command)

    monkeypatch.setattr(index, "acquire_library_lock", update_before_lock)
    assert index.build_index(library, lexicon_selections=iter([pack_path])) == ()
    document = index.read_index(paths.index_path, expected_key=paths.key)
    assert document["aliases_sha256"] == sha256(updated_aliases).hexdigest()
    assert document["lexicons"] == [{"language": "ru", "sha256": sha256(updated_pack).hexdigest()}]
    terms = document["skills"]["alpha"]["terms"]
    assert terms["aliases"] == {"needle": 1}
    assert terms["body"] == {}


def test_index_preserves_previous_publication_if_aliases_become_invalid(tmp_path, monkeypatch):
    library = tmp_path / "library"
    skill = write_skill(library, "alpha")
    monkeypatch.setenv("SKILL_CRIB_HOME", str(tmp_path / "state"))
    paths = LibraryState(library)
    paths.library_dir.mkdir(parents=True)
    paths.aliases_path.write_bytes(ALIAS_BYTES)
    index.build_index(library)
    previous = paths.index_path.read_bytes()
    skill.write_bytes(skill.read_bytes() + b"Updated body\n")

    def invalidate_before_lock(state, *, command):
        paths.aliases_path.write_bytes(b"{")
        return acquire_library_lock(state, command=command)

    monkeypatch.setattr(index, "acquire_library_lock", invalidate_before_lock)
    with pytest.raises(index.AliasesInvalid, match="^is not valid JSON$"):
        index.build_index(library)
    assert paths.index_path.read_bytes() == previous
    assert not probe_library_lock(paths)


def test_index_holds_the_library_lock_before_config_lock_and_through_publication(tmp_path, monkeypatch):
    library = tmp_path / "library"
    write_skill(library, "alpha")
    monkeypatch.setenv("SKILL_CRIB_HOME", str(tmp_path / "state"))
    paths = LibraryState(library)
    registry_lock = state._registry_lock
    replace = os.replace
    events = []

    @contextmanager
    def observe_registry_lock(path):
        assert probe_library_lock(paths)
        events.append(path.name)
        with registry_lock(path):
            yield

    def observe_replace(source, target):
        assert probe_library_lock(paths)
        events.append(target.name)
        replace(source, target)

    monkeypatch.setattr(state, "_registry_lock", observe_registry_lock)
    monkeypatch.setattr(os, "replace", observe_replace)
    assert index.build_index(library) == ()
    assert events == ["config.lock", "config.json", "index.json"]
    assert not probe_library_lock(paths)


def test_index_refuses_a_held_library_lock_before_config_lock(tmp_path, monkeypatch):
    library = tmp_path / "library"
    write_skill(library, "alpha")
    monkeypatch.setenv("SKILL_CRIB_HOME", str(tmp_path / "state"))
    paths = LibraryState(library)
    monkeypatch.setattr(index, "acquire_library_lock", partial(acquire_library_lock, timeout=0))
    with acquire_library_lock(paths, command="build"):
        with pytest.raises(index.IndexBuildError, match="the library lock is held by another process"):
            index.build_index(library)
        assert not paths.config_path.exists()
        assert not (paths.root / "config.lock").exists()
        assert not paths.index_path.exists()


def test_writer_measures_utf8_and_accepts_exactly_the_byte_limit(tmp_path, monkeypatch):
    library = tmp_path / "library"
    write_skill(library, "навык", name="Описание", description="Пример")
    monkeypatch.setenv("SKILL_CRIB_HOME", str(tmp_path / "state"))
    paths = LibraryState(library)
    index.build_index(library)
    previous = paths.index_path.read_bytes()
    assert len(previous.decode("utf-8")) < len(previous)
    with pytest.raises(index.IndexBuildError, match="exceeds the size limit"):
        index.build_index(library, max_bytes=len(previous.decode("utf-8")))
    assert paths.index_path.read_bytes() == previous
    index.build_index(library, max_bytes=len(previous))
    assert len(paths.index_path.read_bytes()) == len(previous)


def test_build_index_publishes_nothing_when_equivalent_directories_already_exist(tmp_path, monkeypatch):
    first_path = tmp_path / "first"
    second_path = tmp_path / "second"
    first_path.mkdir()
    second_path.mkdir()
    canonicalize = state._canonicalize

    def collide(path):
        text = os.fspath(path)
        if text == os.path.realpath(second_path):
            text = os.path.realpath(first_path)
        elif text == second_path.name:
            text = first_path.name
        return canonicalize(text)

    monkeypatch.setattr(state, "_canonicalize", collide)
    first = LibraryState(first_path)
    second = LibraryState(second_path)
    assert (first.key, first.canonical_identity) == (second.key, second.canonical_identity)
    for library in (first_path, second_path):
        with pytest.raises(state.LibraryKeyCollision):
            index.build_index(library)
    assert not first.config_path.exists()
    assert not first.index_path.exists()
    assert not (first.root / "libraries").exists()
