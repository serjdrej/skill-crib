"""Stage 1, Task 11: the three tools, their errors and their order.

The rules are docs/contracts.md, "The MCP surface" (every paragraph, and the one error
order per tool) and, within it, "Search, outline and resources"; the contract is
contracts/mcp-tools.schema.json.  Every answer below is validated as an exchange against
that schema, with the format checker, and must satisfy rules.violations("mcp-tools", ...).

How a bad argument is answered on the wire (-32602 before 2025-11-25, a tool error from it
on) is the transport's, Task 12: here `call_tool` raises `InvalidParams` and nothing more.
"""

import base64
import builtins
import dataclasses
import importlib.util
import io
import json
import os
import re
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml
from library_builder import can_make_junctions, can_make_symlinks, make_junction, make_symlink, write_skill
from test_contracts import CONTRACTS, validator
from test_cross_schema_rules import documented_error_orders

import skill_crib
from skill_crib import catalog, cli, front_matter, index, input_schemas, markdown, resources, rules, search, tools
from skill_crib.front_matter import MAX_SKILL_MD_BYTES
from skill_crib.state import LibraryState

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_LIBRARY = Path(__file__).resolve().parent / "fixtures" / "library"
MCP_SCHEMA = CONTRACTS / "mcp-tools.schema.json"
INPUT_SCHEMAS_FILE = CONTRACTS / "mcp-input-schemas.json"
EXAMPLES = CONTRACTS / "examples" / "mcp-tools"
GENERATOR = ROOT / "tools" / "generate_input_schemas.py"
EMBEDDED = ROOT / "src" / "skill_crib" / "input_schemas.py"

TOOLS = ("search_skills", "read_skill", "read_skill_resource")
INVALID_PARAMS_MESSAGE = "the arguments do not fit the tool's input schema"
UNKNOWN_TOOL_MESSAGE = "unknown tool"

# Review Focus 3: a request that carries an absolute path.
HOSTILE = (
    "C:\\example",
    "/etc",
    "\\\\example.test\\share",
    "\\\\?\\C:\\example",
    # Inside the grammar of a skill id, yet an absolute path after the first component.
    "a/C:/x/y",
    "x//etc/passwd",
    "file:///C:/x",
)

_VALIDATOR = None


def exchange_validator():
    global _VALIDATOR
    if _VALIDATOR is None:
        _VALIDATOR = validator(MCP_SCHEMA)
    return _VALIDATOR


def check_exchange(tool: str, arguments: object, is_error: bool, payload: dict) -> dict:
    """The answer, as an exchange of the contract: schema-valid and free of rule violations."""
    exchange = {"schema_version": 1, "tool": tool, "arguments": arguments}
    exchange["error" if is_error else "result"] = payload
    errors = [error.message for error in exchange_validator().iter_errors(exchange)]
    assert errors == [], errors
    assert rules.violations("mcp-tools", exchange) == []
    return exchange


def ask(tool: str, arguments: dict, root: Path, *, expose: bool = False) -> tuple[bool, dict]:
    is_error, payload = tools.call_tool(tool, arguments, root=root, expose_skill_root=expose)
    check_exchange(tool, arguments, is_error, payload)
    return is_error, payload


def result_of(tool: str, arguments: dict, root: Path, *, expose: bool = False) -> dict:
    is_error, payload = ask(tool, arguments, root, expose=expose)
    assert not is_error, payload
    return payload


def code_of(tool: str, arguments: dict, root: Path) -> str:
    is_error, payload = ask(tool, arguments, root)
    assert is_error, payload
    assert set(payload) == {"code", "message"}
    assert payload["code"] in tools.ERROR_ORDER[tool]
    return payload["code"]


def build_library(tmp_path: Path) -> Path:
    """A library with a skill that holds resources of every kind the order needs."""
    root = tmp_path / "library"
    write_skill(
        root,
        "alpha",
        name="alpha",
        description="The first ordinary fixture skill.",
        body="# Alpha\n\nBody of the first fixture skill.\n",
    )
    write_skill(root, "broken", raw=b"---\nname: broken\n---\n# Broken\n")
    write_skill(
        root,
        "res",
        name="res",
        description="A skill with resources.",
        body="# Title\n\nIntro.\n\n## Part\n\nPart text.\n",
        resources={
            "notes.txt": b"plain text\n",
            "adir/inner.txt": b"inner\n",
            "good.md": b"# One\n\ntext of one\n\n# Two\n\ntext of two\n",
            "GOOD.MARKDOWN": b"# Upper\n\nbody\n",
            "bad.txt": b"\xff\xfe not utf-8",
            "tests/test_thing.py": b"def test(): pass\n",
            "conftest.py": b"",
        },
    )
    return root


@pytest.fixture
def library(tmp_path: Path) -> Path:
    return build_library(tmp_path)


class Spies:
    """Records the calls of the checks a later error would need, so that a test can say
    the later check was never attempted."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def _wrap(self, label: str, real):
        def spy(*args, **kwargs):
            self.calls.append(label)
            return real(*args, **kwargs)

        return spy

    @contextmanager
    def watching(self, monkeypatch):
        with monkeypatch.context() as patch:
            for module, name in (
                (catalog, "scan"),
                (resources, "resolve_inside"),
                (resources, "read_resource"),
                (resources, "list_resources"),
                (markdown, "section"),
                (markdown, "outline"),
            ):
                patch.setattr(module, name, self._wrap(f"{module.__name__.rsplit('.', 1)[-1]}.{name}", getattr(module, name)))
            patch.setattr(builtins, "open", self._wrap("open", builtins.open))
            yield self


# ---------------------------------------------------------------------------
# The arguments.
# ---------------------------------------------------------------------------


def _invalid_argument_examples() -> list[Path]:
    return sorted(EXAMPLES.glob("invalid-*-arguments-*.json"))


@pytest.mark.parametrize(
    "path", _invalid_argument_examples(), ids=lambda p: p.stem.removeprefix("invalid-").replace("-arguments-", "-"),
)
def test_every_invalid_arguments_example_is_invalid_params(path: Path) -> None:
    exchange = json.loads(path.read_text(encoding="utf-8"))
    assert exchange["tool"] in TOOLS
    with pytest.raises(tools.InvalidParams) as raised:
        tools.call_tool(exchange["tool"], exchange["arguments"], root=FIXTURE_LIBRARY, expose_skill_root=False)
    assert raised.value.message == INVALID_PARAMS_MESSAGE


def test_there_are_invalid_arguments_examples_for_every_tool() -> None:
    names = [p.name for p in _invalid_argument_examples()]
    assert len(names) >= 25
    for marker in ("search-arguments", "read-skill-arguments", "resource-arguments"):
        assert any(marker in name for name in names), marker


def test_the_arguments_of_every_valid_example_are_accepted() -> None:
    """The arguments of an example fit the schema, and the call is answered, never by
    `internal_error`.  The examples that need a library the fixture does not hold fail
    later, with a code of the library's own (`unknown_skill`); the ones whose error the
    arguments alone decide must answer exactly that error."""
    seen = 0
    decided_by_arguments = {"outline_with_section", "limit_out_of_range"}
    for path in sorted(EXAMPLES.glob("valid-*.json")):
        exchange = json.loads(path.read_text(encoding="utf-8"))
        tool, arguments = exchange["tool"], exchange["arguments"]
        is_error, payload = tools.call_tool(tool, arguments, root=FIXTURE_LIBRARY, expose_skill_root=False)
        check_exchange(tool, arguments, is_error, payload)
        if is_error:
            assert payload["code"] != "internal_error", (path.name, payload)
        expected = exchange.get("error", {}).get("code")
        if expected in decided_by_arguments:
            assert is_error and payload["code"] == expected, path.name
        if tool == "search_skills" and "result" in exchange:
            assert not is_error, (path.name, payload)
            assert "skills" in payload, path.name
        seen += 1
    assert seen >= 20


def test_an_unknown_tool_and_unfit_arguments_carry_a_fixed_message_that_echoes_nothing() -> None:
    with pytest.raises(tools.InvalidParams) as raised:
        tools.call_tool("C:\\example", {}, root=FIXTURE_LIBRARY, expose_skill_root=False)
    assert raised.value.message == UNKNOWN_TOOL_MESSAGE
    for tool, arguments in (
        ("search_skills", {"query": "C:\\example", "extra": "/etc"}),
        ("read_skill", {"skill_id": "\\\\example.test\\share", "mode": "C:\\example"}),
        ("read_skill_resource", {"skill_id": "/etc", "relative_path": 7}),
        ("read_skill", None),
        ("read_skill", ["skill_id"]),
    ):
        with pytest.raises(tools.InvalidParams) as raised:
            tools.call_tool(tool, arguments, root=FIXTURE_LIBRARY, expose_skill_root=False)
        assert raised.value.message == INVALID_PARAMS_MESSAGE
        assert str(raised.value) == INVALID_PARAMS_MESSAGE


@pytest.mark.parametrize(
    "limit", [True, False, 1.5, float("nan"), float("inf"), "10", None, [10], {"a": 1}],
    ids=["true", "false", "fraction", "nan", "infinity", "string", "null", "array", "object"],
)
def test_numbers_follow_json_schema_not_python_invalid(limit: object) -> None:
    with pytest.raises(tools.InvalidParams):
        tools.call_tool("search_skills", {"query": "x", "limit": limit}, root=FIXTURE_LIBRARY, expose_skill_root=False)


@pytest.mark.parametrize(
    "limit", [0, 101, -1, 10**30, -(10**30), 1e30, 0.0, 101.0],
    ids=["zero", "over-max", "negative", "huge", "neg-huge", "huge-float", "zero-float", "over-float"],
)
def test_numbers_follow_json_schema_not_python_out_of_range(limit: object) -> None:
    assert code_of("search_skills", {"query": "x", "limit": limit}, FIXTURE_LIBRARY) == "limit_out_of_range"


def test_the_limit_range_and_default_are_the_contracts() -> None:
    defs = json.loads(MCP_SCHEMA.read_text(encoding="utf-8"))["$defs"]
    assert (tools.SEARCH_LIMIT_MIN, tools.SEARCH_LIMIT_MAX) == (
        defs["search_limit_range"]["minimum"],
        defs["search_limit_range"]["maximum"],
    )
    assert tools.DEFAULT_SEARCH_LIMIT == defs["search_skills_arguments"]["properties"]["limit"]["default"]


def test_numbers_follow_json_schema_not_python(tmp_path: Path) -> None:
    root = tmp_path / "library"
    for number in range(12):
        write_skill(root, f"s{number:02d}", name=f"skill{number}", description="common words")
    assert len(result_of("search_skills", {"query": "common", "limit": 10.0}, root)["skills"]) == 10
    assert len(result_of("search_skills", {"query": "common", "limit": 3.0}, root)["skills"]) == 3
    assert len(result_of("search_skills", {"query": "common", "limit": 1}, root)["skills"]) == 1
    assert len(result_of("search_skills", {"query": "common", "limit": 100}, root)["skills"]) == 12
    assert len(result_of("search_skills", {"query": "common"}, root)["skills"]) == 10  # the default


# ---------------------------------------------------------------------------
# The embedded input schemas and the tool definitions.
# ---------------------------------------------------------------------------


def _generator():
    spec = importlib.util.spec_from_file_location("generate_input_schemas", GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_embedded_input_schemas_are_the_contracts() -> None:
    assert input_schemas.INPUT_SCHEMAS == json.loads(INPUT_SCHEMAS_FILE.read_text(encoding="utf-8"))
    assert list(input_schemas.INPUT_SCHEMAS) == list(TOOLS)
    definitions = tools.TOOL_DEFINITIONS
    assert [d["name"] for d in definitions] == list(TOOLS)
    for definition in definitions:
        assert set(definition) == {"name", "description", "inputSchema", "annotations"}, "no outputSchema and no top-level title"
        assert "title" not in definition
        assert definition["inputSchema"] == input_schemas.INPUT_SCHEMAS[definition["name"]]
        assert isinstance(definition["description"], str) and definition["description"].strip()
        assert not re.search(r"[A-Za-z]:[\\/]", definition["description"])


def test_tool_definitions_hold_annotations_with_hints_and_titles() -> None:
    expected_titles = {
        "search_skills": "Search Skills",
        "read_skill": "Read Skill",
        "read_skill_resource": "Read Skill Resource",
    }
    for definition in tools.TOOL_DEFINITIONS:
        assert "title" not in definition, "top-level Tool.title must not be added"
        assert "annotations" in definition
        ann = definition["annotations"]
        assert ann["readOnlyHint"] is True
        assert ann["destructiveHint"] is False
        assert ann["idempotentHint"] is True
        assert ann["openWorldHint"] is False
        assert ann["title"] == expected_titles[definition["name"]]


APPROVED_DESCRIPTIONS = {
    "search_skills": (
        "Find skills by words that describe the task. Search matches names and descriptions, "
        "and uses indexed aliases and content when current. Best matches come first, 10 by default, "
        "up to 100. Each result has its id, name, description and size in bytes; use the size to choose "
        "between reading the whole skill and its outline first. Also returns the ids of skills that cannot "
        "be served. An empty list means no word matched: retry with the words the skill itself would use."
    ),
    "read_skill": (
        "Read one skill by the id search_skills returned. By default a small skill comes back whole; a large "
        "one with headings comes back as its outline when that is smaller, every heading with its size, after a "
        'first line saying so. Pass mode="full" for the whole body, mode="outline" for the outline, or '
        "section=<a heading, or an outline line as given> for one part; outline and section together are an "
        "error. Except for a section reply, the result also lists the skill's files for read_skill_resource "
        "and counts the test files left out of that list; those can still be read by their exact path."
    ),
    "read_skill_resource": (
        "Read one file of a skill by the skill's id and the file's path relative to the skill, as read_skill "
        'lists it. Returns its text. For a Markdown file only, mode="outline" returns its headings with sizes '
        "and section=<heading> returns one part. A path that leaves the skill, or names a file or folder "
        "whose name starts with a dot, is refused."
    ),
}


def test_the_tool_descriptions_are_the_approved_text() -> None:
    assert {d["name"]: d["description"] for d in tools.TOOL_DEFINITIONS} == APPROVED_DESCRIPTIONS


def test_the_embedded_input_schemas_match_what_the_generator_derives() -> None:
    derived = _generator().render(INPUT_SCHEMAS_FILE.read_bytes())
    assert EMBEDDED.read_bytes() == derived, (
        "src/skill_crib/input_schemas.py is stale: run tools/generate_input_schemas.py"
    )
    assert b"\r" not in derived and derived.endswith(b"\n")
    assert b"generated by tools/generate_input_schemas.py - do not edit" in derived


def test_the_error_order_is_the_documented_one() -> None:
    documented = documented_error_orders()
    assert sorted(tools.ERROR_ORDER) == sorted(documented) == sorted(TOOLS)
    for tool, order in documented.items():
        assert tools.ERROR_ORDER[tool] == tuple(order), tool


# ---------------------------------------------------------------------------
# Which error is answered when several apply.
# ---------------------------------------------------------------------------

MISSING = "missing"
LIB = "library"

# (id, tool, arguments, root, the code answered, a code that also held, spied calls that must not happen)
PRECEDENCE = [
    (
        "search-limit",
        "search_skills",
        {"query": "x", "limit": 0},
        MISSING,
        "limit_out_of_range",
        "library_unavailable",
        ["catalog.scan", "open"],
    ),
    (
        "skill-outline",
        "read_skill",
        {"skill_id": "alpha", "mode": "outline", "section": "Alpha"},
        MISSING,
        "outline_with_section",
        "library_unavailable",
        ["catalog.scan", "open"],
    ),
    (
        "skill-library",
        "read_skill",
        {"skill_id": "alpha"},
        MISSING,
        "library_unavailable",
        "unknown_skill",
        ["markdown.section", "markdown.outline", "resources.list_resources"],
    ),
    (
        "skill-unknown",
        "read_skill",
        {"skill_id": "no/such", "section": "Nothing"},
        LIB,
        "unknown_skill",
        "unknown_section",
        ["markdown.section", "resources.list_resources"],
    ),
    (
        "skill-unreadable",
        "read_skill",
        {"skill_id": "broken", "section": "Broken"},
        LIB,
        "unreadable_skill",
        "unknown_section",
        ["markdown.section", "resources.list_resources"],
    ),
    (
        "resource-outline",
        "read_skill_resource",
        {"skill_id": "alpha", "relative_path": "../../etc/passwd", "mode": "outline", "section": "x"},
        LIB,
        "outline_with_section",
        "resource_outside_skill",
        ["catalog.scan", "resources.resolve_inside"],
    ),
    (
        "resource-library",
        "read_skill_resource",
        {"skill_id": "alpha", "relative_path": "x.md"},
        MISSING,
        "library_unavailable",
        "unknown_skill",
        ["resources.resolve_inside", "resources.read_resource"],
    ),
    (
        "resource-skill",
        "read_skill_resource",
        {"skill_id": "no/such", "relative_path": "../../etc/passwd"},
        LIB,
        "unknown_skill",
        "resource_outside_skill",
        ["resources.resolve_inside", "resources.read_resource"],
    ),
    (
        "resource-bad-skill",
        "read_skill_resource",
        {"skill_id": "broken", "relative_path": "../../etc/passwd"},
        LIB,
        "unreadable_skill",
        "resource_outside_skill",
        ["resources.resolve_inside", "resources.read_resource"],
    ),
    (
        "resource-escape",
        "read_skill_resource",
        {"skill_id": "res", "relative_path": "../nothing-here.txt"},
        LIB,
        "resource_outside_skill",
        "unknown_resource",
        ["markdown.section", "markdown.outline"],
    ),
    (
        "resource-unknown",
        "read_skill_resource",
        {"skill_id": "res", "relative_path": "nothing-here.txt", "mode": "outline"},
        LIB,
        "unknown_resource",
        "resource_not_markdown",
        ["markdown.section", "markdown.outline"],
    ),
    (
        "resource-directory",
        "read_skill_resource",
        {"skill_id": "res", "relative_path": "adir", "mode": "outline"},
        LIB,
        "resource_not_a_file",
        "resource_not_markdown",
        ["markdown.section", "markdown.outline"],
    ),
    (
        "resource-unreadable",
        "read_skill_resource",
        {"skill_id": "res", "relative_path": "bad.txt", "section": "x"},
        LIB,
        "unreadable_resource",
        "resource_not_markdown",
        ["markdown.section", "markdown.outline"],
    ),
    (
        "resource-format",
        "read_skill_resource",
        {"skill_id": "res", "relative_path": "notes.txt", "section": "x"},
        LIB,
        "resource_not_markdown",
        "unknown_section",
        ["markdown.section", "markdown.outline"],
    ),
]


@pytest.mark.parametrize(
    "tool, arguments, root_kind, expected, also, forbidden",
    [case[1:] for case in PRECEDENCE],
    ids=[case[0] for case in PRECEDENCE],
)
def test_precedence_where_conditions_compete(
    monkeypatch, tmp_path: Path, library: Path, tool, arguments, root_kind, expected, also, forbidden
) -> None:
    root = tmp_path / "absent" if root_kind == MISSING else library
    order = tools.ERROR_ORDER[tool]
    assert order.index(expected) < order.index(also), "the case must compete in the documented direction"
    with Spies().watching(monkeypatch) as spies:
        code = code_of(tool, arguments, root)
    assert code == expected
    for label in forbidden:
        assert label not in spies.calls, f"{label} was attempted before {expected} was answered: {spies.calls}"


def test_the_latest_checks_of_each_tool_are_reached_when_nothing_earlier_holds(library: Path) -> None:
    assert code_of("read_skill", {"skill_id": "alpha", "section": "Nothing"}, library) == "unknown_section"
    assert (
        code_of("read_skill_resource", {"skill_id": "res", "relative_path": "good.md", "section": "Nothing"}, library)
        == "unknown_section"
    )
    assert (
        code_of("read_skill_resource", {"skill_id": "res", "relative_path": "good.md", "section": "Part"}, library)
        == "unknown_section"
    )  # "Part" is a heading of SKILL.md, not of good.md
    is_error, payload = ask("read_skill", {"skill_id": "res", "section": "Title"}, library)
    assert not is_error and payload["content"].startswith("# Title")


def test_the_ambiguous_heading_is_unknown_section(tmp_path: Path) -> None:
    root = tmp_path / "library"
    write_skill(root, "twice", name="twice", description="d", body="# Same\n\na\n\n# Same\n\nb\n")
    is_error, payload = ask("read_skill", {"skill_id": "twice", "section": "same"}, root)
    assert is_error and payload["code"] == "unknown_section"
    assert "2" in payload["message"]


# ---------------------------------------------------------------------------
# What the tools return.
# ---------------------------------------------------------------------------


def test_search_matches_names_and_descriptions_and_names_the_unavailable() -> None:
    result = result_of("search_skills", {"query": "fixture"}, FIXTURE_LIBRARY)
    assert [skill["id"] for skill in result["skills"]] == ["alpha", "beta", "group/gamma"]
    assert result["unavailable_skill_ids"] == ["broken"]
    alpha = result["skills"][0]
    assert set(alpha) == {"id", "name", "description", "skill_bytes"}
    assert alpha["name"] == "alpha"
    assert alpha["skill_bytes"] == (FIXTURE_LIBRARY / "alpha" / "SKILL.md").stat().st_size
    by_name = result_of("search_skills", {"query": "gamma"}, FIXTURE_LIBRARY)
    assert [skill["id"] for skill in by_name["skills"]] == ["group/gamma"]
    assert result_of("search_skills", {"query": ""}, FIXTURE_LIBRARY)["skills"] == []
    assert result_of("search_skills", {"query": "fixture", "limit": 2}, FIXTURE_LIBRARY)["skills"][1]["id"] == "beta"


def test_read_skill_modes(tmp_path: Path) -> None:
    root = tmp_path / "library"
    big = "# Big\n\n" + "word " * 1200 + "\n\n## Small\n\ntext\n"
    flat = "no heading here " * 400
    write_skill(root, "small", name="small", description="d", body="# One\n\ntext\n")
    write_skill(root, "big", name="big", description="d", body=big)
    write_skill(root, "flat", name="flat", description="d", body=flat)
    body = "# One\n\ntext\n"
    assert result_of("read_skill", {"skill_id": "small"}, root)["content"] == body
    assert result_of("read_skill", {"skill_id": "small", "mode": "full"}, root)["content"] == body
    assert result_of("read_skill", {"skill_id": "small", "mode": "outline"}, root)["content"] == markdown.outline(body)
    assert result_of("read_skill", {"skill_id": "big"}, root)["content"] == markdown.auto(big)
    assert result_of("read_skill", {"skill_id": "big"}, root)["content"].startswith("Over 4096 B of body")
    assert result_of("read_skill", {"skill_id": "big", "mode": "full"}, root)["content"] == big
    assert result_of("read_skill", {"skill_id": "flat"}, root)["content"] == flat
    assert result_of("read_skill", {"skill_id": "big", "section": "small"}, root)["content"] == "## Small\n\ntext"
    assert result_of("read_skill", {"skill_id": "big", "mode": "full", "section": "## Small [10 B]"}, root)["content"] == (
        "## Small\n\ntext"
    )
    heavy = "".join(f"# Heading {i}\nx\n" for i in range(500))
    write_skill(root, "heavy", name="heavy", description="d", body=heavy)
    assert len(heavy.encode("utf-8")) > 4096
    heavy_result = result_of("read_skill", {"skill_id": "heavy"}, root)
    assert heavy_result["content"] == heavy
    assert "resources" in heavy_result
    assert "hidden_test_files" in heavy_result
    assert result_of("read_skill", {"skill_id": "heavy", "mode": "full"}, root)["content"] == heavy
    assert result_of("read_skill", {"skill_id": "heavy", "mode": "outline"}, root)["content"] == markdown.outline(heavy)
    assert result_of("read_skill", {"skill_id": "heavy", "section": "Heading 0"}, root)["content"] == "# Heading 0\nx"



def test_read_skill_resource_modes(library: Path) -> None:
    def read(path: str, **more: str) -> dict:
        return result_of("read_skill_resource", {"skill_id": "res", "relative_path": path, **more}, library)

    assert read("notes.txt") == {"content": "plain text\n"}
    assert read("good.md")["content"] == "# One\n\ntext of one\n\n# Two\n\ntext of two\n"
    assert read("good.md", mode="outline")["content"] == markdown.outline("# One\n\ntext of one\n\n# Two\n\ntext of two\n")
    assert read("good.md", section="two")["content"] == "# Two\n\ntext of two"
    assert read("GOOD.MARKDOWN", section="Upper")["content"] == "# Upper\n\nbody"
    assert read("adir/../good.md", section="One")["content"].startswith("# One")
    assert read("tests/test_thing.py")["content"] == "def test(): pass\n"  # hidden from the listing, readable


@pytest.mark.parametrize(
    "spelling", ["good.md/.", "good.md/", "adir/../good.md", "./good.md"],
    ids=["trailing-dot", "trailing-slash", "parent", "leading-dot"],
)
def test_markdown_is_judged_on_the_file_read_not_on_the_spelling_of_the_request(library: Path, spelling: str) -> None:
    def read(path: str, **more: str) -> dict:
        return result_of("read_skill_resource", {"skill_id": "res", "relative_path": path, **more}, library)

    for more in ({"mode": "outline"}, {"section": "Two"}):
        assert read(spelling, **more) == read("good.md", **more)


def test_a_link_named_like_markdown_to_a_text_file_is_not_markdown(tmp_path: Path) -> None:
    if not can_make_symlinks(tmp_path):
        pytest.skip("needs symbolic links")
    root = tmp_path / "library"
    write_skill(root, "res", name="res", description="d", resources={"data.txt": b"# not a heading\n"})
    make_symlink(root / "res" / "notes.md", root / "res" / "data.txt", directory=False)
    assert code_of("read_skill_resource", {"skill_id": "res", "relative_path": "notes.md", "mode": "outline"}, root) == (
        "resource_not_markdown"
    )


def test_a_section_read_has_no_resources_and_no_hidden_test_files(library: Path) -> None:
    whole = result_of("read_skill", {"skill_id": "res"}, library)
    assert [entry["relative_path"] for entry in whole["resources"]] == [
        "GOOD.MARKDOWN",
        "adir/inner.txt",
        "bad.txt",
        "good.md",
        "notes.txt",
    ]
    assert whole["resources"][0] == {"relative_path": "GOOD.MARKDOWN", "size_bytes": 14}
    assert whole["hidden_test_files"] == 2
    assert whole["unavailable_paths"] == []
    assert whole["id"] == "res"
    outline = result_of("read_skill", {"skill_id": "res", "mode": "outline"}, library)
    assert outline["hidden_test_files"] == 2 and len(outline["resources"]) == 5
    section = result_of("read_skill", {"skill_id": "res", "section": "Part"}, library)
    assert "resources" not in section and "hidden_test_files" not in section
    assert section["content"] == "## Part\n\nPart text."
    assert section["unavailable_paths"] == []
    assert section["skill_bytes"] == whole["skill_bytes"] == (library / "res" / "SKILL.md").stat().st_size


def test_unavailable_paths_come_from_the_listing(monkeypatch, library: Path) -> None:
    listing = resources.Listing((("a.md", 5),), 1, ("sub", "z.bin"))
    monkeypatch.setattr(resources, "list_resources", lambda skill, log_line=None: listing)
    result = result_of("read_skill", {"skill_id": "res"}, library)
    assert result["unavailable_paths"] == ["sub", "z.bin"]
    assert result["resources"] == [{"relative_path": "a.md", "size_bytes": 5}]
    assert result["hidden_test_files"] == 1


def test_result_id_is_the_requested_id() -> None:
    for skill_id in ("alpha", "beta", "group/gamma"):
        assert result_of("read_skill", {"skill_id": skill_id}, FIXTURE_LIBRARY)["id"] == skill_id


def test_skill_root_only_with_the_flag(library: Path) -> None:
    for arguments in ({"skill_id": "res"}, {"skill_id": "res", "section": "Part"}, {"skill_id": "res", "mode": "outline"}):
        without = result_of("read_skill", arguments, library)
        assert "skill_root" not in without
        assert str(library) not in json.dumps(without) and library.as_posix() not in json.dumps(without)
        with_flag = result_of("read_skill", arguments, library, expose=True)
        assert os.path.isabs(with_flag["skill_root"])
        assert os.path.samefile(with_flag["skill_root"], library / "res")
    # The flag adds that field and no other, and never to the other tools.
    assert "skill_root" not in json.dumps(result_of("search_skills", {"query": "res"}, library, expose=True))
    assert result_of("read_skill_resource", {"skill_id": "res", "relative_path": "notes.txt"}, library, expose=True) == {
        "content": "plain text\n"
    }
    # A relative root still gives an absolute skill_root.
    try:
        relative = Path(os.path.relpath(library))
    except ValueError:  # another drive: nothing relative to say
        return
    assert not relative.is_absolute()
    rooted = result_of("read_skill", {"skill_id": "res"}, relative, expose=True)
    assert os.path.isabs(rooted["skill_root"])
    assert os.path.samefile(rooted["skill_root"], library / "res")


# ---------------------------------------------------------------------------
# Failures that belong to no tool, and a skill that cannot be served.
# ---------------------------------------------------------------------------


def test_library_unavailable_is_an_answer_and_the_next_call_works(tmp_path: Path, library: Path) -> None:
    not_a_directory = tmp_path / "a-file"
    not_a_directory.write_bytes(b"x")
    calls = (
        ("search_skills", {"query": "x"}),
        ("read_skill", {"skill_id": "alpha"}),
        ("read_skill_resource", {"skill_id": "alpha", "relative_path": "x.md"}),
    )
    for root in (tmp_path / "absent", not_a_directory):
        for tool, arguments in calls:
            is_error, payload = ask(tool, arguments, root)
            assert is_error and payload["code"] == "library_unavailable"
            assert str(tmp_path) not in payload["message"] and tmp_path.as_posix() not in payload["message"]
            assert result_of("search_skills", {"query": "fixture"}, FIXTURE_LIBRARY)["skills"]
    assert result_of("read_skill", {"skill_id": "alpha"}, library)["id"] == "alpha"


def test_an_escaping_exception_is_internal_error_and_the_next_call_works(monkeypatch, tmp_path: Path, library: Path) -> None:
    boom = RuntimeError(f"SENTINEL {tmp_path} C:\\secret")

    def raises(*args, **kwargs):
        raise boom

    cases = [
        (catalog, "scan", "search_skills", {"query": "alpha"}),
        (catalog, "scan", "read_skill", {"skill_id": "alpha"}),
        (catalog, "scan", "read_skill_resource", {"skill_id": "res", "relative_path": "notes.txt"}),
        (search, "search", "search_skills", {"query": "alpha"}),
        (resources, "list_resources", "read_skill", {"skill_id": "alpha"}),
        (markdown, "outline", "read_skill", {"skill_id": "alpha", "mode": "outline"}),
        (markdown, "section", "read_skill", {"skill_id": "alpha", "section": "Alpha"}),
        (resources, "read_resource", "read_skill_resource", {"skill_id": "res", "relative_path": "notes.txt"}),
        (markdown, "section", "read_skill_resource", {"skill_id": "res", "relative_path": "good.md", "section": "One"}),
    ]
    for module, name, tool, arguments in cases:
        with monkeypatch.context() as patch:
            patch.setattr(module, name, raises)
            is_error, payload = ask(tool, arguments, library)
        assert is_error and payload["code"] == "internal_error", (name, payload)
        message = payload["message"]
        for forbidden in ("SENTINEL", str(tmp_path), "secret", "Traceback", 'File "'):
            assert forbidden not in message, (name, message)
        assert "RuntimeError" in message, message  # it says what failed, enough to file an issue
        # The next call is handled as if this one had not happened.
        assert result_of("read_skill", {"skill_id": "alpha"}, library)["id"] == "alpha"
        assert result_of("search_skills", {"query": "alpha"}, library)["skills"][0]["id"] == "alpha"


def test_checker_defect_in_tools_returns_internal_error_and_next_call_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lib = tmp_path / "defect_library"
    write_skill(lib, "healthy", name="healthy", description="Healthy fixture skill.")
    write_skill(lib, "bad", name="bad", description="Bad fixture skill.")

    sentinel_token = f"SENTINEL_DEFECT_TOKEN_{tmp_path}"
    sentinel_error = KeyError(sentinel_token)

    real_analyze = front_matter._analyze_merge_graph

    def injected_analyze(node, budget):
        if isinstance(node, yaml.MappingNode):
            for k, v in node.value:
                if getattr(k, "value", None) == "name" and getattr(v, "value", None) == "bad":
                    raise sentinel_error
        return real_analyze(node, budget)

    monkeypatch.setattr(front_matter, "_analyze_merge_graph", injected_analyze)

    # 1. search_skills fails with whole-call internal_error
    seen_search: list[str] = []
    is_err_search, payload_search = tools.call_tool(
        "search_skills", {"query": "healthy"}, root=lib, expose_skill_root=False, log_line=seen_search.append
    )
    assert is_err_search and payload_search["code"] == "internal_error"
    msg_search = payload_search["message"]
    assert "KeyError" in msg_search
    for forbidden in (sentinel_token, str(tmp_path), "secret", "Traceback", 'File "'):
        assert forbidden not in msg_search
        for line in seen_search:
            assert forbidden not in line
    assert seen_search == ["skill-crib: the search_skills call failed with an unexpected KeyError"]

    # 2. Reading the affected skill fails with internal_error.
    seen_read: list[str] = []
    is_err_read, payload_read = tools.call_tool(
        "read_skill", {"skill_id": "bad"}, root=lib, expose_skill_root=False, log_line=seen_read.append
    )
    assert is_err_read and payload_read["code"] == "internal_error"
    msg_read = payload_read["message"]
    assert "KeyError" in msg_read
    for forbidden in (sentinel_token, str(tmp_path), "secret", "Traceback", 'File "'):
        assert forbidden not in msg_read
        for line in seen_read:
            assert forbidden not in line
    assert seen_read == ["skill-crib: the read_skill call failed with an unexpected KeyError"]

    # 3. Reading a different skill succeeds while the fault is still present.
    assert result_of("read_skill", {"skill_id": "healthy"}, lib)["id"] == "healthy"

    monkeypatch.setattr(front_matter, "_analyze_merge_graph", real_analyze)
    assert result_of("search_skills", {"query": "healthy"}, lib)["skills"][0]["id"] == "healthy"


def test_checker_defect_at_startup_cli_main_exits_7_with_sanitized_diagnostic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lib = tmp_path / "cli_defect_library"
    write_skill(lib, "healthy", name="healthy", description="Healthy fixture skill.")
    write_skill(lib, "bad", name="bad", description="Bad fixture skill.")

    sentinel_token = f"SENTINEL_STARTUP_DEFECT_{tmp_path}"
    sentinel_error = KeyError(sentinel_token)

    real_analyze = front_matter._analyze_merge_graph

    def injected_analyze(node, budget):
        if isinstance(node, yaml.MappingNode):
            for k, v in node.value:
                if getattr(k, "value", None) == "name" and getattr(v, "value", None) == "bad":
                    raise sentinel_error
        return real_analyze(node, budget)

    monkeypatch.setattr(front_matter, "_analyze_merge_graph", injected_analyze)

    class _Std:
        def __init__(self, buffer: io.BytesIO) -> None:
            self.buffer = buffer

        def flush(self) -> None:
            pass

    sink = io.BytesIO()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdin", _Std(io.BytesIO(b"")))
    monkeypatch.setattr(sys, "stdout", _Std(sink))
    monkeypatch.setattr(sys, "stderr", stderr)

    code = cli.main(["serve", "--library", str(lib)])

    assert code == 7
    err_text = stderr.getvalue()
    assert "internal error: KeyError" in err_text
    assert f"this is a defect in {cli.PROG} {skill_crib.__version__}" in err_text
    for forbidden in (sentinel_token, str(tmp_path), "secret", "Traceback", 'File "'):
        assert forbidden not in err_text


def test_a_handler_that_raises_reports_one_line_to_the_stream_it_is_given(monkeypatch, library: Path) -> None:
    """N4: the tool's name and the exception's class, and nothing the exception carries."""

    def raises(*args, **kwargs):
        raise RuntimeError("SENTINEL C:\\secret")

    seen: list[str] = []
    monkeypatch.setattr(search, "search", raises)
    is_error, payload = tools.call_tool(
        "search_skills", {"query": "alpha"}, root=library, expose_skill_root=False, log_line=seen.append
    )
    assert is_error and payload["code"] == "internal_error"
    assert seen == ["skill-crib: the search_skills call failed with an unexpected RuntimeError"]


def test_the_listing_of_resources_is_given_the_stream_too(monkeypatch, library: Path) -> None:
    """M7: `call_tool` hands its line writer on to the listing."""
    seen: list[object] = []

    def spy(skill, log_line=None):
        seen.append(log_line)
        return resources.Listing((), 0, ())

    monkeypatch.setattr(resources, "list_resources", spy)
    writer = [].append
    tools.call_tool("read_skill", {"skill_id": "alpha"}, root=library, expose_skill_root=False, log_line=writer)
    assert seen == [writer]


def test_what_is_not_an_exception_passes_through(monkeypatch, library: Path) -> None:
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(catalog, "scan", interrupt)
    with pytest.raises(KeyboardInterrupt):
        tools.call_tool("search_skills", {"query": "x"}, root=library, expose_skill_root=False)


def test_unavailable_skill_ids_and_unreadable_skill_agree() -> None:
    unavailable = result_of("search_skills", {"query": "x"}, FIXTURE_LIBRARY)["unavailable_skill_ids"]
    assert unavailable == ["broken"]
    for skill_id in unavailable:
        is_error, payload = ask("read_skill", {"skill_id": skill_id}, FIXTURE_LIBRARY)
        assert is_error and payload["code"] == "unreadable_skill"
        assert payload["message"].startswith("front-matter.description-missing: ")
        assert code_of("read_skill_resource", {"skill_id": skill_id, "relative_path": "x.md"}, FIXTURE_LIBRARY) == (
            "unreadable_skill"
        )
    assert code_of("read_skill", {"skill_id": "nothing"}, FIXTURE_LIBRARY) == "unknown_skill"


@pytest.mark.parametrize("tool, extra_arguments", [
    pytest.param("read_skill", {}, id="skill"),
    pytest.param("read_skill_resource", {"relative_path": "note.txt"}, id="resource"),
])
def test_read_tools_open_only_the_requested_skill_md(tmp_path, monkeypatch, tool, extra_arguments):
    target = write_skill(tmp_path, "target", body="Target body\n", resources={"note.txt": b"Target note\n"})
    write_skill(tmp_path, "other")
    write_skill(tmp_path, "malformed", raw=b"---\nname: [\n---\n")
    opened = []

    def record_open(path, *args, **kwargs):
        opened.append(Path(path))
        return builtins.open(path, *args, **kwargs)

    monkeypatch.setattr(catalog, "open", record_open, raising=False)
    result = result_of(tool, {"skill_id": "target", **extra_arguments}, tmp_path)
    assert result["content"] == ("Target note\n" if extra_arguments else "Target body\n")
    assert opened == [target, target]


@pytest.mark.parametrize(
    "corpus_file",
    [
        "refused-cyclic-merge-canonical.json",
        "refused-yaml-budget-exceeded-dag.json",
    ],
    ids=["merge-cycle", "merge-budget"],
)
def test_refused_merge_corpus_in_tools_isolates_bad_skill(tmp_path: Path, corpus_file: str) -> None:
    corpus_path = CONTRACTS / "examples" / "front-matter-text" / corpus_file
    data = json.loads(corpus_path.read_text(encoding="utf-8"))
    raw = base64.b64decode(data["text_base64"])
    rule = data["reason"]
    message = data["message"]
    expected_message = f"{rule}: {message}"

    root = tmp_path / f"lib_{corpus_file}"
    write_skill(root, "healthy", name="healthy", description="A healthy fixture skill.", body="# Healthy\n\nContent.\n")
    write_skill(root, "bad", raw=raw)

    search_result = result_of("search_skills", {"query": "healthy"}, root)
    assert [s["id"] for s in search_result["skills"]] == ["healthy"]
    assert search_result["unavailable_skill_ids"] == ["bad"]

    read_healthy = result_of("read_skill", {"skill_id": "healthy"}, root)
    assert read_healthy["id"] == "healthy"
    assert "Healthy" in read_healthy["content"]

    is_error, payload = ask("read_skill", {"skill_id": "bad"}, root)
    assert is_error
    assert payload["code"] == "unreadable_skill"
    assert payload["message"] == expected_message

    is_err_res, payload_res = ask("read_skill_resource", {"skill_id": "bad", "relative_path": "x.md"}, root)
    assert is_err_res
    assert payload_res["code"] == "unreadable_skill"
    assert payload_res["message"] == expected_message


def _collided(library: Path) -> catalog.Snapshot:
    message = "Skill directories collide under the collision key: Foo, foo"
    return catalog.Snapshot(
        skills={},
        unavailable={name: catalog.Unavailable(name, message) for name in ("Foo", "foo")},
        diagnostics=(),
    )


def test_a_collision_is_unavailable_and_unreadable_naming_every_directory(monkeypatch, library: Path) -> None:
    monkeypatch.setattr(catalog, "scan", lambda root, **kwargs: _collided(root))
    assert result_of("search_skills", {"query": "x"}, library)["unavailable_skill_ids"] == ["Foo", "foo"]
    for skill_id in ("Foo", "foo"):
        for tool, arguments in (
            ("read_skill", {"skill_id": skill_id}),
            ("read_skill_resource", {"skill_id": skill_id, "relative_path": "x.md"}),
        ):
            is_error, payload = ask(tool, arguments, library)
            assert is_error and payload["code"] == "unreadable_skill"
            assert payload["message"] == "Skill directories collide under the collision key: Foo, foo"
            assert not re.search(r"(^|\s)(/|[A-Za-z]:)", payload["message"])


def test_a_directory_that_could_not_be_listed_wins_over_a_served_skill(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "library"
    write_skill(root, "blocked/inner", name="inner", description="d")
    write_skill(root, "blocked2/inner", name="other", description="d")
    real = catalog.scan

    def scan(path, **kwargs):
        return dataclasses.replace(real(path, **kwargs), unlisted=("blocked",))

    monkeypatch.setattr(catalog, "scan", scan)
    for tool, arguments in (
        ("read_skill", {"skill_id": "blocked/inner"}),
        ("read_skill", {"skill_id": "blocked"}),
        ("read_skill", {"skill_id": "blocked/never/seen", "section": "x"}),
        ("read_skill_resource", {"skill_id": "blocked/inner", "relative_path": "x.md"}),
        ("read_skill_resource", {"skill_id": "blocked/never/seen", "relative_path": "../x"}),
    ):
        is_error, payload = ask(tool, arguments, root)
        assert is_error and payload["code"] == "unreadable_skill", (tool, arguments)
        assert payload["message"] == catalog.UNLISTED_MESSAGE
    assert result_of("read_skill", {"skill_id": "blocked2/inner"}, root)["id"] == "blocked2/inner"
    assert code_of("read_skill", {"skill_id": "blocked2/missing"}, root) == "unknown_skill"


# ---------------------------------------------------------------------------
# Review Focus 3: a request that carries an absolute path.
# ---------------------------------------------------------------------------

_ABSOLUTE_LOOKING = re.compile(r"(?<![\w.])(?:[A-Za-z]:[\\/]|\\\\|/)")


def assert_message_is_clean(message: str, root: Path, values: tuple[str, ...]) -> None:
    for value in values:
        assert value not in message, (value, message)
    for spelling in (str(root), root.as_posix(), str(root.parent)):
        assert spelling not in message
    assert not _ABSOLUTE_LOOKING.search(message), message
    assert message.strip()


def test_no_message_carries_an_absolute_path_or_echoes_one(library: Path) -> None:
    answered = 0
    for value in HOSTILE:
        requests = [
            ("read_skill", {"skill_id": value}),
            ("read_skill", {"skill_id": "alpha", "section": value}),
            ("read_skill", {"skill_id": value, "mode": "outline"}),
            ("read_skill_resource", {"skill_id": value, "relative_path": "x.md"}),
            ("read_skill_resource", {"skill_id": "res", "relative_path": value}),
            ("read_skill_resource", {"skill_id": "res", "relative_path": value, "mode": "outline"}),
            ("read_skill_resource", {"skill_id": "res", "relative_path": "good.md", "section": value}),
            ("read_skill_resource", {"skill_id": value, "relative_path": value}),
            ("search_skills", {"query": value}),
        ]
        for tool, arguments in requests:
            is_error, payload = ask(tool, arguments, library)
            answered += 1
            if is_error:
                assert_message_is_clean(payload["message"], library, HOSTILE)
            else:
                assert str(library) not in json.dumps(payload)
    # The fixed messages of the other codes, too.
    for tool, arguments, code in (
        ("read_skill", {"skill_id": "broken"}, "unreadable_skill"),
        ("read_skill_resource", {"skill_id": "res", "relative_path": "../alpha/SKILL.md"}, "resource_outside_skill"),
        ("read_skill_resource", {"skill_id": "res", "relative_path": "nothing.txt"}, "unknown_resource"),
        ("read_skill_resource", {"skill_id": "res", "relative_path": "adir"}, "resource_not_a_file"),
        ("read_skill_resource", {"skill_id": "res", "relative_path": "bad.txt"}, "unreadable_resource"),
        ("read_skill_resource", {"skill_id": "res", "relative_path": "notes.txt", "mode": "outline"}, "resource_not_markdown"),
        ("read_skill", {"skill_id": "alpha", "section": "Nothing"}, "unknown_section"),
        ("read_skill", {"skill_id": "alpha", "mode": "outline", "section": "x"}, "outline_with_section"),
        ("search_skills", {"query": "x", "limit": 0}, "limit_out_of_range"),
    ):
        is_error, payload = ask(tool, arguments, library)
        assert is_error and payload["code"] == code
        assert_message_is_clean(payload["message"], library, HOSTILE)
    assert answered == len(HOSTILE) * 9


def test_an_unknown_skill_message_echoes_nothing_of_the_request(library: Path) -> None:
    write_skill(library, "café")
    for value in HOSTILE + ("no/such-skill", "../x", "a\nb", "a\x00b", "bad\ud800name", "x" * 5000, "cafe\u0301"):
        for tool, arguments in (
            ("read_skill", {"skill_id": value}),
            ("read_skill_resource", {"skill_id": value, "relative_path": "x.md"}),
        ):
            is_error, payload = ask(tool, arguments, library)
            assert is_error and payload["code"] == "unknown_skill"
            assert payload["message"] == tools.UNKNOWN_SKILL_MESSAGE


# ---------------------------------------------------------------------------
# Review Focus 4: the library changes under a call.
# ---------------------------------------------------------------------------


def _delete_skill_md(library: Path, patch) -> None:
    (library / "res" / "SKILL.md").unlink()


def _skill_md_becomes_a_directory(library: Path, patch) -> None:
    (library / "res" / "SKILL.md").unlink()
    (library / "res" / "SKILL.md").mkdir()


def _skill_md_grows(library: Path, patch) -> None:
    (library / "res" / "SKILL.md").write_bytes(b"---\nname: res\ndescription: d\n---\n" + b"x" * MAX_SKILL_MD_BYTES)


def _skill_md_becomes_unreadable(library: Path, patch) -> None:
    def refuse(path, flags):
        raise PermissionError(13, "SENTINEL denied", path)

    patch.setattr(catalog, "_open_regular", refuse)


def _skill_md_loses_its_front_matter(library: Path, patch) -> None:
    (library / "res" / "SKILL.md").write_bytes(b"no front matter\n")


def _skill_directory_vanishes(library: Path, patch) -> None:
    shutil.rmtree(library / "res")


def _outside_skill(library: Path) -> Path:
    """A valid skill with a secret, outside the library, for a link to lead to."""
    outside = library.parent / "outside"
    write_skill(
        outside,
        "target",
        name="res",
        description="Outside the library.",
        body="# OUTSIDE BODY\n",
        resources={"secret.txt": b"OUTSIDE SECRET\n", "notes.txt": b"outside notes\n"},
    )
    return outside / "target"


def _skill_directory_becomes_a_junction(library: Path, patch) -> None:
    if not can_make_junctions(library.parent):
        pytest.skip("needs directory junctions (Windows)")
    target = _outside_skill(library)
    shutil.rmtree(library / "res")
    make_junction(library / "res", target)


def _skill_directory_becomes_a_symlink(library: Path, patch) -> None:
    if not can_make_symlinks(library.parent):
        pytest.skip("needs symbolic links")
    target = _outside_skill(library)
    shutil.rmtree(library / "res")
    make_symlink(library / "res", target, directory=True)


def _skill_directory_cannot_be_listed(library: Path, patch) -> None:
    denied = os.path.normcase(os.fspath(library / "res"))
    real_scandir = os.scandir

    def scandir(path="."):
        if os.path.normcase(os.fspath(path)) == denied:
            raise PermissionError(13, "SENTINEL denied", os.fspath(path))
        return real_scandir(path)

    patch.setattr(os, "scandir", scandir)


CHANGES = [
    ("deleted", _delete_skill_md, "unknown_skill"),
    ("junction", _skill_directory_becomes_a_junction, "unknown_skill"),
    ("symlink", _skill_directory_becomes_a_symlink, "unknown_skill"),
    ("unlistable", _skill_directory_cannot_be_listed, "unreadable_skill"),
    ("directory", _skill_md_becomes_a_directory, "unknown_skill"),
    ("grown-past-1-MiB", _skill_md_grows, "unreadable_skill"),
    ("unreadable", _skill_md_becomes_unreadable, "unreadable_skill"),
    ("front-matter-lost", _skill_md_loses_its_front_matter, "unreadable_skill"),
    ("directory-removed", _skill_directory_vanishes, "unknown_skill"),
]
READS = [
    ("read_skill", {"skill_id": "res"}),
    ("read_skill", {"skill_id": "res", "section": "Part"}),
    ("read_skill", {"skill_id": "res", "mode": "outline"}),
    ("read_skill_resource", {"skill_id": "res", "relative_path": "notes.txt"}),
    ("read_skill_resource", {"skill_id": "res", "relative_path": "good.md", "section": "One"}),
    ("read_skill_resource", {"skill_id": "res", "relative_path": "missing.txt"}),
]


@pytest.mark.parametrize(
    "tool, arguments", READS,
    ids=["skill", "skill-section", "skill-outline", "resource", "resource-section", "missing-resource"],
)
@pytest.mark.parametrize("label, change, expected", CHANGES, ids=[c[0] for c in CHANGES])
def test_the_library_changing_under_a_call_is_not_internal_error(
    monkeypatch, tmp_path: Path, label, change, expected, tool, arguments
) -> None:
    library = build_library(tmp_path)
    real = catalog.scan
    with monkeypatch.context() as patch:

        def scan(path, **kwargs):
            snapshot = real(path, **kwargs)  # the skill is served at the scan
            change(library, patch)  # and changes before the read
            return snapshot

        patch.setattr(catalog, "scan", scan)
        is_error, payload = ask(tool, arguments, library)
    assert is_error, (label, payload)
    assert payload["code"] == expected, (label, payload)
    assert "SENTINEL" not in payload["message"]
    assert str(tmp_path) not in payload["message"]
    if label == "unlistable":
        assert payload["message"] == catalog.UNLISTED_MESSAGE
    assert "OUTSIDE" not in json.dumps(payload)


@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("read_skill", {"skill_id": "grp/inner"}),
        ("read_skill_resource", {"skill_id": "grp/inner", "relative_path": "x.md"}),
    ],
    ids=["read_skill", "read_skill_resource"],
)
def test_a_directory_on_the_way_to_a_skill_becoming_a_link_is_unknown_skill(
    monkeypatch, tmp_path: Path, tool, arguments
) -> None:
    library = tmp_path / "library"
    write_skill(library, "grp/inner", name="inner", description="d", body="# Inner\n")
    outside = tmp_path / "outside"
    write_skill(outside, "inner", name="inner", description="d", body="# OUTSIDE BODY\n")
    real = catalog.scan

    def scan(path, **kwargs):
        snapshot = real(path, **kwargs)  # the skill is served at the scan, for every call
        shutil.rmtree(library / "grp")
        if can_make_junctions(tmp_path):
            make_junction(library / "grp", outside)
        elif can_make_symlinks(tmp_path):
            make_symlink(library / "grp", outside, directory=True)
        else:
            pytest.skip("needs directory junctions or symbolic links")
        return snapshot

    monkeypatch.setattr(catalog, "scan", scan)
    is_error, payload = ask(tool, arguments, library)
    assert is_error and payload["code"] == "unknown_skill", payload
    assert "OUTSIDE" not in json.dumps(payload)


@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("read_skill", {"skill_id": "grp/inner"}),
        ("read_skill_resource", {"skill_id": "grp/inner", "relative_path": "x.md"}),
    ],
    ids=["read_skill", "read_skill_resource"],
)
def test_a_directory_on_the_way_whose_kind_cannot_be_told_is_unreadable_skill_as_in_a_fresh_call(
    monkeypatch, tmp_path: Path, tool, arguments
) -> None:
    library = tmp_path / "library"
    write_skill(library, "grp/inner", name="inner", description="d", body="# Inner\n")
    denied = os.path.normcase(os.fspath(library / "grp"))
    real_isjunction = os.path.isjunction

    def isjunction(path):
        if os.path.normcase(os.fspath(path)) == denied:
            raise PermissionError(13, "SENTINEL denied", os.fspath(path))
        return real_isjunction(path)

    # a fresh call in that state
    with monkeypatch.context() as patch:
        patch.setattr(os.path, "isjunction", isjunction)
        fresh = ask(tool, arguments, library)

    # the same state reached after the scan
    real_scan = catalog.scan

    def scan(path, **kwargs):
        snapshot = real_scan(path, **kwargs)  # the skill is served at the scan
        monkeypatch.setattr(os.path, "isjunction", isjunction)  # and its kind cannot be told before the read
        return snapshot

    with monkeypatch.context() as patch:
        patch.setattr(catalog, "scan", scan)
        changed = ask(tool, arguments, library)

    for is_error, payload in (fresh, changed):
        assert is_error, payload
        assert payload["code"] == "unreadable_skill", payload
        assert payload["message"] == catalog.UNLISTED_MESSAGE, payload
        assert "SENTINEL" not in payload["message"]
    assert changed == fresh


def test_a_search_is_unaffected_by_a_skill_changing_after_the_scan(monkeypatch, tmp_path: Path) -> None:
    library = build_library(tmp_path)
    real = catalog.scan

    def scan(path, **kwargs):
        snapshot = real(path, **kwargs)
        shutil.rmtree(library / "res")
        return snapshot

    with monkeypatch.context() as patch:
        patch.setattr(catalog, "scan", scan)
        assert "res" in [skill["id"] for skill in result_of("search_skills", {"query": "resources"}, library)["skills"]]
    assert "res" not in [skill["id"] for skill in result_of("search_skills", {"query": "resources"}, library)["skills"]]


def test_search_checks_the_limit_then_library_then_packs_then_index(tmp_path, monkeypatch):
    root = tmp_path / "library"
    paths = LibraryState(root)
    paths.library_dir.mkdir(parents=True)
    paths.index_path.write_bytes(b"{")
    paths.lexicons_dir.mkdir()
    pack = paths.lexicons_dir / "ru.json"
    pack.write_bytes(b"{")
    index_reads = []
    read_index = index.read_index

    def reading_index(path, *, expected_key):
        index_reads.append(path)
        return read_index(path, expected_key=expected_key)

    monkeypatch.setattr(index, "read_index", reading_index)
    assert code_of("search_skills", {"query": "cache", "limit": 0}, root) == "limit_out_of_range"
    _, missing = ask("search_skills", {"query": "cache"}, root)
    assert missing["code"] == "library_unavailable" and "library root is missing" in missing["message"]

    write_skill(root, "cache", name="Cache", description="Lookup")
    _, lexicon_error = ask("search_skills", {"query": "cache"}, root)
    assert lexicon_error["code"] == "library_unavailable" and "language pack" in lexicon_error["message"]
    assert index_reads == []

    pack.unlink()
    _, index_error = ask("search_skills", {"query": "cache"}, root)
    assert index_error["code"] == "library_unavailable" and "skill-crib index" in index_error["message"]
    assert index_reads == [paths.index_path]


def test_a_call_scans_the_library_afresh_every_time(tmp_path: Path) -> None:
    library = build_library(tmp_path)
    assert code_of("read_skill", {"skill_id": "late"}, library) == "unknown_skill"
    write_skill(library, "late", name="late", description="added after the first call")
    assert result_of("read_skill", {"skill_id": "late"}, library)["id"] == "late"
    shutil.rmtree(library / "late")
    assert code_of("read_skill", {"skill_id": "late"}, library) == "unknown_skill"


def test_out_of_scope_skills_are_unknown_without_leaking_existence(tmp_path):
    root = tmp_path / "library"
    write_skill(root, "core/tool", name="Core", description="Usage")
    write_skill(root, "other/tool", name="Other", description="Usage")
    write_skill(root, "other/broken", raw=b"not front matter\n")
    for tool, arguments in (
        ("read_skill", {"skill_id": "other/tool"}),
        ("read_skill", {"skill_id": "other/broken"}),
        ("read_skill_resource", {"skill_id": "other/tool", "relative_path": "SKILL.md"}),
    ):
        is_error, payload = tools.call_tool(tool, arguments, root=root, expose_skill_root=False, scopes=("core",))
        assert is_error
        assert payload == {"code": "unknown_skill", "message": tools.UNKNOWN_SKILL_MESSAGE}
    is_error, payload = tools.call_tool(
        "read_skill", {"skill_id": "core/tool"}, root=root, expose_skill_root=False, scopes=("core",)
    )
    assert not is_error and payload["id"] == "core/tool"


def test_library_unavailable_still_precedes_the_scope_refusal(tmp_path):
    missing = tmp_path / "missing"
    is_error, payload = tools.call_tool(
        "read_skill", {"skill_id": "other/tool"}, root=missing, expose_skill_root=False, scopes=("core",)
    )
    assert is_error and payload["code"] == "library_unavailable"


def test_search_session_scopes_filter_results_and_unavailable_when_call_tool_does_not_repeat_them(tmp_path):
    root = tmp_path / "library"
    write_skill(root, "core/tool", name="core", description="usage")
    write_skill(root, "other/tool", name="other", description="usage")
    write_skill(root, "other/broken", raw=b"not front matter\n")
    session = search.SearchSession(scopes=("core",), state_root=tmp_path / "state")
    is_error, payload = tools.call_tool(
        "search_skills", {"query": "usage"}, root=root, expose_skill_root=False, search_session=session
    )
    assert not is_error
    assert [skill["id"] for skill in payload["skills"]] == ["core/tool"]
    assert payload["unavailable_skill_ids"] == []


def test_search_session_scopes_apply_to_read_tools_when_call_tool_omits_scopes(tmp_path):
    root = tmp_path / "library"
    write_skill(root, "core/tool", name="Core", description="Usage", resources={"notes.txt": b"core\n"})
    write_skill(root, "other/tool", name="Other", description="Usage", resources={"notes.txt": b"other\n"})
    session = search.SearchSession(scopes=("core",), state_root=tmp_path / "state")

    for tool, arguments in (
        ("read_skill", {"skill_id": "core/tool"}),
        ("read_skill_resource", {"skill_id": "core/tool", "relative_path": "notes.txt"}),
    ):
        is_error, payload = tools.call_tool(
            tool, arguments, root=root, expose_skill_root=False, search_session=session
        )
        assert not is_error, payload
    for tool, arguments in (
        ("read_skill", {"skill_id": "other/tool"}),
        ("read_skill_resource", {"skill_id": "other/tool", "relative_path": "notes.txt"}),
    ):
        is_error, payload = tools.call_tool(
            tool, arguments, root=root, expose_skill_root=False, search_session=session
        )
        assert is_error and payload == {"code": "unknown_skill", "message": tools.UNKNOWN_SKILL_MESSAGE}

    is_error, payload = tools.call_tool(
        "read_skill", {"skill_id": "other/tool"}, root=root, expose_skill_root=False,
        search_session=session, scopes=("other",),
    )
    assert not is_error and payload["id"] == "other/tool"
