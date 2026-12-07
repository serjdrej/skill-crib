"""Stage 1, Task 4: the stdio transport contract, as text and as advertised schemas.

The rules live in docs/contracts.md, "The stdio transport". The three
advertised `inputSchema` objects live in contracts/mcp-input-schemas.json, each
self-contained (no `$ref`, no `$defs`), derived from the argument definitions of
contracts/mcp-tools.schema.json by tools/generate_advertised_input_schemas.py.
This file checks that the advertised schemas need no registry, judge arguments
as the repository schema does, match what the generator derives, and describe
every argument for the model that calls the tool, and that the section states
each rule.
"""

import importlib.util
import json
import re
import subprocess

import jsonschema
import pytest
from referencing import Registry
from test_contracts import CONTRACTS, schema_registry

DOCS = CONTRACTS.parent / "docs" / "contracts.md"
MCP_SCHEMA = CONTRACTS / "mcp-tools.schema.json"
INPUT_SCHEMAS = CONTRACTS / "mcp-input-schemas.json"
EXAMPLES = CONTRACTS / "examples" / "mcp-tools"
GENERATOR = CONTRACTS.parent / "tools" / "generate_advertised_input_schemas.py"

DIALECT = "https://json-schema.org/draft/2020-12/schema"
TOOLS = ("search_skills", "read_skill", "read_skill_resource")

SECTION_HEADING = "## The stdio transport"

# The constant line of encoding step 3 ("The stdio transport", Encoding is total).
NULL_ID_CONSTANT = '{"jsonrpc":"2.0","id":null,"error":{"code":-32603,"message":"internal error"}}'

# Each rule of the section, with the sub-heading that carries it and the
# anchors that heading's text must hold (whitespace-collapsed).
RULE_ANCHORS = {
    "### Framing": (
        "Newline-delimited JSON-RPC 2.0",
        "UTF-8",
        "LF",
        "Nothing else is ever written to stdout",
        "MUST NOT** contain embedded newlines",
        "stderr",
    ),
    "### Eras and versions": (
        "`2026-07-28`",
        "`2025-11-25`",
        "`2025-06-18`",
        "`2025-03-26`",
        "`2024-11-05`",
        "modern",
        "legacy",
        "**One process serves both eras.**",
        "MAY** serve both eras concurrently",
    ),
    "### Telling the era of a message": (
        "`initialize`",
        "`io.modelcontextprotocol/protocolVersion`",
        "served statelessly",
        "unmarked",
        "MUST NOT** rely on prior requests",
    ),
    "### Modern requests": (
        "`io.modelcontextprotocol/clientCapabilities`",
        "`-32602`",
        "UnsupportedProtocolVersionError",
        "`-32022`",
        "`supported`",
        "`requested`",
        "`-32601`",
        "`resultType`",
        "`io.modelcontextprotocol/serverInfo`",
        "`subscriptions/listen`",
        "A modern `ping` is `-32601`",
        "Remove `ping`, `logging/setLevel`",
    ),
    "### Subscriptions": (
        "`notifications/subscriptions/acknowledged`",
        '"notifications":{}',
        "`io.modelcontextprotocol/subscriptionId`",
        "MUST** send `notifications/subscriptions/acknowledged` as the first message",
        "SHOULD** respond to the original `subscriptions/listen` request with a completion result",
        '"result":{"resultType":"complete","_meta":{"io.modelcontextprotocol/subscriptionId":ID,"io.modelcontextprotocol/serverInfo":SERVER_INFO}}',
        "the JSON-RPC ID of the `subscriptions/listen` request",
        "the subscription ends at once",
        "`InputRequiredResult`",
    ),
    "### What the server declares": (
        '`{"tools": {}}`',
        "no `listChanged`",
        "skill_crib.__version__",
        "`server/discover`",
        "`supportedVersions`",
        "`ttlMs: 300000`",
        '`cacheScope: "public"`',
        "`initialize`",
        "`instructions`",
        "skill-crib serves a read-only library of skills",
    ),
    "### Versions": (
        "MUST** respond with the same version",
        "`2025-11-25`, the newest legacy version",
        "never negotiates a modern version",
        "`-32602`",
    ),
    "### Methods": (
        "`initialize`",
        "`notifications/initialized`",
        "`ping` (legacy only)",
        "`server/discover` and `subscriptions/listen` (modern only)",
        "`tools/list`",
        "`tools/call`",
        "`-32601`",
        "`-32700`",
        "`-32600`",
        "`id: null`",
        "A notification gets no reply",
    ),
    "### Requests before `initialize`": (
        "unmarked",
        "`-32602`",
        "send initialize first, or put the protocol version and the client capabilities in _meta",
        "era-ambiguous method",
        "never served under legacy semantics",
    ),
    "### Batches": (
        "MUST** support receiving JSON-RPC batches",
        "Remove support for JSON-RPC **batching**",
        "only in a process whose `initialize` negotiated `2025-03-26`",
        "`[]` is `-32600` with `id: null`",
        "`-32600` object with `id: null`",
    ),
    "### Invalid Request": (
        '`"jsonrpc": "2.0"`',
        "`method` is absent or is not a string",
        "`params` is present and is not an object",
        "a notification held parameters that are not an object and was ignored",
        "`params` is an array: `-32602`",
        "any other non-object",
        "inbound response",
        "dropped without a reply",
        "a JSON-RPC response was received and was ignored",
        "`notifications/`",
        "`notifications/initialized` with an id",
        '{"jsonrpc": "2.0", "method": 1, "params": "bar"}',
    ),
    "### Text that is not Unicode text, inbound": (
        "U+D800",
        "keys included",
        "strict UTF-8",
        "`id` member is a string that holds one",
        "`method` member holds one",
        "has a usable `id`",
        "`-32600` with that `id` echoed",
        "MUST NOT reply to a Notification",
        "a notification held text that is not Unicode and was ignored",
        "Q19",
        "`_meta`",
    ),
    "### The request id": (
        "string or an integer",
        "not a boolean",
        "`id_bytes`",
        "MUST NOT be null",
        "`1.5`",
        "`1e2`",
        "`id: null`",
        "ensure_ascii=False",
        "could not be read due a malformed request",
        "it MUST be Null",
        "`string | number`",
    ),
    "### Encoding is total": (
        "One ladder",
        "completely before anything is written",
        "Encode the reply",
        "allow_nan=False",
        "Encode a minimal error from the stored id",
        "never re-serialises the failed reply",
        "`tools/call`",
        "`isError: true`",
        "`internal_error`",
        "The null-id constant",
        NULL_ID_CONSTANT,
        "A partial line is never written",
    ),
    "### Listing the tools": (
        "`tools/list`",
        "exactly the three tools",
        "no `outputSchema`",
        "`contracts/mcp-input-schemas.json`",
        "`tools/generate_advertised_input_schemas.py`",
        "`$ref`",
        "`$defs`",
        DIALECT,
        "written for the model",
        "`annotations`",
        "`readOnlyHint`",
        "`destructiveHint`",
        "`idempotentHint`",
        "`openWorldHint`",
        "`2024-11-05`",
    ),
    "### Invalid parameters and argument errors": (
        "unknown tool",
        "`-32602`",
        "tool execution error",
        "`isError: true`",
        "`2025-11-25` and `2026-07-28`",
        "`2025-06-18`, `2025-03-26` and `2024-11-05`",
        "`invalid_parameters`",
        "Input validation errors",
        "the amendment",
    ),
    "### Results and errors": (
        "`CallToolResult`",
        "`isError: false`",
        "`structuredContent`",
        "`2025-06-18`",
        "`text`",
        "`isError: true`",
        "`{code, message}`",
        "allow_nan=False",
        "`resultType: \"complete\"`",
    ),
}

# Words an advertised description must not hold: a description is read by a model
# that calls the tool, so it carries neither pointers to the contract nor notes
# about how the schema is built.
FORBIDDEN_IN_DESCRIPTIONS = (
    "contracts.md",
    "docs/",
    "$ref",
    "$defs",
    "schema",
    "definition",
    "exchange",
    "search_limit_range",
    "contract",
)


def _read_schemas() -> dict:
    return json.loads(INPUT_SCHEMAS.read_text(encoding="utf-8"))


def _generator():
    spec = importlib.util.spec_from_file_location("generate_advertised_input_schemas", GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _walk_keys(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _walk_keys(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_keys(item)


def _section() -> str:
    text = DOCS.read_text(encoding="utf-8")
    start = text.index(SECTION_HEADING)
    end = text.find("\n## ", start + len(SECTION_HEADING))
    return text[start : end if end != -1 else len(text)]


def _sub_section(section: str, heading: str) -> str:
    start = section.index("\n" + heading + "\n") + 1
    end = section.find("\n### ", start + len(heading))
    # Line wrapping is not content: anchors are matched on whitespace-collapsed text.
    return " ".join(section[start : end if end != -1 else len(section)].split())


def test_the_input_schemas_file_has_the_three_tools() -> None:
    assert list(_read_schemas()) == list(TOOLS)


@pytest.mark.parametrize("tool", TOOLS)
def test_each_advertised_input_schema_is_self_contained(tool: str) -> None:
    schema = _read_schemas()[tool]
    keys = set(_walk_keys(schema))
    assert "$ref" not in keys, f"{tool} still holds a $ref"
    assert "$defs" not in keys, f"{tool} still holds $defs"
    assert "$id" not in keys, f"{tool} must not claim an identity of its own"
    assert schema["$schema"] == DIALECT
    assert schema["type"] == "object"
    jsonschema.Draft202012Validator.check_schema(schema)
    # An empty registry: nothing outside the schema can be reached.
    validator = jsonschema.Draft202012Validator(schema, registry=Registry())
    sample = {
        "search_skills": {"query": "q"},
        "read_skill": {"skill_id": "skills/a"},
        "read_skill_resource": {"skill_id": "skills/a", "relative_path": "x.md"},
    }[tool]
    validator.validate(sample)
    assert not validator.is_valid({})


def _example_arguments() -> list[tuple[str, str, object]]:
    found = []
    # The exchange examples and the cross-checked ones (those the schema alone accepts).
    for path in sorted(EXAMPLES.glob("*.json")) + sorted((EXAMPLES / "cross-checked").glob("*.json")):
        exchange = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(exchange, dict) and exchange.get("tool") in TOOLS and "arguments" in exchange:
            found.append((f"{path.parent.name}/{path.name}", exchange["tool"], exchange["arguments"]))
    return found


def test_each_advertised_input_schema_judges_as_the_contract_does() -> None:
    advertised = _read_schemas()
    registry = schema_registry()
    verdicts: dict[str, set[bool]] = {tool: set() for tool in TOOLS}
    examples = _example_arguments()
    assert any(name.startswith("cross-checked/") for name, _, _ in examples), "no cross-checked example was compared"
    for name, tool, arguments in examples:
        own = jsonschema.Draft202012Validator(advertised[tool], registry=Registry())
        reference = jsonschema.Draft202012Validator(
            {"$ref": f"{json.loads(MCP_SCHEMA.read_text(encoding='utf-8'))['$id']}#/$defs/{tool}_arguments"},
            registry=registry,
        )
        assert own.is_valid(arguments) == reference.is_valid(arguments), (
            f"{name}: the advertised {tool} schema and the repository definition disagree"
        )
        verdicts[tool].add(reference.is_valid(arguments))
    # The comparison has teeth: every tool has examples on both sides of the verdict.
    for tool, seen in verdicts.items():
        assert seen == {True, False}, f"{tool}: examples never produce both verdicts ({seen})"


def test_the_advertised_input_schemas_match_what_the_generator_derives() -> None:
    generator = _generator()
    schema = json.loads(MCP_SCHEMA.read_text(encoding="utf-8"))
    derived = generator.render(generator.build(schema))
    assert INPUT_SCHEMAS.read_bytes() == derived, (
        "contracts/mcp-input-schemas.json is stale: run tools/generate_advertised_input_schemas.py"
    )
    # The file's own formatting: UTF-8, LF only, one final newline.
    assert b"\r" not in derived and derived.endswith(b"}\n")


def test_the_generator_applies_ref_siblings_as_2020_12_does() -> None:
    deref = _generator().deref
    defs = {"n": {"type": "integer", "description": "target"}}
    # An annotation beside a $ref replaces the target's.
    assert deref({"$ref": "#/$defs/n", "description": "mine", "default": 3}, defs) == {
        "type": "integer",
        "description": "mine",
        "default": 3,
    }
    # A validation keyword beside a $ref applies together with the target, not instead of it.
    merged = deref({"$ref": "#/$defs/n", "minimum": 1, "description": "mine"}, defs)
    assert merged == {"description": "mine", "allOf": [{"type": "integer"}, {"minimum": 1}]}
    validator = jsonschema.Draft202012Validator(merged)
    assert validator.is_valid(2) and not validator.is_valid(0) and not validator.is_valid("2")
    # A sibling the tool cannot merge stops the run.
    for sibling in ({"$id": "urn:x"}, {"$anchor": "a"}, {"$defs": {}}):
        with pytest.raises(SystemExit):
            deref({"$ref": "#/$defs/n", **sibling}, defs)
    with pytest.raises(SystemExit):
        deref({"$ref": "https://example.test/other.json#/x"}, defs)


def _properties(schema: dict):
    for name, prop in schema.get("properties", {}).items():
        yield name, prop


def test_every_advertised_argument_is_described_for_the_model_that_calls_the_tool() -> None:
    for tool, schema in _read_schemas().items():
        for name, prop in _properties(schema):
            description = prop.get("description")
            assert isinstance(description, str) and description.strip(), f"{tool}.{name} has no description"
            lowered = description.lower()
            for word in FORBIDDEN_IN_DESCRIPTIONS:
                assert word.lower() not in lowered, f"{tool}.{name}: description holds {word!r}: {description!r}"
            assert len(description) <= 400, f"{tool}.{name}: description is too long to read in a tool list"
    # `query` has one (it had none before).
    assert _read_schemas()["search_skills"]["properties"]["query"]["description"]


def test_the_mode_descriptions_state_the_real_restriction() -> None:
    # The contract refuses only mode outline together with a section; full with a
    # section is valid (valid-read-skill-result-section-full-mode.json).
    schemas = _read_schemas()
    for tool in ("read_skill", "read_skill_resource"):
        description = schemas[tool]["properties"]["mode"]["description"]
        assert "outline cannot be combined with section" in description, tool
        assert "Cannot be combined with section" not in description, tool
        assert "cannot be combined with section" not in description.replace("outline cannot be combined with section", ""), tool


def test_the_advertised_descriptions_use_a_neutral_example_id() -> None:
    for tool, schema in _read_schemas().items():
        for name, prop in _properties(schema):
            description = prop["description"]
            if name == "skill_id":
                assert "skills/example-skill" in description, f"{tool}.{name}"
            assert "example-skill" not in description.replace("skills/example-skill", ""), f"{tool}.{name}"


def test_the_auto_threshold_is_the_same_number_in_the_schema_and_the_advertised_mode() -> None:
    schema = json.loads(MCP_SCHEMA.read_text(encoding="utf-8"))
    fixed = re.search(r"threshold is (\d+) bytes", schema["$defs"]["read_skill_mode"]["description"])
    advertised = re.search(r"over (\d+) bytes", _read_schemas()["read_skill"]["properties"]["mode"]["description"])
    assert fixed and advertised, "a threshold number is missing from one of the descriptions"
    assert fixed.group(1) == advertised.group(1)


def test_the_advertised_read_skill_mode_description_covers_full_auto_rule() -> None:
    mode_desc = _read_schemas()["read_skill"]["properties"]["mode"]["description"]
    # R1: advertised mode must require >4096 UTF-8 bytes, has headings, and
    # actual full framed outline strictly smaller than body in UTF-8 bytes; otherwise body.
    assert "4096" in mode_desc
    assert "has headings" in mode_desc
    assert "framed outline is strictly smaller than the body in UTF-8 bytes" in mode_desc
    assert "the whole body otherwise" in mode_desc
    # Keep explicit modes and section constraint
    assert "full: the whole body" in mode_desc
    assert "outline: only the headings" in mode_desc
    assert "outline cannot be combined with section" in mode_desc
    # Rejection of bare outline wording without framed outline qualification
    assert "and the outline is strictly smaller" not in mode_desc


def test_the_transport_error_code_has_a_home_and_no_exchange_carries_it() -> None:
    schema = json.loads(MCP_SCHEMA.read_text(encoding="utf-8"))
    defs = schema["$defs"]
    assert defs["transport_error_code"]["enum"] == ["invalid_parameters"]
    # Nothing references it: no tool's error accepts it.
    assert "#/$defs/transport_error_code" not in MCP_SCHEMA.read_text(encoding="utf-8")
    for text in (defs["error"]["description"], defs["server_error_code"]["description"]):
        assert "invalid_parameters" in text and "The stdio transport" in text
    for path in sorted(EXAMPLES.rglob("*.json")):
        assert "invalid_parameters" not in path.read_text(encoding="utf-8"), path.name


def test_the_transport_section_states_each_rule() -> None:
    section = _section()
    docs = DOCS.read_text(encoding="utf-8")
    # The section follows the error-order block of "The MCP surface" and does not move it.
    assert docs.index("*`read_skill_resource`*") < docs.index(SECTION_HEADING) < docs.index("\n## The library\n")
    headings = re.findall(r"^### .*$", section, flags=re.MULTILINE)
    assert headings == list(RULE_ANCHORS), "the section's headings are not the rules the test knows"
    for heading, anchors in RULE_ANCHORS.items():
        body = _sub_section(section, heading)
        for anchor in anchors:
            assert anchor in body, f"{heading}: missing anchor {anchor!r}"
    # The anchors the plan names, wherever they sit in the section.
    flat = " ".join(section.split())
    for anchor in ("`id: null`", "MUST NOT reply to a Notification", NULL_ID_CONSTANT):
        assert anchor in flat
    # Q19 option (b) is not chosen: the section must not offer the escaped wire form.
    assert "ensure_ascii=True" not in section


def test_the_mcp_surface_points_to_the_argument_error_rule() -> None:
    docs = DOCS.read_text(encoding="utf-8")
    surface = docs[: docs.index(SECTION_HEADING)]
    flat = " ".join(surface.split())
    assert "from `2025-11-25` on it is a tool execution error" in flat
    assert '"The stdio transport", Invalid parameters and argument errors' in flat
    # The old closed answer is gone.
    assert "is not a tool exchange at all" not in flat


def test_no_tracked_file_names_the_owners_plugin() -> None:
    """The examples are public sample data: none may name the owner's plugin."""
    root = CONTRACTS.parent
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True
    ).stdout.split(b"\0")
    guards = {"tests/test_stage_1_transport_contract.py"}  # holds the guards themselves
    word = "pat" + "ent"
    named = []
    for raw in listed:
        name = raw.decode("utf-8")
        if not name or name.startswith(".dev/") or name in guards:
            continue
        if word.encode() in (root / name).read_bytes().lower():
            named.append(name)
    assert named == []
