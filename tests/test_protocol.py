"""Stage 1, Task 12: the stdio transport.

The rules are docs/contracts.md, "The stdio transport" whole ("Eras and versions",
"Telling the era of a message", "Encoding is total", "The request id", "Text that is not
Unicode text, inbound" under Q19 (a)), with "The MCP surface" for what is answered.  Every
test runs in process over byte streams; the real-pipe test belongs to Task 13.

Every answer to a tool call is validated as an exchange against
contracts/mcp-tools.schema.json, with the format checker, and must satisfy
rules.violations("mcp-tools", ...).
"""

import ast
import io
import json
import re
import shutil
from pathlib import Path

import pytest
from library_builder import write_skill
from test_contracts import CONTRACTS, validator

import skill_crib
from skill_crib import index, protocol, rules, search, tools

ROOT = Path(__file__).resolve().parent.parent
PROTOCOL_SOURCE = ROOT / "src" / "skill_crib" / "protocol.py"
DOCS = ROOT / "docs" / "contracts.md"
MCP_SCHEMA = CONTRACTS / "mcp-tools.schema.json"
INPUT_SCHEMAS_FILE = CONTRACTS / "mcp-input-schemas.json"

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
ALL_VERSIONS = (MODERN, *LEGACY)
STRUCTURED = ("2026-07-28", "2025-11-25", "2025-06-18")
TOOL_ERROR_ARGUMENTS = ("2026-07-28", "2025-11-25")  # an argument that fails its schema is a tool error
NULL_ID_CONSTANT = '{"jsonrpc":"2.0","id":null,"error":{"code":-32603,"message":"internal error"}}'
SERVER_INFO = {"name": "skill-crib", "version": skill_crib.__version__}
INVALID_PARAMS_MESSAGE = "the arguments do not fit the tool's input schema"
SEND_INITIALIZE_FIRST = "send initialize first, or put the protocol version and the client capabilities in _meta"
K_VERSION = "io.modelcontextprotocol/protocolVersion"
K_CAPS = "io.modelcontextprotocol/clientCapabilities"
K_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
K_SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"
SURROGATE_ESCAPE = rb"\uD800"  # six characters on the wire; json.loads turns them into a lone surrogate

INSTRUCTIONS = (
    "skill-crib serves a read-only library of skills. Before a task a skill might cover, "
    "call search_skills with a few words about the task. Read the best match with read_skill: "
    "a long skill arrives as an outline when that is smaller than the body, so pass "
    'section="<heading>" for one part or mode="full" for all of it. The files that belong '
    "to a skill are listed under resources; read one with read_skill_resource. "
    "Nothing here writes to the library or runs a file."
)
TOOL_TITLES = {
    "search_skills": "Search Skills",
    "read_skill": "Read Skill",
    "read_skill_resource": "Read Skill Resource",
}
EXPECTED_ANNOTATIONS = {
    name: {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
        "title": TOOL_TITLES[name],
    }
    for name in ("search_skills", "read_skill", "read_skill_resource")
}

_VALIDATOR = None


def exchange_validator():
    global _VALIDATOR
    if _VALIDATOR is None:
        _VALIDATOR = validator(MCP_SCHEMA)
    return _VALIDATOR


# ---------------------------------------------------------------------------
# Running the server over byte streams.
# ---------------------------------------------------------------------------


class Sink(io.BytesIO):
    """A binary stdout that remembers each `write` call and each flush."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[bytes] = []
        self.flushes = 0

    def write(self, data) -> int:
        self.writes.append(bytes(data))
        return super().write(data)

    def flush(self) -> None:
        self.flushes += 1


class Run:
    def __init__(self, sink: Sink, stderr: str) -> None:
        self.writes = sink.writes
        self.flushes = sink.flushes
        self.stdout = sink.getvalue()
        self.stderr = stderr
        self.lines = self.stdout.split(b"\n")[:-1] if self.stdout else []
        self.replies = [json.loads(line.decode("utf-8")) for line in self.lines]


def line_of(item) -> bytes:
    if isinstance(item, bytes):
        return item
    if isinstance(item, str):
        return item.encode("utf-8")
    return json.dumps(item).encode("utf-8")  # ASCII: a surrogate becomes its six-character escape


def run(items, *, root: Path | None = None, expose: bool = False, allow_null_constant: bool = False, **options) -> Run:
    """Feed the items, one per line, and return what the server wrote.  Across every test in
    this file, no line answering a request that had an id may be the null-id constant."""
    stdin = io.BytesIO(b"".join(line_of(item) + b"\n" for item in items))
    sink = Sink()
    stderr = io.StringIO()
    protocol.serve_stdio(stdin, sink, stderr, root=root or Path("no-such-library"), expose_skill_root=expose, **options)
    result = Run(sink, stderr.getvalue())
    for write in result.writes:
        assert write.endswith(b"\n") and write.count(b"\n") == 1, write
        assert b"\r" not in write
        if not allow_null_constant:
            assert write != NULL_ID_CONSTANT.encode() + b"\n"
    assert b"".join(result.writes) == result.stdout
    return result


def request(method: str, id_=1, params=None) -> dict:
    message: dict = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        message["params"] = params
    return message


def notification(method: str, params=None) -> dict:
    message: dict = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    return message


def initialize(version: str = "2025-11-25", id_=0) -> dict:
    return request("initialize", id_, {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})


def modern_meta() -> dict:
    return {K_VERSION: MODERN, K_CAPS: {}}


def modern(method: str, id_=1, **params) -> dict:
    return request(method, id_, {"_meta": modern_meta(), **params})


def as_version(version: str, method: str, id_=1, **params) -> list[dict]:
    """The lines that make a request be served under `version`: a modern request carries its
    version, a legacy one follows an `initialize`."""
    if version == MODERN:
        return [modern(method, id_, **params)]
    return [initialize(version), request(method, id_, params or None)]


def call_in(version: str, name: str, arguments=None, id_=1) -> list[dict]:
    params: dict = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    return as_version(version, "tools/call", id_, **params)


def expect_error(reply: dict, code: int, id_) -> dict:
    assert set(reply) == {"jsonrpc", "id", "error"}, reply
    assert reply["jsonrpc"] == "2.0" and reply["id"] == id_ and type(reply["id"]) is type(id_), reply
    assert reply["error"]["code"] == code, reply
    assert isinstance(reply["error"]["message"], str) and reply["error"]["message"]
    return reply["error"]


def expect_result(reply: dict, id_) -> dict:
    assert set(reply) == {"jsonrpc", "id", "result"}, reply
    assert reply["jsonrpc"] == "2.0" and reply["id"] == id_, reply
    return reply["result"]


def check_tool_answer(tool: str, arguments: object, result: dict) -> dict:
    """The wire `CallToolResult`, held to the contract: one text item that is the JSON of the
    object, the same object in `structuredContent` where the version has it, and the object
    as an exchange of mcp-tools.schema.json, free of rule violations."""
    assert len(result["content"]) == 1 and result["content"][0]["type"] == "text"
    obj = json.loads(result["content"][0]["text"])
    if "structuredContent" in result:
        assert result["structuredContent"] == obj
    exchange = {"schema_version": 1, "tool": tool, "arguments": arguments}
    exchange["error" if result["isError"] else "result"] = obj
    errors = [error.message for error in exchange_validator().iter_errors(exchange)]
    assert errors == [], errors
    assert rules.violations("mcp-tools", exchange) == []
    return obj


@pytest.fixture
def library(tmp_path: Path) -> Path:
    root = tmp_path / "library"
    write_skill(
        root,
        "alpha",
        name="alpha",
        description="The first ordinary fixture skill.",
        body="# Alpha\n\nBody of the first fixture skill.\n",
        resources={"notes.txt": b"plain text\n"},
    )
    write_skill(root, "cyr", name="навык", description="Описание навыка для проверки кодировки", body="# Навык\n\nТекст.\n")
    return root


# ---------------------------------------------------------------------------
# Versions and the handshake.
# ---------------------------------------------------------------------------


def test_the_supported_versions_are_the_five_newest_first():
    assert protocol.SUPPORTED_PROTOCOL_VERSIONS == ALL_VERSIONS


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("2025-11-25", "2025-11-25"),
        ("2025-06-18", "2025-06-18"),
        ("2025-03-26", "2025-03-26"),
        ("2024-11-05", "2024-11-05"),
        ("2026-07-28", "2025-11-25"),  # an initialize never negotiates a modern version
        ("2030-01-01", "2025-11-25"),
        ("", "2025-11-25"),
    ],
    ids=["nov25", "jun25", "mar25", "nov24", "modern", "future", "empty"],
)
def test_initialize_negotiates_the_requested_or_the_newest_version(requested, expected):
    out = run([initialize(requested, id_=0)])
    result = expect_result(out.replies[0], 0)
    assert result == {
        "protocolVersion": expected,
        "capabilities": {"tools": {}},
        "serverInfo": SERVER_INFO,
        "instructions": INSTRUCTIONS,
    }


def test_a_second_initialize_replaces_the_negotiated_version(library):
    out = run(
        [initialize("2024-11-05", 1), call_in("2024-11-05", "search_skills", {"query": "alpha"})[1],
         initialize("2025-11-25", 3), request("tools/call", 4, {"name": "search_skills", "arguments": {"query": "alpha"}})],
        root=library,
    )
    assert expect_result(out.replies[0], 1)["protocolVersion"] == "2024-11-05"
    assert "structuredContent" not in expect_result(out.replies[1], 1)
    assert expect_result(out.replies[2], 3)["protocolVersion"] == "2025-11-25"
    assert "structuredContent" in expect_result(out.replies[3], 4)


def test_initialize_whose_meta_is_modern_is_still_the_legacy_handshake():
    message = initialize("2026-07-28")
    message["params"]["_meta"] = modern_meta()
    result = expect_result(run([message]).replies[0], 0)
    assert result["protocolVersion"] == "2025-11-25"
    assert "resultType" not in result and "_meta" not in result


@pytest.mark.parametrize(
    "params",
    [None, [], "x", {}, {"protocolVersion": 20251125}, {"protocolVersion": None}, {"protocolVersion": ["2025-11-25"]}],
    ids=["absent", "array", "text", "empty", "number", "null", "version-list"],
)
def test_a_malformed_initialize_is_32602_and_does_not_open_the_session(params):
    message = request("initialize", 5, params) if params is not None else request("initialize", 5)
    out = run([message, request("tools/list", 6)])
    if params == []:  # an array of params on a request is Invalid params by the rule for params
        expect_error(out.replies[0], -32602, 5)
    elif params == "x":  # any other non-object is Invalid Request
        expect_error(out.replies[0], -32600, 5)
    else:
        expect_error(out.replies[0], -32602, 5)
    assert expect_error(out.replies[1], -32602, 6)["message"] == SEND_INITIALIZE_FIRST


# ---------------------------------------------------------------------------
# tools/list.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version", ALL_VERSIONS, ids=str)
def test_tools_list_is_exactly_the_three_with_self_contained_input_schemas_and_no_output_schema(version):
    out = run(as_version(version, "tools/list"))
    result = expect_result(out.replies[-1], 1)
    advertised = json.loads(INPUT_SCHEMAS_FILE.read_text(encoding="utf-8"))
    assert [tool["name"] for tool in result["tools"]] == ["search_skills", "read_skill", "read_skill_resource"]
    assert "nextCursor" not in result
    for tool in result["tools"]:
        assert tool["inputSchema"] == advertised[tool["name"]]
        assert "outputSchema" not in tool
        assert "title" not in tool
        if version == "2024-11-05":
            assert "annotations" not in tool
        else:
            assert tool["annotations"] == EXPECTED_ANNOTATIONS[tool["name"]]
    for tool in result["tools"]:
        assert "outputSchema" not in tool
        assert tool["inputSchema"] == advertised[tool["name"]]
        assert tool["inputSchema"]["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    text = json.dumps(result["tools"])
    assert "$ref" not in text and "$defs" not in text
    if version == MODERN:
        assert result["resultType"] == "complete"
        assert result["ttlMs"] == 300000 and result["cacheScope"] == "public"
        assert result["_meta"] == {K_SERVER_INFO: SERVER_INFO}
    else:
        assert set(result) == {"tools"}


# ---------------------------------------------------------------------------
# tools/call: results, tool errors, structured content, argument errors.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version", ALL_VERSIONS, ids=str)
def test_a_tool_error_is_is_error_true_with_code_and_message(version, library):
    arguments = {"skill_id": "no-such-skill"}
    out = run(call_in(version, "read_skill", arguments), root=library)
    result = expect_result(out.replies[-1], 1)
    assert result["isError"] is True
    obj = check_tool_answer("read_skill", arguments, result)
    assert set(obj) == {"code", "message"} and obj["code"] == "unknown_skill"
    assert "no-such-skill" not in result["content"][0]["text"]


@pytest.mark.parametrize("version", ALL_VERSIONS, ids=str)
def test_structured_content_only_where_the_version_has_it(version, library):
    arguments = {"query": "alpha"}
    out = run(call_in(version, "search_skills", arguments), root=library)
    result = expect_result(out.replies[-1], 1)
    assert result["isError"] is False
    obj = check_tool_answer("search_skills", arguments, result)
    assert [skill["id"] for skill in obj["skills"]] == ["alpha"]
    assert ("structuredContent" in result) == (version in STRUCTURED)
    # One serialisation: the text item is exactly the compact JSON of the object.
    assert result["content"][0]["text"] == json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if version == MODERN:
        assert result["resultType"] == "complete" and result["_meta"] == {K_SERVER_INFO: SERVER_INFO}
    else:
        assert "resultType" not in result and "_meta" not in result


@pytest.mark.parametrize("version", ALL_VERSIONS, ids=str)
def test_each_tool_answers_through_the_wire(version, library):
    cases = [
        ("read_skill", {"skill_id": "alpha"}),
        ("read_skill", {"skill_id": "alpha", "mode": "outline"}),
        ("read_skill_resource", {"skill_id": "alpha", "relative_path": "notes.txt"}),
        ("read_skill_resource", {"skill_id": "alpha", "relative_path": "../x"}),
    ]
    for tool, arguments in cases:
        out = run(call_in(version, tool, arguments), root=library)
        check_tool_answer(tool, arguments, expect_result(out.replies[-1], 1))


def test_the_root_and_the_flag_reach_the_tool(monkeypatch, tmp_path):
    seen = []

    def stub(name, arguments, *, root, expose_skill_root, log_line, search_session):
        assert callable(log_line)  # the server's own error stream, one whole line at a time
        assert search_session.selections == ()
        seen.append((name, arguments, root, expose_skill_root))
        return False, {"skills": [], "unavailable_skill_ids": []}

    monkeypatch.setattr(tools, "call_tool", stub)
    run(call_in("2025-11-25", "search_skills", {"query": "q"}), root=tmp_path, expose=True)
    assert seen == [("search_skills", {"query": "q"}, tmp_path, True)]


def test_search_uses_live_fallback_per_skill_and_reports_staleness_once(tmp_path):
    library = tmp_path / "library"
    write_skill(library, "fresh", name="Guide", description="Reference", body="# Phoenix\n")
    for skill_id in ("changed", "deleted", "broken"):
        write_skill(library, skill_id, name="Obsolete", description="Prior revision", body="# Phoenix\n")
    index.build_index(library)

    (library / "changed" / "SKILL.md").unlink()
    write_skill(library, "changed", name="Phoenix", description="Current revision", body="# Nonindexed\n")
    shutil.rmtree(library / "deleted")
    (library / "broken" / "SKILL.md").write_bytes(b"unavailable")
    write_skill(library, "new", name="Added", description="Phoenix", body="# Nonindexed\n")

    queries = ("phoenix", "obsolete", "nonindexed", "phoenix")
    messages = [initialize("2025-11-25")]
    for id_, query in enumerate(queries, 1):
        messages.append(request("tools/call", id_, {"name": "search_skills", "arguments": {"query": query}}))
    out = run(messages, root=library)
    assert out.stderr.splitlines() == [
        "skill-crib: index-stale: 4 skill(s) differ from the index; rebuild with skill-crib index",
    ]
    for id_, (query, expected) in enumerate(zip(queries, (
        ["changed", "new", "fresh"], [], [], ["changed", "new", "fresh"],
    )), 1):
        answer = check_tool_answer("search_skills", {"query": query}, expect_result(out.replies[id_], id_))
        assert set(answer) == {"skills", "unavailable_skill_ids"}
        assert [skill["id"] for skill in answer["skills"]] == expected
        assert answer["unavailable_skill_ids"] == ["broken"]
    assert out.replies[1]["result"]["structuredContent"]["skills"][0]["description"] == "Current revision"


@pytest.mark.parametrize("version", ALL_VERSIONS, ids=str)
def test_an_unknown_tool_is_32602_in_every_version(version):
    out = run(call_in(version, "delete_everything-9f3", {}))
    error = expect_error(out.replies[-1], -32602, 1)
    assert error["message"] == "unknown tool"
    assert b"delete_everything" not in out.stdout  # the name the caller sent is never echoed


BAD_ARGUMENTS = (
    {},
    {"query": 5},
    {"query": "a", "extra": 1},
    {"query": "a", "limit": True},
    {"query": "a", "limit": 1.5},
    {"query": ["a"]},
)


@pytest.mark.parametrize("version", ALL_VERSIONS, ids=str)
@pytest.mark.parametrize(
    "arguments", BAD_ARGUMENTS,
    ids=["missing", "query-number", "unknown-field", "limit-bool", "limit-fraction", "query-list"],
)
def test_bad_arguments_are_a_tool_error_from_2025_11_25_and_32602_before(version, arguments, library):
    out = run(call_in(version, "search_skills", arguments), root=library)
    reply = out.replies[-1]
    if version in TOOL_ERROR_ARGUMENTS:
        result = expect_result(reply, 1)
        assert result["isError"] is True
        obj = json.loads(result["content"][0]["text"])
        assert obj == {"code": "invalid_parameters", "message": INVALID_PARAMS_MESSAGE}
        if "structuredContent" in result:
            assert result["structuredContent"] == obj
        assert ("resultType" in result) == (version == MODERN)
    else:
        error = expect_error(reply, -32602, 1)
        assert error["message"] == INVALID_PARAMS_MESSAGE
    assert b"extra" not in out.stdout  # the message names no argument and echoes no value


def test_absent_arguments_are_an_empty_object():
    out = run([initialize("2025-11-25"), request("tools/call", 1, {"name": "search_skills"})])
    result = expect_result(out.replies[-1], 1)
    assert json.loads(result["content"][0]["text"])["code"] == "invalid_parameters"  # query is missing
    out = run([initialize("2025-06-18"), request("tools/call", 1, {"name": "search_skills"})])
    expect_error(out.replies[-1], -32602, 1)


@pytest.mark.parametrize("version", [MODERN, "2025-03-26"], ids=["modern", "legacy"])
@pytest.mark.parametrize("literal, error_code", [
    pytest.param(b"1.0000000000000001", "invalid_parameters", id="rounded-fraction"),
    pytest.param(b"10.0", None, id="decimal-integer"),
    pytest.param(b"1e1", None, id="exponent-integer"),
    pytest.param(b"1.0000000000000000", None, id="zero-fraction"),
    pytest.param(b"100e-02", None, id="negative-integer-exponent"),
    pytest.param(b"1e309", "limit_out_of_range", id="overflow"),
    pytest.param(b"-1e309", "limit_out_of_range", id="negative-overflow"),
    pytest.param(b"1e10000000", "limit_out_of_range", id="huge-exponent"),
    pytest.param(b"1" + b"0" * 309, "limit_out_of_range", id="large-integer"),
    pytest.param(b"1." + b"0" * 309 + b"1e309", "invalid_parameters", id="fractional-overflow"),
    pytest.param(b"1e-500", "invalid_parameters", id="underflow"),
    pytest.param(b"1e-" + b"9" * 5000, "invalid_parameters", id="huge-negative-exponent"),
    pytest.param(b"0e-" + b"9" * 5000, "limit_out_of_range", id="zero-huge-exponent"),
])
def test_search_limit_uses_the_exact_wire_numbers(library, version, literal, error_code):
    *setup, message = call_in(version, "search_skills", {"query": "x", "limit": "TOKEN"})
    line = line_of(message).replace(b'"TOKEN"', literal)
    reply = run([*setup, line], root=library).replies[-1]
    if version not in TOOL_ERROR_ARGUMENTS and error_code == "invalid_parameters":
        assert expect_error(reply, -32602, 1)["message"] == INVALID_PARAMS_MESSAGE
        return
    result = expect_result(reply, 1)
    assert result.get("isError", False) == (error_code is not None)
    if error_code is not None:
        assert json.loads(result["content"][0]["text"])["code"] == error_code


@pytest.mark.parametrize("version", ALL_VERSIONS, ids=str)
def test_a_range_error_is_a_tool_error_not_invalid_parameters(version, library):
    out = run(call_in(version, "search_skills", {"query": "a", "limit": 0}), root=library)
    result = expect_result(out.replies[-1], 1)
    assert result["isError"] is True
    assert check_tool_answer("search_skills", {"query": "a", "limit": 0}, result)["code"] == "limit_out_of_range"


@pytest.mark.parametrize("version", ALL_VERSIONS, ids=str)
@pytest.mark.parametrize(
    "params",
    [{}, {"name": 5}, {"name": None}, {"name": "search_skills", "arguments": []}, {"name": "search_skills", "arguments": None}, {"name": "search_skills", "arguments": "q"}],
    ids=["missing", "numeric-name", "null-name", "array-args", "null-args", "text-args"],
)
def test_a_malformed_tools_call_is_32602_in_every_version(version, params):
    lines = [modern("tools/call", 1, **params)] if version == MODERN else [initialize(version), request("tools/call", 1, params)]
    expect_error(run(lines).replies[-1], -32602, 1)


def test_tools_call_without_params_is_32602():
    out = run([initialize(), request("tools/call", 1)])
    expect_error(out.replies[-1], -32602, 1)


# ---------------------------------------------------------------------------
# Methods, framing, Invalid Request.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method", ["resources/list", "prompts/list", "completion/complete", "tools", "", "Initialize"],
    ids=["resources", "prompts", "completion", "tools", "empty", "capitalized"],
)
def test_unknown_method_is_32601(method):
    out = run([initialize(), request(method, 2)])
    expect_error(out.replies[-1], -32601, 2)
    expect_error(run([request(method, 3)]).replies[0], -32601, 3)  # also before any initialize
    expect_error(run([modern(method, 4)]).replies[0], -32601, 4)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(b"this is not json", id="words"),
        pytest.param(b"\xff\xfe\xff", id="invalid-utf8"),
        pytest.param(b"{'a': 1}", id="single-quotes"),
        pytest.param(b'{"jsonrpc":"2.0"', id="truncated"),
        pytest.param(b"NaN", id="nan"),
        pytest.param(b"", id="empty"),
        pytest.param(b"  ", id="blank"),
        pytest.param(b"[" * 100000, id="too-deep"),
        pytest.param(b"\xef\xbb\xbf{}", id="byte-order-mark"),
        pytest.param(b'{"a":Infinity}', id="infinity"),
    ],
)
def test_a_line_that_is_not_json_is_32700_and_the_next_line_is_served(bad):
    out = run([bad, request("ping", 2)])
    expect_error(out.replies[0], -32700, None)
    assert out.replies[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}
    assert len(out.lines) == 2


@pytest.mark.parametrize(
    "value", [b"5", b'"text"', b"null", b"true", b"1.5"],
    ids=["integer", "string", "null", "bool", "fraction"],
)
def test_a_non_object_request_is_32600(value):
    out = run([value, request("ping", 2)])
    expect_error(out.replies[0], -32600, None)
    assert out.replies[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_a_notification_gets_no_reply():
    out = run(
        [
            notification("notifications/initialized"),
            notification("notifications/cancelled", {"requestId": 3, "reason": "x"}),
            notification("no/such/method"),
            notification("tools/call", {"name": "search_skills", "arguments": {"query": "x"}}),
            notification("ping"),
            request("ping", 2),
        ]
    )
    assert out.replies == [{"jsonrpc": "2.0", "id": 2, "result": {}}]
    assert out.stderr == ""


@pytest.mark.parametrize("lines", [[], [initialize()]], ids=["fresh", "initialized"])
def test_ping_answers_empty(lines):
    out = run([*lines, request("ping", 7), request("ping", "seven")])
    assert out.replies[-2:] == [{"jsonrpc": "2.0", "id": 7, "result": {}}, {"jsonrpc": "2.0", "id": "seven", "result": {}}]


def test_the_end_of_input_ends_the_loop_and_a_last_line_without_lf_is_served():
    stdin = io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\r\n{"jsonrpc":"2.0","id":2,"method":"ping"}')
    sink = Sink()
    protocol.serve_stdio(stdin, sink, io.StringIO(), root=Path("x"), expose_skill_root=False)
    assert sink.getvalue() == b'{"jsonrpc":"2.0","id":1,"result":{}}\n{"jsonrpc":"2.0","id":2,"result":{}}\n'
    sink = Sink()
    protocol.serve_stdio(io.BytesIO(b""), sink, io.StringIO(), root=Path("x"), expose_skill_root=False)
    assert sink.getvalue() == b""


def test_stdout_carries_only_protocol_lines_utf8_and_lf(library):
    identifier = "идентификатор-ü"
    out = run(
        [initialize(), request("tools/call", identifier, {"name": "search_skills", "arguments": {"query": "навык"}}), request("ping", 3)],
        root=library,
    )
    assert len(out.writes) == 3 and out.flushes >= 3
    for write in out.writes:
        text = write.decode("utf-8")  # strict
        assert text.endswith("\n") and "\r" not in text and text.count("\n") == 1
        json.loads(text)
    reply = out.replies[1]
    assert reply["id"] == identifier
    assert "навык".encode() in out.stdout  # raw UTF-8, not \u escapes
    assert b"\\u04" not in out.stdout
    assert out.stderr == ""


def test_the_cyrillic_skill_round_trips(library):
    out = run(call_in("2025-11-25", "read_skill", {"skill_id": "cyr"}), root=library)
    obj = check_tool_answer("read_skill", {"skill_id": "cyr"}, expect_result(out.replies[-1], 1))
    assert "Текст." in obj["content"]


@pytest.mark.parametrize(
    ("message", "code", "id_"),
    [
        ({"id": 1, "method": "ping"}, -32600, 1),
        ({"jsonrpc": "1.0", "id": 2, "method": "ping"}, -32600, 2),
        ({"jsonrpc": 2.0, "id": 3, "method": "ping"}, -32600, 3),
        ({"method": "ping"}, -32600, None),
        ({"jsonrpc": "2.0", "id": 4}, -32600, 4),
        ({"jsonrpc": "2.0", "id": 5, "method": 1}, -32600, 5),
        ({"jsonrpc": "2.0", "method": 1, "params": "bar"}, -32600, None),
        ({"jsonrpc": "2.0", "id": 6, "method": ["ping"]}, -32600, 6),
        ({"jsonrpc": "2.0", "id": 7, "method": "ping", "params": []}, -32602, 7),
        ({"jsonrpc": "2.0", "id": 8, "method": "ping", "params": [1, 2]}, -32602, 8),
        ({"jsonrpc": "2.0", "id": 9, "method": "ping", "params": "x"}, -32600, 9),
        ({"jsonrpc": "2.0", "id": 10, "method": "ping", "params": 5}, -32600, 10),
        ({"jsonrpc": "2.0", "id": 11, "method": "ping", "params": True}, -32600, 11),
        ({"jsonrpc": "2.0", "id": 12, "method": "ping", "params": None}, -32600, 12),
        ({"jsonrpc": "2.0", "id": True, "method": "ping", "params": []}, -32600, None),
        ({"jsonrpc": "2.0", "id": 13, "method": "notifications/initialized"}, -32600, 13),
        ({"jsonrpc": "2.0", "id": "n", "method": "notifications/cancelled", "params": {}}, -32600, "n"),
        ({"jsonrpc": "2.0", "id": 14, "method": "notifications/no-such"}, -32600, 14),
    ],
    ids=[
        "no-version", "legacy", "numeric", "bare", "no-method", "numeric-method",
        "bad-notice", "array-method", "array-params", "pair-params", "text-params", "number-params",
        "bool-params", "null-params", "bool-id", "initialized", "cancelled", "unknown-notice",
    ],
)
def test_a_message_that_is_not_a_valid_request_is_32600_by_its_own_rule(message, code, id_):
    out = run([message, request("ping", 99)])
    expect_error(out.replies[0], code, id_)
    assert out.replies[1] == {"jsonrpc": "2.0", "id": 99, "result": {}}
    assert out.stderr == ""


@pytest.mark.parametrize("params", ["bar", [1], 5, True, None], ids=["text", "list", "number", "bool", "null"])
def test_a_notification_whose_params_are_not_an_object_is_dropped_with_one_stderr_line(params):
    out = run([{"jsonrpc": "2.0", "method": "notifications/initialized", "params": params}, request("ping", 2)])
    assert out.replies == [{"jsonrpc": "2.0", "id": 2, "result": {}}]
    assert out.stderr.splitlines() == ["skill-crib: a notification held parameters that are not an object and was ignored"]


@pytest.mark.parametrize(
    "response",
    [
        {"jsonrpc": "2.0", "id": 1, "result": {}},
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "x"}},
        {"jsonrpc": "2.0", "id": None, "result": "x"},
        {"id": 1, "result": 1},
        {"jsonrpc": "2.0", "id": 1, "result": "\ud800"},  # its members are not walked, and nothing is echoed
    ],
    ids=["result", "error", "null-id", "no-version", "surrogate"],
)
def test_an_inbound_response_is_dropped_without_a_reply(response):
    out = run([response, request("ping", 2)])
    assert out.replies == [{"jsonrpc": "2.0", "id": 2, "result": {}}]
    assert out.stderr.splitlines() == ["skill-crib: a JSON-RPC response was received and was ignored"]


# ---------------------------------------------------------------------------
# The request id.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "id_", [0, 1, -5, 10**20, "x", "", "a b", "идент", 'a"b\\c\nd'],
    ids=["zero", "one", "negative", "large", "string", "empty", "space", "cyrillic", "escaped"],
)
def test_a_usable_id_is_echoed_exactly(id_):
    out = run([request("ping", id_)])
    assert out.replies == [{"jsonrpc": "2.0", "id": id_, "result": {}}]
    assert len(out.lines) == 1


@pytest.mark.parametrize(
    "line",
    [
        b'{"jsonrpc":"2.0","id":true,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":false,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":1.5,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":1.0,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":1e2,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":null,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":{},"method":"ping"}',
        b'{"jsonrpc":"2.0","id":[1],"method":"ping"}',
    ],
    ids=["true", "false", "fraction", "decimal", "exponent", "null", "object", "array"],
)
def test_the_null_id_constant_is_used_only_without_a_usable_id(line):
    # An id that is not usable is Invalid Request by the inbound rule, `-32600` with `id: null`,
    # never a successful reply and never a notification; the next request is served.
    out = run([line, request("ping", 9)])
    assert len(out.lines) == 2
    expect_error(out.replies[0], -32600, None)
    assert out.replies[1] == {"jsonrpc": "2.0", "id": 9, "result": {}}


def test_a_notification_whose_handling_raises_gets_no_reply(monkeypatch):
    def boom(self, method, params):
        raise RuntimeError("defect")

    monkeypatch.setattr(protocol._Session, "on_notification", boom)
    out = run([notification("notifications/initialized"), request("ping", 2)])
    assert out.replies == [{"jsonrpc": "2.0", "id": 2, "result": {}}]
    assert out.stderr.splitlines() == ["skill-crib: a notification could not be handled and was ignored"]


def test_step_three_is_reached_only_without_a_usable_id(monkeypatch):
    def refuse(value):
        raise TypeError("cannot serialise")

    monkeypatch.setattr(protocol, "_dumps", refuse)
    out = run([b"5", request("ping", 3), request("ping", "s")], allow_null_constant=True)
    # A message with no usable id, whose reply is owed, gets the constant; a request with a
    # usable id never does: it keeps its id through step 2.
    assert out.lines[0].decode() == NULL_ID_CONSTANT
    assert out.replies[1] == {"jsonrpc": "2.0", "id": 3, "error": {"code": -32603, "message": "internal error"}}
    assert out.replies[2] == {"jsonrpc": "2.0", "id": "s", "error": {"code": -32603, "message": "internal error"}}


# ---------------------------------------------------------------------------
# Encoding is total.
# ---------------------------------------------------------------------------

SURROGATE = "\ud800"
ASTRAL = "\U0001d11e"


def stub_result(**fields):
    return {"skills": [], "unavailable_skill_ids": [], **fields}


SURROGATE_RESULTS = {
    "name": stub_result(skills=[{"id": "a", "name": f"x{SURROGATE}", "description": "d", "skill_bytes": 1}]),
    "description": stub_result(skills=[{"id": "a", "name": "n", "description": SURROGATE, "skill_bytes": 1}]),
    "id": stub_result(skills=[{"id": f"{SURROGATE}", "name": "n", "description": "d", "skill_bytes": 1}]),
    "content": {"id": "a", "content": f"text {SURROGATE} text", "skill_bytes": 1, "unavailable_paths": []},
    "key": {SURROGATE: 1},
    "ids_list": stub_result(unavailable_skill_ids=[SURROGATE]),
}


@pytest.mark.parametrize("version", ["2024-11-05", "2025-11-25", MODERN], ids=str)
@pytest.mark.parametrize("where", list(SURROGATE_RESULTS), ids=str)
def test_a_response_can_never_fail_to_encode(where, version, monkeypatch):
    monkeypatch.setattr(tools, "call_tool", lambda *a, **k: (False, SURROGATE_RESULTS[where]))
    out = run([*call_in(version, "search_skills", {"query": "q"}, id_=5), initialize(), request("ping", 6)])
    served = [reply for reply in out.replies if reply.get("id") == 5]
    assert len(served) == 1
    result = expect_result(served[0], 5)
    assert result["isError"] is True
    obj = json.loads(result["content"][0]["text"])
    assert obj["code"] == "internal_error" and obj["message"]
    if "structuredContent" in result:
        assert result["structuredContent"] == obj
    assert ("resultType" in result) == (version == MODERN)
    assert out.replies[-1] == {"jsonrpc": "2.0", "id": 6, "result": {}}  # the next request is still served
    for line in out.lines:
        line.decode("utf-8")  # strict
    assert b"\xed\xa0\x80" not in out.stdout


def test_a_character_above_the_basic_plane_is_served_as_it_is(monkeypatch):
    payload = stub_result(skills=[{"id": "a", "name": f"clef {ASTRAL}", "description": "d", "skill_bytes": 1}])
    monkeypatch.setattr(tools, "call_tool", lambda *a, **k: (False, payload))
    out = run(call_in("2025-11-25", "search_skills", {"query": "q"}, id_=5))
    result = expect_result(out.replies[-1], 5)
    assert result["isError"] is False
    assert result["structuredContent"]["skills"][0]["name"] == f"clef {ASTRAL}"
    assert ASTRAL.encode("utf-8") in out.stdout


def cyclic():
    loop: list = []
    loop.append(loop)
    return {"loop": loop}


def too_deep():
    value: list = []
    for _ in range(100000):
        value = [value]
    return {"deep": value}


BAD_RESULTS = {
    "set": lambda: {"x": {1, 2}},
    "bytes": lambda: {"x": b"raw"},
    "nan": lambda: {"x": float("nan")},
    "infinity": lambda: {"x": float("inf")},
    "cycle": cyclic,
    "depth": too_deep,
    "late-surrogate": lambda: {"a": "x" * 100000, "z": SURROGATE},
    "object": lambda: {"x": object()},
}


@pytest.mark.parametrize("kind", list(BAD_RESULTS), ids=str)
def test_an_encoding_failure_never_writes_a_partial_line(kind, monkeypatch):
    monkeypatch.setattr(tools, "call_tool", lambda *a, **k: (False, BAD_RESULTS[kind]()))
    out = run([*call_in("2025-11-25", "search_skills", {"query": "q"}, id_=4), request("ping", 5)])
    # stdout holds whole lines only: exactly one line per request (initialize, the call, ping).
    assert out.stdout.endswith(b"\n")
    assert len(out.writes) == 3 == len(out.lines)
    result = out.replies[1]["result"]
    if kind == "depth" and result["isError"] is False:
        # Whether a 100000-deep list encodes depends on the Python (the recursion guard follows
        # the real C stack on 3.14 and later): the invariant is a whole line, not the outcome.
        assert "deep" in json.loads(result["content"][0]["text"])
    else:
        assert json.loads(result["content"][0]["text"])["code"] == "internal_error"
    assert out.replies[1]["id"] == 4
    assert out.replies[2] == {"jsonrpc": "2.0", "id": 5, "result": {}}


def test_the_tool_returning_something_that_is_not_an_answer_is_internal_error(monkeypatch):
    monkeypatch.setattr(tools, "call_tool", lambda *a, **k: "not a tuple")
    out = run(call_in("2025-11-25", "search_skills", {"query": "q"}, id_=4))
    obj = json.loads(out.replies[-1]["result"]["content"][0]["text"])
    assert obj["code"] == "internal_error" and "could not encode its answer" in obj["message"]


class Ошибка(Exception):  # a class name outside ASCII, and still `\w`
    pass


@pytest.mark.parametrize("version", ["2024-11-05", "2025-11-25", MODERN], ids=str)
def test_a_tool_that_raises_is_internal_error_that_says_the_tool_failed(version, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("defect with a secret path")

    monkeypatch.setattr(tools, "call_tool", boom)
    out = run([*call_in(version, "read_skill", {"skill_id": "a"}, id_=4), request("ping", 5)])
    result = expect_result(out.replies[-2], 4)
    obj = json.loads(result["content"][0]["text"])
    assert obj == {
        "code": "internal_error",
        "message": "The read_skill call failed with an unexpected RuntimeError; this is a defect in the server",
    }
    assert "structuredContent" not in result or result["structuredContent"] == obj
    assert out.replies[-1] == {"jsonrpc": "2.0", "id": 5, "result": {}}
    assert out.stderr.splitlines() == ["skill-crib: the read_skill call failed with an unexpected RuntimeError"]
    assert "secret" not in out.stderr and b"secret" not in out.stdout


def test_a_failed_tool_with_a_class_name_outside_ascii_reaches_stderr_escaped(monkeypatch):
    def boom(*args, **kwargs):
        raise Ошибка("x")

    monkeypatch.setattr(tools, "call_tool", boom)
    stdin = io.BytesIO(b"".join(line_of(item) + b"\n" for item in call_in("2025-11-25", "search_skills", {"query": "q"}, id_=4)))
    raw = io.BytesIO()
    stderr = io.TextIOWrapper(raw, encoding="ascii", errors="strict", newline="\n")  # refuses non-ASCII
    protocol.serve_stdio(stdin, Sink(), stderr, root=Path("x"), expose_skill_root=False)
    stderr.flush()
    written = raw.getvalue().decode("ascii")
    assert written == "skill-crib: the search_skills call failed with an unexpected \\u041e\\u0448\\u0438\\u0431\\u043a\\u0430\n"


def test_a_diagnostic_phrase_outside_ascii_is_escaped_not_lost():
    raw = io.BytesIO()
    stderr = io.TextIOWrapper(raw, encoding="ascii", errors="strict", newline="\n")
    protocol._Session(stderr, Path("x"), False).log("caf\u00e9 \u0434")
    stderr.flush()
    assert raw.getvalue() == b"skill-crib: caf\\xe9 \\u0434\n"


def test_a_tool_that_raises_is_internal_error_and_the_next_request_is_served(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("defect")

    monkeypatch.setattr(tools, "call_tool", boom)
    out = run([*call_in("2025-11-25", "search_skills", {"query": "q"}, id_=4), request("ping", 5)])
    assert json.loads(out.replies[1]["result"]["content"][0]["text"])["code"] == "internal_error"
    assert out.replies[-1] == {"jsonrpc": "2.0", "id": 5, "result": {}}


def test_an_encoding_failure_logs_that_the_reply_could_not_be_encoded(monkeypatch):
    monkeypatch.setattr(tools, "call_tool", lambda *a, **k: (False, {"x": {1}}))
    out = run(call_in("2025-11-25", "search_skills", {"query": "q"}, id_=4))
    obj = json.loads(out.replies[-1]["result"]["content"][0]["text"])
    assert obj["code"] == "internal_error" and "could not encode its answer" in obj["message"]
    assert out.stderr.splitlines() == ["skill-crib: a reply could not be encoded: TypeError"]


class ShortWriter(io.RawIOBase):
    """A raw stdout that takes at most ten bytes per call, as `FileIO` may."""

    def __init__(self) -> None:
        self.data = bytearray()
        self.calls = 0

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:
        self.calls += 1
        taken = bytes(data)[:10]
        self.data += taken
        return len(taken)


def test_a_raw_stream_that_takes_a_few_bytes_at_a_time_still_gets_whole_lines():
    stdin = io.BytesIO(b"".join(line_of(item) + b"\n" for item in [initialize(), request("tools/list", 2), request("ping", 3)]))
    sink = ShortWriter()
    protocol.serve_stdio(stdin, sink, io.StringIO(), root=Path("x"), expose_skill_root=False)
    lines = bytes(sink.data).split(b"\n")
    assert lines[-1] == b"" and len(lines) == 4
    assert [json.loads(line)["id"] for line in lines[:-1]] == [0, 2, 3]
    assert sink.calls > 3


class StuckWriter(io.RawIOBase):
    def writable(self) -> bool:
        return True

    def write(self, data):
        return None  # a non-blocking raw stream that can take nothing


def test_a_stream_that_takes_nothing_ends_the_loop_instead_of_spinning():
    stdin = io.BytesIO(line_of(request("ping", 1)) + b"\n")
    protocol.serve_stdio(stdin, StuckWriter(), io.StringIO(), root=Path("x"), expose_skill_root=False)


def test_a_surrogate_id_request_then_a_valid_request():
    first = b'{"jsonrpc":"2.0","id":"' + SURROGATE_ESCAPE + b'","method":"ping"}'
    assert len(SURROGATE_ESCAPE) == 6
    out = run([first, b'{"jsonrpc":"2.0","id":2,"method":"ping"}'])
    assert len(out.lines) == 2
    assert out.replies[0]["id"] is None and out.replies[0]["error"]["code"] == -32600
    assert set(out.replies[0]) == {"jsonrpc", "id", "error"}
    assert out.lines[0].startswith(b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,')
    assert out.lines[1] == b'{"jsonrpc":"2.0","id":2,"result":{}}'
    for line in out.lines:
        line.decode("utf-8")
    assert b"\xed" not in out.stdout and b"ud800" not in out.stdout.lower()


def wire(template: bytes) -> bytes:
    return template.replace(b"@", SURROGATE_ESCAPE)


# Task 4's rule 2, Q19 (a): where the surrogate is decides the answer.
INBOUND_CASES = {
    "method-with-id": (wire(b'{"jsonrpc":"2.0","id":1,"method":"pi@ng"}'), -32600, 1),
    "method-without-id": (wire(b'{"jsonrpc":"2.0","method":"pi@ng"}'), -32600, None),
    "notice-method": (wire(b'{"jsonrpc":"2.0","method":"notifications/@"}'), -32600, None),
    # Q19 rule 2 governs: a surrogate in `method` is not a notification, whatever its `params`.
    "notice-text-params": (wire(b'{"jsonrpc":"2.0","method":"pi@ng","params":"x"}'), -32600, None),
    "notice-num-params": (wire(b'{"jsonrpc":"2.0","method":"pi@ng","params":5}'), -32600, None),
    "notice-array-params": (wire(b'{"jsonrpc":"2.0","method":"pi@ng","params":[1]}'), -32600, None),
    "method-text-params": (wire(b'{"jsonrpc":"2.0","id":2,"method":"pi@ng","params":"x"}'), -32600, 2),
    "method-array-params": (wire(b'{"jsonrpc":"2.0","id":9,"method":"pi@ng","params":[]}'), -32600, 9),
    "params-with-usable-id": (wire(b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"@"}}'), -32600, 3),
    "params-with-string-id": (wire(b'{"jsonrpc":"2.0","id":"s","method":"ping","params":{"x":["a",{"y":"@"}]}}'), -32600, "s"),
    "key-with-id": (wire(b'{"jsonrpc":"2.0","id":4,"method":"ping","params":{"k@":1}}'), -32600, 4),
    "other-member-with-id": (wire(b'{"jsonrpc":"2.0","id":5,"method":"ping","extra":"@"}'), -32600, 5),
    "top-level-key-with-id": (wire(b'{"jsonrpc":"2.0","id":6,"method":"ping","@":1}'), -32600, 6),
    "modern-meta-with-id": (wire(b'{"jsonrpc":"2.0","id":7,"method":"tools/list","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{},"x":"@"}}}'), -32600, 7),
    "arguments-with-id": (wire(b'{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"search_skills","arguments":{"query":"@"}}}'), -32600, 8),
}


@pytest.mark.parametrize("case", list(INBOUND_CASES), ids=str)
def test_each_inbound_surrogate_case_gets_its_rule(case):
    line, code, id_ = INBOUND_CASES[case]
    out = run([line, request("ping", 99)])
    assert len(out.lines) == 2
    expect_error(out.replies[0], code, id_)
    assert out.replies[1] == {"jsonrpc": "2.0", "id": 99, "result": {}}
    assert b"ud800" not in out.stdout.lower() and out.stderr == ""


def test_a_notification_with_a_surrogate_is_dropped_with_one_stderr_line():
    line = wire(b'{"jsonrpc":"2.0","method":"notifications/initialized","params":{"x":"@"}}')
    out = run([line, request("ping", 99)])
    assert out.replies == [{"jsonrpc": "2.0", "id": 99, "result": {}}]
    assert out.stderr.splitlines() == ["skill-crib: a notification held text that is not Unicode and was ignored"]
    assert "ud800" not in out.stderr.lower()


def test_a_surrogate_in_a_batch_element_is_that_elements_rule():
    batch = b'[' + wire(b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":"@"}}') + b"," + b'{"jsonrpc":"2.0","id":2,"method":"ping"}]'
    out = run([initialize("2025-03-26"), batch])
    elements = out.replies[1]
    expect_error(elements[0], -32600, 1)
    assert elements[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}


@pytest.mark.parametrize(
    "id_", ["abc", "идент", 'q"\n\\', 12, 10**25],
    ids=["string", "cyrillic", "escaped", "integer", "large"],
)
@pytest.mark.parametrize("version", ["2025-03-26", "2025-11-25", MODERN], ids=str)
def test_step_two_keeps_the_id_exactly_as_id_bytes_encoded_it(id_, version, monkeypatch):
    monkeypatch.setattr(tools, "call_tool", lambda *a, **k: (False, {"x": {1}}))
    out = run(call_in(version, "search_skills", {"query": "q"}, id_=id_))
    expected = json.dumps(id_, ensure_ascii=False).encode("utf-8")
    line = out.lines[-1]
    assert line.startswith(b'{"jsonrpc":"2.0","id":' + expected + b',"result":{')
    assert out.replies[-1]["id"] == id_


@pytest.mark.parametrize("version", ["2024-11-05", "2025-06-18", MODERN], ids=str)
def test_a_reply_that_cannot_be_serialised_keeps_its_id(version, monkeypatch):
    # tools/call: an isError result with internal_error, keeping the id.
    monkeypatch.setattr(tools, "call_tool", lambda *a, **k: (False, {"x": {1, 2}}))
    seen: list[tuple[object, bool]] = []
    real_dumps = json.dumps

    def spy(value, *args, **kwargs):
        try:
            text = real_dumps(value, *args, **kwargs)
        except Exception:
            seen.append((value, True))
            raise
        seen.append((value, False))
        return text

    monkeypatch.setattr(json, "dumps", spy)
    lines = [modern("tools/call", 7, name="search_skills", arguments={"query": "q"})] if version == MODERN else [
        initialize(version),
        request("tools/call", 7, {"name": "search_skills", "arguments": {"query": "q"}}),
    ]
    out = run(lines)
    monkeypatch.setattr(json, "dumps", real_dumps)
    result = expect_result(out.replies[-1], 7)
    assert result["isError"] is True and json.loads(result["content"][0]["text"])["code"] == "internal_error"
    assert ("structuredContent" in result) == (version != "2024-11-05")
    assert ("resultType" in result) == (version == MODERN)
    failed = [index for index, (_, raised) in enumerate(seen) if raised]
    assert failed, "the probe never reached the serialiser"
    assert failed[-1] == len(seen) - 1, "step 2 called json.dumps after the failure"
    # Encoding and continuation.
    out.stdout.decode("utf-8")
    again = run([*lines, request("ping", 8)])
    assert again.replies[-1] == {"jsonrpc": "2.0", "id": 8, "result": {}}


@pytest.mark.parametrize("version", ["2025-11-25", MODERN], ids=str)
def test_a_tools_list_that_cannot_be_serialised_is_32603_with_its_id(version, monkeypatch):
    monkeypatch.setattr(tools, "TOOL_DEFINITIONS", ({"name": "search_skills", "bad": {1}},))
    out = run([*as_version(version, "tools/list", 7), initialize(), request("ping", 8)])
    error = expect_error(out.replies[0 if version == MODERN else 1], -32603, 7)
    assert error == {"code": -32603, "message": "internal error"}
    assert out.replies[-1] == {"jsonrpc": "2.0", "id": 8, "result": {}}


def _module_level_bytes_names() -> set[str]:
    return {name for name, value in vars(protocol).items() if isinstance(value, bytes)}


def _leaves(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BinOp):
        assert isinstance(node.op, ast.Add), "step two is concatenation only"
        return _leaves(node.left) + _leaves(node.right)
    return [node]


@pytest.mark.parametrize(
    "name", ["_minimal_reply", "_subscription_acknowledgment", "_subscription_completion"],
    ids=["minimal", "ack", "completion"],
)
def test_step_two_cannot_fail(name):
    """An AST check: the function is one `return` of a concatenation whose parts are
    module-level `bytes` constants and its own arguments, with no call, so it cannot raise."""
    module = ast.parse(PROTOCOL_SOURCE.read_text(encoding="utf-8"))
    functions = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == name]
    assert len(functions) == 1, name
    function = functions[0]
    body = [node for node in function.body if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))]
    assert len(body) == 1 and isinstance(body[0], ast.Return), "one return statement"
    assert not any(isinstance(node, (ast.Call, ast.Subscript, ast.Attribute, ast.Lambda)) for node in ast.walk(body[0]))
    arguments = {argument.arg for argument in function.args.args}
    constants = _module_level_bytes_names()
    leaves = _leaves(body[0].value)
    assert len(leaves) >= 3
    for leaf in leaves:
        assert isinstance(leaf, ast.Name), ast.dump(leaf)
        assert leaf.id in arguments or leaf.id in constants, leaf.id
    assert any(leaf.id in arguments for leaf in leaves)


def test_step_two_tails_are_module_level_bytes():
    assert isinstance(protocol._TAIL_ERROR, bytes) and isinstance(protocol._HEAD, bytes)
    assert set(protocol._CALL_TAILS) == set(ALL_VERSIONS)
    assert all(isinstance(tail, bytes) for tail in protocol._CALL_TAILS.values())
    assert protocol._NULL_ID_REPLY.decode("ascii") == NULL_ID_CONSTANT
    # Step 2 for a method other than tools/call is the constant's shape with the id spliced in.
    assert protocol._minimal_reply(b"7", protocol._TAIL_ERROR) == b'{"jsonrpc":"2.0","id":7,"error":{"code":-32603,"message":"internal error"}}'


def _is_name(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def test_every_tail_step_two_can_take_is_a_module_level_bytes_constant_built_at_import():
    module = ast.parse(PROTOCOL_SOURCE.read_text(encoding="utf-8"))
    assigned: list[ast.AST] = []
    spliced: list[ast.AST] = []
    for node in ast.walk(module):
        if isinstance(node, ast.Assign):
            assigned += [node.value for target in node.targets if isinstance(target, ast.Attribute) and target.attr == "tail"]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Attribute) and node.target.attr == "tail" and node.value:
            assigned.append(node.value)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Attribute) and node.target.attr == "tail":
            pytest.fail("a tail is assigned, never extended")
        elif isinstance(node, ast.Call) and _is_name(node.func, "_minimal_reply"):
            assert len(node.args) == 2 and not node.keywords
            spliced.append(node.args[1])
    assert len(assigned) >= 2 and len(spliced) >= 2
    for value in assigned:  # every `ctx.tail = ...`
        is_error = _is_name(value, "_TAIL_ERROR")
        is_call_tail = isinstance(value, ast.Subscript) and _is_name(value.value, "_CALL_TAILS")
        assert is_error or is_call_tail, ast.dump(value)
    for value in spliced:  # every caller of step 2 passes the context's tail and nothing else
        assert isinstance(value, ast.Attribute) and value.attr == "tail" and _is_name(value.value, "ctx"), ast.dump(value)
    # The constants are bytes at import and are not rebuilt later: they are assigned only at module level.
    names = {"_TAIL_ERROR", "_CALL_TAILS"}
    top_level = {target.id for node in module.body if isinstance(node, (ast.Assign, ast.AnnAssign)) for target in ([node.target] if isinstance(node, ast.AnnAssign) else node.targets) if isinstance(target, ast.Name)}
    assert names <= top_level
    for node in ast.walk(module):
        if isinstance(node, ast.FunctionDef):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Global):
                    assert not names & set(inner.names)
    assert isinstance(protocol._TAIL_ERROR, bytes) and all(isinstance(tail, bytes) for tail in protocol._CALL_TAILS.values())


def test_the_tails_actually_used_are_the_module_constants(monkeypatch):
    used: list[bytes] = []
    real = protocol._minimal_reply

    def spy(id_bytes, tail):
        used.append(tail)
        return real(id_bytes, tail)

    monkeypatch.setattr(protocol, "_minimal_reply", spy)
    monkeypatch.setattr(tools, "call_tool", lambda *a, **k: (False, {"x": {1}}))
    for version in ALL_VERSIONS:
        run(call_in(version, "search_skills", {"query": "q"}))
    monkeypatch.setattr(tools, "TOOL_DEFINITIONS", ({"name": "search_skills", "bad": {1}},))
    run([request("tools/list", 3)])
    run(as_version(MODERN, "tools/list", 4))
    allowed = {protocol._TAIL_ERROR, *protocol._CALL_TAILS.values()}
    assert len(used) >= len(ALL_VERSIONS) and set(used) <= allowed
    assert protocol._TAIL_ERROR in used and any(tail in used for tail in protocol._CALL_TAILS.values())


# ---------------------------------------------------------------------------
# The two eras, and telling them apart.
# ---------------------------------------------------------------------------


def test_server_discover_names_the_versions_the_capabilities_and_the_identity():
    out = run([modern("server/discover", 1)])
    assert expect_result(out.replies[0], 1) == {
        "resultType": "complete",
        "supportedVersions": [MODERN],
        "capabilities": {"tools": {}},
        "instructions": INSTRUCTIONS,
        "ttlMs": 300000,
        "cacheScope": "public",
        "_meta": {K_SERVER_INFO: SERVER_INFO},
    }


def test_initial_instructions_exact_content_across_all_handshakes():
    assert len(INSTRUCTIONS) == 461
    assert len(INSTRUCTIONS.encode("ascii")) == 461
    assert "\n" not in INSTRUCTIONS
    assert len(INSTRUCTIONS) <= 600
    for legacy_ver in LEGACY:
        out = run([initialize(legacy_ver, id_=1)])
        res = expect_result(out.replies[0], 1)
        assert res["instructions"] == INSTRUCTIONS
    out_modern = run([modern("server/discover", 2)])
    res_modern = expect_result(out_modern.replies[0], 2)
    assert res_modern["instructions"] == INSTRUCTIONS


def test_tools_list_mixed_eras_and_projection_does_not_mutate_definitions():
    out1 = run([initialize("2024-11-05", 1), request("tools/list", 2)])
    tools_v1 = expect_result(out1.replies[1], 2)["tools"]
    for tool in tools_v1:
        assert "annotations" not in tool
        assert "title" not in tool
    out2 = run([modern("tools/list", 3)])
    tools_modern = expect_result(out2.replies[0], 3)["tools"]
    for tool in tools_modern:
        assert tool["annotations"] == EXPECTED_ANNOTATIONS[tool["name"]]
        assert "title" not in tool
    out3 = run([initialize("2024-11-05", 4), request("tools/list", 5)])
    tools_v1_again = expect_result(out3.replies[1], 5)["tools"]
    for tool in tools_v1_again:
        assert "annotations" not in tool
    out4 = run([initialize("2025-11-25", 6), request("tools/list", 7)])
    tools_v4 = expect_result(out4.replies[1], 7)["tools"]
    for tool in tools_v4:
        assert tool["annotations"] == EXPECTED_ANNOTATIONS[tool["name"]]
    out5 = run([initialize("2024-11-05", 8), modern("tools/list", 9), request("tools/list", 10)])
    m_tools = expect_result(out5.replies[1], 9)["tools"]
    assert all("annotations" in t for t in m_tools)
    legacy_tools = expect_result(out5.replies[2], 10)["tools"]
    assert all("annotations" not in t for t in legacy_tools)
    out6 = run([initialize("unknown-future-version", 11), request("tools/list", 12)])
    fallback_tools = expect_result(out6.replies[1], 12)["tools"]
    assert all("annotations" in t for t in fallback_tools)


def test_a_modern_request_is_served_whether_or_not_an_initialize_came_before():
    before = run([modern("tools/list", 1)])
    after = run([initialize("2024-11-05"), modern("tools/list", 2)])
    assert expect_result(before.replies[0], 1)["resultType"] == "complete"
    assert expect_result(after.replies[1], 2)["resultType"] == "complete"


def test_an_unmarked_request_is_served_under_the_version_initialize_negotiated(library):
    lines = [
        initialize("2024-11-05"),
        modern("tools/call", 2, name="search_skills", arguments={"query": "alpha"}),
        request("tools/call", 3, {"name": "search_skills", "arguments": {"query": "alpha"}}),
    ]
    out = run(lines, root=library)
    assert expect_result(out.replies[1], 2)["resultType"] == "complete"
    legacy = expect_result(out.replies[2], 3)
    assert "resultType" not in legacy and "structuredContent" not in legacy  # 2024-11-05, not modern
    assert "isError" in legacy


def test_a_modern_request_does_not_open_a_session():
    out = run([modern("tools/list", 1), request("tools/list", 2)])
    assert expect_error(out.replies[1], -32602, 2)["message"] == SEND_INITIALIZE_FIRST


@pytest.mark.parametrize(
    "meta", [{"x": 1}, [], "m", None, {K_CAPS: {}}, {"io.modelcontextprotocol/protocolversion": MODERN}],
    ids=["extra", "list", "text", "null", "capabilities", "bad-case"],
)
def test_a_meta_without_the_version_key_is_unmarked(meta):
    params = {"_meta": meta}
    out = run([request("tools/list", 1, params)])
    assert expect_error(out.replies[0], -32602, 1)["message"] == SEND_INITIALIZE_FIRST


@pytest.mark.parametrize("method", ["tools/list", "tools/call"], ids=["list", "call"])
def test_an_unmarked_request_before_initialize_is_32602_with_the_fixed_message(method):
    params = {"name": "search_skills", "arguments": {"query": "x"}} if method == "tools/call" else None
    out = run([request(method, 1, params), request("ping", 2)])
    assert expect_error(out.replies[0], -32602, 1)["message"] == SEND_INITIALIZE_FIRST
    assert out.replies[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}  # an unmarked ping is answered


@pytest.mark.parametrize("method", ["server/discover", "subscriptions/listen"], ids=["discover", "listen"])
@pytest.mark.parametrize("initialised", [False, True], ids=["fresh", "initialized"])
def test_an_unmarked_modern_only_method_is_32602_in_every_state(method, initialised):
    lines = [initialize()] if initialised else []
    out = run([*lines, request(method, 5)])
    expect_error(out.replies[-1], -32602, 5)


def test_the_modern_checks_run_in_the_documented_order():
    def with_meta(meta, method="tools/list", id_=1):
        return request(method, id_, {"_meta": meta})

    caps = {K_CAPS: {}}
    cases = [
        (with_meta({K_VERSION: 20260728, **caps}), -32602),  # 1: the version is not a string
        (with_meta({K_VERSION: 20260728}), -32602),
        (with_meta({K_VERSION: "2025-11-25", **caps}), -32022),  # 2: a legacy version is never selected by _meta
        (with_meta({K_VERSION: "1999-01-01"}), -32022),  # 2 before 3
        (with_meta({K_VERSION: "2025-11-25"}, method="ping"), -32022),  # 2 before 4
        (with_meta({K_VERSION: MODERN}), -32602),  # 3: capabilities absent
        (with_meta({K_VERSION: MODERN, K_CAPS: []}), -32602),  # 3: not an object
        (with_meta({K_VERSION: MODERN, K_CAPS: None}), -32602),
        (with_meta({K_VERSION: MODERN}, method="ping"), -32602),  # 3 before 4
        (with_meta({K_VERSION: MODERN, **caps}, method="ping"), -32601),  # 4: a modern ping is removed
        (with_meta({K_VERSION: MODERN, **caps}, method="resources/list"), -32601),
        (with_meta({K_VERSION: MODERN, **caps}, method="notifications/initialized"), -32600),
    ]
    for message, code in cases:
        expect_error(run([message]).replies[0], code, 1)


def test_an_unsupported_version_is_32022_with_the_supported_and_requested_versions():
    out = run([request("tools/list", 3, {"_meta": {K_VERSION: "2025-11-25", K_CAPS: {}}})])
    error = expect_error(out.replies[0], -32022, 3)
    assert error["message"] == "Unsupported protocol version"
    assert error["data"] == {"supported": [MODERN], "requested": "2025-11-25"}


def test_clientinfo_is_optional_and_other_meta_keys_are_ignored():
    meta = {**modern_meta(), "io.modelcontextprotocol/clientInfo": {"name": "c", "version": "1"}, "other": 1}
    out = run([request("server/discover", 1, {"_meta": meta})])
    assert expect_result(out.replies[0], 1)["resultType"] == "complete"


def test_a_modern_ping_is_removed_and_a_legacy_one_stays():
    expect_error(run([modern("ping", 1)]).replies[0], -32601, 1)
    assert run([initialize(), request("ping", 2)]).replies[-1]["result"] == {}


# ---------------------------------------------------------------------------
# Subscriptions.
# ---------------------------------------------------------------------------


def expected_subscription_lines(id_) -> tuple[bytes, bytes]:
    id_text = json.dumps(id_, ensure_ascii=False)
    server_info = json.dumps(SERVER_INFO, separators=(",", ":"))
    acknowledgment = (
        '{"jsonrpc":"2.0","method":"notifications/subscriptions/acknowledged","params":'
        f'{{"_meta":{{"{K_SUBSCRIPTION}":{id_text}}},"notifications":{{}}}}}}'
    )
    completion = (
        f'{{"jsonrpc":"2.0","id":{id_text},"result":{{"resultType":"complete","_meta":'
        f'{{"{K_SUBSCRIPTION}":{id_text},"{K_SERVER_INFO}":{server_info}}}}}}}'
    )
    return acknowledgment.encode("utf-8"), completion.encode("utf-8")


@pytest.mark.parametrize("id_", [5, "sub-1", "идент"], ids=["integer", "string", "cyrillic"])
@pytest.mark.parametrize(
    "filter_", [None, {}, {"toolsListChanged": True, "resourceSubscriptions": ["x"]}],
    ids=["absent", "empty", "subscriptions"],
)
def test_subscriptions_listen_is_acknowledged_then_completed_at_once(id_, filter_):
    params = {} if filter_ is None else {"notifications": filter_}
    out = run([modern("subscriptions/listen", id_, **params), modern("tools/list", 6)])
    acknowledgment, completion = expected_subscription_lines(id_)
    assert out.lines[0] == acknowledgment and out.lines[1] == completion
    assert len(out.writes) == 3 and out.writes[0] == acknowledgment + b"\n"  # one write per line
    assert "result" in out.replies[2] and out.replies[2]["id"] == 6  # the subscription ended; the server serves on
    ack = out.replies[0]
    assert "id" not in ack and ack["params"]["notifications"] == {}  # no type of the filter is honoured
    assert ack["params"]["_meta"][K_SUBSCRIPTION] == id_


@pytest.mark.parametrize(
    "notifications", [[], "x", 5, True, None, [{}]],
    ids=["empty-list", "text", "number", "bool", "null", "object-list"],
)
def test_a_listen_whose_notifications_is_not_an_object_is_32602(notifications):
    out = run([modern("subscriptions/listen", 4, notifications=notifications)])
    expect_error(out.replies[0], -32602, 4)
    assert len(out.lines) == 1


def test_a_listen_is_checked_as_every_modern_request_is():
    expect_error(run([request("subscriptions/listen", 1, {"_meta": {K_VERSION: "2025-11-25", K_CAPS: {}}})]).replies[0], -32022, 1)
    expect_error(run([request("subscriptions/listen", 2, {"_meta": {K_VERSION: MODERN}})]).replies[0], -32602, 2)


# ---------------------------------------------------------------------------
# C1: every modern result carries `serverInfo` in its `_meta`, the fixed-byte ones too.
# ---------------------------------------------------------------------------


def test_every_modern_result_carries_server_info(library, monkeypatch):
    lines = [
        modern("server/discover", 1),
        modern("tools/list", 2),
        modern("tools/call", 3, name="search_skills", arguments={"query": "alpha"}),
        modern("tools/call", 4, name="read_skill", arguments={"skill_id": "missing"}),
        modern("tools/call", 5, name="search_skills", arguments={}),
        modern("subscriptions/listen", 6),
    ]
    out = run(lines, root=library)
    results = [reply["result"] for reply in out.replies if "result" in reply]
    assert len(results) == 6
    for result in results:
        assert result["resultType"] == "complete"
        assert result["_meta"][K_SERVER_INFO] == SERVER_INFO


def test_the_fixed_byte_subscription_completion_carries_server_info():
    out = run([modern("subscriptions/listen", "s")])
    assert out.replies[1]["result"]["_meta"] == {K_SUBSCRIPTION: "s", K_SERVER_INFO: SERVER_INFO}


def test_the_fixed_byte_step_two_tool_result_carries_server_info(monkeypatch):
    monkeypatch.setattr(tools, "call_tool", lambda *a, **k: (False, {"x": {1}}))
    out = run([modern("tools/call", 9, name="search_skills", arguments={"query": "q"})])
    result = expect_result(out.replies[0], 9)
    assert result["resultType"] == "complete"
    assert result["_meta"] == {K_SERVER_INFO: SERVER_INFO}
    assert result["isError"] is True and result["structuredContent"]["code"] == "internal_error"
    assert result["structuredContent"] == json.loads(result["content"][0]["text"])
    exchange = {"schema_version": 1, "tool": "search_skills", "arguments": {"query": "q"}, "error": result["structuredContent"]}
    assert [e.message for e in exchange_validator().iter_errors(exchange)] == []


def test_the_contract_states_the_server_info_without_exception():
    flat = " ".join(DOCS.read_text(encoding="utf-8").split())
    assert "Every modern result also carries, in its `_meta`, `io.modelcontextprotocol/serverInfo`" in flat
    assert "they omit the modern `_meta`" not in flat
    assert '"io.modelcontextprotocol/subscriptionId":ID,"io.modelcontextprotocol/serverInfo":SERVER_INFO' in flat


# ---------------------------------------------------------------------------
# Batches.
# ---------------------------------------------------------------------------


def batch(*elements) -> bytes:
    return json.dumps(list(elements)).encode("utf-8")


def test_a_batch_is_served_only_where_2025_03_26_was_negotiated():
    elements = [request("ping", 1), notification("notifications/initialized"), request("tools/list", 2), 5, request("initialize", 3, {"protocolVersion": "2025-03-26"}), request("nope", 4)]
    out = run([initialize("2025-03-26"), batch(*elements), request("ping", 9)])
    replies = out.replies[1]
    assert isinstance(replies, list) and len(out.lines) == 3
    assert replies[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert expect_result(replies[1], 2)["tools"]
    expect_error(replies[2], -32600, None)  # an element that is not an object
    expect_error(replies[3], -32600, 3)  # the handshake cannot be batched
    expect_error(replies[4], -32601, 4)
    assert len(replies) == 5  # no reply for the notification
    assert out.lines[1].startswith(b"[{") and out.lines[1].endswith(b"}]")
    assert out.replies[2] == {"jsonrpc": "2.0", "id": 9, "result": {}}


def test_a_batch_whose_elements_all_get_no_reply_gets_no_reply():
    out = run([initialize("2025-03-26"), batch(notification("notifications/initialized"), notification("x")), request("ping", 2)])
    assert len(out.lines) == 2


@pytest.mark.parametrize("negotiated", [None, "2025-11-25", "2025-06-18", "2024-11-05"], ids=str)
def test_a_batch_in_every_other_state_is_one_32600_with_null_id(negotiated):
    lines = [initialize(negotiated)] if negotiated else []
    out = run([*lines, batch(request("ping", 1), request("ping", 2)), request("ping", 3)])
    expect_error(out.replies[-2], -32600, None)
    assert out.replies[-1] == {"jsonrpc": "2.0", "id": 3, "result": {}}


@pytest.mark.parametrize("negotiated", [None, "2025-03-26", "2025-11-25"], ids=str)
def test_an_empty_array_is_32600_with_null_id_in_every_state(negotiated):
    lines = [initialize(negotiated)] if negotiated else []
    out = run([*lines, b"[]"])
    expect_error(out.replies[-1], -32600, None)


def test_a_batch_holding_a_modern_request_is_32600_even_in_2025_03_26():
    out = run([initialize("2025-03-26"), batch(request("ping", 1), modern("tools/list", 2)), request("ping", 3)])
    expect_error(out.replies[1], -32600, None)
    assert out.replies[2] == {"jsonrpc": "2.0", "id": 3, "result": {}}


def test_a_batch_encodes_each_reply_on_its_own(monkeypatch, library):
    real = tools.call_tool
    monkeypatch.setattr(tools, "call_tool", lambda name, arguments, **k: (False, {"x": {1}}) if arguments.get("query") == "bad" else real(name, arguments, **k))
    good = request("tools/call", 1, {"name": "search_skills", "arguments": {"query": "alpha"}})
    bad = request("tools/call", 2, {"name": "search_skills", "arguments": {"query": "bad"}})
    out = run([initialize("2025-03-26"), batch(good, bad)], root=library)
    replies = out.replies[1]
    assert replies[0]["id"] == 1 and replies[0]["result"]["isError"] is False
    assert replies[1]["id"] == 2 and json.loads(replies[1]["result"]["content"][0]["text"])["code"] == "internal_error"


# ---------------------------------------------------------------------------
# Messages carry no absolute path; stderr carries fixed phrases only.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hostile", ["C:\\example", "/etc", "\\\\example.test\\share", "\\\\?\\C:\\example"],
    ids=["drive", "posix", "unc", "device"],
)
def test_a_hostile_request_value_is_not_echoed_on_the_wire(hostile, library):
    lines = [
        *call_in("2025-11-25", "read_skill", {"skill_id": hostile}),
        request("tools/call", 3, {"name": "read_skill_resource", "arguments": {"skill_id": "alpha", "relative_path": hostile}}),
        request("tools/call", 4, {"name": hostile, "arguments": {}}),
    ]
    out = run(lines, root=library)
    assert hostile.encode() not in out.stdout and json.dumps(hostile).encode() not in out.stdout
    assert out.stderr == ""


# ---------------------------------------------------------------------------
# Carried from the Task 12 reviews (N1, N2, N4, M7), settled in Task 13.
# ---------------------------------------------------------------------------


def test_an_initialize_in_a_batch_is_32600_when_it_passes_the_invalid_request_rules_and_32602_when_params_is_an_array():
    """N1: "Batches" and "Versions" agree; the Invalid Request rules run first."""
    elements = [
        request("initialize", 1, {"protocolVersion": "2025-03-26"}),  # passes the rules: the handshake cannot be batched
        request("initialize", 2, []),  # array params: Invalid params, as "Versions" says
        request("initialize", 3, "x"),  # any other non-object: Invalid Request
    ]
    out = run([initialize("2025-03-26"), batch(*elements)])
    replies = out.replies[1]
    expect_error(replies[0], -32600, 1)
    expect_error(replies[1], -32602, 2)
    expect_error(replies[2], -32600, 3)


def test_the_batches_paragraph_says_which_initialize_is_32600():
    text = DOCS.read_text(encoding="utf-8")
    start = text.index("### Batches")
    section = text[start : text.index("### Invalid Request", start)]
    flat = " ".join(section.split())
    assert "An `initialize` element that passes the Invalid Request rules is answered `-32600`" in flat
    assert "is `-32602`, as \"Versions\" says" in flat


class RefusingWriter(io.RawIOBase):
    def writable(self) -> bool:
        return True

    def write(self, data):
        raise BrokenPipeError("the reader has gone")


OUTPUT_LOST_LINE = "skill-crib: the output stream stopped accepting bytes; the server is ending\n"


@pytest.mark.parametrize("writer", [RefusingWriter, StuckWriter], ids=["refuses", "stalls"])
def test_a_stdout_that_stops_accepting_bytes_ends_the_loop_with_one_fixed_stderr_line(writer):
    """N2: the end is reported, and `serve_stdio` says it was not the end of input."""
    stdin = io.BytesIO(line_of(request("ping", 1)) + b"\n" + line_of(request("ping", 2)) + b"\n")
    stderr = io.StringIO()
    outcome = protocol.serve_stdio(stdin, writer(), stderr, root=Path("x"), expose_skill_root=False)
    assert outcome is False
    assert stderr.getvalue() == OUTPUT_LOST_LINE


def test_the_end_of_input_is_reported_as_the_end_of_input():
    stderr = io.StringIO()
    stdin = io.BytesIO(line_of(request("ping", 1)) + b"\n")
    assert protocol.serve_stdio(stdin, Sink(), stderr, root=Path("x"), expose_skill_root=False) is True
    assert stderr.getvalue() == ""


@pytest.mark.parametrize("version", ["2024-11-05", "2025-11-25", MODERN], ids=str)
def test_a_handler_that_raises_inside_call_tool_writes_the_same_line_as_call_tool_raising(version, monkeypatch):
    """N4: the two paths write one diagnostic, the tool's name and the exception's class."""

    def boom(*args, **kwargs):
        raise RuntimeError("defect with a secret path")

    expected = ["skill-crib: the read_skill call failed with an unexpected RuntimeError"]
    messages = []
    for path in ("handler", "call_tool"):
        with monkeypatch.context() as patch:
            if path == "handler":
                patch.setitem(tools._HANDLERS, "read_skill", boom)
            else:
                patch.setattr(tools, "call_tool", boom)
            out = run([*call_in(version, "read_skill", {"skill_id": "a"}, id_=4), request("ping", 5)])
        assert out.stderr.splitlines() == expected, path
        messages.append(json.loads(expect_result(out.replies[-2], 4)["content"][0]["text"]))
    assert messages[0] == messages[1]


def test_the_unrepresentable_line_goes_to_the_stderr_the_server_was_given(tmp_path, monkeypatch, capsys):
    """M7: it is written to the given stream, relative, and never to the process's own."""
    from test_resources import _Entry, fake_directories  # the patched file system of Task 8's tests

    from skill_crib import catalog, resources

    resources._reported.clear()
    root = tmp_path / "library"
    write_skill(root, "s", name="s", description="d")
    top = str(root / "s")
    fake_directories(
        monkeypatch,
        {top: [_Entry(top, "SKILL.md", "file", 40), _Entry(top, "ok.md", "file", 5), _Entry(top, "bad\\name.md", "file", 1)]},
    )
    out = run([*call_in("2025-11-25", "read_skill", {"skill_id": "s"})], root=root)
    reason = resources.UNREPRESENTABLE_REASON
    assert out.stderr.splitlines() == [f"skill-crib: unrepresentable: s/{catalog.escape_for_diagnostic('bad\\name.md')}: {reason}"]
    assert str(tmp_path) not in out.stderr and tmp_path.as_posix() not in out.stderr
    assert capsys.readouterr().err == ""
    resources._reported.clear()


def test_dynamic_instructions_are_in_both_handshakes_and_the_base_text_is_exact(tmp_path):
    assert len(protocol.INSTRUCTIONS) == 461
    assert protocol.build_instructions() == protocol.INSTRUCTIONS
    scopes = ("core", "shared/tool")
    note = "Operator note"
    legacy = run([initialize()], scopes=scopes, instructions_note=note)
    expected = protocol.INSTRUCTIONS + " Active scopes: core, shared/tool. Operator note"
    assert expect_result(legacy.replies[-1], 0)["instructions"] == expected
    modern_out = run([modern("server/discover")], scopes=scopes, instructions_note=note)
    assert expect_result(modern_out.replies[-1], 1)["instructions"] == expected
    plain = run([initialize()])
    assert expect_result(plain.replies[-1], 0)["instructions"] == protocol.INSTRUCTIONS


@pytest.mark.parametrize("version", ALL_VERSIONS, ids=str)
def test_scoped_tools_list_suffix_is_per_response_and_never_mutates_the_shared_definitions(version):
    before = json.loads(json.dumps(tools.TOOL_DEFINITIONS))
    out = run(as_version(version, "tools/list"), scopes=("core", "shared/tool"))
    advertised = expect_result(out.replies[-1], 1)["tools"]
    search_tool = next(tool for tool in advertised if tool["name"] == "search_skills")
    assert search_tool["description"].endswith(" Active scopes: core, shared/tool.")
    assert len(advertised) == 3
    if version == "2024-11-05":
        assert all("annotations" not in tool for tool in advertised)
    else:
        assert all("annotations" in tool for tool in advertised)
    assert json.loads(json.dumps(tools.TOOL_DEFINITIONS)) == before
    unscoped = run(as_version(version, "tools/list"))
    plain_search = next(tool for tool in unscoped.replies[-1]["result"]["tools"] if tool["name"] == "search_skills")
    assert "Active scopes:" not in plain_search["description"]


@pytest.mark.parametrize(
    "note",
    ["", "   ", "x" * 301, "two\nlines", "tab\there", "control\x01", "\ud800", "bidi\u202e"],
    ids=["empty", "space", "long", "newline", "tab", "control", "surrogate", "bidi"],
)
def test_instructions_note_rejects_forbidden_text(note):
    with pytest.raises(ValueError):
        protocol.validate_instructions_note(note)


def test_instructions_note_strips_edges_and_accepts_300_characters():
    assert protocol.validate_instructions_note("  operator note  ") == "operator note"
    assert protocol.validate_instructions_note("x" * 300) == "x" * 300
    with pytest.raises(ValueError):
        protocol.validate_instructions_note(None)


def test_session_instructions_use_search_session_scopes_and_explicit_scopes_win(tmp_path):
    session = search.SearchSession(scopes=("core",), state_root=tmp_path / "state")
    transport = protocol._Session(io.StringIO(), tmp_path, False, search_session=session)
    assert transport.scopes == ("core",)
    assert transport.instructions == protocol.build_instructions(("core",), None)

    explicit = protocol._Session(io.StringIO(), tmp_path, False, search_session=session, scopes=("other",))
    assert explicit.scopes == ("other",)
    assert explicit.instructions == protocol.build_instructions(("other",), None)
