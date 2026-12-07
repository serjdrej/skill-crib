"""Stage 1, Task 3: the library contract, as text and as a corpus of SKILL.md texts.

The rules live in docs/contracts.md ("The library", "The MCP surface"); the
corpus in contracts/examples/front-matter-text/ holds the bytes of SKILL.md
files, stored as base64 inside JSON so that they are exact on every checkout.
This file checks what can be checked without a YAML parser (PyYAML is a runtime
dependency from Task 6 on): the delimiter rules, the shape of every example, the
fixed messages, and that the contract states each rule.
"""

import base64
import json
import re
from pathlib import Path

import jsonschema
import pytest
from test_contracts import CONTRACTS, validator
from test_cross_schema_rules import rules

CORPUS = CONTRACTS / "examples" / "front-matter-text"
DOCS = CONTRACTS.parent / "docs" / "contracts.md"
MCP_SCHEMA = CONTRACTS / "mcp-tools.schema.json"

SIZE_LIMIT = 1_048_576

# The stable refusal identifiers ("The library", Reading a SKILL.md).
SKILL_MD_IDS = (
    "skill-md.too-large",
    "skill-md.bom",
    "skill-md.not-utf8",
    "skill-md.no-front-matter",
    "skill-md.unclosed-front-matter",
    "skill-md.not-yaml",
    "skill-md.cyclic-merge",
    "skill-md.yaml-budget-exceeded",
    "skill-md.not-a-mapping",
    "skill-md.duplicate-key",
)
FIELD_IDS = tuple(
    f"front-matter.{key}-{kind}"
    for key in ("name", "description")
    for kind in ("missing", "not-string", "not-text", "blank")
)
KNOWN_RULES = SKILL_MD_IDS + FIELD_IDS

# Reasons decided by the bytes and the delimiters alone.
DELIMITER_LEVEL = SKILL_MD_IDS[:5]

NOT_YAML_PHRASES = (
    "the front matter contains a character YAML does not allow",
    "the front matter could not be read as YAML tokens",
    "the front matter's YAML structure is malformed or incomplete",
    "the front matter uses an anchor or alias that YAML cannot resolve",
    "the front matter holds a tag or value the safe loader does not construct",
    "the front matter is not valid YAML",
    "the front matter is nested too deeply",
    "a value in the front matter could not be constructed (for example an impossible date or an oversized number)",
)
TYPE_WORDS = (
    "a boolean",
    "a whole number",
    "a decimal number",
    "an empty value",
    "a date and time",
    "a date",
    "a list",
    "a mapping",
    "a set",
    "binary data",
    "text",
    "a value that is not text",
)

REQUIRED_ACCEPTED = (
    "accepted-plain-values-lf",
    "accepted-plain-values-crlf",
    "accepted-single-quoted-values",
    "accepted-double-quoted-values",
    "accepted-literal-block-description",
    "accepted-folded-block-description",
    "accepted-crlf-literal-block-description",
    "accepted-unknown-key-nested-mapping-and-block-list",
    "accepted-comment-line",
    "accepted-cyrillic-name",
    "accepted-no-body",
    "accepted-closing-delimiter-at-end-of-file",
    "accepted-body-with-a-delimiter-line",
    "accepted-duplicate-unknown-key",
    "accepted-explicit-name-beside-merged-name",
    "accepted-astral-name",
)
REQUIRED_REFUSED_NAME_NOT_STRING = (
    "refused-name-not-string-yes",
    "refused-name-not-string-on",
    "refused-name-not-string-date",
    "refused-name-not-string-float",
    "refused-name-not-string-tilde",
    "refused-name-not-string-empty",
    "refused-name-not-string-list",
)
REQUIRED_REFUSED_NOT_YAML = (
    "refused-not-yaml-reader-nul",
    "refused-not-yaml-scanner-tab-indent",
    "refused-not-yaml-parser-open-bracket",
    "refused-not-yaml-composer-undefined-alias",
    "refused-not-yaml-constructor-tag-with-path",
    "refused-not-yaml-value-error-impossible-date",
    "refused-not-yaml-value-error-5000-digit-integer",
    "refused-not-yaml-recursion-error-deep-nesting",
)


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def accepted() -> list[Path]:
    return sorted(CORPUS.glob("accepted-*.json"))


def refused() -> list[Path]:
    return sorted(CORPUS.glob("refused-*.json"))


def raw_bytes(example: dict) -> bytes:
    return base64.b64decode(example["text_base64"], validate=True)


def split_front_matter(raw: bytes):
    """The size, byte-order mark, UTF-8 and delimiter rules of "Reading a
    SKILL.md", in their order. Returns ("refused", id) or ("ok", yaml_text,
    body_offset), with body_offset in bytes."""
    if len(raw) > SIZE_LIMIT:
        return "refused", "skill-md.too-large"
    if raw.startswith(b"\xef\xbb\xbf"):
        return "refused", "skill-md.bom"
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return "refused", "skill-md.not-utf8"
    # A line ends at LF (CRLF included); a lone CR ends no line here.
    lines = re.findall(rb"[^\n]*\n|[^\n]+", raw)
    if not lines or lines[0] not in (b"---\n", b"---\r\n"):
        return "refused", "skill-md.no-front-matter"
    offset = len(lines[0])
    for number, line in enumerate(lines[1:], start=1):
        offset += len(line)
        if line in (b"---\n", b"---\r\n", b"---"):
            return "ok", b"".join(lines[1:number]).decode("utf-8"), offset
    return "refused", "skill-md.unclosed-front-matter"


def docs_text() -> str:
    return DOCS.read_text(encoding="utf-8")


def flat_docs() -> str:
    return " ".join(docs_text().split())


def message_templates() -> dict[str, str]:
    """The message column of the table in "Reading a SKILL.md", by identifier
    (a K in a `front-matter.K-...` row stands for name or description)."""
    templates: dict[str, str] = {}
    for line in docs_text().splitlines():
        row = re.fullmatch(r"\| `([a-z0-9.\-K]+)` \| `(.*)` \|", line)
        if row:
            templates[row.group(1)] = row.group(2)
    return templates


def stated(reason: str) -> bool:
    """The identifier is written in the contract: whole, or with K for name or description."""
    docs = docs_text()
    if reason.startswith("front-matter."):
        return reason.replace("name", "K", 1).replace("description", "K", 1) in docs
    return f"`{reason}`" in docs


def expected_message(reason: str, templates: dict[str, str]) -> str | None:
    if reason in templates:
        return templates[reason]
    for key in ("name", "description"):
        if reason.startswith(f"front-matter.{key}-"):
            return templates[reason.replace(key, "K", 1)].replace("K", key)
    return None


# --------------------------------------------------------------------------
# The corpus
# --------------------------------------------------------------------------


def test_the_corpus_has_examples_of_both_kinds() -> None:
    assert accepted() and refused()
    names = {p.stem for p in accepted()} | {p.stem for p in refused()}
    for name in REQUIRED_ACCEPTED + REQUIRED_REFUSED_NAME_NOT_STRING + REQUIRED_REFUSED_NOT_YAML:
        assert name in names, f"{name} is required by the plan's corpus list"


@pytest.mark.parametrize("path", refused(), ids=lambda p: p.stem)
def test_every_front_matter_text_example_names_a_known_rule(path: Path) -> None:
    example = load(path)
    assert sorted(example) == ["message", "reason", "text_base64"], path.name
    reason = example["reason"]
    assert reason in KNOWN_RULES, f"{path.name}: {reason!r} is not a rule of the contract"
    assert stated(reason), f"{reason} is not stated in the contract"
    message = example["message"]
    assert isinstance(message, str) and 0 < len(message) <= 200, path.name
    assert not message.endswith("."), "a message ends without a full stop"
    assert not re.search(r"(^|[\s(])(/|[A-Za-z]:[\\/]|\\\\)", message), f"{path.name}: an absolute path in the message"
    assert "C:/example" not in message

    raw = raw_bytes(example)
    if reason in DELIMITER_LEVEL:
        assert split_front_matter(raw) == ("refused", reason), path.name
    else:
        assert split_front_matter(raw)[0] == "ok", f"{path.name}: refused earlier than {reason}"

    templates = message_templates()
    wanted = expected_message(reason, templates)
    if reason == "skill-md.duplicate-key":
        assert message in (wanted.replace("K", "name"), wanted.replace("K", "description")), path.name
    elif reason == "skill-md.not-yaml":
        phrase, _, location = message.rpartition(" (")
        assert phrase in NOT_YAML_PHRASES, path.name
        assert re.fullmatch(r"(line \d+, column \d+|in the front matter, lines 1–\d+)\)", location), path.name
    elif reason in ("skill-md.not-a-mapping",) or reason.endswith("-not-string"):
        assert wanted is not None and "T" in wanted
        head, tail = wanted.split("T", 1)
        if reason.endswith("-not-string"):
            head = head.replace("K", reason.split(".")[1].split("-")[0])
        assert message.startswith(head) and message.endswith(tail), path.name
        assert message[len(head) : len(message) - len(tail)] in TYPE_WORDS, path.name
    else:
        assert message == wanted, f"{path.name}: {message!r} is not the contract's {wanted!r}"


def test_every_rule_has_a_refused_example() -> None:
    seen = {load(p)["reason"] for p in refused()}
    assert set(KNOWN_RULES) <= seen, sorted(set(KNOWN_RULES) - seen)
    assert seen <= set(KNOWN_RULES)


def test_the_rule_identifiers_are_stated_in_the_contract() -> None:
    docs = docs_text()
    for identifier in SKILL_MD_IDS:
        assert f"`{identifier}`" in docs, identifier
    for identifier in FIELD_IDS:
        assert stated(identifier), identifier
    assert rules.FRONT_MATTER_NAME == "front-matter.name-blank"
    assert rules.FRONT_MATTER_DESCRIPTION == "front-matter.description-blank"


@pytest.mark.parametrize("path", accepted(), ids=lambda p: p.stem)
def test_accepted_examples_carry_what_the_schema_requires(path: Path) -> None:
    example = load(path)
    assert sorted(example) == ["body_offset", "description", "name", "text_base64"], path.name
    parsed = {"name": example["name"], "description": example["description"]}
    validator(CONTRACTS / "front-matter.schema.json").validate(parsed)
    assert rules.violations("front-matter", parsed) == [], path.name
    for value in parsed.values():
        assert not any(0xD800 <= ord(c) <= 0xDFFF for c in value), "a lone surrogate is not text"
    raw = raw_bytes(example)
    verdict = split_front_matter(raw)
    assert verdict[0] == "ok", f"{path.name}: {verdict}"
    assert verdict[2] == example["body_offset"], path.name
    assert isinstance(example["body_offset"], int) and not isinstance(example["body_offset"], bool)
    raw[example["body_offset"] :].decode("utf-8")


def test_the_schema_refuses_a_blank_and_a_not_string_value_as_the_corpus_does() -> None:
    schema_validator = validator(CONTRACTS / "front-matter.schema.json")
    with pytest.raises(jsonschema.ValidationError):
        schema_validator.validate({"name": "\u200b", "description": "d"})
    with pytest.raises(jsonschema.ValidationError):
        schema_validator.validate({"name": True, "description": "d"})


# --------------------------------------------------------------------------
# The contract text
# --------------------------------------------------------------------------

RULE_ANCHORS = (
    # (a) 1 "Parsable"
    "yaml.SafeLoader",
    "never used",
    "any exception raised by the load call",
    "No text from the input, and no text from PyYAML's `problem`, `context` or `str(error)`",
    "YAML 1.1 typing",
    "The result must be a mapping.",
    # (a) 2 line endings and the body
    "The server never rewrites line endings.",
    # (a) 3 discovery
    "never descends through a directory symlink or a junction",
    "A scan error is never an empty result",
    # (a) 4 start-up diagnostics
    "skill-crib: <kind>: <relative path escaped>: <reason>",
    "`unreadable-directory`",
    # (a) 5 search
    "case-folded with `str.casefold()`",
    "2 for each distinct query term found in the name",
    # (a) 6 outline and section
    "without that last line's line break",
    "A *fence* is opened by a run of three or more backticks",
    "N sections, B B of body.",
    # (a) 7 and 8
    "4096",
    ".markdown",
    # (a) 9 test files
    "conftest.py",
    "`test_*.py` or `*_test.py`",
    # (a) 10 resource reading
    "Phase 1, containment.",
    "nothing else is examined",
    "Only phase 2 opens or reads a file",
    # (a) 11
    "every file the listing found but could not `stat` or open",
)

AMENDMENT_ANCHORS = (
    # Q1
    "skill-crib: search: <reason>",
    # Q2
    "answers `library_unavailable` on each call",
    # Q3
    "any path that passes through a dotted component",
    # Q4
    "Every unavailable skill is reported",
    # Q8
    "The `auto` threshold is 4096 bytes of body",
    # Q12
    "an inner skill directory and everything below it",
    # Q13
    "or is not valid UTF-8",
    # Q14
    "A body over it with no heading is returned in full",
    # Q15
    "`sub/../reference.md` is `reference.md`",
    # Q16
    "A name no result can carry is never listed, never counted and never served",
    # Q17
    "before merge keys",
    # Q18
    "`unknown_section` also answers a heading carried by more than one section; it is not a separate check and keeps its place in each order.",
    # Q19
    "is not text",
    "`front-matter.name-not-text`",
    "A path holding a code point of category Cs",
    "is treated as outside the grammar too; the schema pattern cannot express it",
    # Fix round 1
    "*holds a `SKILL.md`* when its entry named exactly `SKILL.md`",
    "judged by `lstat` alone, a regular file or a link",
    "A `SKILL.md` that is a link makes its directory a skill",
    "`read_skill_resource` answers `resource_outside_skill` for it",
    "is settled: the owner confirmed it on 2026-10-20",
    "at or below that directory is answered `unreadable_skill`",
    "A directory at or above this skill could not be listed, so the skill cannot be found or read",
    "`SKILL.md is a link that leaves its skill directory`",
    "`SKILL.md could not be read`",
    "Over 4096 B of body, so this is the outline; pass mode=\"full\" for the whole text.",
    "one line for each colliding identifier",
    "`sys.get_int_max_str_digits()` (4300)",
    "believed unreachable from `SafeLoader` on a `str`",
)


@pytest.mark.parametrize("anchor", RULE_ANCHORS)
def test_the_contract_states_each_stage_1_library_rule(anchor: str) -> None:
    assert anchor in flat_docs(), anchor


@pytest.mark.parametrize("anchor", AMENDMENT_ANCHORS)
def test_the_contract_states_each_approved_amendment(anchor: str) -> None:
    assert anchor in flat_docs(), anchor


def test_stage_2_closes_the_library_key_gap() -> None:
    docs = flat_docs()
    assert "14. **Closed by Stage 2 (Q20).**" in docs
    assert "os.path.realpath(os.fspath(path), strict=False)" in docs
    export = json.loads((CONTRACTS / "export.schema.json").read_text(encoding="utf-8"))
    key = export["$defs"]["library_record"]["properties"]["key"]
    assert "docs/contracts.md#the-state-root-and-library-key" in key["description"]


def test_stage_2_closes_index_and_language_pack_gaps() -> None:
    docs = flat_docs()
    assert "**U12. Closed by Q21.**" in docs
    assert "**U13. Closed by Stage 1 and Q22–Q23.**" in docs
    assert "**N1. Closed by Q24.**" in docs
    assert "a skill missing from a stale index is not found" not in docs


def test_search_result_stays_closed_when_search_state_can_fail() -> None:
    defs = json.loads(MCP_SCHEMA.read_text(encoding="utf-8"))["$defs"]
    result = defs["search_skills_result"]
    assert result["additionalProperties"] is False
    assert set(result["required"]) == set(result["properties"]) == {
        "skills",
        "unavailable_skill_ids",
    }
    errors = defs["server_error_code"]
    assert errors["enum"] == ["library_unavailable", "internal_error"]
    assert "a language pack is invalid" in errors["description"]


def test_the_error_orders_are_untouched_and_the_q18_sentence_follows_them() -> None:
    text = docs_text()
    block = text.split("one fixed\norder per tool.**", 1)[1].split("**Three fields", 1)[0]
    last_order_item = block.rindex("11. `internal_error`")
    sentence = block.index("`unknown_section` also answers a heading carried by more than one section")
    assert last_order_item < sentence


def test_the_schema_descriptions_carry_the_approved_amendments() -> None:
    defs = json.loads(MCP_SCHEMA.read_text(encoding="utf-8"))["$defs"]
    skill_error = defs["read_skill_error"]["description"]
    resource_error = defs["read_skill_resource_error"]["description"]
    widened = "or more than one heading carries it, so that no one section is the one asked for; the message says which, and for an ambiguous heading how many carry it."
    assert f"unknown_section: the skill has no section with the given heading, {widened}" in skill_error
    assert f"unknown_section: the Markdown resource has no section with the given heading, {widened}" in resource_error
    assert "outside the servable tree" in resource_error and "passes through a dotted component" in resource_error
    assert "inner skill's directory" in resource_error
    assert "is the skill's own SKILL.md (read with read_skill)" in resource_error
    for description in (skill_error, resource_error):
        assert "lies at or below a directory that could not be listed" in description
    assert "is not valid UTF-8; the message says which" in resource_error
    assert "4096 bytes of body" in defs["read_skill_mode"]["description"]
    assert "belongs to Stage 1" not in defs["read_skill_mode"]["description"]
    assert "inner skill directory and everything below it" in defs["read_skill_result"]["properties"]["resources"]["description"]
    paths = defs["read_skill_result"]["properties"]["unavailable_paths"]["description"]
    assert "a directory it could not list" in paths and "never listed here" in paths
    assert "directory that could not be listed" in defs["resource_relative_path"]["description"]


def test_no_new_example_or_text_carries_a_home_directory_path() -> None:
    pattern = re.compile(r"[A-Za-z]:[\\/](?:Users|Documents and Settings)[\\/][^<\\/%$]|/(?:home|Users)/[^<$\s/]")
    for path in [DOCS, MCP_SCHEMA, Path(__file__), *sorted(CORPUS.glob("*.json"))]:
        text = path.read_text(encoding="utf-8")
        if path.parent == CORPUS:
            text += base64.b64decode(json.loads(text)["text_base64"]).decode("utf-8", "replace")
        assert not pattern.search(text), path.name
