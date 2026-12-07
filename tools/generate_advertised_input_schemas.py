"""Generate contracts/mcp-input-schemas.json from contracts/mcp-tools.schema.json.

Usage: python tools/generate_advertised_input_schemas.py [repository root]

Docs: docs/contracts.md, "The stdio transport", Listing the tools.

Each tool's argument definition (`<tool>_arguments` under `$defs`) is copied with
every local `$ref` replaced by its target, so that no `$ref` or `$defs` is left.
The validation keywords stay generated from the repository schema. Only the
`description` of each argument is replaced, from DESCRIPTIONS below: the
advertised copy is read by a model that is calling the tool, not by a contract
author. This module is distinct from Task 11's `tools/generate_input_schemas.py`.

`$ref` siblings follow JSON Schema 2020-12: a validation keyword beside a `$ref`
applies together with the target (both go under `allOf`), never as an override;
an annotation replaces the target's. A sibling the tool cannot merge (an
identity or structural keyword) stops the run.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

DIALECT = "https://json-schema.org/draft/2020-12/schema"
TOOLS = ("search_skills", "read_skill", "read_skill_resource")

# Annotations: they describe, they never validate. A $ref sibling of one of
# these replaces the target's own value.
ANNOTATIONS = frozenset({"description", "title", "default", "examples", "deprecated", "readOnly", "writeOnly", "$comment"})
# Keywords that give a subschema an identity or change how references resolve.
# Beside a $ref they cannot be merged into the target, so the run stops.
UNMERGEABLE = frozenset({"$id", "$anchor", "$dynamicAnchor", "$dynamicRef", "$defs", "$schema", "$vocabulary", "$ref"})

# What the model that calls a tool reads. (tool, argument) -> description.
DESCRIPTIONS = {
    ("search_skills", "query"): (
        "Words that describe the skill you are looking for: a topic, a task or a domain. "
        "Search matches skill names and descriptions. A current index also matches aliases and skill body content."
    ),
    ("search_skills", "limit"): (
        "The most skills to return: a whole number from 1 to 100. Default 10. A number outside that range is refused."
    ),
    ("read_skill", "skill_id"): (
        "The id of the skill, exactly as search_skills returned it: the skill's directory "
        "relative to the library root, for example skills/example-skill."
    ),
    # The 4096 is fixed in one place, read_skill_mode's description in the repository
    # schema; a test requires the two numbers to agree. auto requires >4096 bytes,
    # headings, and framed outline strictly smaller than body in UTF-8 bytes.
    ("read_skill", "mode"): (
        "How much of the skill to return. full: the whole body. outline: only the headings, "
        "to find the section you need. auto (the default): the outline when the body is over "
        "4096 bytes, has headings, and the framed outline is strictly smaller than the body "
        "in UTF-8 bytes, the whole body otherwise. outline cannot be combined with section."
    ),
    ("read_skill", "section"): (
        "The heading of one section of the skill to return, as the outline lists it. "
        "Cannot be combined with mode outline."
    ),
    ("read_skill_resource", "skill_id"): (
        "The id of the skill that holds the file, exactly as search_skills returned it, "
        "for example skills/example-skill."
    ),
    ("read_skill_resource", "relative_path"): (
        "The file to read, as a path inside the skill's directory, written with forward slashes, "
        "for example reference/guide.md. A path that leaves the skill's directory is refused."
    ),
    ("read_skill_resource", "mode"): (
        "full (the default) returns the whole file. outline returns the headings of a Markdown "
        "file. outline cannot be combined with section."
    ),
    ("read_skill_resource", "section"): (
        "The heading of one section of a Markdown file to return, as its outline lists it. "
        "Only for Markdown files; cannot be combined with mode outline."
    ),
}


def deref(node, defs, trail=()):
    """Return `node` with every local $ref replaced by its target."""
    if isinstance(node, list):
        return [deref(item, defs, trail) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" not in node:
        return {key: deref(value, defs, trail) for key, value in node.items()}
    ref = node["$ref"]
    prefix = "#/$defs/"
    if not isinstance(ref, str) or not ref.startswith(prefix):
        raise SystemExit(f"non-local $ref {ref!r} in an argument definition")
    name = ref[len(prefix):]
    if name in trail:
        raise SystemExit(f"recursive $ref {ref!r}")
    if name not in defs:
        raise SystemExit(f"$ref {ref!r} names no definition")
    siblings = {key: value for key, value in node.items() if key != "$ref"}
    unmergeable = sorted(set(siblings) & UNMERGEABLE)
    if unmergeable:
        raise SystemExit(f"$ref {ref!r} has sibling keyword(s) {unmergeable} that cannot be merged")
    target = deref(copy.deepcopy(defs[name]), defs, trail + (name,))
    annotations = {key: deref(value, defs, trail) for key, value in siblings.items() if key in ANNOTATIONS}
    validation = {key: deref(value, defs, trail) for key, value in siblings.items() if key not in ANNOTATIONS}
    if not validation:
        target.update(annotations)
        return target
    # A validation keyword applies together with the target, never in place of it.
    kept = {key: value for key, value in target.items() if key not in annotations}
    merged = dict(annotations)
    merged["allOf"] = [kept, validation]
    return merged


def apply_descriptions(tool, body):
    properties = body.get("properties", {})
    used = set()
    for (owner, argument), text in DESCRIPTIONS.items():
        if owner != tool:
            continue
        if argument not in properties:
            raise SystemExit(f"{tool}: the description map names {argument!r}, which is not an argument")
        properties[argument]["description"] = text
        used.add(argument)
    missing = sorted(set(properties) - used)
    if missing:
        raise SystemExit(f"{tool}: no client-facing description for {missing}")


def build(schema):
    """The advertised schemas, as a dict keyed by tool name, from the loaded repository schema."""
    defs = schema["$defs"]
    out = {}
    for tool in TOOLS:
        body = deref(defs[f"{tool}_arguments"], defs)
        apply_descriptions(tool, body)
        out[tool] = {"$schema": DIALECT, **body}
    return out


def render(built):
    """The bytes of the file: UTF-8, LF, two-space indent, one final newline."""
    return (json.dumps(built, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def main(argv):
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[1]
    schema = json.loads((root / "contracts" / "mcp-tools.schema.json").read_text(encoding="utf-8"))
    (root / "contracts" / "mcp-input-schemas.json").write_bytes(render(build(schema)))


if __name__ == "__main__":
    main(sys.argv)
