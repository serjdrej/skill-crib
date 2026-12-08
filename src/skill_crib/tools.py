"""The three tools: their arguments, their answers, their errors and the order of the errors.

Implements docs/contracts.md, "The MCP surface" (every paragraph, and the one error order
per tool) with its "Search, outline and resources"; the contract is
contracts/mcp-tools.schema.json.  Standard library only.

`call_tool` answers `(is_error, object)`: a result object, or an error object
`{code, message}`.  It raises `InvalidParams` for arguments that fail the tool's input
schema and for an unknown tool; how that is answered on the wire depends on the protocol
version and belongs to the transport ("The stdio transport", Invalid parameters and
argument errors). Every other failure is an answer. Each call checks the live library,
and search also checks the current search state.
"""

import copy
import math
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

from skill_crib import catalog, index, lexicon, markdown, resources, search
from skill_crib.front_matter import SkillText
from skill_crib.input_schemas import INPUT_SCHEMAS
from skill_crib.state import StateError

# "The MCP surface": the one error order per tool.  Written here once; a test holds each
# list equal to the one the document states, so that a new code cannot be added to one and
# not the other.  `_fail` refuses a code that is not in its tool's list.
ERROR_ORDER: dict[str, tuple[str, ...]] = {
    "search_skills": ("limit_out_of_range", "library_unavailable", "internal_error"),
    "read_skill": (
        "outline_with_section",
        "library_unavailable",
        "unknown_skill",
        "unreadable_skill",
        "unknown_section",
        "internal_error",
    ),
    "read_skill_resource": (
        "outline_with_section",
        "library_unavailable",
        "unknown_skill",
        "unreadable_skill",
        "resource_outside_skill",
        "unknown_resource",
        "resource_not_a_file",
        "unreadable_resource",
        "resource_not_markdown",
        "unknown_section",
        "internal_error",
    ),
}

# The range a `search_skills` limit must lie in for the call to succeed
# (`search_limit_range` in the contract); the default is the schema's own.
SEARCH_LIMIT_MIN = 1
SEARCH_LIMIT_MAX = 100
DEFAULT_SEARCH_LIMIT: int = INPUT_SCHEMAS["search_skills"]["properties"]["limit"]["default"]

# "The library", Start-up: every line on the error stream begins so; `LogLine` writes one whole line.
LOG_PREFIX = "skill-crib: "
LogLine = Callable[[str], None]

# "The stdio transport", Invalid parameters and argument errors: fixed, and they echo nothing.
INVALID_PARAMS_MESSAGE = "the arguments do not fit the tool's input schema"
UNKNOWN_TOOL_MESSAGE = "unknown tool"

# A message echoes nothing of the request: one fixed text for an unknown skill.
UNKNOWN_SKILL_MESSAGE = "No skill has this id"

_DESCRIPTIONS = {
    "search_skills": (
        "Find skills by words that describe the task. Search matches names and descriptions, "
        "and uses indexed aliases and content when current. Best matches come first, "
        "10 by default, up to 100. Each result has its id, name, description and size in bytes; use the "
        "size to choose between reading the whole skill and its outline first. Also returns the ids of "
        "skills that cannot be served. An empty list means no word matched: retry with the words the "
        "skill itself would use."
    ),
    "read_skill": (
        "Read one skill by the id search_skills returned. By default a small skill comes back whole; a "
        "large one with headings comes back as its outline when that is smaller, every heading with its size, "
        "after a first line saying so. Pass mode=\"full\" for the whole body, mode=\"outline\" for the outline, "
        "or section=<a heading, or an outline line as given> for one part; outline and section together are an "
        "error. Except for a section reply, the result also lists the skill's files for read_skill_resource and "
        "counts the test files left out of that list; those can still be read by their exact path."
    ),
    "read_skill_resource": (
        "Read one file of a skill by the skill's id and the file's path relative to the skill, as "
        "read_skill lists it. Returns its text. For a Markdown file only, mode=\"outline\" returns its "
        "headings with sizes and section=<heading> returns one part. A path that leaves the skill, or "
        "names a file or folder whose name starts with a dot, is refused."
    ),
}

TOOL_TITLES = {
    "search_skills": "Search Skills",
    "read_skill": "Read Skill",
    "read_skill_resource": "Read Skill Resource",
}

TOOL_ANNOTATIONS = {
    name: {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
        "title": TOOL_TITLES[name],
    }
    for name in ERROR_ORDER
}
_ANNOTATIONS = TOOL_ANNOTATIONS

TOOL_DEFINITIONS: tuple[dict, ...] = tuple(
    {
        "name": name,
        "description": _DESCRIPTIONS[name],
        "inputSchema": copy.deepcopy(INPUT_SCHEMAS[name]),
        "annotations": copy.deepcopy(_ANNOTATIONS[name]),
    }
    for name in ERROR_ORDER
)


class InvalidParams(Exception):
    """The arguments do not fit the tool's input schema, or the tool is unknown.  The
    message is fixed and carries nothing from the request."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _ToolError(Exception):
    """A failed check of a tool: an answer, `{code, message}`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _fail(tool: str, code: str, message: str) -> NoReturn:
    # A code outside the tool's order is a defect in the server: it escapes as `internal_error`.
    if code not in ERROR_ORDER[tool]:
        raise AssertionError(f"{code} is not a code of {tool}")
    raise _ToolError(code, message)


# ---------------------------------------------------------------------------
# The arguments, validated by hand over the closed argument definitions.
# ---------------------------------------------------------------------------

# The keywords the embedded input schemas use.  Any other one stops the import, so that a
# contract change that this validator does not understand cannot pass unnoticed.
_SCHEMA_META_KEYS = frozenset({"$schema", "description", "default"})
_VALIDATION = frozenset({"type", "additionalProperties", "required", "properties", "minLength", "enum"})


def _check_supported(schema: dict) -> None:
    unsupported = set(schema) - _SCHEMA_META_KEYS - _VALIDATION
    if unsupported:
        raise ImportError(f"the input schemas use keywords this validator does not read: {sorted(unsupported)}")
    for sub in schema.get("properties", {}).values():
        _check_supported(sub)


for _schema in INPUT_SCHEMAS.values():
    _check_supported(_schema)


class JsonFloat(float):
    """A JSON number whose integer status comes from its exact decimal spelling."""

    def __new__(cls, literal: str):
        value = super().__new__(cls, literal)
        value._literal = literal
        return value

    def is_integer(self) -> bool:
        mantissa, _, exponent = self._literal.lower().partition("e")
        whole, _, fraction = mantissa.removeprefix("-").partition(".")
        significant = (whole + fraction).rstrip("0")
        if not significant:
            return True
        # The exponent must shift the decimal point past the last nonzero digit.
        minimum_shift = len(significant) - len(whole)
        negative = exponent.startswith("-")
        digits = exponent.lstrip("+-0") or "0"
        if len(digits) > len(str(abs(minimum_shift))):
            return not negative
        shift = int(digits)
        return (-shift if negative else shift) >= minimum_shift


def _is_json_integer(value: object) -> bool:
    """JSON Schema's `integer`: a whole number, written with a fraction or not.  Python's
    `bool` is an `int` and is not one; `10.0` is a `float` and is one."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, JsonFloat):
        return value.is_integer()
    return isinstance(value, float) and math.isfinite(value) and value.is_integer()


def _fits(schema: dict, value: object) -> bool:
    if "enum" in schema and not any(type(value) is type(option) and value == option for option in schema["enum"]):
        return False
    kind = schema.get("type")
    if kind == "string":
        if not isinstance(value, str) or len(value) < schema.get("minLength", 0):
            return False
    elif kind == "integer":
        if not _is_json_integer(value):
            return False
    elif kind == "object":
        if not isinstance(value, dict):
            return False
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False and not all(
            isinstance(key, str) and key in properties for key in value
        ):
            return False
        if not all(name in value for name in schema.get("required", ())):
            return False
        return all(_fits(properties[name], item) for name, item in value.items() if name in properties)
    return True


def _validated(tool: str, arguments: object) -> dict:
    if not _fits(INPUT_SCHEMAS[tool], arguments):
        raise InvalidParams(INVALID_PARAMS_MESSAGE)
    assert isinstance(arguments, dict)
    return arguments


# ---------------------------------------------------------------------------
# Shared steps.
# ---------------------------------------------------------------------------


def _scan(tool: str, root: Path, *, target_skill_id: str | None = None) -> catalog.Snapshot:
    try:
        if tool == "search_skills":
            return catalog.scan(root, include_digests=True)
        return catalog.scan(root, target_skill_id=target_skill_id)
    except catalog.LibraryUnavailable as unavailable:
        _fail(tool, "library_unavailable", f"The library cannot be used: {unavailable.reason}")


def _find_skill(tool: str, snapshot: catalog.Snapshot, skill_id: str) -> catalog.Skill:
    """`unknown_skill`, then `unreadable_skill`.  A directory that could not be listed wins
    over a skill found at or below it ("The library", Finding skills)."""
    if snapshot.is_under_unlisted(skill_id):
        _fail(tool, "unreadable_skill", catalog.UNLISTED_MESSAGE)
    skill = snapshot.skills.get(skill_id)
    if skill is not None:
        return skill
    unavailable = snapshot.unavailable.get(skill_id)
    if unavailable is not None:
        _fail(tool, "unreadable_skill", unavailable.message)
    _fail(tool, "unknown_skill", UNKNOWN_SKILL_MESSAGE)


def _reread(tool: str, root: Path, skill: catalog.Skill) -> SkillText:
    """The skill's `SKILL.md` as it is now, by the rules of the scan.  The library may have
    changed since the scan: a skill that is gone is `unknown_skill`, one that cannot be
    read or parsed any more is `unreadable_skill`, and neither is a defect."""
    outcome = catalog.reread(root, skill)
    if outcome is None:
        _fail(tool, "unknown_skill", UNKNOWN_SKILL_MESSAGE)
    if isinstance(outcome, SkillText):
        return outcome
    _fail(tool, "unreadable_skill", outcome)


def _no_outline_with_section(tool: str, arguments: dict) -> None:
    if arguments.get("mode") == "outline" and "section" in arguments:
        _fail(tool, "outline_with_section", "mode outline cannot be combined with a section")


def _section(tool: str, text: str, heading: str) -> str:
    try:
        return markdown.section(text, heading)
    except markdown.SectionNotFound as refusal:
        _fail(tool, "unknown_section", refusal.message)


# ---------------------------------------------------------------------------
# The tools.
# ---------------------------------------------------------------------------


def _search_skills(
    arguments: dict,
    root: Path,
    log_line: LogLine,
    session: search.SearchSession,
    *,
    scopes: tuple[str, ...] | None = None,
) -> dict:
    tool = "search_skills"
    raw_limit = arguments.get("limit", DEFAULT_SEARCH_LIMIT)
    if not SEARCH_LIMIT_MIN <= raw_limit <= SEARCH_LIMIT_MAX:
        _fail(tool, "limit_out_of_range", f"limit must be a whole number from {SEARCH_LIMIT_MIN} to {SEARCH_LIMIT_MAX}")
    limit = int(raw_limit)
    snapshot = _scan(tool, root)
    effective_scopes = session.scopes if scopes is None else scopes
    try:
        found = session.find(root, snapshot, arguments["query"], limit, log_line, scopes=effective_scopes)
    except StateError as refusal:
        _fail(tool, "library_unavailable", refusal.message)
    except lexicon.BuiltinLexiconError:
        raise  # A shipped pack defect is an internal_error.
    except lexicon.LexiconLoadError:
        _fail(tool, "library_unavailable", "An active language pack cannot be used")
    except index.IndexUnavailable as refusal:
        _fail(tool, "library_unavailable", f"The index cannot be used ({refusal.reason}). Rebuild with skill-crib index")
    scoped_snapshot = catalog.filter_snapshot(snapshot, effective_scopes)
    return {
        "skills": [
            {
                "id": skill.id,
                "name": skill.text.name,
                "description": skill.text.description,
                "skill_bytes": skill.text.skill_bytes,
            }
            for skill in found
        ],
        "unavailable_skill_ids": sorted(scoped_snapshot.unavailable),
    }


def _read_skill(
    arguments: dict,
    root: Path,
    expose_skill_root: bool,
    log_line: LogLine,
    *,
    scopes: tuple[str, ...] | None = None,
) -> dict:
    tool = "read_skill"
    _no_outline_with_section(tool, arguments)
    snapshot = _scan(tool, root, target_skill_id=arguments["skill_id"])
    if scopes is not None and not catalog.in_scopes(arguments["skill_id"], scopes):
        _fail(tool, "unknown_skill", UNKNOWN_SKILL_MESSAGE)
    skill = _find_skill(tool, snapshot, arguments["skill_id"])
    text = _reread(tool, root, skill)
    try:
        listing = resources.list_resources(skill, log_line)
    except resources.ResourceError as refusal:
        _fail(tool, refusal.code, refusal.message)
    mode = arguments.get("mode", "auto")
    section = arguments.get("section")
    if section is not None:
        content = _section(tool, text.body, section)
    elif mode == "outline":
        content = markdown.outline(text.body)
    elif mode == "full":
        content = text.body
    else:
        content = markdown.auto(text.body)
    result: dict = {
        "id": skill.id,
        "content": content,
        "skill_bytes": text.skill_bytes,
        "unavailable_paths": list(listing.unavailable_paths),
    }
    if section is None:
        # A section read follows an outline that already listed the resources.
        result["resources"] = [{"relative_path": path, "size_bytes": size} for path, size in listing.resources]
        result["hidden_test_files"] = listing.hidden_test_files
    if expose_skill_root:
        result["skill_root"] = os.path.abspath(os.fspath(skill.directory))
    return result


def _read_skill_resource(
    arguments: dict,
    root: Path,
    expose_skill_root: bool,
    log_line: LogLine,
    *,
    scopes: tuple[str, ...] | None = None,
) -> dict:
    tool = "read_skill_resource"
    _no_outline_with_section(tool, arguments)
    snapshot = _scan(tool, root, target_skill_id=arguments["skill_id"])
    if scopes is not None and not catalog.in_scopes(arguments["skill_id"], scopes):
        _fail(tool, "unknown_skill", UNKNOWN_SKILL_MESSAGE)
    skill = _find_skill(tool, snapshot, arguments["skill_id"])
    _reread(tool, root, skill)
    relative_path = arguments["relative_path"]
    try:
        text = resources.read_resource(skill, relative_path)
    except resources.ResourceError as refusal:
        _fail(tool, refusal.code, refusal.message)
    mode = arguments.get("mode", "full")
    section = arguments.get("section")
    if mode == "full" and section is None:
        return {"content": text}
    # Markdown is a property of the file read, not of the spelling of the request.
    try:
        file_name = resources.resolve_inside(skill, relative_path).name
    except resources.ResourceError as refusal:
        _fail(tool, refusal.code, refusal.message)
    if not markdown.is_markdown(file_name):
        _fail(tool, "resource_not_markdown", "An outline or a section can be read only from a Markdown file")
    if section is not None:
        return {"content": _section(tool, text, section)}
    return {"content": markdown.outline(text)}


_HANDLERS: dict[str, Callable[..., dict]] = {
    "read_skill": _read_skill,
    "read_skill_resource": _read_skill_resource,
}
_DEFAULT_SEARCH_SESSION = search.SearchSession()


def exception_name(error: BaseException) -> str:
    """The class of an exception, and nothing it carries; "exception" when the name is not a
    short word, so that a diagnostic holds no value."""
    kind = type(error).__name__
    return kind if re.fullmatch(r"\w{1,80}", kind) else "exception"


def unexpected_failure_message(name: str, error: BaseException) -> str:
    """The `internal_error` message of a tool that raised: the tool and the class."""
    return f"The {name} call failed with an unexpected {exception_name(error)}; this is a defect in the server"


def report_unexpected_failure(name: str, error: BaseException, log_line: LogLine | None) -> None:
    """The one diagnostic line a tool that raised leaves on the error stream, whether the
    handler raised inside `call_tool` or `call_tool` itself raised: the tool's name and the
    exception's class ("The library", Start-up: no path, no text of the error)."""
    try:
        (log_line or resources.write_process_stderr)(f"{LOG_PREFIX}the {name} call failed with an unexpected {exception_name(error)}")
    except Exception:  # a diagnostic is never allowed to change the answer
        pass


def call_tool(
    name: str,
    arguments: object,
    *,
    root: Path,
    expose_skill_root: bool,
    log_line: LogLine | None = None,
    search_session: search.SearchSession = _DEFAULT_SEARCH_SESSION,
    scopes: tuple[str, ...] | None = None,
) -> tuple[bool, dict]:
    """Answer one call: `(False, result)`, or `(True, {code, message})`.

    Raises `InvalidParams` for an unknown tool and for arguments that fail the tool's input
    schema ("The stdio transport" decides the wire form).  An exception no listed code
    anticipated, whatever the point it escapes from, is `internal_error`: its message names
    the exception's class and nothing it carries, so no path and no trace.  Lines for the
    error stream go to `log_line`, one whole line each; the process's own when none is given."""
    if not isinstance(name, str) or name not in ERROR_ORDER:
        raise InvalidParams(UNKNOWN_TOOL_MESSAGE)
    writer: LogLine = log_line or resources.write_process_stderr
    try:
        validated = _validated(name, arguments)
        effective_scopes = search_session.scopes if scopes is None else scopes
        if name == "search_skills":
            return False, _search_skills(validated, root, writer, search_session, scopes=effective_scopes)
        return False, _HANDLERS[name](validated, root, expose_skill_root, writer, scopes=effective_scopes)
    except InvalidParams:
        raise
    except _ToolError as refusal:
        return True, {"code": refusal.code, "message": refusal.message}
    except Exception as error:
        report_unexpected_failure(name, error, writer)
        return True, {"code": "internal_error", "message": unexpected_failure_message(name, error)}
