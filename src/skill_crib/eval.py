"""Read evaluation cases and measure the library's search results."""

import json
import os
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from fractions import Fraction
from pathlib import Path

from skill_crib import catalog, index, lexicon, rules, search
from skill_crib.state import LibraryState, StateError

__all__ = ["EvalCase", "EvalQueriesInvalid", "EvalReport", "EvalStateError", "evaluate_library", "read_queries"]

_Path = str | os.PathLike[str]
_MAX_QUERIES_BYTES = 1_048_576
_SEARCH_LIMIT = 10


class EvalQueriesInvalid(ValueError):
    """The queries file cannot be read or fails its contract."""

    def __init__(self) -> None:
        super().__init__("the --queries file cannot be read or is invalid")


class EvalStateError(Exception):
    """The library or its local state cannot be evaluated. The message is path-free."""


@dataclass(frozen=True)
class EvalCase:
    """One query and its unordered set of relevant skill IDs."""

    query: str
    expected_skill_ids: frozenset[str]


@dataclass(frozen=True)
class EvalReport:
    """Aggregate metrics. Recall and mean rank are undefined without positive cases."""

    recall: Fraction | None
    false_answers: int
    mean_rank: Fraction | None

    def __str__(self) -> str:
        recall = self.recall if self.recall is not None else "n/a"
        mean_rank = self.mean_rank if self.mean_rank is not None else "n/a"
        return f"Recall: {recall}\nFalse answers: {self.false_answers}\nMean rank: {mean_rank}"


def _nonblocking_open(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _reject_constant(_: str) -> None:
    raise EvalQueriesInvalid()


def read_queries(path: _Path) -> tuple[EvalCase, ...]:
    """Read the UTF-8 query cases in file order, or raise EvalQueriesInvalid."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise EvalQueriesInvalid()
        with open(path, "rb", opener=_nonblocking_open) as stream:
            status = os.fstat(stream.fileno())
            if not stat.S_ISREG(status.st_mode) or status.st_size > _MAX_QUERIES_BYTES:
                raise EvalQueriesInvalid()
            data = stream.read(_MAX_QUERIES_BYTES + 1)
        if len(data) > _MAX_QUERIES_BYTES or data.startswith(b"\xef\xbb\xbf"):
            raise EvalQueriesInvalid()
        # Decimal preserves numeric equality for the schema's const and avoids
        # the integer conversion limit. Exponents outside its range cannot be 1.
        document = json.loads(
            data.decode("utf-8"), parse_int=Decimal, parse_float=Decimal, parse_constant=_reject_constant,
        )
    except EvalQueriesInvalid:
        raise
    except (OSError, ValueError, DecimalException, RecursionError):
        raise EvalQueriesInvalid() from None

    if not isinstance(document, dict) or document.keys() != {"schema_version", "queries"}:
        raise EvalQueriesInvalid()
    version, cases = document["schema_version"], document["queries"]
    if not isinstance(version, Decimal) or version != 1:
        raise EvalQueriesInvalid()
    if not isinstance(cases, list) or not cases:
        raise EvalQueriesInvalid()
    for case in cases:
        if not isinstance(case, dict) or case.keys() != {"query", "expected_skill_ids"}:
            raise EvalQueriesInvalid()
        query, expected = case["query"], case["expected_skill_ids"]
        if not (
            isinstance(query, str)
            and isinstance(expected, list)
            and all(isinstance(skill_id, str) and catalog.in_grammar(skill_id) for skill_id in expected)
            and len(expected) == len(set(expected))
        ):
            raise EvalQueriesInvalid()
    if rules.violations("eval-queries", document):
        raise EvalQueriesInvalid()
    return tuple(EvalCase(case["query"], frozenset(case["expected_skill_ids"])) for case in cases)


def _load_index(
    state: LibraryState,
    snapshot: catalog.Snapshot,
    lexicons: lexicon.LexiconSet,
    *,
    aliases_path: _Path | None = None,
) -> dict[str, index.SkillRecord]:
    try:
        document = index.read_index(state.index_path, expected_key=state.key)
        if document is None:
            raise index.IndexUnavailable("there is no index")
        if not search.index_inputs_match(state, document, lexicons, aliases_path=aliases_path):
            raise index.IndexUnavailable("the index is stale")
    except index.IndexUnavailable as error:
        raise EvalStateError(f"skill-crib: index-unavailable: {error.reason}; rebuild with skill-crib index") from None
    return search.fresh_index_records(snapshot, document)


def evaluate_library(
    library: _Path,
    cases: Iterable[EvalCase],
    *,
    no_index: bool = False,
    lexicon_selections: Iterable[_Path] = (),
    scopes: Sequence[str] | None = None,
    aliases_path: _Path | None = None,
) -> EvalReport:
    """Score validated cases from one read-only library scan.

    Require a usable index with matching lexicons and aliases unless no_index is set.
    Skills without a fresh record use live names and descriptions.
    Raise EvalStateError for an unusable library, registry or required index.
    Propagate language pack errors from lexicon.load_lexicons.
    """
    normalized_scopes = catalog.normalize_scopes(scopes)
    try:
        state = LibraryState(library)
        state.check_paths(state.lexicons_dir)
        snapshot = catalog.scan(Path(library), include_digests=not no_index)
        state.read_config()
    except catalog.LibraryUnavailable as error:
        raise EvalStateError(error.diagnostic) from None
    except StateError as error:
        raise EvalStateError(f"skill-crib: library-unavailable: {error.message}") from None

    lexicons = lexicon.load_lexicons(state.lexicons_dir, lexicon_selections)
    if aliases_path is not None:
        index.read_aliases(aliases_path, required=True)
    records = None if no_index else _load_index(state, snapshot, lexicons, aliases_path=aliases_path)
    scoped_snapshot = catalog.filter_snapshot(snapshot, normalized_scopes)
    scoped_records = (
        None
        if records is None
        else {skill_id: records[skill_id] for skill_id in scoped_snapshot.skills if skill_id in records}
    )
    positive_cases = false_answers = rank_sum = 0
    recall_sum = Fraction(0)
    for case in cases:
        results = search.search(scoped_snapshot, case.query, _SEARCH_LIMIT, lexicons=lexicons, fresh_records=scoped_records)
        if not case.expected_skill_ids:
            false_answers += bool(results)
            continue
        positive_cases += 1
        ranks = [rank for rank, skill in enumerate(results, 1) if skill.id in case.expected_skill_ids]
        recall_sum += Fraction(len(ranks), len(case.expected_skill_ids))
        rank_sum += ranks[0] if ranks else _SEARCH_LIMIT + 1
    if not positive_cases:
        return EvalReport(None, false_answers, None)
    return EvalReport(recall_sum / positive_cases, false_answers, Fraction(rank_sum, positive_cases))
