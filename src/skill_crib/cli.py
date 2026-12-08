"""Serve, build, check, index, evaluate, diagnose or register a skill library.

Implements docs/contracts.md, "Exit codes" (the table, and the two Python defaults it
overrides: `argparse` exits 2 on a usage error, and an unhandled exception exits 1), "The
library", Start-up (what `serve` writes on its error stream, and the missing-library answer
of Q2), and "Importer commands and library locking" for `build` and `check`. See "Search,
index and language packs" for index publication.

`serve` reports the library and search state to the error stream, then serves
the three tools on the binary standard streams until input closes. It reads
the library and local state without writing to either.
"""

import argparse
import json
import os
import sys
from functools import partial
from pathlib import Path
from typing import NoReturn, TextIO

from skill_crib import __version__, catalog, lexicon, protocol, search, tools

# "Exit codes": the codes this command uses.  Each is written here once.
EXIT_OK = 0  # success, nothing to report: standard input closed
EXIT_INVALID_INPUT = 1  # a bad argument
EXIT_DRIFT = 3  # drift or unimported source found by check
EXIT_HOST_FAILURE = 4  # the reader stopped accepting our standard output
EXIT_LOCAL_STATE = 5  # a library or its search state cannot be used
EXIT_INTERNAL_ERROR = 7  # a defect in the tool itself
EXIT_INTERRUPTED = 130  # interrupted by the user

PROG = "skill-crib"


class _Parser(argparse.ArgumentParser):
    """A parser whose usage error exits 1, not argparse's 2 ("Exit codes").  The message is
    fixed: it never repeats what the user typed, so it can carry no path."""

    def __init__(self, *args, **kwargs) -> None:
        if sys.version_info >= (3, 14):
            kwargs["color"] = False
        if sys.version_info[:2] == (3, 14):
            # 3.14 constructs the formatter before applying the parser's color setting.
            kwargs["formatter_class"] = partial(argparse.HelpFormatter, color=False)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        try:
            if sys.stderr is not None:
                self.print_usage(sys.stderr)
                _emit(sys.stderr, f"{self.prog}: error: the arguments are not valid")
        except (OSError, ValueError):
            pass
        self.exit(EXIT_INVALID_INPUT)


class _VersionAction(argparse.Action):
    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, **kwargs):
        super().__init__(option_strings=option_strings, dest=dest, nargs=0, default=default, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        reconfigure = getattr(sys.stdout, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(newline="\n")
            except (OSError, ValueError):
                pass
        ok = _emit(sys.stdout, f"{PROG} {__version__}")
        parser.exit(EXIT_OK if ok else EXIT_HOST_FAILURE)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog=PROG, description="Serve a skill library you own, so a skill costs context only when asked for.")
    parser.add_argument("--version", action=_VersionAction, help="print the version and exit")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command", parser_class=_Parser)
    serve = commands.add_parser("serve", help="serve a library over MCP on standard input and output")
    serve.add_argument("--library", required=True, type=Path, metavar="DIR", help="the directory that holds the skills")
    serve.add_argument("--scope", action="append", default=None, metavar="PREFIX", help="expose only a skill-id prefix (repeatable)")
    serve.add_argument("--aliases", metavar="FILE", help="use this aliases.json instead of the state-root file")
    serve.add_argument("--instructions-note", metavar="TEXT", help="append one operator note to the MCP instructions")
    serve.add_argument(
        "--expose-skill-root",
        action="store_true",
        help="add skill_root, the skill's absolute directory, to read_skill results (off by default)",
    )
    listing = commands.add_parser("list", help="list the available skills of a library")
    listing.add_argument("--library", required=True, type=Path, metavar="DIR", help="the directory that holds the skills")
    listing.add_argument("--scope", action="append", default=None, metavar="PREFIX", help="list only a skill-id prefix (repeatable)")
    listing.add_argument("--json", action="store_true", dest="as_json", help="write one machine-readable JSON line")
    index = commands.add_parser("index", help="build the search index for a library")
    index.add_argument("--library", required=True, metavar="DIR", help="the directory that holds the skills")
    index.add_argument(
        "--allow-unavailable", action="store_true", help="build the index even if some skills cannot be included",
    )
    index.add_argument("--aliases", metavar="FILE", help="use this aliases.json instead of the state-root file")
    evaluation = commands.add_parser("eval", help="evaluate search against a file of queries")
    evaluation.add_argument("--library", required=True, metavar="DIR", help="the directory that holds the skills")
    evaluation.add_argument("--queries", required=True, type=Path, metavar="FILE", help="the JSON evaluation cases")
    evaluation.add_argument("--no-index", action="store_true", help="search live skill names and descriptions")
    evaluation.add_argument("--scope", action="append", default=None, metavar="PREFIX", help="evaluate only a skill-id prefix (repeatable)")
    evaluation.add_argument("--aliases", metavar="FILE", help="use this aliases.json instead of the state-root file")
    doctor = commands.add_parser("doctor", help="inspect local library state")
    doctor.add_argument("--library", metavar="DIR", help="inspect one library instead of registered state")
    doctor.add_argument("--prune", action="store_true", help="remove eligible residue under the local state root")
    doctor.add_argument("--aliases", metavar="FILE", help="use this aliases.json instead of the state-root file")
    doctor.add_argument("--json", action="store_true", dest="as_json", help="write one machine-readable JSON line")
    install = commands.add_parser("install", help="register a library in a client's MCP config")
    install.add_argument("--client", required=True, choices=("claude-code", "codex", "opencode"))
    install.add_argument("--library", required=True, metavar="DIR", help="the directory that holds the skills")
    install.add_argument("--name", metavar="SERVER-NAME", help="name of the server entry")
    install.add_argument("--config", metavar="FILE", help="override the client config path")
    install.add_argument("--project", metavar="DIR", help="write the client's project-local config in this directory")
    install.add_argument("--scope", action="append", default=None, metavar="PREFIX", help="pass a skill-id scope to the server (repeatable)")
    install.add_argument("--aliases", metavar="FILE", help="pass an aliases.json path to the server")
    install.add_argument("--instructions-note", metavar="TEXT", help="pass an operator note to the server")
    install.add_argument("--from", dest="package", metavar="WHEEL-OR-SPEC", help="source to pass to uvx")
    install.add_argument("--expose-skill-root", action="store_true", help="include absolute skill paths in results")
    install.add_argument("--dry-run", action="store_true", help="print the planned entry without writing")
    build = commands.add_parser(
        "build", allow_abbrev=False, help="build a library from declared sources",
    )
    build.add_argument("--library", required=True, metavar="DIR", help="the directory that holds the skills")
    build.add_argument("--sources", required=True, metavar="FILE", help="the JSON source declarations")
    build.add_argument("--dry-run", action="store_true", help="write review material and a manifest without importing")
    build.add_argument("--approve", action="append", default=[], metavar="MANIFEST-ID", help="approve a live review manifest")
    build.add_argument("--by", action="append", default=None, metavar="LABEL", help="label recorded for --approve")
    build.add_argument("--no-review", action="store_true", help="apply the manifest without approval")
    build.add_argument("--keep", action="store_true", help="keep review material after a successful import")
    check = commands.add_parser(
        "check", allow_abbrev=False, help="check declared sources for drift",
    )
    check.add_argument("--library", required=True, metavar="DIR", help="the directory that holds the skills")
    check.add_argument("--sources", required=True, metavar="FILE", help="the JSON source declarations")
    check.add_argument("--json", action="store_true", dest="as_json", help="write one machine-readable JSON line")
    for command in (serve, index, evaluation, doctor, install):
        command.add_argument(
            "--lexicon", action="append", default=[], metavar="TAG-OR-PATH", help="select a language pack (repeatable)",
        )
    return parser


def _emit(stream: TextIO | None, line: str) -> bool:
    """Write a line to a text stream; a line the stream cannot encode is written escaped.  A
    missing or unwritable stream returns False."""
    if stream is None:
        return False
    try:
        try:
            stream.write(line + "\n")
        except UnicodeEncodeError:
            stream.write(line.encode("ascii", "backslashreplace").decode("ascii") + "\n")
        stream.flush()
    except (OSError, ValueError):
        return False
    return True


def _settle(stream: TextIO | None) -> None:
    """Make sure the interpreter's own flush of `stream` at exit cannot fail.  A stream whose reader
    has gone keeps its unwritten bytes, and the flush at exit would turn the exit code into 120:
    point its descriptor at the null device, so the bytes go nowhere."""
    if stream is None:
        return
    try:
        stream.flush()
        return
    except (OSError, ValueError, AttributeError):
        pass
    try:
        null = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null, stream.fileno())
        finally:
            os.close(null)
    except (OSError, ValueError, AttributeError):
        pass  # a stream with no descriptor to redirect has nothing the interpreter could fail to flush


def _use_utf8(stream: TextIO | None, *, lf: bool = False) -> None:
    """Diagnostics carry the library's own names: write them as UTF-8 whatever the code page."""
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is not None:
        try:
            if lf:
                reconfigure(encoding="utf-8", errors="backslashreplace", newline="\n")
            else:
                reconfigure(encoding="utf-8", errors="backslashreplace")
        except (OSError, ValueError):
            pass  # a stream that cannot be reconfigured keeps its encoding; _emit escapes what it cannot carry


def _scopes_or_error(command: str, values: list[str] | None) -> tuple[str, ...] | None:
    try:
        return catalog.normalize_scopes(values)
    except (TypeError, ValueError):
        _emit(sys.stderr, f"skill-crib: {command}: invalid --scope")
        raise SystemExit(EXIT_INVALID_INPUT) from None


def _json_line(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _catalog_prefixes(skills: list[catalog.Skill]) -> list[str]:
    prefixes = set()
    for skill in skills:
        parts = skill.id.split("/")
        for end in range(1, len(parts)):
            prefixes.add("/".join(parts[:end]))
    return sorted(prefixes)


def _list(arguments: argparse.Namespace) -> int:
    _use_utf8(sys.stdout, lf=True)
    _use_utf8(sys.stderr)
    normalized_scopes = _scopes_or_error("list", arguments.scope)
    try:
        snapshot = catalog.scan(arguments.library, include_digests=False)
    except catalog.LibraryUnavailable as error:
        _emit(sys.stderr, error.diagnostic)
        return EXIT_LOCAL_STATE
    scoped = catalog.filter_snapshot(snapshot, normalized_scopes)
    skills = sorted(scoped.skills.values(), key=lambda skill: skill.id)
    if not arguments.as_json:
        output_ok = True
        for skill in skills:
            if not _emit(sys.stdout, skill.id):
                output_ok = False
                break
        return EXIT_OK if output_ok else EXIT_HOST_FAILURE
    payload = {
        "schema_version": 1,
        "skills": [
            {
                "id": skill.id,
                "name": skill.text.name,
                "description": skill.text.description,
                "skill_bytes": skill.text.skill_bytes,
            }
            for skill in skills
        ],
        "unavailable_skill_ids": sorted(scoped.unavailable),
        "scope_prefixes": _catalog_prefixes(skills),
    }
    return EXIT_OK if _emit(sys.stdout, _json_line(payload)) else EXIT_HOST_FAILURE


def _serve(
    library: Path,
    expose_skill_root: bool,
    lexicon_selections: list[str],
    scopes: list[str] | None,
    aliases: str | None,
    instructions_note: str | None,
) -> int:
    stderr = sys.stderr
    _use_utf8(stderr)
    normalized_scopes = _scopes_or_error("serve", scopes)
    aliases_path = None
    if aliases is not None:
        if not aliases or catalog.has_surrogate(aliases) or "\0" in aliases:
            _emit(stderr, "skill-crib: serve: invalid --aliases")
            return EXIT_INVALID_INPUT
        aliases_path = Path(os.path.abspath(aliases))
    if instructions_note is not None:
        try:
            protocol.validate_instructions_note(instructions_note)
        except ValueError:
            _emit(stderr, "skill-crib: serve: invalid --instructions-note")
            return EXIT_INVALID_INPUT
    lines: list[str] = []
    try:
        lines.extend(catalog.scan(library).diagnostics)
    except catalog.LibraryUnavailable as unavailable:
        # Q2 (a): report once, start all the same, and answer `library_unavailable` on each call.
        lines.append(unavailable.diagnostic)
    search_session = search.SearchSession(lexicon_selections, scopes=normalized_scopes, aliases_path=aliases_path)
    lines.extend(search_session.startup_diagnostics(library))
    for line in lines:
        _emit(stderr, line)
    ended = protocol.serve_stdio(
        sys.stdin.buffer, sys.stdout.buffer, stderr, root=library, expose_skill_root=expose_skill_root,
        search_session=search_session, scopes=normalized_scopes, instructions_note=instructions_note,
    )
    return EXIT_OK if ended else EXIT_HOST_FAILURE


def _index(library: str, allow_unavailable: bool, lexicon_selections: list[str], aliases: str | None) -> int:
    from skill_crib import index
    from skill_crib.state import StateError

    stderr = sys.stderr
    _use_utf8(stderr)
    try:
        diagnostics = index.build_index(
            library, allow_unavailable=allow_unavailable, lexicon_selections=lexicon_selections, aliases_path=aliases,
        )
    except catalog.LibraryUnavailable as error:
        _emit(stderr, error.diagnostic)
        return EXIT_LOCAL_STATE
    except StateError as error:
        _emit(stderr, f"{tools.LOG_PREFIX}library-unavailable: {error.message}")
        return EXIT_LOCAL_STATE
    except index.IndexBuildError as error:
        for line in error.diagnostics:
            _emit(stderr, line)
        return EXIT_LOCAL_STATE
    except index.AliasesInvalid as error:
        _emit(stderr, f"{tools.LOG_PREFIX}aliases-invalid: aliases.json: {error.reason}")
        return EXIT_INVALID_INPUT
    except lexicon.LexiconLoadError as error:
        return _report_lexicon_error(error)
    for line in diagnostics:
        _emit(stderr, line)
    return EXIT_OK


def _eval(
    library: str,
    queries: Path,
    no_index: bool,
    lexicon_selections: list[str],
    scopes: list[str] | None,
    aliases: str | None,
) -> int:
    from skill_crib import eval as evaluation
    from skill_crib import index

    stderr = sys.stderr
    _use_utf8(stderr)
    normalized_scopes = _scopes_or_error("eval", scopes)
    try:
        cases = evaluation.read_queries(queries)
        report = evaluation.evaluate_library(
            library,
            cases,
            no_index=no_index,
            lexicon_selections=lexicon_selections,
            scopes=normalized_scopes,
            aliases_path=aliases,
        )
    except evaluation.EvalQueriesInvalid as error:
        _emit(stderr, f"{tools.LOG_PREFIX}eval-queries-invalid: {error}")
        return EXIT_INVALID_INPUT
    except evaluation.EvalStateError as error:
        _emit(stderr, str(error))
        return EXIT_LOCAL_STATE
    except index.AliasesInvalid as error:
        _emit(stderr, f"{tools.LOG_PREFIX}aliases-invalid: aliases.json: {error.reason}")
        return EXIT_INVALID_INPUT
    except lexicon.LexiconLoadError as error:
        return _report_lexicon_error(error)
    stdout = sys.stdout
    if stdout is None:
        return EXIT_HOST_FAILURE
    output = f"{report}\n"
    try:
        stdout.write(output)
        stdout.flush()
    except (OSError, ValueError):
        return EXIT_HOST_FAILURE
    return EXIT_OK


def _report_internal_error(error: BaseException) -> None:
    """Enough to file an issue, and no path: the class of the exception and the version."""
    try:
        _emit(sys.stderr, f"{tools.LOG_PREFIX}internal error: {tools.exception_name(error)}; this is a defect in {PROG} {__version__}")
    except Exception:
        pass


def _doctor(arguments: argparse.Namespace) -> int:
    from skill_crib import doctor
    from skill_crib.state import StateError

    _use_utf8(sys.stdout, lf=arguments.as_json)
    _use_utf8(sys.stderr)
    if arguments.aliases is not None and arguments.library is None:
        _emit(sys.stderr, "skill-crib: doctor: --aliases requires --library")
        return EXIT_INVALID_INPUT
    try:
        report = doctor.inspect(arguments.library, arguments.lexicon, prune=arguments.prune, aliases_path=arguments.aliases)
    except StateError as error:
        report = doctor.Report()
        report.issue(f"skill-crib: doctor: {error.message}")
    except lexicon.LexiconLoadError as error:
        if arguments.as_json and not isinstance(error, lexicon.BuiltinLexiconError):
            for line in error.diagnostics:
                _emit(sys.stderr, line)
            payload = {
                "schema_version": 1,
                "healthy": False,
                "findings": [],
                "input_errors": list(error.diagnostics),
            }
            _emit(sys.stdout, _json_line(payload))
            return EXIT_INVALID_INPUT
        return _report_lexicon_error(error)
    for line in report.input_errors:
        _emit(sys.stderr, line)
    if arguments.as_json:
        payload = {
            "schema_version": 1,
            "healthy": not report.unhealthy and not report.input_errors,
            "findings": list(report.lines),
            "input_errors": list(report.input_errors),
        }
        output_ok = _emit(sys.stdout, _json_line(payload))
    else:
        summary = "issues found" if report.unhealthy or report.input_errors else "healthy"
        output_ok = all(_emit(sys.stdout, line) for line in [*report.lines, f"skill-crib: doctor: {summary}"])
    if report.input_errors:
        return EXIT_INVALID_INPUT
    if not output_ok:
        return EXIT_HOST_FAILURE
    return EXIT_LOCAL_STATE if report.unhealthy else EXIT_OK


def _install(arguments: argparse.Namespace) -> int:
    from skill_crib import install
    from skill_crib.state import StateError

    _use_utf8(sys.stdout)
    _use_utf8(sys.stderr)
    try:
        message = install.install(
            arguments.client, arguments.library, name=arguments.name, config=arguments.config,
            package=arguments.package, expose_skill_root=arguments.expose_skill_root,
            selections=arguments.lexicon, dry_run=arguments.dry_run,
            project=arguments.project, scopes=arguments.scope, aliases=arguments.aliases,
            instructions_note=arguments.instructions_note,
        )
    except install.InstallInputError as error:
        _emit(sys.stderr, f"skill-crib: install: {error}")
        return EXIT_INVALID_INPUT
    except catalog.LibraryUnavailable as error:
        _emit(sys.stderr, error.diagnostic)
        return EXIT_LOCAL_STATE
    except StateError as error:
        _emit(sys.stderr, f"skill-crib: install: {error.message}")
        return EXIT_LOCAL_STATE
    except lexicon.LexiconLoadError as error:
        return _report_lexicon_error(error)
    return EXIT_OK if _emit(sys.stdout, message) else EXIT_HOST_FAILURE


def _emit_command_result(result) -> int:
    """Write an importer result, with output loss outranking only a successful finding."""
    for line in result.stderr_lines:
        _emit(sys.stderr, line)
    output_ok = True
    for line in result.stdout_lines:
        if not _emit(sys.stdout, line):
            output_ok = False
    if not output_ok and result.exit_code in (EXIT_OK, EXIT_DRIFT):
        return EXIT_HOST_FAILURE
    return result.exit_code


def _emit_command_result_json(result) -> int:
    for line in result.stderr_lines:
        _emit(sys.stderr, line)
    output_ok = True
    if result.exit_code != EXIT_INTERRUPTED:
        sources = []
        for outcome in result.outcomes:
            item = {"id": outcome.source_id, "status": outcome.status, "exit_code": outcome.exit_code}
            if outcome.detail:
                item["detail"] = outcome.detail
            if outcome.locked_revision is not None:
                item["locked_revision"] = outcome.locked_revision
            if outcome.remote_revision is not None:
                item["remote_revision"] = outcome.remote_revision
            sources.append(item)
        payload = {
            "schema_version": 1,
            "exit_code": result.exit_code,
            "sources": sources,
            "errors": list(result.stderr_lines),
        }
        output_ok = _emit(sys.stdout, _json_line(payload))
    if not output_ok and result.exit_code in (EXIT_OK, EXIT_DRIFT):
        return EXIT_HOST_FAILURE
    return result.exit_code


def _build(arguments: argparse.Namespace) -> int:
    from skill_crib import importer

    _use_utf8(sys.stdout)
    _use_utf8(sys.stderr)
    if arguments.by is not None and len(arguments.by) > 1:
        _emit(sys.stderr, f"{PROG}: build: --by can be given at most once")
        return EXIT_INVALID_INPUT
    options = importer.BuildOptions(
        dry_run=arguments.dry_run,
        approve=tuple(arguments.approve),
        by=arguments.by[0] if arguments.by else None,
        no_review=arguments.no_review,
        keep=arguments.keep,
    )
    return _emit_command_result(importer.run_build(arguments.library, arguments.sources, options))


def _check(arguments: argparse.Namespace) -> int:
    from skill_crib import importer

    _use_utf8(sys.stdout, lf=arguments.as_json)
    _use_utf8(sys.stderr)
    result = importer.run_check(arguments.library, arguments.sources)
    if arguments.as_json:
        return _emit_command_result_json(result)
    return _emit_command_result(result)


def _report_lexicon_error(error: lexicon.LexiconLoadError) -> int:
    for line in error.diagnostics:
        _emit(sys.stderr, line)
    if isinstance(error, lexicon.BuiltinLexiconError):
        _report_internal_error(error)
        return EXIT_INTERNAL_ERROR
    return EXIT_INVALID_INPUT


def main(argv: list[str] | None = None) -> int:
    """Run the command and return its exit code, an integer from the "Exit codes" table."""
    try:
        return _run(argv)
    finally:
        _settle(sys.stdout)
        _settle(sys.stderr)


def _run(argv: list[str] | None) -> int:
    try:
        arguments = _build_parser().parse_args(argv)
        if arguments.command == "list":
            return _list(arguments)
        if arguments.command == "index":
            return _index(arguments.library, arguments.allow_unavailable, arguments.lexicon, arguments.aliases)
        if arguments.command == "eval":
            return _eval(
                arguments.library, arguments.queries, arguments.no_index, arguments.lexicon, arguments.scope, arguments.aliases
            )
        if arguments.command == "doctor":
            return _doctor(arguments)
        if arguments.command == "install":
            return _install(arguments)
        if arguments.command == "build":
            return _build(arguments)
        if arguments.command == "check":
            return _check(arguments)
        return _serve(
            arguments.library,
            arguments.expose_skill_root,
            arguments.lexicon,
            arguments.scope,
            arguments.aliases,
            arguments.instructions_note,
        )
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except SystemExit as stop:  # argparse: a usage error (already 1), or --help (0)
        if stop.code is None:
            return EXIT_OK
        return stop.code if type(stop.code) is int else EXIT_INVALID_INPUT
    except Exception as error:
        _report_internal_error(error)
        return EXIT_INTERNAL_ERROR
