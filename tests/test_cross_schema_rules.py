"""The rules in src/skill_crib/rules.py: what no schema can carry, in code.

rules.py is loaded by file path and is standard library only; these tests may
use jsonschema.
"""

import ast
import copy
import importlib.util
import itertools
import json
import re
import sys
import unicodedata
from hashlib import sha256
from pathlib import Path

import jsonschema
import pytest
from test_contracts import CONTRACTS, STAGE_3_KINDS, schema_registry, validator

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "skill_crib"
RULES_PATH = PACKAGE / "rules.py"
EXAMPLES = CONTRACTS / "examples"

_spec = importlib.util.spec_from_file_location("skill_crib_contract_rules", RULES_PATH)
rules = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rules)  # type: ignore[union-attr]


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def kinds() -> list[str]:
    return sorted(p.name.removesuffix(".schema.json") for p in CONTRACTS.glob("*.schema.json"))


def cross_checked() -> list[Path]:
    return sorted(EXAMPLES.glob("*/cross-checked/*.json"))


def valid_examples() -> list[Path]:
    return sorted(EXAMPLES.glob("*/valid-*.json"))


def kind_of(example: Path) -> str:
    return example.relative_to(EXAMPLES).parts[0]


def schema_for(kind: str) -> Path:
    return CONTRACTS / f"{kind}.schema.json"


def ident(path: Path) -> str:
    return "/".join(path.relative_to(EXAMPLES).parts)


def example_id(path: Path) -> str:
    kind = kind_of(path)
    if kind == "lock" and path.parent.name == "cross-checked":
        return f"lock/{path.stem.removeprefix('invalid-')}"
    if kind in STAGE_3_KINDS or kind == "sources" and path.parent.name == "cross-checked":
        return f"{kind}/{path.stem}"
    return ident(path)


# --------------------------------------------------------------------------
# 1-3: the examples
# --------------------------------------------------------------------------

# Written out, not derived from the file name.
CROSS_CHECKED_RULE = {
    "intent-journal/cross-checked/invalid-duplicate-path.json": "intent-journal.planned-path-duplicate",
    "intent-journal/cross-checked/invalid-colliding-path.json": "intent-journal.planned-path-duplicate",
    "intent-journal/cross-checked/invalid-missing-image.json": "intent-journal.before-images",
    "intent-journal/cross-checked/invalid-deleted-image.json": "intent-journal.before-images",
    "intent-journal/cross-checked/invalid-image-mode.json": "intent-journal.before-images",
    "intent-journal/cross-checked/invalid-image-hash.json": "intent-journal.before-images",
    "intent-journal/cross-checked/invalid-image-repeat.json": "intent-journal.before-images",
    "intent-journal/cross-checked/invalid-nested-destination.json": "intent-journal.destinations-overlap",
    "intent-journal/cross-checked/invalid-equal-destination.json": "intent-journal.destinations-overlap",
    "intent-journal/cross-checked/invalid-path-surrogate.json": "intent-journal.path-not-text",
    "intent-journal/cross-checked/invalid-recovery-surrogate.json": "intent-journal.path-not-text",
    "intent-journal/cross-checked/invalid-manifest.json": "intent-journal.operation-fields",
    "intent-journal/cross-checked/invalid-remove-manifest.json": "intent-journal.operation-fields",
    "intent-journal/cross-checked/invalid-source-destination.json": "intent-journal.operation-fields",
    "intent-journal/cross-checked/invalid-missing-source-destination.json": "intent-journal.operation-fields",
    "intent-journal/cross-checked/invalid-relocate-discard.json": "intent-journal.operation-fields",
    "intent-journal/cross-checked/invalid-missing-discard.json": "intent-journal.operation-fields",
    "intent-journal/cross-checked/invalid-remove-create.json": "intent-journal.operation-fields",
    "intent-journal/cross-checked/invalid-move-content.json": "intent-journal.operation-fields",
    "intent-journal/cross-checked/invalid-recovery-phase.json": "intent-journal.recovery-phase",
    "intent-journal/cross-checked/invalid-lock-digests.json": "intent-journal.lock-digests",
    "intent-journal/cross-checked/invalid-directory-collision.json": "intent-journal.created-directories",
    "intent-journal/cross-checked/invalid-directory-case.json": "intent-journal.created-directories",
    "intent-journal/cross-checked/invalid-directory-order.json": "intent-journal.created-directories",
    "intent-journal/cross-checked/invalid-directory-surrogate.json": "intent-journal.path-not-text",
    "intent-journal/cross-checked/invalid-missing-converted-directory.json": "intent-journal.created-directories",
    "intent-journal/cross-checked/invalid-unplanned-directory.json": "intent-journal.created-directories",
    "intent-journal/cross-checked/invalid-remove-directory.json": "intent-journal.created-directories",
    "intent-journal/cross-checked/invalid-remove-no-previous-entry.json": "intent-journal.lock-digests",
    "intent-journal/cross-checked/invalid-relocate-no-previous-entry.json": "intent-journal.lock-digests",
    "intent-journal/cross-checked/invalid-file-dir-before.json": "intent-journal.file-directory-conflict",
    "intent-journal/cross-checked/invalid-file-dir-after.json": "intent-journal.file-directory-conflict",
    "intent-journal/cross-checked/invalid-recovery-collision.json": "intent-journal.recovery-paths",
    "intent-journal/cross-checked/invalid-recovery-unplanned.json": "intent-journal.recovery-paths",
    "intent-journal/cross-checked/invalid-recovery-remove-replace.json": "intent-journal.recovery-paths",
    "intent-journal/cross-checked/invalid-recovery-restore-create.json": "intent-journal.recovery-paths",
    "aliases/cross-checked/invalid-phrase-surrogate.json": "aliases.phrase-not-text",
    "aliases/cross-checked/invalid-skill-id-surrogate.json": "library.skill-id-not-canonical",
    "config/cross-checked/invalid-identity-not-nfc.json": "config.canonical-identity",
    "config/cross-checked/invalid-identity-surrogate.json": "config.canonical-identity",
    "config/cross-checked/invalid-identity-windows-backslash.json": "config.canonical-identity",
    "config/cross-checked/invalid-identity-windows-case.json": "config.canonical-identity",
    "config/cross-checked/invalid-key-mismatch.json": "config.library-key-mismatch",
    "eval-queries/cross-checked/invalid-query-surrogate.json": "eval-queries.query-not-text",
    "eval-queries/cross-checked/invalid-skill-id-not-nfc.json": "library.skill-id-not-canonical",
    "export/cross-checked/invalid-lexicon-language-duplicate-case-insensitive.json": "export.lexicon-language-duplicate",
    "export/cross-checked/invalid-library-key-duplicate.json": "export.library-key-duplicate",
    "front-matter/cross-checked/invalid-name-only-astral-format-character.json": "front-matter.name-blank",
    "index/cross-checked/invalid-lexicon-language-duplicate-case-insensitive.json": "index.lexicon-language-duplicate",
    "index/cross-checked/invalid-skill-id-not-nfc.json": "library.skill-id-not-canonical",
    "front-matter/cross-checked/invalid-description-only-astral-format-character.json": "front-matter.description-blank",
    "language-pack/cross-checked/invalid-synonyms-key-missing-script-char.json": "language-pack.synonyms-key-script",
    "language-pack/cross-checked/invalid-script-unknown.json": "language-pack.script-unknown",
    "lock/cross-checked/invalid-overlapping-destinations.json": "lock.destinations-overlap",
    "lock/cross-checked/invalid-duplicate-owned-path.json": "lock.owned-path-duplicate",
    "lock/cross-checked/invalid-duplicate-id.json": "lock.source-id-duplicate",
    "lock/cross-checked/invalid-tool-version-surrogate.json": "lock.not-text",
    "mcp-tools/cross-checked/invalid-read-skill-result-id-differs-from-request.json": "mcp-tools.result-id-differs-from-request",
    "mcp-tools/cross-checked/invalid-search-result-more-skills-than-limit.json": "mcp-tools.search-result-over-limit",
    "mcp-tools/cross-checked/invalid-skill-id-not-nfc.json": "library.skill-id-not-nfc",
    "review-manifest/cross-checked/invalid-declaration-exclude-not-sorted.json": "review-manifest.exclude-order",
    "review-manifest/cross-checked/invalid-entries-not-strictly-increasing.json": "review-manifest.entries-order",
    "review-manifest/cross-checked/invalid-manifest-id-not-hash-of-scope.json": "review-manifest.manifest-id",
    "review-manifest/cross-checked/invalid-selection-entries-partition-mismatch.json": "review-manifest.selection-partition",
    "review-manifest/cross-checked/invalid-selection-imported-not-regular.json": "review-manifest.imported-not-regular",
    "review-manifest/cross-checked/invalid-selection-not-strictly-increasing.json": "review-manifest.selection-order",
    "sources/cross-checked/invalid-destination-surrogate.json": "sources.declaration-not-text",
}

def test_the_table_names_every_cross_checked_example() -> None:
    assert sorted(CROSS_CHECKED_RULE) == sorted(ident(p) for p in cross_checked() if p.name.startswith("invalid-"))


@pytest.mark.parametrize("example", cross_checked(), ids=example_id)
def test_cross_checked_example_is_valid_against_its_schema(example: Path) -> None:
    validator(schema_for(kind_of(example))).validate(load(example))


@pytest.mark.parametrize("example", cross_checked(), ids=example_id)
def test_cross_checked_example_has_expected_rules(example: Path) -> None:
    if example.name.startswith("valid-"):
        expected = []
    else:
        expected = [CROSS_CHECKED_RULE[ident(example)]]
    assert rules.violations(kind_of(example), load(example)) == expected


@pytest.mark.parametrize("example", valid_examples(), ids=example_id)
def test_valid_example_breaks_no_rule(example: Path) -> None:
    assert rules.violations(kind_of(example), load(example)) == []


@pytest.mark.parametrize(
    "field,value",
    [
        pytest.param("id", "example-\udfff", id="id"),
        pytest.param("url", "https://example.org/\udfff.git", id="url"),
        pytest.param("ref", "refs/heads/\udfff", id="ref"),
        pytest.param("source_path", "skills/\udfff", id="source-path"),
        pytest.param("destination", "vendor/\udfff", id="destination"),
        pytest.param("exclude", ["good", "skills/\udfff"], id="exclude-item"),
    ],
)
def test_sources_text_checks_each_declaration_field(field: str, value: str | list[str]) -> None:
    document = load(EXAMPLES / "sources" / "valid-minimal.json")
    # The id grammar also excludes surrogates. Exercise the cross-rule directly.
    document["sources"][0][field] = value
    with pytest.raises(ValueError, match=rf"^sources\.declaration-not-text: sources\[0\]\.{field}\b"):
        rules.check_sources_declaration_text(document)


@pytest.mark.parametrize("field", ("restored_paths", "removed_paths"), ids=("restored", "removed"))
def test_journal_recovery_reports_path_collisions(field: str) -> None:
    journal = load(EXAMPLES / "intent-journal" / "valid-rollback.json")
    path = journal["recovery"][field][0]
    journal["recovery"][field].append(path.upper())
    with pytest.raises(ValueError, match=rf"recovery-paths: {field} contains colliding paths"):
        rules.check_journal_recovery_paths(journal)


def test_journal_path_text_checks_recovery_independently_of_the_plan() -> None:
    journal = load(EXAMPLES / "intent-journal" / "valid-rollback.json")
    journal["recovery"]["removed_paths"].append("\udfff")
    with pytest.raises(ValueError, match="intent-journal.path-not-text"):
        rules.check_journal_path_text(journal)


@pytest.mark.parametrize(
    "directory",
    [
        pytest.param("vendor/exam", id="partial-component"),
        pytest.param("vendor/example/guide/SKILL.md", id="same-path"),
    ],
)
def test_journal_created_directory_must_be_a_strict_component_ancestor(directory: str) -> None:
    journal = load(EXAMPLES / "intent-journal" / "valid-build.json")
    journal["created_directories"] = [directory]
    assert rules.violations("intent-journal", journal) == ["intent-journal.created-directories"]


def test_journal_created_directory_uses_exact_destination_spelling() -> None:
    journal = load(EXAMPLES / "intent-journal" / "valid-relocate.json")
    journal["created_directories"] = ["vendor", "vendor/example", "vendor/example/guide"]
    assert rules.violations("intent-journal", journal) == []
    for directory in ("vendor/old/guide", "VENDOR/EXAMPLE/GUIDE"):
        journal["created_directories"] = [directory]
        assert rules.violations("intent-journal", journal) == ["intent-journal.created-directories"]


def test_journal_created_directory_duplicates_use_the_collision_key() -> None:
    journal = load(EXAMPLES / "intent-journal/cross-checked/invalid-directory-collision.json")
    with pytest.raises(ValueError, match="collides with another"):
        rules.check_journal_created_directories(journal)


def test_journal_file_to_directory_requires_all_new_ancestors() -> None:
    journal = load(EXAMPLES / "intent-journal" / "valid-file-to-directory.json")
    journal["planned_writes"][1]["path"] = "a/nested/deeper/child"
    journal["created_directories"] = ["vendor/example/a", "vendor/example/a/nested/deeper"]
    assert rules.violations("intent-journal", journal) == ["intent-journal.created-directories"]
    journal["created_directories"].insert(1, "vendor/example/a/nested")
    assert rules.violations("intent-journal", journal) == []


def test_journal_file_to_directory_preserves_the_deleted_path_spelling() -> None:
    journal = load(EXAMPLES / "intent-journal" / "valid-file-to-directory.json")
    journal["planned_writes"][1]["path"] = "A/child"
    journal["created_directories"] = ["vendor/example/A"]
    assert rules.violations("intent-journal", journal) == ["intent-journal.created-directories"]


def test_journal_created_directory_ignores_deleted_files() -> None:
    journal = load(EXAMPLES / "intent-journal" / "valid-file-to-directory.json")
    journal["planned_writes"][0]["path"] = "retired/file"
    journal["before_images"][0]["path"] = "retired/file"
    journal["created_directories"].append("vendor/example/retired")
    assert rules.violations("intent-journal", journal) == ["intent-journal.created-directories"]


def test_journal_path_text_checks_created_directories() -> None:
    journal = load(EXAMPLES / "intent-journal" / "valid-build.json")
    journal["created_directories"].append("vendor/\udfff")
    with pytest.raises(ValueError, match="intent-journal.path-not-text"):
        rules.check_journal_path_text(journal)


@pytest.mark.parametrize("operation", ("build", "relocate", "remove"))
def test_journal_expected_digest_nullability_depends_on_operation(operation: str) -> None:
    journal = load(EXAMPLES / "intent-journal" / f"valid-{operation}.json")
    journal["expected_lock_entry_sha256"] = "f" * 64 if operation == "remove" else None
    assert rules.violations("intent-journal", journal) == ["intent-journal.lock-digests"]


def test_lock_entry_digest_uses_canonical_utf8() -> None:
    entry = {"id": "example", "destination": "café"}
    canonical = '{"destination":"café","id":"example"}'.encode("utf-8")
    assert rules.lock_entry_sha256(entry) == sha256(canonical).hexdigest()
    assert rules.lock_entry_sha256(None) is None


def test_lock_entry_digest_tracks_only_the_selected_source() -> None:
    journal = load(EXAMPLES / "intent-journal" / "valid-discard.json")
    lock = load(EXAMPLES / "lock" / "valid-single-git-source.json")
    previous = lock["sources"][0]
    expected = {**previous, "imported_at": "2026-11-23T10:00:00Z"}
    assert previous["review"]["manifest_id"] == expected["review"]["manifest_id"] == journal["manifest_id"]
    assert rules.lock_entry_sha256(previous) == journal["previous_lock_entry_sha256"]
    assert rules.lock_entry_sha256(expected) == journal["expected_lock_entry_sha256"]
    assert journal["previous_lock_entry_sha256"] != journal["expected_lock_entry_sha256"]

    other = {**previous, "id": "other", "destination": "upstream/other"}
    for entry, digest_field in (
        (previous, "previous_lock_entry_sha256"),
        (expected, "expected_lock_entry_sha256"),
    ):
        before_other = {**lock, "sources": [entry]}
        after_other = {**lock, "sources": [other, entry]}
        validator(schema_for("lock")).validate(after_other)
        serialized = json.dumps(after_other, indent=4).encode("utf-8")
        assert serialized != json.dumps(before_other, indent=4).encode("utf-8")
        records = {record["id"]: record for record in json.loads(serialized)["sources"]}
        assert rules.lock_entry_sha256(records[journal["source"]]) == journal[digest_field]
    edited = {**expected, "tool_version": "0.2.0"}
    assert rules.lock_entry_sha256(edited) not in (
        journal["previous_lock_entry_sha256"],
        journal["expected_lock_entry_sha256"],
    )


def test_search_text_accepts_astral_characters_and_decomposed_text() -> None:
    text = "cafe\u0301 \U0001F9CB"
    aliases = {"schema_version": 1, "aliases": {"examples/coffee": [text]}}
    queries = {"schema_version": 1, "queries": [{"query": text, "expected_skill_ids": []}]}
    assert rules.violations("aliases", aliases) == []
    assert rules.violations("eval-queries", queries) == []


def test_every_schema_kind_has_an_entry_in_violations() -> None:
    for kind in kinds():
        assert rules.violations(kind, _smallest_valid(kind)) == []
    with pytest.raises(ValueError):
        rules.violations("no-such-kind", {})


def _smallest_valid(kind: str):
    return load(sorted((EXAMPLES / kind).glob("valid-*.json"))[0])


@pytest.mark.parametrize(
    "identity,key",
    [
        ("/", "lib-8a5edab282632443"),
        ("c:/", "c-508e9f1d9b22d570"),
        ("//server/share/skills", "skills-38dd7f01e5f0e937"),
        ("/srv/навыки", "lib-8fcca301b934bf7f"),
        ("/srv/café", "caf-9e472a79e137f132"),
        ("/srv/Skills", "skills-4dfa2f07f5d19e55"),
        (r"/srv/Foo\Bar", "foo-bar-f5c9e075ce4f636b"),
        ("/srv/" + "a" * 46 + "-more", "a" * 46 + "-056fc594d9134a6a"),
        ("/srv/" + "a" * 60, "a" * 47 + "-27ceb997cbeefc02"),
    ],
)
def test_library_key_projection_from_canonical_identity(identity: str, key: str) -> None:
    assert rules.library_key_from_identity(identity) == key


@pytest.mark.parametrize(
    "identity,expected_rules",
    [
        ("//server/share/skills", []),
        ("//Server/share/skills", ["config.canonical-identity"]),
        (r"//server/share/skills\docs", ["config.canonical-identity"]),
        ("c:/programs/straße", ["config.canonical-identity"]),
        (r"/srv/Foo\Bar", []),
    ],
)
def test_registry_checks_windows_spelling_by_prefix(identity: str, expected_rules: list[str]) -> None:
    key = rules.library_key_from_identity(identity)
    config = {
        "schema_version": 1,
        "libraries": {key: {"canonical_identity": identity, "original_path": identity}},
    }
    validator(schema_for("config")).validate(config)
    assert rules.violations("config", config) == expected_rules


def test_config_rule_diagnostics_omit_both_paths() -> None:
    config = load(EXAMPLES / "config/cross-checked/invalid-key-mismatch.json")
    record = config["libraries"]["other-1c8a91610064906e"]
    record["original_path"] = "/srv/spelling"
    with pytest.raises(ValueError, match=r"^config\.library-key-mismatch: ") as caught:
        rules.check_config_library_keys(config)
    for path in record.values():
        assert path not in str(caught.value)


# --------------------------------------------------------------------------
# 4: the plan's three tests
# --------------------------------------------------------------------------


def test_overlapping_destinations_are_refused() -> None:
    lock = load(EXAMPLES / "lock/cross-checked/invalid-overlapping-destinations.json")
    with pytest.raises(ValueError, match="overlapping destination") as caught:
        rules.check_destinations_disjoint(lock)
    assert str(caught.value).startswith("lock.destinations-overlap: ")


def test_owned_path_collisions_are_scoped_to_one_source() -> None:
    lock = load(EXAMPLES / "lock/cross-checked/invalid-duplicate-owned-path.json")
    first = lock["sources"][0]
    second = {**first, "id": "other", "destination": "other", "owned_paths": [first["owned_paths"].pop()]}
    lock["sources"].append(second)
    validator(schema_for("lock")).validate(lock)
    assert rules.violations("lock", lock) == []


@pytest.mark.parametrize("blocked", [".git", ".mcp", "agents", "commands", "external_plugins", "hooks"])
def test_blocked_source_root_is_never_a_source_root(blocked: str) -> None:
    with pytest.raises(ValueError, match="never a source root") as caught:
        rules.check_source_path(f"{blocked}/anything", dotted_source_path=True)
    assert str(caught.value).startswith("source-path.policy: ")


@pytest.mark.parametrize("example", sorted(EXAMPLES.glob("review-manifest/valid-*.json")), ids=ident)
def test_manifest_id_equals_the_files(example: Path) -> None:
    manifest = load(example)
    assert rules.manifest_id(manifest) == manifest["manifest_id"]


def test_manifest_id_is_outside_approval_and_schema_version() -> None:
    manifest = load(EXAMPLES / "review-manifest/valid-approved.json")
    changed = copy.deepcopy(manifest)
    changed.pop("approval", None)
    changed["schema_version"] = 2
    assert rules.manifest_id(changed) == rules.manifest_id(manifest)
    changed["declaration"]["ref"] = "other"
    assert rules.manifest_id(changed) != rules.manifest_id(manifest)


# --------------------------------------------------------------------------
# 2: the source-path policy, code against schema
# --------------------------------------------------------------------------

BLOCKED = [".git", ".mcp", "agents", "commands", "external_plugins", "hooks"]
NEAR_MISSES = [".gitx", "hooksy", "my-agents", "x.git", ".mcp2", "Agents", "Hooks", "git"]
OTHER_COMPONENTS = ["x", "skills", ".hidden", ".", "..", "a.b", ".github", ".git.d"]


def policy_paths() -> list[str]:
    paths: set[str] = set()
    for name in BLOCKED + NEAR_MISSES + OTHER_COMPONENTS:
        paths.update([name, f"{name}/x", f"x/{name}", f"x/{name}/y", f"x/y/{name}", f"{name}/{name}"])
    for first, second in itertools.product(BLOCKED + [".hidden", "x"], BLOCKED + [".hidden", "x"]):
        paths.add(f"{first}/{second}")
    return sorted(paths)


def schema_policy_verdict(path: str, opt_in: object) -> bool:
    policy = jsonschema.Draft202012Validator(
        {"$ref": "https://skill-crib.dev/contracts/sources.schema.json#/$defs/source_path_policy"},
        registry=schema_registry(),
    )
    instance: dict = {"source_path": path}
    if opt_in is not None:
        instance["dotted_source_path"] = opt_in
    return not list(policy.iter_errors(instance))


def code_policy_verdict(path: str, opt_in: object) -> bool:
    try:
        rules.check_source_path(path, dotted_source_path=bool(opt_in))
    except ValueError:
        return False
    return True


def test_source_path_policy_code_agrees_with_schema() -> None:
    disagreements = []
    count = 0
    for path in policy_paths():
        for opt_in in (None, False, True):
            count += 1
            schema, code = schema_policy_verdict(path, opt_in), code_policy_verdict(path, opt_in)
            if schema != code:
                disagreements.append((path, opt_in, schema, code))
    assert count > 500
    assert not disagreements


def test_source_path_policy_checks_any_component_not_only_the_first() -> None:
    for path in ("skills/hooks", "a/b/.git/c", "x/commands"):
        with pytest.raises(ValueError, match="never a source root"):
            rules.check_source_path(path, dotted_source_path=True)
    with pytest.raises(ValueError, match="dotted"):
        rules.check_source_path("a/b/.hidden", dotted_source_path=False)
    rules.check_source_path("a/b/.hidden", dotted_source_path=True)
    rules.check_source_path(".", dotted_source_path=False)


def test_the_source_path_policy_is_applied_to_sources_and_to_the_declaration() -> None:
    sources = load(EXAMPLES / "sources/valid-minimal.json")
    sources["sources"][0]["source_path"] = "a/hooks"
    assert rules.violations("sources", sources) == ["source-path.policy"]
    manifest = load(EXAMPLES / "review-manifest/valid-approved.json")
    manifest["declaration"]["source_path"] = "skills/.hidden"
    assert "source-path.policy" in rules.violations("review-manifest", manifest)


# --------------------------------------------------------------------------
# Rules 1 and 13: the collision key
# --------------------------------------------------------------------------

STRASSE_NFC = "straße"
CAFE_NFC = "café"
CAFE_NFD = "café"


def lock_with(*destinations: str) -> dict:
    lock = copy.deepcopy(load(EXAMPLES / "lock/valid-two-disjoint-sources.json"))
    template = lock["sources"][0]
    lock["sources"] = []
    for index, destination in enumerate(destinations):
        source = copy.deepcopy(template)
        source["id"] = f"s{index}"
        source["destination"] = destination
        lock["sources"].append(source)
    return lock


@pytest.mark.parametrize(
    "first,second",
    [
        ("a/b", "a/b"),
        ("a/b", "a/b/c"),
        ("a/b/c", "a/b"),
        ("a", "a/b"),
        ("a/B", "a/b"),
        (f"u/{STRASSE_NFC}", "u/strasse"),
        (f"u/{CAFE_NFC}", f"u/{CAFE_NFD}"),
        (f"u/{CAFE_NFD}/x", f"u/{CAFE_NFC}"),
        ("u/STRASSE", f"u/{STRASSE_NFC}/y"),
    ],
)
def test_destinations_that_overlap(first: str, second: str) -> None:
    with pytest.raises(ValueError, match="overlapping destination"):
        rules.check_destinations_disjoint(lock_with(first, second))


@pytest.mark.parametrize(
    "first,second",
    [("a/b", "a/bc"), ("a/bc", "a/b"), ("a/b", "a/c"), ("ab", "a"), ("a", "b"), ("up/x", "u/x")],
)
def test_destinations_that_do_not_overlap(first: str, second: str) -> None:
    rules.check_destinations_disjoint(lock_with(first, second))
    assert rules.violations("lock", lock_with(first, second)) == []


def test_the_collision_key_is_one_definition_used_by_both_rules() -> None:
    assert rules.collision_key(STRASSE_NFC) == rules.collision_key("STRASSE") == rules.collision_key("strasse")
    assert rules.collision_key(CAFE_NFC) == rules.collision_key(CAFE_NFD)
    tree = ast.parse(RULES_PATH.read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    assert sum(c.func.attr == "casefold" for c in calls) == 1
    users = {
        f.name
        for f in ast.walk(tree)
        if isinstance(f, ast.FunctionDef)
        and any(isinstance(n, ast.Name) and n.id == "collision_key" for n in ast.walk(f))
    }
    assert {"check_destinations_disjoint", "check_skill_identifier_collisions"} <= users


@pytest.mark.parametrize(
    "first,second",
    [
        ("skills/Alpha", "skills/alpha"),
        (f"skills/{STRASSE_NFC}", "skills/strasse"),
        (f"skills/{CAFE_NFC}", f"skills/{CAFE_NFD}"),
        ("skills/x", "skills/x"),
    ],
)
def test_skill_identifiers_that_collide_name_both_paths(first: str, second: str) -> None:
    with pytest.raises(ValueError) as caught:
        rules.check_skill_identifier_collisions(["other/one", first, "other/two", second])
    message = str(caught.value)
    assert message.startswith("library.skill-id-collision: ")
    assert "collide under the collision key" in message and "same identifier" not in message
    assert repr(first) in message and repr(second) in message


def test_skill_identifiers_that_do_not_collide() -> None:
    rules.check_skill_identifier_collisions(["a/b", "a/bc", "ab/c", "x/straße", "x/strase"])
    rules.check_skill_identifier_collisions([])


def test_skill_identifier_nfc() -> None:
    rules.check_skill_identifier_nfc(f"skills/{CAFE_NFC}")
    with pytest.raises(ValueError, match="^library.skill-id-not-nfc: "):
        rules.check_skill_identifier_nfc(f"skills/{CAFE_NFD}")


def test_nfc_applies_to_every_skill_id_in_an_mcp_exchange() -> None:
    base = load(EXAMPLES / "mcp-tools/valid-search-result.json")
    for placement in ("skills", "unavailable"):
        exchange = copy.deepcopy(base)
        if placement == "skills":
            exchange["result"]["skills"][0]["id"] = f"skills/{CAFE_NFD}"
        else:
            exchange["result"]["unavailable_skill_ids"] = [f"skills/{CAFE_NFD}"]
        assert rules.violations("mcp-tools", exchange) == ["library.skill-id-not-nfc"]
    exchange = load(EXAMPLES / "mcp-tools/valid-read-skill-result-with-skill-root.json")
    exchange["arguments"]["skill_id"] = exchange["result"]["id"] = f"skills/{CAFE_NFD}"
    assert rules.violations("mcp-tools", exchange) == ["library.skill-id-not-nfc"]
    # arguments are never checked: a non-NFC request id is a valid exchange
    request = load(EXAMPLES / "mcp-tools/valid-read-skill-error-unknown-skill-non-nfc-request-id.json")
    assert request["arguments"]["skill_id"] == f"skills/upstream/{CAFE_NFD}"
    assert rules.violations("mcp-tools", request) == []


# --------------------------------------------------------------------------
# Rules 3-10 and 12: constructed documents
# --------------------------------------------------------------------------


def valid_manifest() -> dict:
    return copy.deepcopy(load(EXAMPLES / "review-manifest/valid-approved.json"))


def reseal(manifest: dict) -> dict:
    manifest["manifest_id"] = rules.manifest_id(manifest)
    return manifest


def test_selection_partition_counts_each_entry_exactly_once() -> None:
    manifest = valid_manifest()
    manifest["selection"]["imported"].append("not/an/entry")
    assert "review-manifest.selection-partition" in rules.violations("review-manifest", reseal(manifest))
    manifest = valid_manifest()
    omitted_path = manifest["selection"]["omitted"][0]["path"]
    manifest["selection"]["imported"].append(omitted_path)
    manifest["selection"]["imported"].sort()
    assert "review-manifest.selection-partition" in rules.violations("review-manifest", reseal(manifest))


def test_orders_are_by_code_point_not_utf16() -> None:
    # U+FF5E (BMP) sorts below U+10000 (astral) by code point, above it by UTF-16 unit.
    manifest = valid_manifest()
    template = manifest["entries"][0]
    manifest["entries"] = []
    for path in ("～", "\U00010000"):
        entry = copy.deepcopy(template)
        entry["path"] = path
        manifest["entries"].append(entry)
    manifest["selection"] = {"imported": [], "omitted": [{"path": p, "reason": "r"} for p in ("～", "\U00010000")]}
    assert rules.violations("review-manifest", reseal(manifest)) == []
    manifest["entries"].reverse()
    assert "review-manifest.entries-order" in rules.violations("review-manifest", reseal(manifest))


def test_exclude_may_be_empty_and_single() -> None:
    manifest = valid_manifest()
    for exclude in ([], ["a"]):
        manifest["declaration"]["exclude"] = exclude
        assert "review-manifest.exclude-order" not in rules.violations("review-manifest", reseal(manifest))


def test_export_uniqueness_rules() -> None:
    export = load(EXAMPLES / "export/valid-full-archive.json")
    assert rules.violations("export", export) == []
    export["lexicons"].append({"language": export["lexicons"][0]["language"].upper(), "sha256": "a" * 64})
    assert rules.violations("export", export) == ["export.lexicon-language-duplicate"]
    export = load(EXAMPLES / "export/valid-full-archive.json")
    export["libraries"].append(copy.deepcopy(export["libraries"][0]))
    assert rules.violations("export", export) == ["export.library-key-duplicate"]


def test_search_limit_default_agrees_with_the_schema() -> None:
    schema = load(CONTRACTS / "mcp-tools.schema.json")
    assert schema["$defs"]["search_skills_arguments"]["properties"]["limit"]["default"] == rules._SEARCH_DEFAULT_LIMIT


def test_search_result_limit_uses_the_default_when_absent() -> None:
    exchange = load(EXAMPLES / "mcp-tools/valid-search-result-default-limit-with-unavailable.json")
    assert "limit" not in exchange["arguments"]
    skill = exchange["result"]["skills"][0]
    exchange["result"]["skills"] = [copy.deepcopy(skill) for _ in range(rules._SEARCH_DEFAULT_LIMIT)]
    assert rules.violations("mcp-tools", exchange) == []
    exchange["result"]["skills"].append(copy.deepcopy(skill))
    assert rules.violations("mcp-tools", exchange) == ["mcp-tools.search-result-over-limit"]


def test_every_result_that_carries_an_id_is_checked_against_the_request() -> None:
    schema = load(CONTRACTS / "mcp-tools.schema.json")
    carrying = [
        name
        for name, definition in schema["$defs"].items()
        if name.endswith("_result") and "id" in definition.get("properties", {})
    ]
    assert carrying == ["read_skill_result"], "a new result carries an id: extend check_result_id_matches_request"
    assert "id" not in schema["$defs"]["read_skill_resource_result"]["properties"]


# --------------------------------------------------------------------------
# Rule 14: a visible character
# --------------------------------------------------------------------------


def schema_visible_pattern() -> re.Pattern:
    return re.compile(load(CONTRACTS / "front-matter.schema.json")["$defs"]["visible_string"]["pattern"])


def test_visibility_agrees_with_the_schema_on_every_bmp_code_point() -> None:
    pattern = schema_visible_pattern()
    disagreements = [
        f"U+{cp:04X}"
        for cp in range(0x10000)
        if bool(pattern.search(chr(cp))) != rules.is_visible(chr(cp))
    ]
    assert not disagreements, disagreements[:20]


def test_every_bmp_code_point_the_schema_class_names_is_blank_to_code() -> None:
    pattern = schema_visible_pattern()
    named = [cp for cp in range(0x10000) if not pattern.search(chr(cp))]
    assert len(named) == 127
    for cp in named:
        assert not rules.is_visible(chr(cp)), f"U+{cp:04X}"
        assert rules.violations("front-matter", {"name": chr(cp), "description": "d"}) == ["front-matter.name-blank"]
        assert rules.violations("front-matter", {"name": "n", "description": chr(cp) * 3}) == ["front-matter.description-blank"]


ASTRAL_CF = [cp for cp in range(0x10000, sys.maxunicode + 1) if unicodedata.category(chr(cp)) == "Cf"]


def test_astral_format_characters_are_blank_to_code_though_the_schema_accepts_them() -> None:
    assert 0xE0001 in ASTRAL_CF and 0x1D173 in ASTRAL_CF and 0x1BCA0 in ASTRAL_CF
    pattern = schema_visible_pattern()
    for cp in ASTRAL_CF:
        assert pattern.search(chr(cp)), f"the schema is expected to accept U+{cp:04X}"
        assert not rules.is_visible(chr(cp)), f"U+{cp:04X}"


def test_no_astral_cc_or_whitespace_is_missed() -> None:
    for cp in range(0x10000, sys.maxunicode + 1):
        character = chr(cp)
        if unicodedata.category(character) in ("Cc", "Zs", "Zl", "Zp") or character.isspace():
            assert not rules.is_visible(character), f"U+{cp:04X}"


def test_a_visible_astral_letter_passes() -> None:
    for character in ("\U00010400", "\U0001d400", "\U0001f600"):
        assert rules.is_visible(character)
        assert rules.violations("front-matter", {"name": character, "description": character}) == []


def test_a_blank_name_beside_a_visible_one_is_visible() -> None:
    assert rules.violations("front-matter", {"name": "​\U000e0001a", "description": " x"}) == []


def test_ecma_262_whitespace_members() -> None:
    members = "\t\n\v\f\r    ﻿"
    assert all(rules._is_ecma_262_space(c) for c in members)
    zs = [chr(cp) for cp in range(sys.maxunicode + 1) if unicodedata.category(chr(cp)) == "Zs"]
    assert zs and all(rules._is_ecma_262_space(c) for c in zs)
    assert not rules._is_ecma_262_space("\u0085")  # Python-only, caught by the other dialect
    assert not rules.is_visible("\u0085") and not rules.is_visible("\x1c")


# --------------------------------------------------------------------------
# 7: standard library only
# --------------------------------------------------------------------------


def test_rules_imports_nothing_outside_the_standard_library() -> None:
    tree = ast.parse(RULES_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import is not the standard library"
            imported.add((node.module or "").split(".")[0])
    assert imported, "rules.py imports nothing: the test would prove nothing"
    assert imported <= set(sys.stdlib_module_names), sorted(imported - set(sys.stdlib_module_names))


# --------------------------------------------------------------------------
# Rule 11: Unicode Script, from the generated table
# --------------------------------------------------------------------------

UNICODE_SOURCE_SHA256 = {
    "Scripts.txt": "0eacb65169ae6eb1d399cd70826b3da15fff19f6f586eecf819b70c83b1d9b32",
    "PropertyValueAliases.txt": "4b7411fc592c4985e5f03643aa0bddfdfd45250ff1790d358926614d20e37652",
    "license.txt": "e7a93b009565cfce55919a381437ac4db883e9da2126fa28b91d12732bc53d96",
}


@pytest.mark.parametrize(
    "character,script",
    [
        ("а", "Cyrl"),
        ("a", "Latn"),
        ("あ", "Hira"),
        ("ア", "Kana"),
        ("漢", "Hani"),
        ("1", "Zyyy"),
        ("́", "Zinh"),
        ("͸", "Zzzz"),  # unassigned
        ("􏿿", "Zzzz"),
        ("𐐀", "Dsrt"),
    ],
)
def test_script_of(character: str, script: str) -> None:
    assert rules.script_of(character) == script


def pack(script: str, *keys: str) -> dict:
    return {"script": script, "synonyms": {key: ["x"] for key in keys}}


def test_a_key_of_digits_only_fails_in_a_cyrl_pack() -> None:
    assert rules.violations("language-pack", pack("Cyrl", "123")) == ["language-pack.synonyms-key-script"]
    assert rules.violations("language-pack", pack("Cyrl", "-!? 1")) == ["language-pack.synonyms-key-script"]
    assert rules.violations("language-pack", pack("Cyrl", "а́")) == []


def test_a_mixed_key_passes_in_a_cyrl_pack() -> None:
    assert rules.violations("language-pack", pack("Cyrl", "abc-а")) == []
    assert rules.violations("language-pack", pack("Cyrl", "abc")) == ["language-pack.synonyms-key-script"]


def test_every_key_must_hold_a_character_of_the_script() -> None:
    assert rules.violations("language-pack", pack("Cyrl", "а", "abc")) == ["language-pack.synonyms-key-script"]


@pytest.mark.parametrize(
    "script,keys,ok",
    [
        ("Jpan", ["漢", "あ", "ア"], True),
        ("Jpan", ["가"], False),
        ("Kore", ["가", "漢"], True),
        ("Kore", ["あ"], False),
        ("Hans", ["漢"], True),
        ("Hant", ["漢"], True),
        ("Hanb", ["漢", "ㄅ"], True),
        ("Hrkt", ["あ", "ア"], True),
        ("Hrkt", ["漢"], False),
        ("Jamo", ["ᄀ"], True),
        ("Hang", ["가"], True),
        ("Hang", ["漢"], False),
    ],
)
def test_iso_15924_composites_expand_by_isos_definitions(script: str, keys: list[str], ok: bool) -> None:
    assert (rules.violations("language-pack", pack(script, *keys)) == []) is ok


@pytest.mark.parametrize("script", ["Xxxx", "Zyyy", "Zinh", "Zzzz", "Zsym", "Zxxx", "Qaaa", "Latx"])
def test_an_unknown_script_is_one_named_violation(script: str) -> None:
    assert rules.violations("language-pack", pack(script, "abc", "123")) == ["language-pack.script-unknown"]


def test_every_code_unicode_lists_is_accepted_except_the_scriptless() -> None:
    codes = rules._UNICODE_SCRIPTS.SCRIPT_CODES
    assert len(codes) == 165 and {"Latn", "Hrkt", "Zyyy", "Zinh", "Zzzz"} <= codes
    for code in codes:
        assert (rules.pack_scripts(code) is None) is (code in {"Zyyy", "Zinh", "Zzzz"}), code


def test_the_generated_table_header_names_its_sources() -> None:
    header = (PACKAGE / "unicode_scripts.py").read_text(encoding="utf-8").split('"""')[1]
    assert "generated by tools/generate_unicode_scripts.py - do not edit" in header
    assert "Unicode version: 15.1.0" in header
    for name, digest in UNICODE_SOURCE_SHA256.items():
        assert f"{name}  {digest}" in header
    import hashlib

    licence = (PACKAGE / "LICENSE-UNICODE.txt").read_bytes()
    assert hashlib.sha256(licence).hexdigest() == UNICODE_SOURCE_SHA256["license.txt"]


def test_rules_loads_exactly_one_local_module_and_by_path() -> None:
    tree = ast.parse(RULES_PATH.read_text(encoding="utf-8"))
    literals = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == "unicode_scripts.py"]
    assert len(literals) == 1
    table = ast.parse((PACKAGE / "unicode_scripts.py").read_text(encoding="utf-8"))
    assert not [n for n in ast.walk(table) if isinstance(n, (ast.Import, ast.ImportFrom))]


# --------------------------------------------------------------------------
# Task 10c: the shared MCP server codes, and the exit code of a policy rule
# --------------------------------------------------------------------------

TOOL_ERROR_DEFS = {
    "search_skills": "search_skills_error",
    "read_skill": "read_skill_error",
    "read_skill_resource": "read_skill_resource_error",
}


def test_every_tool_error_references_the_one_server_error_code_definition() -> None:
    defs = load(CONTRACTS / "mcp-tools.schema.json")["$defs"]
    shared = defs["server_error_code"]["enum"]
    assert shared == ["library_unavailable", "internal_error"]
    for tool, name in TOOL_ERROR_DEFS.items():
        code = defs[name]["allOf"][1]["properties"]["code"]
        assert {"$ref": "#/$defs/server_error_code"} in code["anyOf"], tool
        own = [branch for branch in code["anyOf"] if "enum" in branch]
        assert len(own) == 1 and not set(shared) & set(own[0]["enum"]), f"{tool} restates a shared code"


@pytest.mark.parametrize("tool", sorted(TOOL_ERROR_DEFS))
@pytest.mark.parametrize("code", ["library_unavailable", "internal_error"])
def test_each_server_code_has_a_valid_example_for_each_tool(tool: str, code: str) -> None:
    found = [
        p
        for p in (EXAMPLES / "mcp-tools").glob("valid-*.json")
        if load(p)["tool"] == tool and load(p).get("error", {}).get("code") == code
    ]
    assert len(found) == 1, (tool, code, found)
    assert rules.violations("mcp-tools", load(found[0])) == []


def test_the_source_path_policy_says_which_exit_it_gives() -> None:
    description = load(CONTRACTS / "sources.schema.json")["$defs"]["source_path_policy"]["description"]
    assert "exit 2" in description and "exit 1" in description
    docs = (CONTRACTS.parent / "docs" / "contracts.md").read_text(encoding="utf-8")
    assert "decided by the rule broken, not by the mechanism" in docs
    assert "exit 2 is given only when the policy rule is the only rule broken" in " ".join(docs.split())


def test_importer_exit_precedence_and_build_success_are_defined_once() -> None:
    docs = " ".join((CONTRACTS.parent / "docs" / "contracts.md").read_text(encoding="utf-8").split())
    rule = docs.split("**`check` moves no manifest.**", 1)[1].split("**Without a terminal", 1)[0]
    assert 'follow "Importer commands and library locking" and "Exit codes"' in rule
    assert not re.search(r"\b(1|2|4|5|7|130)\b", rule), "check lists no exit codes: the table is the one definition"
    assert docs.count("A source succeeds when the command leaves it in the state the command promises for it") == 1
    definition = docs.split("A source succeeds when", 1)[1].split("**Importer exit precedence.**", 1)[0]
    assert "the command leaves it in the state the command promises for it, including the case where it was already in that state" in definition
    assert "finds the live one still current" in definition
    precedence = docs.split("**Importer exit precedence.**", 1)[1].split("**The exit code is decided", 1)[0]
    assert "**130 > 7 > 1 > 5 > 2 > 4**" in precedence
    assert "130 and 7 take precedence over partial success" in precedence
    assert "exit 6 if at least one source succeeded and at least one did not" in precedence
    assert "If no source succeeded and a failure occurred, use the precedence above" in precedence
    assert "`check` reports one result per source and never exits 6" in precedence
    assert 'any `drift` or `not-imported` result gives 3. Otherwise the exit is 0' in precedence


def documented_error_orders() -> dict[str, list[str]]:
    text = (CONTRACTS.parent / "docs" / "contracts.md").read_text(encoding="utf-8")
    block = text.split("one fixed\norder per tool.**", 1)[1].split("**Three fields", 1)[0]
    orders: dict[str, list[str]] = {}
    current = None
    for line in block.splitlines():
        heading = re.fullmatch(r"\*`(\w+)`\*", line)
        if heading:
            current = orders.setdefault(heading.group(1), [])
        elif current is not None and (item := re.match(r"\d+\. `(\w+)`", line)):
            current.append(item.group(1))
    return orders


def test_the_documented_error_order_names_every_code_of_each_tool_exactly_once() -> None:
    defs = load(CONTRACTS / "mcp-tools.schema.json")["$defs"]
    shared = defs["server_error_code"]["enum"]
    orders = documented_error_orders()
    assert sorted(orders) == sorted(TOOL_ERROR_DEFS)
    for tool, name in TOOL_ERROR_DEFS.items():
        branches = defs[name]["allOf"][1]["properties"]["code"]["anyOf"]
        own = [code for branch in branches if "enum" in branch for code in branch["enum"]]
        order = orders[tool]
        assert sorted(order) == sorted(own + shared), f"{tool}: the order must place every code once"
        assert len(order) == len(set(order))
        assert order[-1] == "internal_error"
        assert order.index("library_unavailable") < order.index("unknown_section" if "unknown_section" in order else "internal_error")
        assert "Which one is answered when several apply" in defs[name]["description"], tool
    assert orders["read_skill_resource"][0] == "outline_with_section"
    assert orders["read_skill_resource"].index("unreadable_skill") < orders["read_skill_resource"].index("resource_outside_skill")
    assert orders["read_skill_resource"][-2] == "unknown_section"


def test_a_collision_is_answered_by_unavailable_ids_and_unreadable_skill_naming_relative_paths() -> None:
    folder = EXAMPLES / "mcp-tools"
    search = load(folder / "valid-search-result-collided-identifiers-unavailable.json")
    colliding = search["result"]["unavailable_skill_ids"]
    assert len({rules.collision_key(i) for i in colliding}) == 1 and len(colliding) == 2
    for name in ("valid-read-skill-error-unreadable-skill-collision.json", "valid-read-skill-resource-error-unreadable-skill-collision.json"):
        exchange = load(folder / name)
        assert exchange["error"]["code"] == "unreadable_skill" and exchange["arguments"]["skill_id"] in colliding
        assert all(path in exchange["error"]["message"] for path in colliding)
        assert "derive the same identifier" not in exchange["error"]["message"], "Alpha and alpha are two identifiers"
        assert "collide under the collision key" in exchange["error"]["message"]
        assert not re.search(r"(^|\s)(/|[A-Za-z]:)", exchange["error"]["message"])
        assert rules.violations("mcp-tools", exchange) == []


def test_the_identifier_is_derived_nfc_and_a_path_outside_the_grammar_is_reported_not_served() -> None:
    docs = " ".join((CONTRACTS.parent / "docs" / "contracts.md").read_text(encoding="utf-8").split())
    assert "a non-NFC identifier cannot arise from derivation" in docs
    assert "A path outside the grammar is never served and is always reported" in docs
    assert "diagnostic on its error stream at start" in docs
    schema = (CONTRACTS / "mcp-tools.schema.json").read_text(encoding="utf-8")
    assert "that is not NFC" not in schema


def test_dotdot_source_path_breaks_grammar_and_policy_so_exit_1_wins() -> None:
    sources = load(EXAMPLES / "sources/valid-minimal.json")
    sources["sources"][0]["source_path"] = ".."
    keywords = {(e.validator, tuple(e.absolute_path)[-1:]) for e in validator(schema_for("sources")).iter_errors(sources)}
    assert ("pattern", ("source_path",)) in keywords, "the grammar rule is broken: a non-policy rule, so exit 1"
    assert code_policy_verdict("..", False) is False, "the policy rule is broken too, so the precedence matters"
    assert code_policy_verdict(".hidden", False) is False and schema_policy_verdict(".hidden", None) is False


def test_an_interrupted_operation_does_not_refuse_every_source() -> None:
    docs = " ".join((CONTRACTS.parent / "docs" / "contracts.md").read_text(encoding="utf-8").split())
    assert "an interrupted build) refuses every source" not in docs
    rule = docs.split("**The ruling on the next `build`.**", 1)[1].split("**Explicit replay.**", 1)[0]
    assert "it refuses only that source with exit 5" in rule
    assert "`build --dry-run` and `check` report unfinished journals" in rule
    assert "without rolling them back, replaying them or refusing on C10" in rule
