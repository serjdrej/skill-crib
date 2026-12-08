"""Runtime query-file validation and search quality metrics."""

import json
import os
import subprocess
import sys
from fractions import Fraction

import pytest
from library_builder import write_skill
from test_contracts import CONTRACTS, validator

from skill_crib import eval as evaluation, index, lexicon, rules
from skill_crib.eval import EvalCase, EvalQueriesInvalid, EvalReport, evaluate_library, read_queries
from skill_crib.state import LibraryState

EXAMPLES = CONTRACTS / "examples" / "eval-queries"
VALID_QUERY = b'{"schema_version":1,"queries":[{"query":"","expected_skill_ids":[]}]}'


@pytest.mark.parametrize("example", sorted(EXAMPLES.rglob("*.json")), ids=lambda path: path.stem[:28])
def test_reader_agrees_with_schema_and_rules_on_every_example(example):
    document = json.loads(example.read_bytes())
    valid = validator(CONTRACTS / "eval-queries.schema.json").is_valid(document) and not rules.violations(
        "eval-queries", document,
    )
    assert valid == example.name.startswith("valid-")
    if valid:
        assert read_queries(example) == tuple(
            EvalCase(case["query"], frozenset(case["expected_skill_ids"])) for case in document["queries"]
        )
    else:
        with pytest.raises(EvalQueriesInvalid):
            read_queries(example)


@pytest.mark.parametrize(("version", "valid"), [
    pytest.param(b"1", True, id="int"),
    pytest.param(b"1.0", True, id="fraction"),
    pytest.param(b"1e0", True, id="exponent"),
    pytest.param(b"10e-1", True, id="scaled"),
    pytest.param(b"1.0000000000000001", False, id="rounds-to-one"),
    pytest.param(b"1e1000000000000000000", False, id="huge-exp"),
    pytest.param(b"true", False, id="bool"),
    pytest.param(b'"1"', False, id="string"),
    pytest.param(b"NaN", False, id="nan"),
    pytest.param(b"Infinity", False, id="infinity"),
])
def test_schema_version_is_exact_json_number_one(tmp_path, version, valid):
    path = tmp_path / "queries.json"
    path.write_bytes(VALID_QUERY.replace(b"1", version, 1))
    if valid:
        assert read_queries(path) == (EvalCase("", frozenset()),)
    else:
        with pytest.raises(EvalQueriesInvalid):
            read_queries(path)


@pytest.mark.parametrize("data", [
    pytest.param(b"\xef\xbb\xbf" + VALID_QUERY, id="bom"),
    pytest.param(VALID_QUERY.replace(b'"query":""', b'"query":"\xff"'), id="utf8"),
    pytest.param(b"{", id="json"),
    pytest.param(b"[]", id="object"),
    pytest.param(b"[" * 12_000 + b"]" * 12_000, id="nesting"),
    pytest.param(b'{"schema_version":1,"queries":[]}', id="empty-cases"),
    pytest.param(b'{"schema_version":1,"queries":[null]}', id="case-type"),
    pytest.param(VALID_QUERY.replace(b'"query":""', b'"query":1'), id="query-type"),
    pytest.param(VALID_QUERY.replace(b"[]", b"{}"), id="ids-type"),
    pytest.param(VALID_QUERY.replace(b"[]", b"[1]"), id="id-type"),
    pytest.param(VALID_QUERY.replace(b"[]", b'["."]'), id="root-id"),
    pytest.param(VALID_QUERY.replace(b"[]", b'["skills/../other"]'), id="parent-id"),
    pytest.param(VALID_QUERY.replace(b"[]", b'["/skill"]'), id="absolute-id"),
    pytest.param(VALID_QUERY.replace(b"[]", b'["skill\\udfff"]'), id="surrogate-id"),
    pytest.param(VALID_QUERY.replace(b'"query":""', b'"query":"\\udfff"'), id="surrogate-query"),
    pytest.param(VALID_QUERY.replace(b'"query":""', b'"query":"","extra":0'), id="extra-case-key"),
    pytest.param(VALID_QUERY.replace(b"{", b'{"extra":0,', 1), id="extra-root-key"),
])
def test_other_invalid_query_files_have_one_fixed_error(tmp_path, data):
    path = tmp_path / "queries.json"
    path.write_bytes(data)
    with pytest.raises(EvalQueriesInvalid) as caught:
        read_queries(path)
    assert str(caught.value) == "the --queries file cannot be read or is invalid"


def test_query_text_accepts_non_nfc_and_surrogate_pairs(tmp_path):
    path = tmp_path / "queries.json"
    path.write_bytes(VALID_QUERY.replace(b'"query":""', b'"query":"e\\u0301\\ud83d\\ude00"'))
    assert read_queries(path) == (EvalCase("e\u0301😀", frozenset()),)


def test_query_file_size_limit_is_inclusive(tmp_path):
    path = tmp_path / "queries.json"
    maximum = VALID_QUERY.ljust(1_048_576, b" ")
    path.write_bytes(maximum)
    assert read_queries(path) == (EvalCase("", frozenset()),)
    path.write_bytes(maximum + b" ")
    with pytest.raises(EvalQueriesInvalid):
        read_queries(path)


def test_query_path_must_exist_and_be_regular(tmp_path):
    for path in (tmp_path, tmp_path / "missing.json"):
        with pytest.raises(EvalQueriesInvalid):
            read_queries(path)


def test_query_read_error_drops_path_and_os_detail(tmp_path, monkeypatch):
    path = tmp_path / "queries.json"
    path.write_bytes(VALID_QUERY)

    def deny(*args, **kwargs):
        raise PermissionError(13, "private OS detail", str(path))

    monkeypatch.setattr(evaluation, "open", deny, raising=False)
    with pytest.raises(EvalQueriesInvalid) as caught:
        read_queries(path)
    assert str(caught.value) == "the --queries file cannot be read or is invalid"


@pytest.mark.skipif(os.name == "nt", reason="requires a POSIX device file")
def test_query_device_is_rejected():
    with pytest.raises(EvalQueriesInvalid):
        read_queries(os.devnull)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires FIFO support")
def test_query_fifo_is_rejected_without_a_writer(tmp_path):
    path = tmp_path / "queries.json"
    os.mkfifo(path)
    done = subprocess.run(
        [sys.executable, "-m", "skill_crib", "eval", "--library", str(tmp_path), "--queries", str(path)],
        cwd=tmp_path, capture_output=True, timeout=15,
    )
    assert done.returncode == 1 and done.stdout == b""
    assert done.stderr.splitlines() == [b"skill-crib: eval-queries-invalid: the --queries file cannot be read or is invalid"]


@pytest.fixture
def coffee_library(tmp_path):
    library = tmp_path / "library"
    for skill_id in ("alpha", "bravo", "charlie"):
        write_skill(library, skill_id, name="Coffee", description="Brewing guide")
    index.build_index(library)
    return library


@pytest.mark.parametrize(("expected_ids", "recall", "mean_rank"), [
    pytest.param({"alpha"}, Fraction(1), 1, id="first"),
    pytest.param({"charlie", "missing"}, Fraction(1, 2), 3, id="partial"),
    pytest.param({"missing"}, Fraction(0), 11, id="miss"),
])
def test_positive_query_metrics(coffee_library, expected_ids, recall, mean_rank):
    case = EvalCase("coffee", frozenset(expected_ids))
    assert evaluate_library(coffee_library, (case,)) == EvalReport(recall, 0, Fraction(mean_rank))


def test_positive_metrics_average_per_case_and_negative_cases_count_individually(coffee_library):
    cases = (
        EvalCase("coffee", frozenset({"alpha"})),
        EvalCase("coffee", frozenset({"charlie", "missing"})),
        EvalCase("zzzxylophone", frozenset({"bravo"})),
        EvalCase("coffee", frozenset()),
        EvalCase("coffee", frozenset()),
        EvalCase("", frozenset()),
    )
    assert evaluate_library(coffee_library, cases) == EvalReport(Fraction(1, 2), 2, Fraction(5))


def test_negative_only_report_has_undefined_recall_and_rank(coffee_library):
    cases = (EvalCase("coffee", frozenset()), EvalCase("zzzxylophone", frozenset()))
    assert evaluate_library(coffee_library, cases) == EvalReport(None, 1, None)


def test_fallback_stops_at_the_contract_limit(tmp_path):
    library = tmp_path / "library"
    for number in range(11):
        write_skill(library, f"skill-{number:02}", name="Coffee", description="Brewing guide")
    case = EvalCase("coffee", frozenset({"skill-09", "skill-10"}))
    assert evaluate_library(library, (case,), no_index=True) == EvalReport(Fraction(1, 2), 0, Fraction(10))


def test_indexed_fields_are_searchable_only_with_the_index(tmp_path):
    library = tmp_path / "library"
    write_skill(library, "alpha", name="Coffee", description="Brewing guide", body="# Temperature\n")
    paths = LibraryState(library)
    paths.library_dir.mkdir(parents=True)
    paths.aliases_path.write_bytes(b'{"schema_version":1,"aliases":{"alpha":["grind"]}}')
    index.build_index(library)
    cases = tuple(EvalCase(query, frozenset({"alpha"})) for query in ("temperature", "grind", "coffee"))
    assert evaluate_library(library, cases) == EvalReport(Fraction(1), 0, Fraction(1))
    assert evaluate_library(library, cases, no_index=True) == EvalReport(Fraction(1, 3), 0, Fraction(23, 3))


def test_indexed_search_translates_russian_and_rejects_unanswerable_queries(tmp_path):
    library = tmp_path / "library"
    for number in range(6):
        write_skill(library, f"backup-{number}", name="Backup", description="Save a snapshot", body="# Examples\n")
    index.build_index(library, lexicon_selections=("ru",))
    cases = (
        EvalCase("как резервное копирование", frozenset({"backup-0"})),
        EvalCase("sourdough резервное копирование", frozenset()),
        EvalCase("sourdough bread examples", frozenset()),
    )
    assert evaluate_library(library, cases, lexicon_selections=("ru",)) == EvalReport(Fraction(1), 0, Fraction(1))
    assert evaluate_library(library, (cases[0],), no_index=True, lexicon_selections=("en",)) == EvalReport(
        Fraction(0), 0, Fraction(11),
    )


def test_evaluate_library_validates_scopes_before_the_library(tmp_path):
    with pytest.raises(ValueError, match="invalid scope"):
        evaluate_library(tmp_path / "missing", (), scopes=["bad/"])


def test_builtin_lexicon_error_precedes_invalid_aliases(tmp_path, monkeypatch):
    library = tmp_path / "library"
    write_skill(library, "alpha")

    def broken_lexicons(*args, **kwargs):
        raise lexicon.BuiltinLexiconError(["shipped pack is invalid"])

    monkeypatch.setattr(lexicon, "load_lexicons", broken_lexicons)
    with pytest.raises(lexicon.BuiltinLexiconError):
        evaluate_library(library, [], no_index=True, aliases_path=tmp_path / "missing.json")
