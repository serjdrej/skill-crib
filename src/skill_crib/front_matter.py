"""Bytes of a SKILL.md to a skill, or a named refusal.

Implements docs/contracts.md, "The library" -> "Reading a SKILL.md".  This is the
only module of the package that imports PyYAML.
"""

import datetime
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass

import yaml

from skill_crib import rules

MAX_SKILL_MD_BYTES: int = 1_048_576
MERGE_PAIR_BUDGET: int = 4096

_STR_TAG = "tag:yaml.org,2002:str"
_MERGE_TAG = "tag:yaml.org,2002:merge"
_VALUE_TAG = "tag:yaml.org,2002:value"
_KEYS = ("name", "description")


@dataclass(frozen=True)
class SkillText:
    name: str
    description: str
    body: str
    skill_bytes: int
    sha256: str | None = None


class SkillRefused(Exception):
    """A SKILL.md the library contract refuses: a stable rule identifier and a
    fixed message that never carries text from the input."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(message)
        self.rule = rule
        self.message = message


def _collect_all_mappings(root: yaml.Node | None) -> list[yaml.MappingNode]:
    mappings: list[yaml.MappingNode] = []
    if root is None:
        return mappings
    visited: set[int] = set()
    stack: list[yaml.Node] = [root]
    while stack:
        curr = stack.pop()
        curr_id = id(curr)
        if curr_id in visited:
            continue
        visited.add(curr_id)
        if isinstance(curr, yaml.MappingNode):
            mappings.append(curr)
            for key, val in curr.value:
                stack.append(key)
                stack.append(val)
        elif isinstance(curr, yaml.SequenceNode):
            stack.extend(curr.value)
    return mappings


def _analyze_merge_graph(root: yaml.Node | None, budget: int) -> tuple[bool, int]:
    """Iteratively check for merge cycles and count merge-copied pairs with saturation.

    Returns:
        (has_cycle, copied_pairs)
        - on cycle: (True, 0)
        - acyclic: (False, copied_pairs) up to budget or sentinel budget + 1
    """
    edges: dict[yaml.Node, list[yaml.Node]] = {}
    own_pairs: dict[yaml.Node, int] = {}
    for mapping in _collect_all_mappings(root):
        sources: list[yaml.Node] = []
        own_count = 0
        for key, value in mapping.value:
            if key.tag != _MERGE_TAG:
                own_count += 1
            elif isinstance(value, (yaml.MappingNode, yaml.SequenceNode)):
                sources.append(value)
                if isinstance(value, yaml.SequenceNode) and value not in edges:
                    # An aliased sequence has one set of edges. Keep repeated members for costing.
                    edges[value] = [item for item in value.value if isinstance(item, yaml.MappingNode)]
        edges[mapping] = sources
        own_pairs[mapping] = own_count

    # Pass 1: iterative 3-color DFS to detect any merge cycle across the entire graph.
    # 0=unvisited (WHITE), 1=visiting (GRAY), 2=visited (BLACK)
    color: dict[yaml.Node, int] = {}
    post_order: list[yaml.Node] = []

    for start in edges:
        if start in color:
            continue
        stack = [(start, iter(edges[start]))]
        color[start] = 1
        while stack:
            node, sources_iter = stack[-1]
            source = next(sources_iter, None)
            if source is None:
                color[node] = 2
                post_order.append(node)
                stack.pop()
                continue
            next_color = color.get(source, 0)
            if next_color == 1:
                return True, 0
            if next_color == 0:
                color[source] = 1
                stack.append((source, iter(edges[source])))

    # Pass 2: iterative post-order size computation with saturation at budget + 1.
    flat_sizes: dict[yaml.Node, int] = {}
    total_copied_pairs = 0
    limit = budget + 1

    for node in post_order:
        copied = min(limit, sum(flat_sizes[source] for source in edges[node]))
        flat_sizes[node] = min(limit, own_pairs.get(node, 0) + copied)
        if node in own_pairs:
            # Charge at mappings that copy pairs. A sequence only groups its members' sizes.
            total_copied_pairs += copied
            if total_copied_pairs >= limit:
                return False, limit

    return False, total_copied_pairs


class FrontMatterLoader(yaml.SafeLoader):
    """PyYAML's pure-Python SafeLoader. It checks the composed merge graph for
    cycles and merge expansion budget before construction, and records repeated
    `name` or `description` among the explicit keys of the top-level mapping.
    It records findings and defects without raising during load."""

    duplicated: list[str]
    record_refusal: list[SkillRefused]
    record_defect: list[Exception]

    def __init__(self, stream):
        super().__init__(stream)
        self._flattened_mappings: set[yaml.MappingNode] = set()
        self._flattened_sequences: dict[yaml.SequenceNode, list[tuple[yaml.Node, yaml.Node]]] = {}

    def construct_document(self, node):
        self._root_node = node
        try:
            has_cycle, copied_pairs = _analyze_merge_graph(node, MERGE_PAIR_BUDGET)
            if has_cycle:
                if hasattr(self, "record_refusal"):
                    self.record_refusal.append(
                        SkillRefused(
                            "skill-md.cyclic-merge",
                            "The YAML front matter contains a cyclic merge key reference",
                        )
                    )
                return None
            if copied_pairs > MERGE_PAIR_BUDGET:
                if hasattr(self, "record_refusal"):
                    self.record_refusal.append(
                        SkillRefused(
                            "skill-md.yaml-budget-exceeded",
                            f"The YAML front matter exceeds the merge expansion budget of {MERGE_PAIR_BUDGET} pairs",
                        )
                    )
                return None
        except Exception as defect:
            if hasattr(self, "record_defect"):
                self.record_defect.append(defect)
            return None

        return super().construct_document(node)

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        """Keep PyYAML 6.0.3 merge order across SafeLoader versions."""
        if node in self._flattened_mappings:
            return
        # Preflight ruled out cycles. Resume each mapping after its source is ready.
        stack = [self._flatten_pairs(node)]
        while stack:
            source = next(stack[-1], None)
            if source is None:
                stack.pop()
            elif source not in self._flattened_mappings:
                stack.append(self._flatten_pairs(source))

    def _flatten_pairs(self, node: yaml.MappingNode) -> Iterator[yaml.MappingNode]:
        """Yield dependencies in construction order before using their flattened pairs."""
        merged = []
        fields = []
        for pair in node.value:
            key, value = pair
            if key.tag != _MERGE_TAG:
                if key.tag == _VALUE_TAG:
                    key.tag = _STR_TAG
                fields.append(pair)
                continue
            if isinstance(value, yaml.MappingNode):
                yield value
                merged.extend(value.value)
                continue
            if not isinstance(value, yaml.SequenceNode):
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping", node.start_mark,
                    f"expected a mapping or list of mappings for merging, but found {value.id}", value.start_mark,
                )
            if value not in self._flattened_sequences:
                groups = []
                for item in value.value:
                    if not isinstance(item, yaml.MappingNode):
                        raise yaml.constructor.ConstructorError(
                            "while constructing a mapping", node.start_mark,
                            f"expected a mapping for merging, but found {item.id}", item.start_mark,
                        )
                    yield item
                    groups.append(item.value)
                # Earlier sequence sources override later ones. Keep every pair for construction.
                self._flattened_sequences[value] = [pair for group in reversed(groups) for pair in group]
            merged.extend(self._flattened_sequences[value])
        # The constructor assigns in order, so explicit fields override merges.
        merged.extend(fields)
        node.value = merged
        self._flattened_mappings.add(node)

    def construct_mapping(self, node, deep=False):
        if node is getattr(self, "_root_node", None) and isinstance(node, yaml.MappingNode):
            seen: set[str] = set()
            for key_node, _ in node.value:
                if isinstance(key_node, yaml.ScalarNode) and key_node.tag == _STR_TAG and key_node.value in _KEYS:
                    if key_node.value in seen:
                        self.duplicated.append(key_node.value)
                    seen.add(key_node.value)
        return super().construct_mapping(node, deep=deep)


_LOAD_PHRASES = (
    (yaml.reader.ReaderError, "the front matter contains a character YAML does not allow"),
    (yaml.scanner.ScannerError, "the front matter could not be read as YAML tokens"),
    (yaml.parser.ParserError, "the front matter's YAML structure is malformed or incomplete"),
    (yaml.composer.ComposerError, "the front matter uses an anchor or alias that YAML cannot resolve"),
    (yaml.constructor.ConstructorError, "the front matter holds a tag or value the safe loader does not construct"),
    (yaml.YAMLError, "the front matter is not valid YAML"),
    (RecursionError, "the front matter is nested too deeply"),
)
_OTHER_PHRASE = "a value in the front matter could not be constructed (for example an impossible date or an oversized number)"


def _phrase(error: Exception) -> str:
    for kind, phrase in _LOAD_PHRASES:
        if isinstance(error, kind):
            return phrase
    return _OTHER_PHRASE


def _position_to_line_column(text: str, position: int) -> tuple[int, int]:
    """Zero-based line and column of a character offset, counting the line
    breaks PyYAML counts: LF, U+0085, U+2028 and U+2029 (written as escapes below), and a CR not followed by LF."""
    line = 0
    column = 0
    index = 0
    while index < position:
        character = text[index]
        if character == "\r" and text[index + 1 : index + 2] == "\n":
            index += 1
            character = "\n"
        if character in "\n\u0085\u2028\u2029" or character == "\r":
            line += 1
            column = 0
        else:
            column += 1
        index += 1
    return line, column


def _location(error: Exception, yaml_text: str, closing_line: int) -> str:
    if isinstance(error, yaml.YAMLError):
        for attribute in ("problem_mark", "context_mark"):
            mark = getattr(error, attribute, None)
            if mark is not None:
                return f"(line {mark.line + 2}, column {mark.column + 1})"
        if isinstance(error, yaml.reader.ReaderError) and isinstance(error.position, int):
            line, column = _position_to_line_column(yaml_text, error.position)
            return f"(line {line + 2}, column {column + 1})"
    return f"(in the front matter, lines 1–{closing_line})"


_TYPE_WORDS = (
    (bool, "a boolean"),
    (int, "a whole number"),
    (float, "a decimal number"),
    (type(None), "an empty value"),
    (datetime.datetime, "a date and time"),
    (datetime.date, "a date"),
    (list, "a list"),
    (dict, "a mapping"),
    (set, "a set"),
    (bytes, "binary data"),
    (str, "text"),
)


def _type_word(value: object) -> str:
    for kind, word in _TYPE_WORDS:
        if isinstance(value, kind):
            return word
    return "a value that is not text"


def _lines(text: str) -> list[str]:
    # A line ends at LF (CRLF included); a lone CR ends no line here.
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def _check_field(mapping: dict, key: str, check, blank_rule: str) -> str:
    if key not in mapping:
        raise SkillRefused(f"front-matter.{key}-missing", f"The front matter has no {key} key")
    value = mapping[key]
    if not isinstance(value, str):
        raise SkillRefused(
            f"front-matter.{key}-not-string",
            f"YAML read the value of {key} as {_type_word(value)}; put it in quotes to make it text",
        )
    if any(unicodedata.category(character) == "Cs" for character in value):
        raise SkillRefused(
            f"front-matter.{key}-not-text",
            f"The value of {key} holds a code point of category Cs, which is not text",
        )
    try:
        check({key: value})
    except ValueError as error:
        # the check raises only its own blank refusal; the rule is the one it names
        raise SkillRefused(blank_rule, f"The value of {key} has no visible character") from None
    return value


def parse_skill_md(data: bytes) -> SkillText:
    if len(data) > MAX_SKILL_MD_BYTES:
        raise SkillRefused("skill-md.too-large", f"SKILL.md is larger than 1 MiB ({MAX_SKILL_MD_BYTES} bytes)")
    if data.startswith(b"\xef\xbb\xbf"):
        raise SkillRefused(
            "skill-md.bom", "SKILL.md starts with a byte-order mark; a byte-order mark is rejected, not stripped"
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SkillRefused("skill-md.not-utf8", "SKILL.md is not valid UTF-8") from None

    lines = _lines(text)
    if not lines or lines[0] not in ("---\n", "---\r\n"):
        raise SkillRefused("skill-md.no-front-matter", "SKILL.md has no front matter: its first line is not exactly ---")
    closing = next((n for n in range(1, len(lines)) if lines[n] in ("---\n", "---\r\n", "---")), None)
    if closing is None:
        raise SkillRefused(
            "skill-md.unclosed-front-matter", "The front matter is not closed: no later line is exactly ---"
        )
    yaml_text = "".join(lines[1:closing])
    body = "".join(lines[closing + 1 :])

    duplicated: list[str] = []
    record_refusal: list[SkillRefused] = []
    record_defect: list[Exception] = []

    class _Recording(FrontMatterLoader):
        pass

    _Recording.duplicated = duplicated
    _Recording.record_refusal = record_refusal
    _Recording.record_defect = record_defect
    try:
        loaded = yaml.load(yaml_text, Loader=_Recording)
    except Exception as error:
        raise SkillRefused(
            "skill-md.not-yaml", f"{_phrase(error)} {_location(error, yaml_text, closing + 1)}"
        ) from None

    if record_defect:
        raise record_defect[0]

    if record_refusal:
        raise record_refusal[0]

    if not isinstance(loaded, dict):
        raise SkillRefused(
            "skill-md.not-a-mapping",
            f"YAML read the front matter as {_type_word(loaded)}, not as a mapping of keys to values",
        )
    for key in _KEYS:
        if key in duplicated:
            raise SkillRefused("skill-md.duplicate-key", f"The front matter has the key {key} more than once; keep one")

    name = _check_field(loaded, "name", rules.check_front_matter_name, rules.FRONT_MATTER_NAME)
    description = _check_field(loaded, "description", rules.check_front_matter_description, rules.FRONT_MATTER_DESCRIPTION)
    return SkillText(name=name, description=description, body=body, skill_bytes=len(data))
