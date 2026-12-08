"""The stdio transport: JSON-RPC 2.0 over newline-delimited UTF-8, for the three tools.

Implements docs/contracts.md, "The stdio transport" whole: "Framing", "Eras and versions",
"Telling the era of a message", "Modern requests", "Subscriptions", "What the server
declares", "Versions", "Methods", "Requests before `initialize`", "Batches", "Invalid
Request", "Text that is not Unicode text, inbound" (Q19 (a)), "The request id", "Encoding is
total", "Listing the tools", "Invalid parameters and argument errors" and "Results and
errors"; what a tool answers is "The MCP surface" (`skill_crib.tools`).  Standard library only.

One process serves both eras. The transport keeps the legacy version an `initialize`
negotiated; every other message is judged on its own. Every reply is encoded completely
before anything is written, by the one ladder of `_Session._encode`; a partial line is never
written, and a request with a usable id always gets an answer that keeps that id.
"""

import json
import re
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, TextIO

from skill_crib import __version__, search, tools

# ---------------------------------------------------------------------------
# What the contract fixes.  Each value is written once.
# ---------------------------------------------------------------------------

MODERN_VERSION = "2026-07-28"
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (MODERN_VERSION, *LEGACY_VERSIONS)
_NEWEST_LEGACY = LEGACY_VERSIONS[0]
_BATCH_VERSION = "2025-03-26"  # the one version whose process reads a JSON array as a batch
# "Eras and versions", the table: `structuredContent`, and an argument error as a tool error.
_STRUCTURED = frozenset({"2025-06-18", "2025-11-25", MODERN_VERSION})
_ARGUMENT_ERROR_IS_TOOL_ERROR = frozenset({"2025-11-25", MODERN_VERSION})

SERVER_INFO = {"name": "skill-crib", "version": __version__}
_CAPABILITIES = {"tools": {}}
_CACHE_HINTS = {"ttlMs": 300000, "cacheScope": "public"}

INSTRUCTIONS = (
    "skill-crib serves a read-only library of skills. Before a task a skill might cover, "
    "call search_skills with a few words about the task. Read the best match with read_skill: "
    "a long skill arrives as an outline when that is smaller than the body, so pass "
    'section="<heading>" for one part or mode="full" for all of it. The files that belong '
    "to a skill are listed under resources; read one with read_skill_resource. "
    "Nothing here writes to the library or runs a file."
)

MAX_INSTRUCTIONS_NOTE_CHARS = 300


def validate_instructions_note(note: str) -> str:
    """Validate one single-line operator note and return its stripped form."""
    if not isinstance(note, str):
        raise ValueError("instructions note must be a string")
    if any(
        unicodedata.category(character).startswith("C") or unicodedata.category(character) in {"Zl", "Zp"}
        for character in note
    ):
        raise ValueError("instructions note contains a forbidden control character")
    cleaned = note.strip()
    if not 1 <= len(cleaned) <= MAX_INSTRUCTIONS_NOTE_CHARS:
        raise ValueError("instructions note must be nonempty and at most 300 characters")
    return cleaned


def build_instructions(
    scopes: tuple[str, ...] | None = None, instructions_note: str | None = None
) -> str:
    """Compose the handshake instructions without changing the base text."""
    parts = [INSTRUCTIONS]
    if scopes:
        parts.append(f"Active scopes: {', '.join(scopes)}.")
    if instructions_note is not None:
        parts.append(validate_instructions_note(instructions_note))
    return " ".join(parts)

_K_VERSION = "io.modelcontextprotocol/protocolVersion"
_K_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
_K_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
_K_SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"

_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = -32603
_UNSUPPORTED_PROTOCOL_VERSION = -32022

_MODERN_METHODS = frozenset({"server/discover", "subscriptions/listen", "tools/list", "tools/call"})
_NEEDS_INITIALIZE = "send initialize first, or put the protocol version and the client capabilities in _meta"
_NEEDS_MODERN_FIELDS = "this method needs the protocol version and the client capabilities in _meta"
_TOOL_NAMES = frozenset(definition["name"] for definition in tools.TOOL_DEFINITIONS)

# "Invalid parameters and argument errors": the transport's own code, fixed message.
_INVALID_PARAMETERS = {"code": "invalid_parameters", "message": tools.INVALID_PARAMS_MESSAGE}
# "Encoding is total", step 2: the fixed `internal_error` object of a `tools/call`.
_INTERNAL_ERROR_OBJECT = {
    "code": "internal_error",
    "message": "The server could not encode its answer; this is a defect in the server",
}

# One fixed phrase per diagnostic on stderr: ASCII, naming no value and no path.
_LOG_PREFIX = tools.LOG_PREFIX
_LOG_OUTPUT_LOST = "the output stream stopped accepting bytes; the server is ending"
_LOG_RESPONSE = "a JSON-RPC response was received and was ignored"
_LOG_PARAMS = "a notification held parameters that are not an object and was ignored"
_LOG_NOT_UNICODE = "a notification held text that is not Unicode and was ignored"
_LOG_NOTIFICATION_FAILED = "a notification could not be handled and was ignored"

# A lone surrogate: JSON's \uD800 escape produces one, raw UTF-8 bytes cannot.
_SURROGATE = re.compile("[\ud800-\udfff]")


def _ascii(text: str) -> str:
    return text.encode("ascii", "backslashreplace").decode("ascii")


def _dumps(value: object) -> str:
    """"Results and errors" and "Encoding is total", step 1: the one serialisation."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _modern(fields: dict) -> dict:
    """"Modern requests": every modern result carries `resultType` and, in `_meta`, the
    server's identity."""
    return {**fields, "resultType": "complete", "_meta": {_K_SERVER_INFO: SERVER_INFO}}


def _call_tool_result(obj: dict, is_error: bool, version: str) -> dict:
    """"Results and errors": the object is the JSON of the single `text` item, and also
    `structuredContent` from 2025-06-18 on; the same object, serialised once."""
    result: dict = {"content": [{"type": "text", "text": _dumps(obj)}], "isError": is_error}
    if version in _STRUCTURED:
        result["structuredContent"] = obj
    return _modern(result) if version == MODERN_VERSION else result


# ---------------------------------------------------------------------------
# Fixed bytes.  Built once at import, so a line made from them cannot fail to encode.
# ---------------------------------------------------------------------------

# "Encoding is total", step 2: `_HEAD` + `id_bytes` + a tail.  The tail of a request that is
# not a `tools/call` is an error; that of a `tools/call` is the `internal_error` result the
# request's version has, `_meta` and `resultType` included for a modern one.
_HEAD = b'{"jsonrpc":"2.0","id":'
_TAIL_ERROR = b',"error":{"code":-32603,"message":"internal error"}}'
_CALL_TAILS: dict[str, bytes] = {
    version: b',"result":' + _dumps(_call_tool_result(_INTERNAL_ERROR_OBJECT, True, version)).encode("utf-8") + b"}"
    for version in SUPPORTED_PROTOCOL_VERSIONS
}
# Step 3: used only where a reply is owed and no `id_bytes` exists.
_NULL_ID_REPLY = b'{"jsonrpc":"2.0","id":null,"error":{"code":-32603,"message":"internal error"}}'

# "Subscriptions": the acknowledgment and the completion, from fixed bytes and the id.
_ACK_HEAD = (
    b'{"jsonrpc":"2.0","method":"notifications/subscriptions/acknowledged","params":'
    b'{"_meta":{"io.modelcontextprotocol/subscriptionId":'
)
_ACK_TAIL = b'},"notifications":{}}}'
_DONE_MIDDLE = b',"result":{"resultType":"complete","_meta":{"io.modelcontextprotocol/subscriptionId":'
_DONE_TAIL = b',"io.modelcontextprotocol/serverInfo":' + _dumps(SERVER_INFO).encode("utf-8") + b"}}}"


def _minimal_reply(id_bytes: bytes, tail: bytes) -> bytes:
    """Step 2: concatenation of constants and the stored id, with no call, so it cannot fail."""
    return _HEAD + id_bytes + tail


def _subscription_acknowledgment(id_bytes: bytes) -> bytes:
    return _ACK_HEAD + id_bytes + _ACK_TAIL


def _subscription_completion(id_bytes: bytes) -> bytes:
    return _HEAD + id_bytes + _DONE_MIDDLE + id_bytes + _DONE_TAIL


# ---------------------------------------------------------------------------
# Reading a message.
# ---------------------------------------------------------------------------


def _refuse_constant(name: str) -> object:
    raise ValueError(name)  # NaN and the infinities are not JSON


def _usable_id(value: object) -> bool:
    """"The request id": a string or an integer, never a boolean, never null, and a string
    that holds no lone surrogate (it could not be sent back)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, str) and _SURROGATE.search(value) is None


def _holds_surrogate(message: object) -> bool:
    """"Text that is not Unicode text, inbound": every string of the message, keys included.
    Iterative, so the nesting depth of the message cannot exhaust the stack."""
    pending = [message]
    while pending:
        node = pending.pop()
        if isinstance(node, str):
            if _SURROGATE.search(node):
                return True
        elif isinstance(node, dict):
            for key, value in node.items():
                if _SURROGATE.search(key):
                    return True
                pending.append(value)
        elif isinstance(node, list):
            pending.extend(node)
    return False


def _marked_modern(params: object) -> bool:
    """"Telling the era of a message", rule 2."""
    if not isinstance(params, dict):
        return False
    meta = params.get("_meta")
    return isinstance(meta, dict) and _K_VERSION in meta


def _is_modern_request(element: object) -> bool:
    return (
        isinstance(element, dict)
        and isinstance(element.get("method"), str)
        and element["method"] != "initialize"
        and _marked_modern(element.get("params"))
    )


_error_name = tools.exception_name


class _Ctx:
    """What is known of the message being handled: its usable id, encoded once at receipt
    (`id_bytes`), whether a reply is owed, and the step-2 tail of its answer."""

    __slots__ = ("id", "id_bytes", "owed", "tail")

    def __init__(self) -> None:
        self.id: object = None
        self.id_bytes: bytes | None = None
        self.owed = False
        self.tail = _TAIL_ERROR


_ABSENT = object()


class _Session:
    def __init__(
        self,
        stderr: TextIO | None,
        root: Path,
        expose_skill_root: bool,
        search_session: search.SearchSession | None = None,
        scopes: tuple[str, ...] | None = None,
        instructions_note: str | None = None,
    ) -> None:
        self.stderr = stderr
        self.root = root
        self.expose_skill_root = expose_skill_root
        self.search_session = search_session if search_session is not None else search.SearchSession()
        self.scopes = self.search_session.scopes if scopes is None else scopes
        self.instructions = build_instructions(self.scopes, instructions_note)
        self.negotiated: str | None = None  # the legacy version an `initialize` negotiated

    # -- stderr ------------------------------------------------------------

    def log(self, phrase: str) -> None:
        """One fixed phrase, with its prefix, in ASCII."""
        self.log_line(_LOG_PREFIX + _ascii(phrase))

    def log_line(self, line: str) -> None:
        """One whole line from a tool ("The library", Start-up): written as it is, and in ASCII
        with escapes only when the stream cannot carry it."""
        if self.stderr is None:
            return
        try:
            try:
                self.stderr.write(line + "\n")
            except UnicodeEncodeError:
                self.stderr.write(_ascii(line) + "\n")
            self.stderr.flush()
        except Exception:  # a diagnostic is never allowed to stop the server
            pass

    # -- encoding: the one ladder -------------------------------------------

    def _encode(self, make_reply: Callable[[], object], ctx: _Ctx) -> bytes:
        """Step 1 builds and encodes the reply in one attempt; any failure goes to step 2 (the
        request's `id_bytes` spliced into fixed bytes), or to step 3 when no id was stored."""
        try:
            return _dumps(make_reply()).encode("utf-8")
        except Exception as error:
            self.log(f"a reply could not be encoded: {_error_name(error)}")
        if ctx.id_bytes is not None:
            return _minimal_reply(ctx.id_bytes, ctx.tail)
        return _NULL_ID_REPLY

    def _error(self, ctx: _Ctx, code: int, message: str, data: object = None) -> bytes:
        def reply() -> dict:
            error: dict = {"code": code, "message": message}
            if data is not None:
                error["data"] = data
            return {"jsonrpc": "2.0", "id": ctx.id, "error": error}

        return self._encode(reply, ctx)

    def _invalid_request(self, ctx: _Ctx) -> bytes:
        return self._error(ctx, _INVALID_REQUEST, "Invalid Request")

    def _result(self, ctx: _Ctx, make_result: Callable[[], dict]) -> bytes:
        return self._encode(lambda: {"jsonrpc": "2.0", "id": ctx.id, "result": make_result()}, ctx)

    # -- one line ------------------------------------------------------------

    def process_line(self, raw: bytes) -> list[bytes]:
        """The lines (without LF) that answer one line of input: none, one, or two."""
        try:
            value = json.loads(raw.decode("utf-8"), parse_float=tools.JsonFloat, parse_constant=_refuse_constant)
        except (ValueError, RecursionError):  # invalid UTF-8, invalid JSON, nesting past the limit
            return [self._error(_Ctx(), _PARSE_ERROR, "Parse error")]
        try:
            if isinstance(value, list):
                return self._batch(value)
            return self._handle(value, in_batch=False)
        except Exception as error:
            self.log(f"a line could not be handled: {_error_name(error)}")
            return []

    def _batch(self, elements: list) -> list[bytes]:
        """"Batches": an array is a batch only where 2025-03-26 was negotiated, and never
        when it holds a modern request; elsewhere it is one Invalid Request."""
        if not elements or self.negotiated != _BATCH_VERSION or any(_is_modern_request(e) for e in elements):
            return [self._invalid_request(_Ctx())]
        replies: list[bytes] = []
        for element in elements:
            replies.extend(self._handle(element, in_batch=True))
        return [b"[" + b",".join(replies) + b"]"] if replies else []

    def _handle(self, message: object, *, in_batch: bool) -> list[bytes]:
        ctx = _Ctx()
        try:
            return self._checked(message, in_batch, ctx)
        except Exception as error:
            if not ctx.owed:
                self.log(_LOG_NOTIFICATION_FAILED)
                return []
            self.log(f"a request could not be handled: {_error_name(error)}")
            if ctx.id_bytes is not None:
                return [_minimal_reply(ctx.id_bytes, ctx.tail)]
            return [_NULL_ID_REPLY]

    def on_notification(self, method: str, params: dict) -> None:
        """`notifications/initialized` and `notifications/cancelled` need nothing: nothing
        depends on the first having been sent, and every call is answered before the next
        line is read, so there is nothing in flight to stop ("Subscriptions", end)."""

    def _checked(self, message: object, in_batch: bool, ctx: _Ctx) -> list[bytes]:
        # "Invalid Request" and "Text that is not Unicode text, inbound", in the contract's order.
        if not isinstance(message, dict):
            ctx.owed = True
            return [self._invalid_request(ctx)]
        if "method" not in message and ("result" in message or "error" in message):
            self.log(_LOG_RESPONSE)  # rule 4: dropped; its members are not walked or echoed
            return []
        is_request = "id" in message
        if is_request:
            ctx.owed = True
            if not _usable_id(message["id"]):
                return [self._invalid_request(ctx)]  # `id: null`, and no `id_bytes`
            ctx.id = message["id"]
            ctx.id_bytes = json.dumps(ctx.id, ensure_ascii=False).encode("utf-8")  # at receipt, once
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            ctx.owed = True
            return [self._invalid_request(ctx)]
        if _SURROGATE.search(method):
            # Q19 rule 2: a surrogate in `method` is not a notification, whatever the `params`.
            ctx.owed = True
            return [self._invalid_request(ctx)]
        params = message.get("params", _ABSENT)
        if params is not _ABSENT and not isinstance(params, dict):
            if not is_request:
                self.log(_LOG_PARAMS)
                return []
            if isinstance(params, list):
                return [self._error(ctx, _INVALID_PARAMS, "Invalid params")]
            return [self._invalid_request(ctx)]
        if is_request and method.startswith("notifications/"):
            return [self._invalid_request(ctx)]
        if _holds_surrogate(message):
            if is_request:
                return [self._invalid_request(ctx)]
            self.log(_LOG_NOT_UNICODE)
            return []
        body: dict = {} if params is _ABSENT else params  # type: ignore[assignment]
        if not is_request:
            self.on_notification(method, body)
            return []
        if method == "initialize":
            if in_batch:
                return [self._invalid_request(ctx)]  # the handshake cannot be batched
            return [self._initialize(ctx, body)]
        if _marked_modern(body):
            return self._modern(ctx, method, body)
        return self._unmarked(ctx, method, body)

    # -- legacy ----------------------------------------------------------------

    def _initialize(self, ctx: _Ctx, params: dict) -> bytes:
        """"Versions": the requested legacy version, or the newest legacy one."""
        requested = params.get("protocolVersion")
        if not isinstance(requested, str):
            return self._error(ctx, _INVALID_PARAMS, "Invalid params")
        version = requested if requested in LEGACY_VERSIONS else _NEWEST_LEGACY
        self.negotiated = version
        return self._result(
            ctx,
            lambda: {
                "protocolVersion": version,
                "capabilities": _CAPABILITIES,
                "serverInfo": SERVER_INFO,
                "instructions": self.instructions,
            },
        )

    def _unmarked(self, ctx: _Ctx, method: str, params: dict) -> list[bytes]:
        """"Requests before `initialize`"."""
        if method == "ping":
            return [self._result(ctx, dict)]
        if method in ("tools/list", "tools/call"):
            if self.negotiated is None:
                return [self._error(ctx, _INVALID_PARAMS, _NEEDS_INITIALIZE)]
            return [self._serve(ctx, method, params, self.negotiated)]
        if method in ("server/discover", "subscriptions/listen"):
            return [self._error(ctx, _INVALID_PARAMS, _NEEDS_MODERN_FIELDS)]
        return [self._error(ctx, _METHOD_NOT_FOUND, "Method not found")]

    # -- modern ----------------------------------------------------------------

    def _modern(self, ctx: _Ctx, method: str, params: dict) -> list[bytes]:
        """"Modern requests": checked in this order, and the first failure answers."""
        meta = params["_meta"]
        version = meta[_K_VERSION]
        if not isinstance(version, str):
            return [self._error(ctx, _INVALID_PARAMS, "Invalid params")]
        if version != MODERN_VERSION:
            data = {"supported": [MODERN_VERSION], "requested": version}
            return [self._error(ctx, _UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version", data)]
        if not isinstance(meta.get(_K_CAPABILITIES), dict):
            return [self._error(ctx, _INVALID_PARAMS, "Invalid params")]
        if method not in _MODERN_METHODS:
            return [self._error(ctx, _METHOD_NOT_FOUND, "Method not found")]
        if method == "subscriptions/listen":
            if "notifications" in params and not isinstance(params["notifications"], dict):
                return [self._error(ctx, _INVALID_PARAMS, "Invalid params")]
            assert ctx.id_bytes is not None
            return [_subscription_acknowledgment(ctx.id_bytes), _subscription_completion(ctx.id_bytes)]
        return [self._serve(ctx, method, params, MODERN_VERSION)]

    # -- both eras: the methods that exist in more than one ----------------------

    def _serve(self, ctx: _Ctx, method: str, params: dict, version: str) -> bytes:
        modern = version == MODERN_VERSION
        if method == "server/discover":
            return self._result(
                ctx,
                lambda: _modern(
                    {
                        "supportedVersions": [MODERN_VERSION],
                        "capabilities": _CAPABILITIES,
                        "instructions": self.instructions,
                        **_CACHE_HINTS,
                    }
                ),
            )
        if method == "tools/list":
            # "Listing the tools": exactly `tools.TOOL_DEFINITIONS`, one page.
            def listing() -> dict:
                if self.scopes is None:
                    if version == "2024-11-05":
                        projected = [
                            {k: v for k, v in tool.items() if k != "annotations"}
                            if isinstance(tool, dict) else tool
                            for tool in tools.TOOL_DEFINITIONS
                        ]
                    else:
                        projected = list(tools.TOOL_DEFINITIONS)
                else:
                    projected = []
                    for tool in tools.TOOL_DEFINITIONS:
                        if not isinstance(tool, dict):
                            projected.append(tool)
                            continue
                        item = dict(tool)
                        if item.get("name") == "search_skills" and isinstance(item.get("description"), str):
                            item["description"] += f" Active scopes: {', '.join(self.scopes)}."
                        if version == "2024-11-05":
                            item.pop("annotations", None)
                        projected.append(item)
                body = {"tools": projected}
                return _modern({**body, **_CACHE_HINTS}) if modern else body

            return self._result(ctx, listing)
        ctx.tail = _CALL_TAILS[version]
        return self._encode(lambda: self._tools_call(ctx, params, version), ctx)

    def _tools_call(self, ctx: _Ctx, params: dict, version: str) -> dict:
        """The whole reply of a `tools/call`, built inside the ladder's first attempt."""
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return _rpc_error(ctx, _INVALID_PARAMS, "Invalid params")
        if name not in _TOOL_NAMES:
            return _rpc_error(ctx, _INVALID_PARAMS, tools.UNKNOWN_TOOL_MESSAGE)
        try:
            options = {
                "root": self.root,
                "expose_skill_root": self.expose_skill_root,
                "log_line": self.log_line,
                "search_session": self.search_session,
            }
            if self.scopes is not None:
                options["scopes"] = self.scopes
            outcome = tools.call_tool(name, arguments, **options)
        except tools.InvalidParams:
            if version not in _ARGUMENT_ERROR_IS_TOOL_ERROR:
                return _rpc_error(ctx, _INVALID_PARAMS, tools.INVALID_PARAMS_MESSAGE)
            outcome = (True, _INVALID_PARAMETERS)
        except Exception as error:
            # A tool that raises is a defect in the tool, not a failure to encode.  The line and
            # the message are `tools.call_tool`'s own, so that a handler raising inside it and
            # `call_tool` raising leave the same trace.
            tools.report_unexpected_failure(name, error, self.log_line)
            outcome = (True, {"code": "internal_error", "message": tools.unexpected_failure_message(name, error)})
        is_error, payload = outcome
        return {"jsonrpc": "2.0", "id": ctx.id, "result": _call_tool_result(payload, is_error, version)}


def _rpc_error(ctx: _Ctx, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": ctx.id, "error": {"code": code, "message": message}}


def _write_whole(stdout: BinaryIO, data: bytes) -> None:
    """Write all of `data`.  A buffered stream takes it in one call; a raw one (`FileIO` under
    `python -u`) may take fewer bytes, and says how many, so the rest is written next.  `None`
    is what a non-blocking raw stream returns when it took nothing.  A stream that takes
    nothing cannot deliver the line: that is a gone reader, not a reason to spin."""
    pending = memoryview(data)
    while pending:
        taken = stdout.write(pending)
        if not taken:  # `None` or 0
            raise OSError("the output stream accepts no bytes")
        pending = pending[taken:]


def serve_stdio(
    stdin: BinaryIO,
    stdout: BinaryIO,
    stderr: TextIO | None,
    *,
    root: Path,
    expose_skill_root: bool,
    search_session: search.SearchSession | None = None,
    scopes: tuple[str, ...] | None = None,
    instructions_note: str | None = None,
) -> bool:
    """Serve until the end of `stdin`.  Each reply is a whole line, written in one `write` call
    where the stream takes it whole (more only when a raw stream takes less), then flushed;
    stdout carries nothing else ("Framing").

    Returns True when the input ended, and False when `stdout` stopped accepting bytes (one
    fixed line on `stderr` says so); the caller maps the second to its exit code."""
    session = _Session(stderr, root, expose_skill_root, search_session, scopes=scopes, instructions_note=instructions_note)
    while True:
        raw = stdin.readline()
        if not raw:
            return True
        for line in session.process_line(raw):
            try:
                _write_whole(stdout, line + b"\n")
                stdout.flush()
            except (OSError, ValueError):  # the reader has gone away
                session.log(_LOG_OUTPUT_LOST)
                return False
