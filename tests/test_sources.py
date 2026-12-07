"""Runtime sources preflight against the schema and importer rules."""

import json
import os
from copy import deepcopy

import pytest
from test_contracts import CONTRACTS, validator

from skill_crib import rules
from skill_crib.sources import MAX_SOURCES_BYTES, SourcesInvalid, check_source_policies, read_sources

EXAMPLES = CONTRACTS / "examples" / "sources"
DECLARATION = {"id": "first", "url": "https://example.test/repo", "destination": "vendor/first"}


def write_sources(path, *entries):
    path.write_text(json.dumps({"schema_version": 1, "sources": entries}), encoding="utf-8")


@pytest.mark.parametrize("example", sorted(EXAMPLES.rglob("*.json")), ids=lambda path: path.stem[:29])
def test_sources_matches_all_contract_examples(example, tmp_path):
    path = tmp_path / "sources.json"
    data = example.read_bytes()
    path.write_bytes(data)
    document = json.loads(data)
    schema = validator(CONTRACTS / "sources.schema.json")
    errors = list(schema.iter_errors(document))
    cross_rules = rules.violations("sources", document) if not errors else []
    is_valid = not errors and not cross_rules
    assert is_valid == example.name.startswith("valid-")
    non_policy_schema = deepcopy(schema.schema)
    del non_policy_schema["properties"]["sources"]["items"]["allOf"]
    policy_only = (
        bool(errors)
        and schema.evolve(schema=non_policy_schema).is_valid(document)
        and rules.violations("sources", document) == [rules.SOURCE_PATH_POLICY]
    )
    if is_valid or policy_only:
        result = read_sources(path)
        assert result.sources == tuple(document["sources"])
        assert bool(result.policy_refusals) is policy_only
        assert all(refusal.exit_code == 2 for refusal in result.policy_refusals.values())
    else:
        with pytest.raises(SourcesInvalid) as caught:
            read_sources(path)
        assert caught.value.exit_code == 1
    assert path.read_bytes() == data


def test_policy_refuses_only_its_source(tmp_path):
    path = tmp_path / "sources.json"
    write_sources(
        path,
        {**DECLARATION, "source_path": "vendor/hooks", "dotted_source_path": True},
        {**DECLARATION, "id": "second", "destination": "vendor/second"},
        {**DECLARATION, "id": "third", "destination": "vendor/third", "source_path": ".private"},
    )
    result = read_sources(path)
    assert [source["id"] for source in result.sources] == ["first", "second", "third"]
    assert list(result.policy_refusals) == ["first", "third"]
    assert result.policy_refusals["first"].source_id == "first"
    assert "never a source root" in result.policy_refusals["first"].reason
    assert "requires dotted_source_path" in result.policy_refusals["third"].reason
    schema_only = read_sources(path, check_policy=False)
    assert schema_only.sources == result.sources
    assert schema_only.policy_refusals == {}
    assert check_source_policies(iter(schema_only.sources)) == result.policy_refusals


@pytest.mark.parametrize(
    "changes",
    [
        {"ref": ""},
        {"id": "first"},
        {"destination": "vendor/first"},
        {"destination": "VENDOR/FIRST/deeper"},
        {"ref": "\ud800"},
        {"exclude": ["\udfff"]},
        {"source_path": ".."},
        {"dotted_source_path": "true"},
    ],
    ids=["schema", "dup-id", "equal-dest", "nested-folded", "ref-surrogate", "exclude-surrogate", "dotdot", "bool"],
)
def test_any_non_policy_error_wins_across_sources(tmp_path, changes):
    path = tmp_path / "sources.json"
    write_sources(
        path,
        {**DECLARATION, "source_path": "hooks"},
        {**DECLARATION, "id": "second", "destination": "vendor/second", **changes},
    )
    with pytest.raises(SourcesInvalid):
        read_sources(path)


def test_destinations_use_normalized_collision_keys(tmp_path):
    path = tmp_path / "sources.json"
    write_sources(
        path,
        {**DECLARATION, "destination": "Straße/café"},
        {**DECLARATION, "id": "second", "destination": "STRASSE/cafe\u0301/nested"},
    )
    with pytest.raises(SourcesInvalid, match="overlapping destination"):
        read_sources(path)


@pytest.mark.parametrize(
    "version,valid",
    [
        (b"1", True), (b"1e0", True), (b"1.000", True), (b"true", False), (b'"1"', False),
        (b"1.0000000000000000001", False), (b"0.9999999999999999999", False), (b"NaN", False),
        (b"1e99999999999999999999999999999", False),
    ],
    ids=["int", "exp", "fraction", "bool", "str", "above", "below", "nan", "huge-exp"],
)
def test_schema_version_is_exact(tmp_path, version, valid):
    path = tmp_path / "sources.json"
    write_sources(path, DECLARATION)
    path.write_bytes(path.read_bytes().replace(b'"schema_version": 1', b'"schema_version": ' + version, 1))
    if valid:
        assert read_sources(path).sources == (DECLARATION,)
    else:
        with pytest.raises(SourcesInvalid):
            read_sources(path)


@pytest.mark.parametrize(
    "data",
    [
        b"\xef\xbb\xbf{}",
        b'"\xff"',
        b'{"schema_version": 1, "schema_version": 1, "sources": []}',
        b'{"schema_version": 1, "sources": [{"id": "first", "id": "first", '
        b'"url": "https://example.test/repo", "destination": "vendor/first", "source_path": "hooks"}]}',
    ],
    ids=["bom", "utf8", "dup-top", "dup-source"],
)
def test_malformed_json_is_an_input_wide_failure(tmp_path, data):
    path = tmp_path / "sources.json"
    path.write_bytes(data)
    with pytest.raises(SourcesInvalid):
        read_sources(path)


def test_size_limit_in_bytes_includes_the_boundary(tmp_path):
    path = tmp_path / "sources.json"
    data = json.dumps({"schema_version": 1, "sources": [{**DECLARATION, "ref": "é"}]}, ensure_ascii=False).encode()
    path.write_bytes(data.ljust(MAX_SOURCES_BYTES))
    assert read_sources(path).sources[0]["ref"] == "é"
    with path.open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(SourcesInvalid, match="size limit"):
        read_sources(path)


def test_missing_and_nonregular_sources_are_invalid(tmp_path):
    path = tmp_path / "sources.json"
    with pytest.raises(SourcesInvalid, match="missing"):
        read_sources(path)
    path.mkdir()
    with pytest.raises(SourcesInvalid, match="regular file"):
        read_sources(path)
    if hasattr(os, "mkfifo"):
        path.rmdir()
        os.mkfifo(path)
        with pytest.raises(SourcesInvalid, match="regular file"):
            read_sources(path)
