"""Stage 1, Task 6: bytes of a SKILL.md to a skill, or a named refusal.

The rules are docs/contracts.md, "The library" -> "Reading a SKILL.md"; the corpus
is contracts/examples/front-matter-text/.
"""

import ast
import base64
import json
import re
import sys
from pathlib import Path

import pytest
import yaml
from test_stage_1_library_contract import (
    CORPUS,
    NOT_YAML_PHRASES,
    REQUIRED_REFUSED_NOT_YAML,
    TYPE_WORDS,
    accepted,
    load,
    raw_bytes,
    refused,
    split_front_matter,
)

from skill_crib import front_matter, rules
from skill_crib.front_matter import MAX_SKILL_MD_BYTES, SkillRefused, SkillText, parse_skill_md

SRC = Path(front_matter.__file__).resolve().parent


def md(yaml_text: str, body: str = "Body\n") -> bytes:
    """A SKILL.md made of the YAML text between two delimiter lines."""
    return f"---\n{yaml_text}---\n{body}".encode("utf-8")


def refusal(data: bytes) -> SkillRefused:
    with pytest.raises(SkillRefused) as caught:
        parse_skill_md(data)
    return caught.value


# --------------------------------------------------------------------------
# The corpus
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path", accepted(), ids=lambda p: p.stem)
def test_every_accepted_example_parses_to_its_values(path: Path) -> None:
    example = load(path)
    data = raw_bytes(example)
    skill = parse_skill_md(data)
    assert isinstance(skill, SkillText)
    assert skill.name == example["name"]
    assert skill.description == example["description"]
    assert skill.body == data[example["body_offset"] :].decode("utf-8")
    assert skill.skill_bytes == len(data)


@pytest.mark.parametrize("path", refused(), ids=lambda p: p.stem)
def test_every_refused_example_is_refused_by_its_rule(path: Path) -> None:
    example = load(path)
    error = refusal(raw_bytes(example))
    assert error.rule == example["reason"]
    assert error.message == example["message"]


# --------------------------------------------------------------------------
# YAML 1.1 typing
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["yes", "on", "2026-10-19"])
def test_yaml_1_1_typing_makes_a_name_unavailable(value: str) -> None:
    error = refusal(md(f"name: {value}\ndescription: d\n"))
    assert error.rule == "front-matter.name-not-string"
    assert "put it in quotes" in error.message
    assert value not in error.message


def test_a_quoted_yes_is_the_string_yes() -> None:
    skill = parse_skill_md(md('name: "yes"\ndescription: d\n'))
    assert skill.name == "yes"


# --------------------------------------------------------------------------
# The loader
# --------------------------------------------------------------------------


def test_the_loader_is_the_pure_python_safe_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    used: list[type] = []
    real_load = yaml.load

    def spy(stream, Loader):  # noqa: N803 - PyYAML's own parameter name
        used.append(Loader)
        return real_load(stream, Loader=Loader)

    monkeypatch.setattr(yaml, "load", spy)
    parse_skill_md(md("name: a\ndescription: b\n"))
    assert len(used) == 1
    assert issubclass(used[0], yaml.SafeLoader)
    if hasattr(yaml, "CSafeLoader"):
        assert not issubclass(used[0], yaml.CSafeLoader)
    assert issubclass(front_matter.FrontMatterLoader, yaml.SafeLoader)


def test_a_yaml_error_message_names_the_line_and_no_stream() -> None:
    error = refusal(md("name: a\ndescription: b\nmetadata: *nowhere\n"))
    assert error.rule == "skill-md.not-yaml"
    assert error.message.endswith("(line 4, column 11)")
    assert "<unicode string>" not in error.message
    assert "nowhere" not in error.message
    assert "\\" not in error.message and "/" not in error.message
    assert len(error.message) <= 200


def test_deep_nesting_is_not_yaml_not_a_crash() -> None:
    depth = 100_000
    data = md("name: a\ndescription: b\nunknown: " + "[" * depth + "\n")
    assert len(data) <= MAX_SKILL_MD_BYTES
    error = refusal(data)
    assert error.rule == "skill-md.not-yaml"


@pytest.mark.parametrize("stem", REQUIRED_REFUSED_NOT_YAML)
def test_any_exception_from_the_load_call_is_not_yaml(stem: str) -> None:
    example = load(CORPUS / f"{stem}.json")
    if "5000-digit" in stem:
        # Task 3 review M4: the case assumes Python's default limit.
        assert sys.get_int_max_str_digits() == 4300
    assert refusal(raw_bytes(example)).rule == "skill-md.not-yaml"


@pytest.mark.parametrize("exception", [KeyError("k"), ZeroDivisionError("z"), OSError("o"), AssertionError("a")])
def test_whatever_the_load_call_raises_is_not_yaml(monkeypatch: pytest.MonkeyPatch, exception: Exception) -> None:
    def boom(stream, Loader):  # noqa: N803
        raise exception

    monkeypatch.setattr(yaml, "load", boom)
    error = refusal(md("name: a\ndescription: b\n"))
    assert error.rule == "skill-md.not-yaml"
    assert error.message.startswith("a value in the front matter could not be constructed")


@pytest.mark.parametrize("exception", [KeyboardInterrupt(), SystemExit(3)])
def test_exceptions_that_are_not_exceptions_pass_through(monkeypatch: pytest.MonkeyPatch, exception: BaseException) -> None:
    def boom(stream, Loader):  # noqa: N803
        raise exception

    monkeypatch.setattr(yaml, "load", boom)
    with pytest.raises(type(exception)):
        parse_skill_md(md("name: a\ndescription: b\n"))


LOAD_FAILURE_PHRASE = {
    "refused-not-yaml-reader-nul": NOT_YAML_PHRASES[0],
    "refused-not-yaml-scanner-tab-indent": NOT_YAML_PHRASES[1],
    "refused-not-yaml-parser-open-bracket": NOT_YAML_PHRASES[2],
    "refused-not-yaml-composer-undefined-alias": NOT_YAML_PHRASES[3],
    "refused-not-yaml-constructor-tag-with-path": NOT_YAML_PHRASES[4],
    "refused-not-yaml-value-error-impossible-date": NOT_YAML_PHRASES[7],
    "refused-not-yaml-value-error-5000-digit-integer": NOT_YAML_PHRASES[7],
    "refused-not-yaml-recursion-error-deep-nesting": NOT_YAML_PHRASES[6],
}
HAS_POSITION = {
    "refused-not-yaml-reader-nul",
    "refused-not-yaml-scanner-tab-indent",
    "refused-not-yaml-parser-open-bracket",
    "refused-not-yaml-composer-undefined-alias",
    "refused-not-yaml-constructor-tag-with-path",
}


@pytest.mark.parametrize("stem", REQUIRED_REFUSED_NOT_YAML)
def test_each_load_failure_message_is_its_fixed_phrase_and_location(stem: str) -> None:
    data = raw_bytes(load(CORPUS / f"{stem}.json"))
    message = refusal(data).message
    phrase = LOAD_FAILURE_PHRASE[stem]
    if stem in HAS_POSITION:
        assert re.fullmatch(re.escape(phrase) + r" \(line \d+, column \d+\)", message), message
    else:
        lines = data.decode("utf-8").split("\n")
        # the closing delimiter is the first later line that is exactly ---
        closing = next(number for number, line in enumerate(lines[1:], start=2) if line.rstrip("\r") == "---")
        assert message == f"{phrase} (in the front matter, lines 1\u2013{closing})"


def test_a_reader_error_position_is_counted_in_our_own_text() -> None:
    # U+2028 and a lone CR each end a line for PyYAML; CRLF counts once.
    text = "name: a\ndescription: b\u2028x: 1\rmore: 2\r\nbad: \x00\n"
    data = md(text)
    assert refusal(data).message.endswith("(line 6, column 6)")


def test_a_mark_in_the_second_line_of_the_yaml_is_file_line_three() -> None:
    error = refusal(md("name: a\n\tdescription: b\n"))
    assert error.rule == "skill-md.not-yaml"
    assert "(line 3, column 1)" in error.message


def contains_absolute_path(message: str) -> bool:
    return bool(re.search(r"(^|[\s(])(/|[A-Za-z]:[\\/]|\\\\)", message))


_KEY = r"(?:name|description)"
_TYPE = "(?:" + "|".join(re.escape(word) for word in TYPE_WORDS) + ")"
FIXED_SHAPES = tuple(
    re.compile(shape)
    for shape in (
        re.escape("SKILL.md is larger than 1 MiB (1048576 bytes)"),
        re.escape("SKILL.md starts with a byte-order mark; a byte-order mark is rejected, not stripped"),
        re.escape("SKILL.md is not valid UTF-8"),
        re.escape("SKILL.md has no front matter: its first line is not exactly ---"),
        re.escape("The front matter is not closed: no later line is exactly ---"),
        "(?:" + "|".join(re.escape(p) for p in NOT_YAML_PHRASES) + r") (?:\(line \d+, column \d+\)|\(in the front matter, lines 1–\d+\))",
        re.escape("The YAML front matter contains a cyclic merge key reference"),
        re.escape("The YAML front matter exceeds the merge expansion budget of 4096 pairs"),
        f"YAML read the front matter as {_TYPE}, not as a mapping of keys to values",
        f"The front matter has the key {_KEY} more than once; keep one",
        f"The front matter has no {_KEY} key",
        f"YAML read the value of {_KEY} as {_TYPE}; put it in quotes to make it text",
        f"The value of {_KEY} holds a code point of category Cs, which is not text",
        f"The value of {_KEY} has no visible character",
    )
)


@pytest.mark.parametrize("path", refused(), ids=lambda p: p.stem)
def test_no_load_failure_message_carries_input_or_a_path(path: Path) -> None:
    # Task 11's contains_absolute_path detector will be added to this test;
    # until then the local check below and the C:/ and private checks stand in.
    data = raw_bytes(load(path))
    message = refusal(data).message
    assert "C:/" not in message and "private" not in message
    assert not contains_absolute_path(message)
    # the whole message is one fixed shape: nothing of the input can be in it
    assert any(shape.fullmatch(message) for shape in FIXED_SHAPES), message


def test_an_exception_outside_the_load_call_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(front_matter_mapping):
        raise RuntimeError("defect")

    monkeypatch.setattr(rules, "check_front_matter_name", boom)
    with pytest.raises(RuntimeError):
        parse_skill_md(md("name: a\ndescription: b\n"))


def test_a_body_or_resource_cannot_carry_a_surrogate() -> None:
    data = b"---\nname: a\ndescription: b\n---\nbody \xed\xa0\x80 here\n"
    error = refusal(data)
    assert error.rule == "skill-md.not-utf8"


def test_lone_surrogates_in_values_follow_q19() -> None:
    name = refusal(md('name: "\\uD800"\ndescription: d\n'))
    assert name.rule == "front-matter.name-not-text"
    description = refusal(md('name: n\ndescription: "x\\uDFFF"\n'))
    assert description.rule == "front-matter.description-not-text"
    both = refusal(md('name: "\\uD800"\ndescription: "\\uDFFF"\n'))
    assert both.rule == "front-matter.name-not-text"


# --------------------------------------------------------------------------
# Duplicate keys (Q17, option c)
# --------------------------------------------------------------------------


def test_duplicate_keys_follow_q17() -> None:
    # a duplicated name or description is refused
    assert refusal(md("name: a\nname: b\ndescription: d\n")).rule == "skill-md.duplicate-key"
    assert refusal(md("name: a\ndescription: d\ndescription: e\n")).message == (
        "The front matter has the key description more than once; keep one"
    )
    # whatever spelling YAML resolves to the same string key
    assert refusal(md('name: a\n"name": b\ndescription: d\n')).rule == "skill-md.duplicate-key"
    # the finding comes after not-a-mapping and before name and description
    assert refusal(md("name: a\nname: b\n")).rule == "skill-md.duplicate-key"
    assert refusal(md("name: a\nname: b\ndescription: 5\n")).rule == "skill-md.duplicate-key"
    # a duplicate of any other key is accepted and the last value stands
    skill = parse_skill_md(md("name: a\ndescription: d\nother: 1\nother: 2\n"))
    assert (skill.name, skill.description) == ("a", "d")
    # a duplicate below the top level is accepted
    skill = parse_skill_md(md("name: a\ndescription: d\nmeta:\n  name: x\n  name: y\n"))
    assert skill.name == "a"
    # an explicit key beside a merged one is not a duplicate; the explicit one wins
    skill = parse_skill_md(
        md("base: &base\n  name: merged\n  description: merged-d\n<<: *base\nname: explicit\n")
    )
    assert (skill.name, skill.description) == ("explicit", "merged-d")
    # a duplicate inside the merged mapping is not on the top level
    skill = parse_skill_md(
        md("base: &base\n  name: one\n  name: two\n  description: d\n<<: *base\n")
    )
    assert skill.name == "two"
    # a failed load is still not-yaml, whatever the duplicates
    assert refusal(md("name: a\nname: b\nx: [\n")).rule == "skill-md.not-yaml"
    # a list holding repeated mappings is not a mapping
    assert refusal(md("- name: a\n- name: a\n")).rule == "skill-md.not-a-mapping"


def test_the_loader_records_and_does_not_raise() -> None:
    # a raise inside the load call would be not-yaml
    assert refusal(md("name: a\nname: b\ndescription: d\n")).rule != "skill-md.not-yaml"


# --------------------------------------------------------------------------
# Size, messages, imports
# --------------------------------------------------------------------------


def test_the_size_check_reads_the_limit_and_not_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    assert MAX_SKILL_MD_BYTES == 1_048_576
    data = md("name: a\ndescription: b\n")
    monkeypatch.setattr(front_matter, "MAX_SKILL_MD_BYTES", len(data))
    assert parse_skill_md(data).name == "a"
    monkeypatch.setattr(front_matter, "MAX_SKILL_MD_BYTES", len(data) - 1)
    assert refusal(data).rule == "skill-md.too-large"
    monkeypatch.setattr(front_matter, "MAX_SKILL_MD_BYTES", MAX_SKILL_MD_BYTES)
    assert parse_skill_md(data).skill_bytes == len(data)
    # size comes first, before the byte-order mark
    assert refusal(b"\xef\xbb\xbf" + b"x" * (MAX_SKILL_MD_BYTES)).rule == "skill-md.too-large"


def test_a_refusal_message_carries_no_path_and_no_long_value() -> None:
    marker = "ZZ-UNIQUE-VALUE-" * 20
    cases = [
        md(f"name: [{marker}]\ndescription: d\n"),
        md(f"description: d\nname: {{{marker}: 1}}\n"),
        md(f"- {marker}\n"),
        md(f"{marker}\n"),
        md(f"name: a\ndescription: b\nx: !<C:/example/{marker}> v\n"),
        md(f"name: a\ndescription: b\nx: *{marker}\n"),
        md(f"name: a\nname: {marker}\ndescription: d\n"),
        md(f"name: '{marker}'\ndescription: \"\u200b\"\n"),
    ]
    for data in cases:
        error = refusal(data)
        assert "ZZ-UNIQUE" not in error.message
        assert "C:/" not in error.message and "example" not in error.message
        assert len(error.message) <= 200
        assert not error.message.endswith(".")
    assert str(refusal(cases[0])) != ""


def test_a_refusal_carries_its_rule_and_message() -> None:
    error = SkillRefused("skill-md.bom", "text")
    assert (error.rule, error.message) == ("skill-md.bom", "text")


def test_only_front_matter_imports_yaml() -> None:
    importers = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            if any(name == "yaml" or name.startswith("yaml.") for name in names):
                importers.append(path.name)
    assert sorted(set(importers)) == ["front_matter.py"]


def test_the_delimiter_split_agrees_with_the_corpus_helper() -> None:
    for path in accepted():
        example = load(path)
        verdict = split_front_matter(raw_bytes(example))
        assert verdict[0] == "ok"
        assert parse_skill_md(raw_bytes(example)).body == raw_bytes(example)[verdict[2] :].decode("utf-8")


@pytest.mark.parametrize(
    ("value", "word"),
    [
        ("2026-10-19 10:00:00", "a date and time"),
        ("{a: 1}", "a mapping"),
        ("!!set {a, b}", "a set"),
        ("!!binary aGk=", "binary data"),
    ],
)
def test_the_remaining_type_words(value: str, word: str) -> None:
    error = refusal(md(f"name: {value}\ndescription: d\n"))
    assert error.rule == "front-matter.name-not-string"
    assert error.message == f"YAML read the value of name as {word}; put it in quotes to make it text"


def test_any_other_type_is_a_value_that_is_not_text() -> None:
    # SafeLoader builds no other type from a str, so the default is checked directly.
    assert front_matter._type_word(1j) == "a value that is not text"


def test_a_set_root_with_a_repeated_name_is_not_a_mapping() -> None:
    error = refusal(md("!!set {name, name}\n"))
    assert error.rule == "skill-md.not-a-mapping"
    assert "a set" in error.message


def test_a_closing_line_ending_in_a_lone_cr_at_the_end_of_the_file_is_unclosed() -> None:
    data = b"---\nname: a\ndescription: b\n---\r"
    assert refusal(data).rule == "skill-md.unclosed-front-matter"


def test_base64_of_the_corpus_is_what_is_parsed() -> None:
    example = load(CORPUS / "accepted-plain-values-lf.json")
    assert base64.b64decode(example["text_base64"]) == raw_bytes(example)


def test_cyclic_merge_canonical_is_refused() -> None:
    nested = "{<<: [*a, *a]}"
    for index in reversed(range(1, 12)):
        nested = "{<<: [&n" + str(index) + " " + nested + ", *n" + str(index) + "]}"
    canonical = "a: &a {<<: [&n0 " + nested + ", *n0], x: 1}\n"
    assert len(canonical.encode("utf-8")) == 235
    indented = "\n".join("  " + line for line in canonical.splitlines())
    data = (
        "---\n"
        "name: test-cyclic-skill\n"
        "description: Valid description containing cyclic merge metadata\n"
        "metadata:\n"
        f"{indented}\n"
        "---\n"
        "Body\n"
    ).encode("utf-8")
    error = refusal(data)
    assert error.rule == "skill-md.cyclic-merge"
    assert error.message == "The YAML front matter contains a cyclic merge key reference"


def test_compact_dag_exceeds_merge_budget() -> None:
    lines = ["a0: &a0 {x: 1}"]
    for index in range(1, 13):
        lines.append(f"a{index}: &a{index} {{<<: [*a{index - 1}, *a{index - 1}]}}")
    dag = "\n".join(lines) + "\n"
    indented = "\n".join("  " + line for line in dag.splitlines())
    data = (
        "---\n"
        "name: test-dag-skill\n"
        "description: Valid description containing dag merge metadata\n"
        "metadata:\n"
        f"{indented}\n"
        "---\n"
        "Body\n"
    ).encode("utf-8")
    error = refusal(data)
    assert error.rule == "skill-md.yaml-budget-exceeded"
    assert error.message == "The YAML front matter exceeds the merge expansion budget of 4096 pairs"


def test_merge_budget_exact_boundary() -> None:
    # Exactly 4096 copied pairs is accepted
    base_pairs_4096 = "\n".join(f"  k{i}: {i}" for i in range(4096))
    text_4096 = f"name: ok-boundary\ndescription: d\nbase: &base\n{base_pairs_4096}\ntarget:\n  <<: *base\n"
    skill = parse_skill_md(md(text_4096))
    assert skill.name == "ok-boundary"

    # 4097 copied pairs is refused
    base_pairs_4097 = "\n".join(f"  k{i}: {i}" for i in range(4097))
    text_4097 = f"name: bad-boundary\ndescription: d\nbase: &base\n{base_pairs_4097}\ntarget:\n  <<: *base\n"
    error = refusal(md(text_4097))
    assert error.rule == "skill-md.yaml-budget-exceeded"
    assert error.message == "The YAML front matter exceeds the merge expansion budget of 4096 pairs"


def test_merge_budget_counts_all_sites_and_repeated_sources() -> None:
    # 2 sites of 2000 pairs each = 4000 pairs (within budget)
    base_pairs_2000 = "\n".join(f"  k{i}: {i}" for i in range(2000))
    text_within = (
        f"name: sites-ok\ndescription: d\nbase: &base\n{base_pairs_2000}\n"
        "s1:\n  <<: *base\n"
        "s2:\n  <<: *base\n"
    )
    assert parse_skill_md(md(text_within)).name == "sites-ok"

    # 3 sites of 1500 pairs each = 4500 pairs (exceeds budget)
    base_pairs_1500 = "\n".join(f"  k{i}: {i}" for i in range(1500))
    text_over = (
        f"name: sites-over\ndescription: d\nbase: &base\n{base_pairs_1500}\n"
        "s1:\n  <<: *base\n"
        "s2:\n  <<: *base\n"
        "s3:\n  <<: *base\n"
    )
    err = refusal(md(text_over))
    assert err.rule == "skill-md.yaml-budget-exceeded"

    # Repeated source in sequence: <<: [*base, *base]
    # base has 2049 pairs, merged twice = 4098 pairs -> exceeds budget
    base_pairs_2049 = "\n".join(f"  k{i}: {i}" for i in range(2049))
    text_repeated = (
        f"name: repeated-over\ndescription: d\nbase: &base\n{base_pairs_2049}\n"
        "target:\n  <<: [*base, *base]\n"
    )
    err_rep = refusal(md(text_repeated))
    assert err_rep.rule == "skill-md.yaml-budget-exceeded"


def test_own_pairs_do_not_spend_merge_budget() -> None:
    # More than 4096 own key-value pairs without merges must be accepted
    own_pairs = "\n".join(f"k{i}: {i}" for i in range(4500))
    text = f"name: many-own-pairs\ndescription: d\n{own_pairs}\n"
    skill = parse_skill_md(md(text))
    assert skill.name == "many-own-pairs"


def test_shared_merge_sequence_is_walked_once_per_graph_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    visits = 0

    class CountedSources(list):
        def __iter__(self):
            nonlocal visits
            for source in super().__iter__():
                visits += 1
                yield source

    compose_sequence = yaml.SafeLoader.compose_sequence_node

    def watch_sequence(loader, anchor):
        node = compose_sequence(loader, anchor)
        if anchor == "sources":
            node.value = CountedSources(node.value)
        return node

    monkeypatch.setattr(yaml.SafeLoader, "compose_sequence_node", watch_sequence)
    sequence = ", ".join(["*base"] * 100)
    sites = "".join(f"site{i}: {{<<: *sources}}\n" for i in range(100))
    data = md(f"name: shared\ndescription: d\nbase: &base {{x: 1}}\nsources: &sources [{sequence}]\n{sites}")

    err = refusal(data)
    assert err.rule == "skill-md.yaml-budget-exceeded"
    assert 100 <= visits <= 200


def test_shared_merge_sequence_charges_at_each_reference() -> None:
    sequence = ", ".join(["*base"] * 2048)
    text = (
        f"name: shared\ndescription: d\nbase: &base {{x: 1}}\nsources: &sources [{sequence}]\n"
        "first: {<<: *sources}\nsecond: {<<: *sources}\n"
    )

    assert parse_skill_md(md(text)).name == "shared"
    assert refusal(md(text + "extra: {<<: *base}\n")).rule == "skill-md.yaml-budget-exceeded"


def test_merge_budget_resets_for_each_parse() -> None:
    base_pairs = "\n".join(f"  k{i}: {i}" for i in range(4096))
    text = f"name: reset-test\ndescription: d\nbase: &base\n{base_pairs}\ntarget:\n  <<: *base\n"
    doc = md(text)
    skill1 = parse_skill_md(doc)
    skill2 = parse_skill_md(doc)
    assert skill1.name == "reset-test"
    assert skill2.name == "reset-test"


@pytest.mark.parametrize(
    ("fields", "description"),
    [
        ("<<: [*one, *two]\n", "first source"),
        ("<<: [*two, *one]\n", "second source"),
        ("description: explicit\n<<: [*one, *two]\n", "explicit"),
        ("<<: *one\n<<: *two\n", "second source"),
        ("<<: [*one, *one, *two]\n", "first source"),
    ],
)
def test_merge_precedence_is_stable_across_pyyaml_versions(fields: str, description: str) -> None:
    text = (
        "name: merge-precedence\nbase_one: &one {description: first source}\n"
        "base_two: &two {description: second source}\n" + fields
    )

    assert parse_skill_md(md(text)).description == description


def test_a_chain_of_600_merges_supplies_the_root_description() -> None:
    links = "".join(f"link{i}: &m{i} {{<<: *m{i - 1}}}\n" for i in range(1, 600))
    # The root merge runs before any source has been flattened. Each link copies one pair.
    text = f"name: chain\nbase: &m0 {{description: inherited}}\n{links}<<: *m599\n"

    assert parse_skill_md(md(text)).description == "inherited"


def test_precheck_matches_front_matter_loader_copying() -> None:
    import random

    dags = [
        # Simple
        "base: &base\n  x: 1\n  y: 2\ntarget:\n  <<: *base\n",
        # Sequence
        "b1: &b1\n  x: 1\nb2: &b2\n  y: 2\ntarget:\n  <<: [*b1, *b2]\n",
        # Wide
        "base: &base\n  k: 1\n" + "\n".join(f"t{i}:\n  <<: *base" for i in range(10)) + "\n",
        # Chain
        "a: &a\n  x: 1\nb: &b\n  <<: *a\n  y: 2\nc: &c\n  <<: *b\n  z: 3\n",
        # Doubling 5
        "\n".join(["a0: &a0\n  x: 1"] + [f"a{i}: &a{i}\n  <<: [*a{i-1}, *a{i-1}]" for i in range(1, 6)]) + "\n",
    ]

    rng = random.Random(42)
    rand_lines = []
    for i in range(15):
        if i == 0:
            rand_lines.append(f"n{i}: &n{i} {{v0: 0}}")
        else:
            prevs = [f"*n{j}" for j in rng.sample(range(i), min(i, rng.randint(0, 3)))]
            own = f"v{i}: {i}"
            if not prevs:
                rand_lines.append(f"n{i}: &n{i} {{{own}}}")
            elif len(prevs) == 1:
                rand_lines.append(f"n{i}: &n{i} {{<<: {prevs[0]}, {own}}}")
            else:
                rand_lines.append(f"n{i}: &n{i} {{<<: [{', '.join(prevs)}], {own}}}")
    dags.append("\n".join(rand_lines) + "\n")

    class _ObservingLoader(front_matter.FrontMatterLoader):
        def __init__(self, stream):
            super().__init__(stream)
            self.copied_count = 0

        def _flatten_pairs(self, node):
            own_non_merge = sum(1 for k, _ in node.value if k.tag != "tag:yaml.org,2002:merge")
            yield from super()._flatten_pairs(node)
            self.copied_count += len(node.value) - own_non_merge

    for yaml_text in dags:
        loader_pre = yaml.SafeLoader(yaml_text)
        try:
            node_pre = loader_pre.get_single_node()
        finally:
            loader_pre.dispose()
        has_cycle, pre_copied = front_matter._analyze_merge_graph(node_pre, 4096)
        assert not has_cycle

        loader_real = _ObservingLoader(yaml_text)
        try:
            node_real = loader_real.get_single_node()
            loader_real.construct_document(node_real)
            actual_copied = loader_real.copied_count
        finally:
            loader_real.dispose()

        assert pre_copied == actual_copied


def test_merge_check_is_iterative_and_saturates() -> None:
    nodes = [
        yaml.MappingNode(
            tag="tag:yaml.org,2002:map",
            value=[(yaml.ScalarNode("tag:yaml.org,2002:str", "x"), yaml.ScalarNode("tag:yaml.org,2002:int", "1"))],
        )
    ]
    merge_scalar = yaml.ScalarNode("tag:yaml.org,2002:merge", "<<")
    for _ in range(1, 5000):
        prev = nodes[-1]
        node = yaml.MappingNode(tag="tag:yaml.org,2002:map", value=[(merge_scalar, prev)])
        nodes.append(node)
    root = nodes[-1]
    has_cycle, copied = front_matter._analyze_merge_graph(root, 4096)
    assert not has_cycle
    assert copied == 4097


def test_construction_tripwire_on_refusals(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    real_construct = yaml.SafeLoader.construct_document

    def tripwire(self, node):
        calls.append(node)
        return real_construct(self, node)

    monkeypatch.setattr(yaml.SafeLoader, "construct_document", tripwire)

    nested = "{<<: [*a, *a]}"
    for index in reversed(range(1, 12)):
        nested = "{<<: [&n" + str(index) + " " + nested + ", *n" + str(index) + "]}"
    canonical = "a: &a {<<: [&n0 " + nested + ", *n0], x: 1}\n"
    indented = "\n".join("  " + line for line in canonical.splitlines())
    cyclic_doc = md(f"name: c\ndescription: d\nmetadata:\n{indented}\n")
    calls.clear()
    refusal(cyclic_doc)
    assert len(calls) == 0

    lines = ["a0: &a0 {x: 1}"]
    for index in range(1, 13):
        lines.append(f"a{index}: &a{index} {{<<: [*a{index - 1}, *a{index - 1}]}}")
    dag_doc = md("name: d\ndescription: d\nmetadata:\n" + "\n".join("  " + line for line in lines) + "\n")
    calls.clear()
    refusal(dag_doc)
    assert len(calls) == 0

    valid_doc = md("name: ok\ndescription: d\n")
    calls.clear()
    skill = parse_skill_md(valid_doc)
    assert skill.name == "ok"
    assert len(calls) == 1


def test_precedence_compose_undefined_alias_before_cycle() -> None:
    data = md("name: a\ndescription: d\na: &a {<<: [*a, *missing]}\n")
    err = refusal(data)
    assert err.rule == "skill-md.not-yaml"
    assert "anchor or alias" in err.message


def test_precedence_cycle_before_budget_exceeded() -> None:
    lines = ["a0: &a0 {x: 1}"]
    for index in range(1, 13):
        lines.append(f"a{index}: &a{index} {{<<: [*a{index - 1}, *a{index - 1}]}}")
    lines.append("c: &c {<<: *c}")
    data = md("name: a\ndescription: d\n" + "\n".join(lines) + "\n")
    err = refusal(data)
    assert err.rule == "skill-md.cyclic-merge"


def test_precedence_cycle_before_constructor_tag() -> None:
    data = md("name: a\ndescription: d\na: &a {<<: *a, tag: !custom val}\n")
    err = refusal(data)
    assert err.rule == "skill-md.cyclic-merge"


def test_precedence_cycle_before_duplicate_keys() -> None:
    data = md("name: one\nname: two\ndescription: d\na: &a {<<: *a}\n")
    err = refusal(data)
    assert err.rule == "skill-md.cyclic-merge"


def test_precedence_budget_exceeded_before_constructor_tag() -> None:
    lines = ["a0: &a0 {x: 1}"]
    for index in range(1, 13):
        lines.append(f"a{index}: &a{index} {{<<: [*a{index - 1}, *a{index - 1}]}}")
    lines.append("tag: !custom val")
    data = md("name: a\ndescription: d\n" + "\n".join(lines) + "\n")
    err = refusal(data)
    assert err.rule == "skill-md.yaml-budget-exceeded"


def test_precedence_budget_exceeded_before_not_a_mapping_list_root() -> None:
    lines = ["- &a0 {x: 1}"]
    for index in range(1, 13):
        lines.append(f"- &a{index} {{<<: [*a{index - 1}, *a{index - 1}]}}")
    data = md("\n".join(lines) + "\n")
    err = refusal(data)
    assert err.rule == "skill-md.yaml-budget-exceeded"


def test_invalid_merge_scalar_or_sequence_member_fails_construction() -> None:
    data_scalar = md("name: a\ndescription: d\ntgt:\n  <<: 123\n")
    err1 = refusal(data_scalar)
    assert err1.rule == "skill-md.not-yaml"

    data_seq = md("name: a\ndescription: d\ntgt:\n  <<: [1, 2]\n")
    err2 = refusal(data_seq)
    assert err2.rule == "skill-md.not-yaml"


def test_self_and_mutual_merge_cycles_refused() -> None:
    err_self = refusal(md("name: a\ndescription: d\na: &a\n  <<: *a\n"))
    assert err_self.rule == "skill-md.cyclic-merge"

    err_mutual = refusal(md("name: a\ndescription: d\na: &a {<<: &b {<<: *a}}\n"))
    assert err_mutual.rule == "skill-md.cyclic-merge"


def test_recursive_ordinary_aliases_in_values_accepted() -> None:
    data = md("name: ok\ndescription: d\nmeta: &m\n  self: *m\n")
    skill = parse_skill_md(data)
    assert skill.name == "ok"

    seq_data = md("name: ok-seq\ndescription: d\nmeta: &s [*s]\n")
    skill_seq = parse_skill_md(seq_data)
    assert skill_seq.name == "ok-seq"


def test_quoted_merge_key_is_ordinary_string_key() -> None:
    data = md('name: ok\ndescription: d\nbase: &base {x: 1}\n"<<": *base\n')
    skill = parse_skill_md(data)
    assert skill.name == "ok"


def test_compact_merge_expansion_fixture_is_refused_as_cycle() -> None:
    nested = "{<<: [*a, *a]}"
    for index in reversed(range(1, 12)):
        nested = "{<<: [&n" + str(index) + " " + nested + ", *n" + str(index) + "]}"
    canonical = "a: &a {<<: [&n0 " + nested + ", *n0], x: 1}\n"
    assert len(canonical.encode("utf-8")) == 235

    indented = "\n".join("  " + line for line in canonical.splitlines())
    err = refusal(md(f"name: a\ndescription: d\nmetadata:\n{indented}\n"))
    assert err.rule == "skill-md.cyclic-merge"


def test_checker_defect_escapes_parse_without_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = KeyError("injected-checker-defect")
    constructed = []
    real_construct = yaml.SafeLoader.construct_document

    def failing_analyze(node, budget):
        raise sentinel

    def tripwire(self, node):
        constructed.append(node)
        return real_construct(self, node)

    monkeypatch.setattr(front_matter, "_analyze_merge_graph", failing_analyze)
    monkeypatch.setattr(yaml.SafeLoader, "construct_document", tripwire)

    valid_doc = md("name: ok\ndescription: d\n")
    with pytest.raises(KeyError) as exc_info:
        parse_skill_md(valid_doc)

    assert exc_info.value is sentinel
    assert len(constructed) == 0
