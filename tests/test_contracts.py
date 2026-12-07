"""Every schema validates its valid examples and rejects its invalid ones.

A schema with no invalid example is a failure, not an omission: an example
that cannot fail proves nothing about what the schema refuses.
"""

import json
from pathlib import Path

import jsonschema
import pytest
from referencing import Registry, Resource

CONTRACTS = Path(__file__).parents[1] / "contracts"
STAGE_3_KINDS = frozenset({"fetch-record", "intent-journal", "library-lock", "lock-published"})


def schemas() -> list[Path]:
    return sorted(CONTRACTS.glob("*.schema.json"))


def examples(schema: Path, kind: str) -> list[Path]:
    return sorted((CONTRACTS / "examples" / schema.name.removesuffix(".schema.json")).glob(f"{kind}-*.json"))


def schema_registry() -> Registry:
    registry = Registry()
    registered: dict[str, Path] = {}
    for schema in schemas():
        document = json.loads(schema.read_text(encoding="utf-8"))
        schema_id = document["$id"]
        if schema_id in registered:
            raise AssertionError(
                f"duplicate $id {schema_id!r} declared by {registered[schema_id].name} and {schema.name}"
            )
        registered[schema_id] = schema
        registry = registry.with_resource(schema_id, Resource.from_contents(document))
    return registry


def test_at_least_one_schema_exists() -> None:
    assert schemas(), "no contracts written yet"


def test_stage_2_schemas_are_present() -> None:
    assert {path.name for path in schemas()} >= {
        "aliases.schema.json",
        "config.schema.json",
        "eval-queries.schema.json",
        "index.schema.json",
    }


@pytest.mark.parametrize("kind", sorted(STAGE_3_KINDS))
def test_stage_3_contract_has_a_cross_checked_example(kind: str) -> None:
    assert (CONTRACTS / f"{kind}.schema.json").is_file()
    assert any((CONTRACTS / "examples" / kind / "cross-checked").glob("*.json"))


@pytest.mark.parametrize("schema", schemas(), ids=lambda p: p.name)
def test_schema_is_itself_valid(schema: Path) -> None:
    document = json.loads(schema.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(document)
    assert document.get("$id"), f"{schema.name} has no $id"


def test_schema_ids_are_unique() -> None:
    schema_registry()


def validator(schema: Path) -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(
        json.loads(schema.read_text(encoding="utf-8")),
        registry=schema_registry(),
        format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
    )


@pytest.mark.parametrize(
    "identity,is_valid",
    [
        ("/", True),
        ("c:/", True),
        ("c:/skills", True),
        ("//server/share", True),
        (r"/srv/.hidden/..name/Foo\Bar", True),
        ("/srv/skills/.", False),
        ("c:/skills/./other", False),
        ("//server/share/..", False),
        ("/srv//skills", False),
        ("/srv/skill\x1fs", False),
        ("/srv/skill\x7fs", False),
    ],
)
def test_config_canonical_identity_path_grammar(identity: str, is_valid: bool) -> None:
    schema = validator(CONTRACTS / "config.schema.json")
    instance = {
        "schema_version": 1,
        "libraries": {"skills": {"canonical_identity": identity, "original_path": "/srv/skills"}},
    }
    assert schema.is_valid(instance) is is_valid


@pytest.mark.parametrize("schema", schemas(), ids=lambda p: p.name)
def test_valid_examples_validate(schema: Path) -> None:
    contract_validator = validator(schema)
    found = examples(schema, "valid")
    assert found, f"{schema.name} has no valid example"
    for example in found:
        contract_validator.validate(json.loads(example.read_text(encoding="utf-8")))


@pytest.mark.parametrize("schema", schemas(), ids=lambda p: p.name)
def test_invalid_examples_are_rejected(schema: Path) -> None:
    contract_validator = validator(schema)
    found = examples(schema, "invalid")
    assert found, f"{schema.name} has no invalid example; a schema that cannot fail proves nothing"
    for example in found:
        instance = json.loads(example.read_text(encoding="utf-8"))
        with pytest.raises(jsonschema.ValidationError):
            contract_validator.validate(instance)
        errors = list(contract_validator.iter_errors(instance))
        assert len(errors) == 1, (
            f"{example.name} should produce exactly one error, found {len(errors)}: "
            f"{[e.message for e in errors]}"
        )


@pytest.mark.parametrize(
    "field",
    [
        pytest.param("previous_lock_entry_sha256", id="previous-digest"),
        pytest.param("expected_lock_entry_sha256", id="expected-digest"),
        pytest.param("created_directories", id="created-dirs"),
    ],
)
def test_intent_journal_requires_recovery_inputs(field: str) -> None:
    example = CONTRACTS / "examples" / "intent-journal" / "valid-build.json"
    journal = json.loads(example.read_text(encoding="utf-8"))
    del journal[field]
    errors = list(validator(CONTRACTS / "intent-journal.schema.json").iter_errors(journal))
    assert len(errors) == 1
    assert errors[0].validator == "required"
    assert field in errors[0].message


@pytest.mark.parametrize(
    "field",
    [
        pytest.param("previous_lock_entry_sha256", id="previous-digest"),
        pytest.param("expected_lock_entry_sha256", id="expected-digest"),
    ],
)
def test_intent_journal_lock_entry_digest_has_strict_hex_grammar(field: str) -> None:
    example = CONTRACTS / "examples" / "intent-journal" / "valid-discard.json"
    journal = json.loads(example.read_text(encoding="utf-8"))
    schema = validator(CONTRACTS / "intent-journal.schema.json")
    journal[field] += "\n"
    errors = list(schema.iter_errors(journal))
    assert len(errors) == 1
    assert list(errors[0].path) == [field]


def _escape_json_pointer_token(token: str) -> str:
    """Escape one JSON Pointer (RFC 6901) reference token: '~' -> '~0' then
    '/' -> '~1', in that order (reversing the order would double-escape a
    literal '~1' that started as a '/').
    """
    return token.replace("~", "~0").replace("/", "~1")


def _iter_pattern_tokens(pattern: str):
    """Walk `pattern` once, yielding `(index, char, in_class)` for every
    character that is not itself the character an escaping backslash
    consumed (a backslash always escapes exactly the next character; these
    patterns never rely on any richer escaping), tracking whether that
    character sits inside an ECMA-262 character class (`[...]`).

    Outside a class, an unescaped `[` opens one. Inside a class, only an
    unescaped `]` has special meaning -- it closes the class, even when it
    is the very first character after `[` or `[^`. This is the opposite of
    POSIX, where a leading `]` is a literal and the class stays open for a
    later one: in ECMA-262 `[]` is a valid, self-contained empty class (it
    matches nothing) and `[^]` is a valid, self-contained "any character"
    class, confirmed against Node's `RegExp` before relying on it here --
    `new RegExp("[]$")`, `new RegExp("[^]$")`, `new RegExp("[]")`, and
    `new RegExp("[^]")` all compile, and `/^[^]$/` matches a single
    arbitrary character (including a newline) while `/^[]$/` matches
    nothing. (Python's own `re` module does not accept this ECMA-262
    empty-class syntax at all -- `re.compile("[]")` raises "unterminated
    character set" -- but that is a separate, currently-unreached dialect
    gap: no pattern in this tree uses `[]`/`[^]`, and this scanner's job is
    to check the *ECMA-262* grammar JSON Schema specifies, not to predict
    every way Python's `re` might additionally choke on valid ECMA-262.)

    A `$`, `(`, or `?` inside a class is an ordinary character in both
    dialects, never an anchor or a group opener; callers must only treat a
    character as live regex syntax when `in_class` is false.
    """
    i = 0
    n = len(pattern)
    in_class = False
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        yield i, ch, in_class
        if not in_class and ch == "[":
            in_class = True
        elif in_class and ch == "]":
            in_class = False
        i += 1


def _has_unescaped_dollar(pattern: str) -> bool:
    """True if `pattern` contains a `$` outside any character class --
    start, middle, or end -- that is not itself escaped. In ECMA-262 `$`
    means end-of-input (or, inside `(?:...)`, wherever it appears); in
    Python `re` it also matches just before a trailing newline, so the two
    dialects disagree on any unescaped `$` outside a class, not just a
    trailing one. Where a pattern means "end of input", `(?![\\s\\S])`
    ("no character follows") must be used instead -- it means the same
    thing in both dialects, at the end of a pattern or in the middle of
    one. A `$` inside a class (`[$]`, `[\\]$]`) is an ordinary character
    with no anchor meaning in either dialect and is not a dollar anchor.
    """
    return any(ch == "$" and not in_class for _, ch, in_class in _iter_pattern_tokens(pattern))


_ALLOWED_GROUP_PREFIX_CHARS = (":", "=", "!", "<")


def _find_bad_group_prefixes(pattern: str):
    """Yield the offending prefix for every unescaped '(' outside any
    character class that is immediately followed by '?' whose next
    character is not one of the four characters ECMA-262 permits there:
    ':' (non-capturing group), '=' (lookahead), '!' (negative lookahead),
    or '<' (named group / lookbehind). This is the complete ECMA-262
    grammar for what may follow '(?', not a list of forms we happen to use
    -- so it also catches Python-only syntax such as '(?i)' (inline
    flags), '(?P<name>' (named group, Python's own spelling), or
    '(?#comment)', none of which a non-Python regex engine can parse. A
    literal '(' inside a class (`[(?i)]`, matching one of the four
    characters '(', '?', 'i', ')') is an ordinary character in both
    dialects and never opens a group.
    """
    for i, ch, in_class in _iter_pattern_tokens(pattern):
        if in_class or ch != "(" or pattern[i + 1 : i + 2] != "?":
            continue
        following = pattern[i + 2 : i + 3]
        if following not in _ALLOWED_GROUP_PREFIX_CHARS:
            yield pattern[i : i + 3] if following else pattern[i : i + 2]


def _find_pattern_dialect_problems(node, pointer: str):
    """Yield (json_pointer, pattern, problem) for every `pattern` value that
    either contains an unescaped `$` anywhere, or contains a `(?` group
    prefix ECMA-262 does not define, walking the whole document ($defs,
    properties, allOf/if/then/contains, etc., arbitrarily deep).
    """
    if isinstance(node, dict):
        for key, value in node.items():
            child_pointer = f"{pointer}/{_escape_json_pointer_token(str(key))}"
            if key == "pattern" and isinstance(value, str):
                if _has_unescaped_dollar(value):
                    yield child_pointer, value, "unescaped '$'"
                for bad_prefix in _find_bad_group_prefixes(value):
                    yield child_pointer, value, f"non-ECMA-262 group prefix '{bad_prefix}'"
            yield from _find_pattern_dialect_problems(value, child_pointer)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _find_pattern_dialect_problems(value, f"{pointer}/{_escape_json_pointer_token(str(index))}")


@pytest.mark.parametrize("schema", schemas(), ids=lambda p: p.name)
def test_every_pattern_is_ecma_262_end_of_input_safe(schema: Path) -> None:
    """JSON Schema patterns are ECMA-262 regular expressions, but `jsonschema`
    validates them with Python `re`. Two dialect gaps bite here:

    1. `$` means end-of-input in ECMA-262; in Python `re` it also matches
       just before a trailing newline. A pattern must never rely on a bare
       `$` -- at its end or in the middle -- to mean end-of-input; it must
       use `(?![\\s\\S])` instead, which means the same thing in both.
    2. Only `:`, `=`, `!`, and `<` may follow `(?` in ECMA-262 (non-capturing
       group, lookahead, negative lookahead, lookbehind/named group). Any
       other character -- Python's `(?i)` inline-flags syntax chief among
       them -- fails to compile under a non-Python regex engine entirely.
    """
    document = json.loads(schema.read_text(encoding="utf-8"))
    hits = list(_find_pattern_dialect_problems(document, ""))
    assert not hits, (
        f"{schema.name} has pattern(s) that are not portable ECMA-262: "
        f"{[(pointer, problem, value) for pointer, value, problem in hits]}"
    )
