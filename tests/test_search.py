"""Ranking and freshness under the Stage 1 and Stage 2 search contracts."""

import inspect
import json
import os
import re
import unicodedata
from hashlib import sha256
from pathlib import Path

import pytest
from library_builder import write_skill

from skill_crib import catalog, doctor, index, lexicon
import skill_crib.search as search_module
from skill_crib.catalog import Skill, Snapshot
from skill_crib.front_matter import SkillText
from skill_crib.search import SearchSession, search, terms
from skill_crib.state import LibraryState


def skill(identifier: str, name: str, description: str) -> Skill:
    text = SkillText(name=name, description=description, body="", skill_bytes=0)
    return Skill(id=identifier, directory=Path(identifier), text=text)


def snapshot(*skills: Skill) -> Snapshot:
    return Snapshot(skills={s.id: s for s in skills}, unavailable={}, diagnostics=())


def ids(found: list[Skill]) -> list[str]:
    return [s.id for s in found]


def test_name_outweighs_description() -> None:
    library = snapshot(
        skill("a-described", "other", "about parsing"),
        skill("b-named", "parsing", "other"),
        skill("c-both", "parsing", "parsing again"),
    )
    # name hit scores 2 and a description-only hit 1; a term in both counts as a name hit (2)
    assert ids(search(library, "parsing", 10)) == ["b-named", "c-both", "a-described"]


def test_description_only_terms_add_one_each() -> None:
    library = snapshot(
        skill("one", "alpha", "beta"),
        skill("two", "other", "alpha beta"),
    )
    # one: alpha in name (2) + beta only in description (1) = 3; two: 1 + 1 = 2
    assert ids(search(library, "alpha beta", 10)) == ["one", "two"]


def test_ties_break_by_id_code_point() -> None:
    library = snapshot(
        skill("b", "same", ""),
        skill("B", "same", ""),
        skill("a", "same", ""),
        skill("é", "same", ""),
    )
    assert ids(search(library, "same", 10)) == ["B", "a", "b", "é"]


def test_a_query_without_terms_returns_nothing() -> None:
    library = snapshot(skill("a", "alpha", "beta"))
    assert search(library, "", 10) == []
    assert search(library, "  _ -- !! ", 10) == []


def test_a_query_matching_nothing_returns_nothing() -> None:
    library = snapshot(skill("a", "alpha", "beta"))
    assert search(library, "gamma", 10) == []


def test_unicode_terms_match_case_insensitively() -> None:
    library = snapshot(skill("a", "Совет", "Straße"))
    assert ids(search(library, "совет", 10)) == ["a"]
    assert ids(search(library, "STRASSE", 10)) == ["a"]
    assert terms("Straße") == frozenset({"strasse"})


def test_underscore_separates_terms() -> None:
    assert terms("read_skill") == frozenset({"read", "skill"})
    library = snapshot(skill("a", "read_skill", ""))
    assert ids(search(library, "skill", 10)) == ["a"]
    assert search(library, "read_skill_x", 10) == [library.skills["a"]]


def test_nfd_query_matches_nfc_name() -> None:
    nfc = "café"
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfd != nfc
    library = snapshot(skill("a", nfc, ""))
    assert ids(search(library, nfd, 10)) == ["a"]
    assert terms(nfd) == terms(nfc)


def test_case_folding_does_not_split_a_term() -> None:
    assert len(terms("İstanbul")) == 1
    library = snapshot(
        skill("a-city", "other", "İstanbul"),
        skill("b-tours", "İstanbul", "other"),
    )
    assert ids(search(library, "İstanbul", 10)) == ["b-tours", "a-city"]
    assert search(library, "i", 10) == []


def test_a_word_with_combining_marks_is_one_term() -> None:
    assert len(terms("हिन्दी")) == 1


def test_a_letter_with_a_mark_and_no_precomposed_form_is_one_term() -> None:
    nfd = "q́"
    assert unicodedata.normalize("NFC", nfd) == nfd
    assert len(terms(nfd)) == 1
    library = snapshot(skill("a", nfd, ""))
    assert ids(search(library, nfd, 10)) == ["a"]


def test_underscore_still_separates_beside_marks() -> None:
    assert terms("q́_x") == terms("q́") | {"x"}


def test_no_single_code_point_yields_more_than_one_term() -> None:
    import sys

    for number in range(sys.maxunicode + 1):
        if 0xD800 <= number <= 0xDFFF:
            continue
        character = chr(number)
        if character == "_":
            continue
        if re.match(r"\w", character) or unicodedata.category(character).startswith("M"):
            assert len(terms(character)) <= 1, hex(number)


def test_never_more_than_the_limit() -> None:
    library = snapshot(*(skill(f"s{n}", "same", "") for n in range(5)))
    assert ids(search(library, "same", 3)) == ["s0", "s1", "s2"]
    assert search(library, "same", 0) == []


@pytest.fixture
def indexed_library(tmp_path):
    library = tmp_path / "library"
    write_skill(library, "a-body", name="Reference", description="Usage", body="cache cache cache\n")
    write_skill(library, "b-heading", name="Guide", description="Usage", body="# Cache\n")
    write_skill(library, "c-description", name="Walkthrough", description="Manage cache")
    write_skill(library, "y-name", name="Cache", description="Tutorial")
    write_skill(library, "z-name", name="Cache management", description="Tutorial")
    write_skill(library, "z-alias", name="Storage", description="Management")
    paths = LibraryState(library)
    paths.library_dir.mkdir(parents=True)
    paths.aliases_path.write_text('{"schema_version": 1, "aliases": {"z-alias": ["cache"]}}', encoding="utf-8")
    index.build_index(library)
    return library, paths


def find(library, query, *, selections=()):
    diagnostics = []
    snapshot = catalog.scan(library, include_digests=True)
    found = SearchSession(selections).find(library, snapshot, query, 10, diagnostics.append)
    return ids(found), diagnostics


@pytest.mark.parametrize("query", [
    pytest.param("cache", id="english"),
    pytest.param("кэш", id="russian"),
])
def test_rank_indexed_fields_with_code_point_ties(indexed_library, query):
    library, _ = indexed_library
    assert find(library, query) == (
        ["z-alias", "y-name", "z-name", "c-description", "b-heading", "a-body"],
        [],
    )


@pytest.mark.parametrize("query", [
    pytest.param("?! _", id="punctuation"),
    pytest.param("the and как", id="stopwords"),
    pytest.param("quasars", id="unmatched"),
])
def test_indexed_search_requires_a_matching_analyzed_term(indexed_library, query):
    library, _ = indexed_library
    assert find(library, query) == ([], [])


def test_missing_index_uses_the_active_lexicon_on_live_names_and_descriptions(indexed_library):
    library, paths = indexed_library
    paths.index_path.unlink()
    assert find(library, "кэш") == (["y-name", "z-name", "c-description"], [])


def test_changed_lexicon_selection_makes_every_record_stale(indexed_library):
    library, _ = indexed_library
    assert find(library, "кэш", selections=["en"]) == (
        [],
        ["skill-crib: index-stale: 6 skill(s) differ from the index; rebuild with skill-crib index"],
    )
    assert find(library, "cache", selections=["en"])[0] == ["y-name", "z-name", "c-description"]


def test_edited_lexicon_bytes_make_every_record_stale(indexed_library):
    library, paths = indexed_library
    paths.lexicons_dir.mkdir()
    pack = paths.lexicons_dir / "ru.json"
    source = lexicon.resources.files("skill_crib").joinpath("lexicons", "ru.json").read_bytes()
    pack.write_bytes(source + b"\n")
    assert find(library, "кэш") == (
        ["y-name", "z-name", "c-description"],
        ["skill-crib: index-stale: 6 skill(s) differ from the index; rebuild with skill-crib index"],
    )


def test_lexicon_order_tag_case_and_producer_version_do_not_age_the_index(indexed_library):
    library, paths = indexed_library
    paths.lexicons_dir.mkdir()
    pack = paths.lexicons_dir / "fr.json"
    pack.write_text(json.dumps({
        "schema_version": 1, "language": "fr", "script": "Latn", "min_stem_length": 3,
        "stopwords": [], "stems": {}, "synonyms": {},
    }), encoding="utf-8")
    index.build_index(library)
    document = json.loads(paths.index_path.read_bytes())
    document["lexicons"].reverse()
    for record in document["lexicons"]:
        record["language"] = record["language"].upper()
    document["tool_version"] = "0.0.1"
    paths.index_path.write_text(json.dumps(document), encoding="utf-8")
    found, diagnostics = find(library, "кэш")
    assert found[0] == "z-alias"
    assert diagnostics == []


@pytest.mark.parametrize("change", [
    pytest.param("edit", id="bytes"),
    pytest.param("remove", id="removed"),
    pytest.param("replace", id="nonregular"),
    pytest.param("create", id="created"),
])
def test_aliases_changes_make_every_record_stale(indexed_library, change):
    library, paths = indexed_library
    aliases = paths.aliases_path
    if change == "edit":
        aliases.write_bytes(aliases.read_bytes() + b"\n")
    elif change == "remove":
        aliases.unlink()
    elif change == "replace":
        aliases.unlink()
        aliases.mkdir()
    else:
        data = aliases.read_bytes()
        aliases.unlink()
        index.build_index(library)
        aliases.write_bytes(data)
    assert find(library, "cache") == (
        ["y-name", "z-name", "c-description"],
        ["skill-crib: index-stale: 6 skill(s) differ from the index; rebuild with skill-crib index"],
    )


def test_absent_alias_digest_leaves_alias_freshness_untracked(indexed_library):
    library, paths = indexed_library
    document = json.loads(paths.index_path.read_bytes())
    del document["aliases_sha256"]
    paths.index_path.write_text(json.dumps(document), encoding="utf-8")
    paths.aliases_path.unlink()
    assert find(library, "cache") == (
        ["z-alias", "y-name", "z-name", "c-description", "b-heading", "a-body"],
        [],
    )


def test_alias_freshness_reads_bytes_without_validating_alias_documents(indexed_library):
    library, paths = indexed_library
    aliases = b"{"
    paths.aliases_path.write_bytes(aliases)
    document = json.loads(paths.index_path.read_bytes())
    document["aliases_sha256"] = sha256(aliases).hexdigest()
    paths.index_path.write_text(json.dumps(document), encoding="utf-8")
    found, diagnostics = find(library, "cache")
    assert found[0] == "z-alias"
    assert diagnostics == []


def test_entirely_stale_empty_index_reports_zero_skills(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    index.build_index(library)
    assert find(library, "cache", selections=["en"]) == (
        [],
        ["skill-crib: index-stale: 0 skill(s) differ from the index; rebuild with skill-crib index"],
    )


def python_library(root, size):
    for number in range(size):
        write_skill(
            root, f"py-{number:02}", name="Python", description="Language guide",
            body="# Examples\n\nUse a Python function.\n",
        )
    return root


@pytest.mark.parametrize("common_count", [
    pytest.param(70, id="universal"),
    pytest.param(69, id="near-universal"),
])
def test_common_index_term_cannot_answer_an_unrelated_query(tmp_path, common_count):
    library = python_library(tmp_path / "library", 70)
    if common_count == 69:
        without_examples = library / "py-69" / "SKILL.md"
        without_examples.write_bytes(without_examples.read_bytes().replace(b"# Examples", b"# Setup"))
    index.build_index(library)
    assert find(library, "sourdough bread examples") == ([], [])


@pytest.mark.parametrize("size", [
    pytest.param(1, id="one"),
    pytest.param(5, id="five"),
    pytest.param(70, id="seventy"),
])
def test_index_answers_relevant_queries_across_library_sizes(tmp_path, size):
    library = python_library(tmp_path / "library", size)
    special = library / "py-00" / "SKILL.md"
    special.write_bytes(special.read_bytes() + b"\nA decorator can wrap a function.\n")
    index.build_index(library)
    expected = [f"py-{number:02}" for number in range(min(size, 10))]
    assert find(library, "examples") == (expected, [])
    assert find(library, "python examples") == (expected, [])
    assert find(library, "decorator sourdough") == (["py-00"], [])
    if size <= 5:
        assert find(library, "python sourdough") == (expected, [])


def test_document_frequency_promotes_the_rarer_term_at_equal_field_weight(tmp_path):
    library = python_library(tmp_path / "library", 70)
    for number in range(60, 69):
        other = library / f"py-{number:02}" / "SKILL.md"
        other.write_bytes(other.read_bytes().replace(b"# Examples", b"# Setup"))
    rare = library / "py-69" / "SKILL.md"
    rare.write_bytes(rare.read_bytes().replace(b"# Examples", b"# Decorators"))
    index.build_index(library)
    assert find(library, "examples decorators") == (["py-69", *(f"py-{number:02}" for number in range(9))], [])


def test_large_library_without_index_keeps_the_live_matching_rule(tmp_path):
    library = python_library(tmp_path / "library", 70)
    expected = [f"py-{number:02}" for number in range(10)]
    assert find(library, "python sourdough") == (expected, [])


def test_exact_phrase_translation_survives_the_answerability_floor(tmp_path):
    library = tmp_path / "library"
    expected = [f"backup-{number}" for number in range(6)]
    for skill_id in expected:
        write_skill(library, skill_id, name="Backup", description="Save a snapshot")
    index.build_index(library)
    assert find(library, "как резервное копирование") == (expected, [])
    assert find(library, "sourdough резервное копирование") == ([], [])


@pytest.mark.parametrize(("name", "query", "covered"), [
    pytest.param("Search and lookup tools", "поиск закваски", False, id="one-to-many"),
    pytest.param("Python Backup", "python резервное копирование", True, id="phrase-and-word"),
])
def test_answerability_checks_coverage_of_original_query_tokens(tmp_path, name, query, covered):
    library = tmp_path / "library"
    skill_ids = [f"skill-{number}" for number in range(6)]
    for skill_id in skill_ids:
        write_skill(library, skill_id, name=name, description="Reference")
    index.build_index(library)
    assert find(library, query) == (skill_ids if covered else [], [])


def test_scoped_search_uses_one_whole_library_index_without_false_staleness(indexed_library):
    library, _ = indexed_library
    snapshot = catalog.scan(library, include_digests=True)
    diagnostics = []
    found = SearchSession(scopes=["z-alias"]).find(library, snapshot, "cache", 10, diagnostics.append)
    assert ids(found) == ["z-alias"]
    assert diagnostics == []
    diagnostics = []
    found = SearchSession().find(library, snapshot, "cache", 10, diagnostics.append, scopes=("z-alias",))
    assert ids(found) == ["z-alias"]
    assert diagnostics == []


def test_scoped_search_computes_ranking_only_inside_the_scope(indexed_library):
    library, _ = indexed_library
    snapshot = catalog.scan(library, include_digests=True)
    diagnostics = []
    found = SearchSession(scopes=["a-body"]).find(library, snapshot, "cache", 10, diagnostics.append)
    assert ids(found) == ["a-body"]
    assert diagnostics == []


def test_scoped_idf_isolated_from_out_of_scope_candidates(tmp_path):
    library = tmp_path / "library"
    write_skill(library, "in/z-rare", name="rarealpha", description="other")
    write_skill(library, "in/a-common", name="commonterm", description="other")
    for number in range(6):
        write_skill(library, f"out/n{number}", name="commonterm", description="other")
    state_root = tmp_path / "state"
    index.build_index(library, state_root=state_root)
    scanned = catalog.scan(library, include_digests=True)

    full = SearchSession(state_root=state_root).find(library, scanned, "rarealpha commonterm", 10, lambda _line: None)
    assert ids(full)[:2] == ["in/z-rare", "in/a-common"]

    scoped = SearchSession(state_root=state_root, scopes=["in"]).find(
        library, scanned, "rarealpha commonterm", 10, lambda _line: None
    )
    assert ids(scoped) == ["in/a-common", "in/z-rare"]


def test_aliases_path_runtime_annotations_accept_str_pathlike_or_none():
    expected = str | os.PathLike[str] | None
    assert inspect.signature(search_module.index_inputs_match).parameters["aliases_path"].annotation == expected
    assert inspect.signature(SearchSession).parameters["aliases_path"].annotation == expected
    assert inspect.signature(doctor._inspect_index).parameters["aliases_path"].annotation == expected
    assert inspect.signature(doctor._inspect_library).parameters["aliases_path"].annotation == expected
    assert inspect.signature(doctor.inspect).parameters["aliases_path"].annotation == expected
