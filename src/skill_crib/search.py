"""Rank the live catalog using the available index and active language packs."""

import os
import threading
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from math import fsum, log
from pathlib import Path

from skill_crib import catalog, index, lexicon, markdown
from skill_crib.catalog import Skill, Snapshot
from skill_crib.state import (
    LibraryKeyCollision, LibraryState, RegistryError, StateError, path_is_within_directory, resolve_state_root,
)

MISSING_INDEX_NOTICE = "skill-crib: search: there is no index; search matches skill names and descriptions only"
_REBUILD = "rebuild with skill-crib index"

_ALIAS_WEIGHT = 16
_NAME_WEIGHT = 8
_DESCRIPTION_WEIGHT = 4
_HEADING_WEIGHT = 2
_BODY_WEIGHT = 1
_ANSWERABILITY_MIN_SKILLS = 6
_COMMON_TERM_SHARE = 0.9


def terms(text: str) -> frozenset[str]:
    """The Stage 1 tokenizer's distinct terms before lexicon analysis."""
    return frozenset(lexicon.tokenize(text))


def _indexed_hits(
    skill: Skill, record: index.SkillRecord, wanted: frozenset[str], lexicons: lexicon.LexiconSet
) -> dict[str, int]:
    fields = record["terms"]
    remaining = set(wanted)
    hits: dict[str, int] = {}
    # Count each matching term once, at its highest field weight. Repeating
    # a word within a field does not increase its weight.
    for field, weight in (("aliases", _ALIAS_WEIGHT), ("name", _NAME_WEIGHT), ("description", _DESCRIPTION_WEIGHT)):
        field_hits = {term for term in remaining if term in fields[field]}
        hits.update(dict.fromkeys(field_hits, weight))
        remaining.difference_update(field_hits)

    body_hits = {term for term in remaining if term in fields["body"]}
    if body_hits:
        # Index v1 includes headings in body. The matching digest lets us
        # identify heading hits from the same bytes without changing v1.
        heading_hits = set()
        for heading in markdown.heading_texts(skill.text.body):
            heading_hits.update(body_hits.intersection(lexicons.analyze_text(heading)))
        hits.update(dict.fromkeys(body_hits, _BODY_WEIGHT))
        hits.update(dict.fromkeys(heading_hits, _HEADING_WEIGHT))
    return hits


def search(
    snapshot: Snapshot,
    query: str,
    limit: int,
    *,
    lexicons: lexicon.LexiconSet = lexicon.LexiconSet(),
    fresh_records: Mapping[str, index.SkillRecord] | None = None,
) -> list[Skill]:
    """Return matches in score order using the supplied fresh index records."""
    analysis = lexicons.analyze_query(query)
    wanted = analysis.terms
    if not wanted or limit <= 0:
        return []
    records = fresh_records if fresh_records is not None else {}
    candidates: list[tuple[Skill, dict[str, int]]] = []
    for skill in snapshot.skills.values():
        record = records.get(skill.id)
        if record is not None:
            hits = _indexed_hits(skill, record, wanted, lexicons)
        else:
            in_name = wanted.intersection(lexicons.analyze_text(skill.text.name))
            in_description = (wanted - in_name).intersection(lexicons.analyze_text(skill.text.description))
            hits = dict.fromkeys(in_name, _NAME_WEIGHT)
            hits.update(dict.fromkeys(in_description, _DESCRIPTION_WEIGHT))
        if hits:
            candidates.append((skill, hits))

    idf: dict[str, float] = {}
    common_terms: set[str] = set()
    if records:
        skill_count = len(snapshot.skills)
        # Count each term once per available skill across all searchable
        # fields, including live names/descriptions for per-skill fallback.
        frequencies = Counter(term for _, hits in candidates for term in hits)
        idf = {term: 1 + log((skill_count + 1) / (frequency + 1)) for term, frequency in frequencies.items()}
        if skill_count >= _ANSWERABILITY_MIN_SKILLS:
            common_terms = {
                term for term, frequency in frequencies.items()
                if frequency / skill_count >= _COMMON_TERM_SHARE
            }

    scored: list[tuple[float, str, Skill]] = []
    for skill, hits in candidates:
        # Near-universal terms must cover every original query token.
        if common_terms.issuperset(hits) and not analysis.covers(hits):
            continue
        score = fsum(weight * idf.get(term, 1) for term, weight in hits.items())
        scored.append((score, skill.id, skill))
    scored.sort(key=lambda entry: (-entry[0], entry[1]))
    return [skill for _, _, skill in scored[:limit]]


def _check_state(root: Path, *, state_root: Path | None = None) -> LibraryState:
    state = LibraryState(root, root=state_root)
    state.check_paths(state.lexicons_dir)
    return state


def _skip_inaccessible_path(
    path: Path, directory: Path | None = None, *, state_root: Path | None = None
) -> bool:
    try:
        base = directory if directory is not None else (state_root if state_root is not None else resolve_state_root())
        return path_is_within_directory(path, base)
    except StateError:
        return True


def _neutral_diagnostic(line: str) -> str:
    """The embedding form of a search diagnostic: the same fact without CLI guidance."""
    line = line.removeprefix("skill-crib: ")
    return line.replace(f"; {_REBUILD}", "")


def _lexicon_pairs(records: list[dict[str, str]]) -> set[tuple[str, str]]:
    return {(record["language"].lower(), record["sha256"]) for record in records}


def index_inputs_match(
    state: LibraryState,
    document: index.IndexDocument,
    lexicons: lexicon.LexiconSet,
    *,
    aliases_path: str | os.PathLike[str] | None = None,
) -> bool:
    """Check the active language packs and any recorded alias digest."""
    if _lexicon_pairs(document["lexicons"]) != _lexicon_pairs(lexicons.index_lexicons):
        return False
    if "aliases_sha256" not in document:
        return aliases_path is None
    if aliases_path is not None:
        try:
            return document["aliases_sha256"] == index.read_aliases_digest(aliases_path, required=True)
        except index.AliasesInvalid:
            return False
    try:
        state.check_paths(state.aliases_path)
        return document["aliases_sha256"] == index.read_aliases_digest(state.aliases_path)
    except (index.AliasesInvalid, StateError):
        return False


def fresh_index_records(snapshot: Snapshot, document: index.IndexDocument) -> dict[str, index.SkillRecord]:
    """Select records whose digests match the live, available skills."""
    indexed = document["skills"]
    return {
        skill_id: indexed[skill_id]
        for skill_id, skill in snapshot.skills.items()
        if skill_id in indexed and indexed[skill_id]["skill_md_sha256"] == skill.text.sha256
    }


class SearchSession:
    """Keep selections and the one-time stale notice, reading search state anew on each call."""

    def __init__(
        self,
        selections: Sequence[str] = (),
        *,
        state_root: Path | None = None,
        neutral_diagnostics: bool = False,
        scopes: Sequence[str] | None = None,
        aliases_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self.selections = tuple(selections)
        self.state_root = state_root
        self.neutral_diagnostics = neutral_diagnostics
        self.scopes = catalog.normalize_scopes(scopes)
        self.aliases_path = aliases_path
        self._reported_staleness = False
        self._reported_lock = threading.Lock()

    def _diagnostic(self, line: str) -> str:
        return _neutral_diagnostic(line) if self.neutral_diagnostics else line

    def startup_diagnostics(self, root: Path) -> list[str]:
        """Check independent search inputs in diagnostic order."""
        lines: list[str] = []
        state = None
        index_allowed = False
        lexicons_dir = None
        skip_path: Callable[[Path], bool] | None = partial(_skip_inaccessible_path, state_root=self.state_root)
        try:
            state = _check_state(root, state_root=self.state_root)
            state.read_config()
        except StateError as error:
            lines.append(self._diagnostic(f"skill-crib: library-unavailable: {error.message}"))
            if state is not None and isinstance(error, (LibraryKeyCollision, RegistryError)):
                # A registry refusal blocks this key's directory. Global
                # packs and other independent files can still be checked.
                skip_path = partial(_skip_inaccessible_path, directory=state.library_dir, state_root=self.state_root)
                if not skip_path(state.lexicons_dir):
                    lexicons_dir = state.lexicons_dir
        else:
            index_allowed = True
            lexicons_dir = state.lexicons_dir
            skip_path = None

        try:
            lexicon.load_lexicons(lexicons_dir, self.selections, skip_inaccessible_path=skip_path)
        except lexicon.LexiconLoadError as error:
            lines.extend(self._diagnostic(line) for line in error.diagnostics)

        if self.aliases_path is not None:
            try:
                index.read_aliases(self.aliases_path, required=True)
            except index.AliasesInvalid as error:
                lines.append(self._diagnostic(f"skill-crib: aliases-invalid: aliases.json: {error.reason}"))

        try:
            if not index_allowed or state is None:
                raise index.IndexUnavailable("cannot be read")
            if index.read_index(state.index_path, expected_key=state.key) is None:
                lines.append(self._diagnostic(MISSING_INDEX_NOTICE))
        except index.IndexUnavailable as error:
            lines.append(self._diagnostic(f"skill-crib: index-unavailable: {error.reason}; {_REBUILD}"))
        return lines

    def find(
        self,
        root: Path,
        snapshot: Snapshot,
        query: str,
        limit: int,
        log_line: Callable[[str], None],
        *,
        scopes: tuple[str, ...] | None = None,
        require_valid_aliases: bool = False,
    ) -> list[Skill]:
        state = _check_state(root, state_root=self.state_root)
        state.read_config()
        lexicons = lexicon.load_lexicons(state.lexicons_dir, self.selections)
        if require_valid_aliases and self.aliases_path is not None:
            index.read_aliases(self.aliases_path, required=True)
        document = index.read_index(state.index_path, expected_key=state.key)
        fresh = {}
        if document is not None:
            indexed = document["skills"]
            if index_inputs_match(state, document, lexicons, aliases_path=self.aliases_path):
                fresh = fresh_index_records(snapshot, document)
                stale_count = len(indexed.keys() | snapshot.skills.keys()) - len(fresh)
                stale = stale_count > 0
            else:
                stale_count = len(indexed.keys() | snapshot.skills.keys())
                stale = True
            report = False
            if stale:
                with self._reported_lock:
                    if not self._reported_staleness:
                        self._reported_staleness = True
                        report = True
            if report:
                try:
                    log_line(
                        self._diagnostic(
                            f"skill-crib: index-stale: {stale_count} skill(s) differ from the index; {_REBUILD}"
                        )
                    )
                except Exception:
                    pass  # Diagnostics never change the tool's answer.
        effective_scopes = self.scopes if scopes is None else scopes
        scoped_snapshot = catalog.filter_snapshot(snapshot, effective_scopes)
        scoped_fresh = {skill_id: fresh[skill_id] for skill_id in scoped_snapshot.skills if skill_id in fresh}
        return search(scoped_snapshot, query, limit, lexicons=lexicons, fresh_records=scoped_fresh)
