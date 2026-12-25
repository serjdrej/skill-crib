"""CLI tests for `serve`, `index` and `eval`.

The rules are docs/contracts.md, "Exit codes" (the table, and "the exit code is decided by
the rule broken"), "The stdio transport" and "The library", Start-up, with the answers to
Q1 (a start-up line says search has no index) and Q2 (a missing library: start, report once,
answer `library_unavailable`).  In-process tests drive `cli.main` over fake standard
streams; the real-pipe test and the wheel test run a child process, without
`PYTHONIOENCODING` or `PYTHONUTF8`.
"""

import ast
import builtins
import hashlib
import importlib.metadata
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from uuid import UUID

import pytest
from library_builder import can_make_symlinks, make_symlink, write_skill

import skill_crib
from skill_crib import catalog, cli, index, lexicon, protocol, rules, state
from skill_crib import eval as evaluation
from skill_crib.state import LibraryState

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "src" / "skill_crib"

SEARCH_LINE = "skill-crib: search: there is no index; search matches skill names and descriptions only"
OUTPUT_LOST_LINE = "skill-crib: the output stream stopped accepting bytes; the server is ending"
NETWORK_MODULES = frozenset(
    {"socket", "ssl", "http", "urllib", "ftplib", "smtplib", "telnetlib", "poplib", "imaplib", "xmlrpc"}
    | {"requests", "httpx", "aiohttp", "urllib3", "httplib2", "websockets", "websocket", "pycurl", "treq"}
)
# The names of the state root, in all three spellings the spec gives ("The library contract").
STATE_ROOT_NAMES = (
    "SKILL_CRIB_HOME",
    "XDG_DATA_HOME",
    "expanduser",
    "Path.home",
    ".skill-crib",
    # The other doors to it: the environment and the home variables a probe would read.
    "environ",
    "getenv",
    "USERPROFILE",
    "APPDATA",
    "HOME",
    "XDG_",
)


# ---------------------------------------------------------------------------
# Running `cli.main` over fake standard streams.
# ---------------------------------------------------------------------------


class Std:
    """A standard stream that has only a binary side, as the server must use it."""

    def __init__(self, buffer: io.RawIOBase | io.BytesIO) -> None:
        self.buffer = buffer


class Outcome:
    def __init__(self, code: int, stdout: bytes, stderr: str) -> None:
        self.code = code
        self.stdout = stdout
        self.stderr = stderr
        self.replies = [json.loads(line) for line in stdout.split(b"\n") if line]


def call_main(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], stdin: bytes | io.BytesIO = b"", stdout=None
) -> Outcome:
    sink = stdout if stdout is not None else io.BytesIO()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdin", Std(io.BytesIO(stdin) if isinstance(stdin, bytes) else stdin))
    monkeypatch.setattr(sys, "stdout", Std(sink))
    monkeypatch.setattr(sys, "stderr", stderr)
    code = cli.main(argv)
    assert type(code) is int  # integers only
    written = sink.getvalue() if isinstance(sink, io.BytesIO) else b""
    return Outcome(code, written, stderr.getvalue())


def lines_of(*messages: dict) -> bytes:
    return b"".join(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n" for message in messages)


def rpc(method: str, id_: int, params: dict | None = None) -> dict:
    message: dict = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        message["params"] = params
    return message


INITIALIZE = rpc("initialize", 0, {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})


def full_session() -> bytes:
    """initialize, tools/list and one call of each tool."""
    return lines_of(
        INITIALIZE,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        rpc("tools/list", 1),
        rpc("tools/call", 2, {"name": "search_skills", "arguments": {"query": "alpha"}}),
        rpc("tools/call", 3, {"name": "read_skill", "arguments": {"skill_id": "alpha"}}),
        rpc("tools/call", 4, {"name": "read_skill_resource", "arguments": {"skill_id": "alpha", "relative_path": "notes.txt"}}),
    )


def make_library(root: Path) -> Path:
    write_skill(
        root,
        "alpha",
        name="alpha",
        description="The first ordinary fixture skill.",
        body="# Alpha\n\nBody of the first fixture skill.\n",
        resources={"notes.txt": b"plain text\n"},
    )
    write_skill(root, "навык", name="навык", description="Описание навыка для проверки кодировки", body="# Навык\n\nТекст.\n")
    write_skill(root, "broken", raw=b"no front matter here\n")
    return root


@pytest.fixture
def library(tmp_path: Path) -> Path:
    return make_library(tmp_path / "library")


def tool_object(reply: dict) -> dict:
    return json.loads(reply["result"]["content"][0]["text"])


# ---------------------------------------------------------------------------
# Usage, start-up, the end of input.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param([], id="empty"),
        pytest.param(["serve"], id="no-library"),
        pytest.param(["serve", "--library"], id="library-value"),
        pytest.param(["serve", "--library", "x", "--lexicon"], id="lexicon-value"),
        pytest.param(["serve", "--bogus"], id="bad-flag"),
        pytest.param(["nope"], id="bad-command"),
        pytest.param(["--library", "x"], id="no-command"),
        pytest.param(["serve", "--library", "x", "extra"], id="extra"),
    ],
)
def test_usage_errors_exit_1_not_2(argv, monkeypatch):
    out = call_main(monkeypatch, argv)
    assert out.code == 1
    assert out.stdout == b""
    assert out.stderr.startswith("usage: ") or "\nusage: " in out.stderr


def test_a_usage_error_echoes_nothing_the_user_typed(tmp_path, monkeypatch):
    typed = str(tmp_path / "extra")
    out = call_main(monkeypatch, ["serve", "--library", str(tmp_path), typed, "--nope=" + typed])
    assert out.code == 1
    assert str(tmp_path) not in out.stderr and tmp_path.as_posix() not in out.stderr


def test_a_usage_error_exits_1_in_a_child_process_too(tmp_path):
    done = subprocess.run([sys.executable, "-m", "skill_crib", "serve"], capture_output=True, cwd=tmp_path, timeout=60)
    assert done.returncode == 1  # argparse alone would exit 2
    assert b"usage:" in done.stderr


@pytest.fixture
def index_library(tmp_path, monkeypatch):
    library = tmp_path / "library"
    write_skill(library, "alpha", name="Coffee", description="Filter coffee")
    monkeypatch.setenv("SKILL_CRIB_HOME", str(tmp_path / "state"))
    return library, LibraryState(library)


def call_index(monkeypatch, library, *flags):
    out = call_main(monkeypatch, ["index", "--library", str(library), *flags])
    assert out.stdout == b""
    return out


@pytest.mark.parametrize(
    "flags", [[], ["--library"], ["--library", "fixture", "--lexicon"]],
    ids=["no-library", "library-value", "lexicon-value"],
)
def test_index_requires_complete_cli_arguments(monkeypatch, flags):
    out = call_main(monkeypatch, ["index", *flags])
    assert out.code == 1
    assert "the arguments are not valid" in out.stderr


def test_index_reads_optional_aliases_and_preserves_the_previous_index_on_invalid_input(monkeypatch, index_library):
    library, paths = index_library
    assert call_index(monkeypatch, library).code == 0
    document = json.loads(paths.index_path.read_bytes())
    assert document["aliases_sha256"] is None
    assert document["skills"]["alpha"]["terms"]["aliases"] == {}

    aliases = b'{"schema_version": 1, "aliases": {"alpha": ["brew coffee"]}}\n'
    paths.aliases_path.write_bytes(aliases)
    assert call_index(monkeypatch, library).code == 0
    previous = paths.index_path.read_bytes()
    document = json.loads(previous)
    assert document["aliases_sha256"] == hashlib.sha256(aliases).hexdigest()
    assert document["skills"]["alpha"]["terms"]["aliases"] == {"brew": 1, "coffee": 1}

    paths.aliases_path.write_bytes(b'{"private": "' + str(library).encode() + b'"')
    out = call_index(monkeypatch, library)
    assert out.code == 1
    assert out.stderr == "skill-crib: aliases-invalid: aliases.json: is not valid JSON\n"
    assert paths.index_path.read_bytes() == previous
    assert set(paths.library_dir.iterdir()) == {paths.index_path, paths.aliases_path, paths.library_dir / "library.lock"}


def test_index_limit_refuses_before_any_replacement(monkeypatch, index_library):
    library, paths = index_library
    assert call_index(monkeypatch, library).code == 0
    previous = paths.index_path.read_bytes()
    registry = paths.config_path.read_bytes()
    monkeypatch.setattr(index, "MAX_INDEX_BYTES", len(previous) - 1)

    def unexpected_replace(*args):
        pytest.fail("oversized index reached os.replace")

    monkeypatch.setattr(os, "replace", unexpected_replace)
    out = call_index(monkeypatch, library)
    assert out.code == 5
    assert out.stderr == "skill-crib: index-unavailable: exceeds the size limit\n"
    assert paths.index_path.read_bytes() == previous
    assert paths.config_path.read_bytes() == registry
    assert set(paths.library_dir.iterdir()) == {paths.index_path, paths.library_dir / "library.lock"}


def test_index_discovery_errors_require_opt_in_and_report_omissions(monkeypatch, index_library):
    library, paths = index_library
    write_skill(library, "broken", raw=b"no front matter")
    write_skill(library, ".")  # A skill at the library root has no servable ID.
    subdirectory = library / "unreadable"
    subdirectory.mkdir()
    scandir = os.scandir

    def refuse_subdirectory(path):
        if Path(path) == subdirectory:
            raise PermissionError(f"private OS detail at {path}")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", refuse_subdirectory)
    out = call_index(monkeypatch, library)
    assert out.code == 5
    assert not paths.root.exists()
    for prefix in ("outside-grammar: .:", "unreadable-directory: unreadable:", "unavailable: broken:"):
        assert f"skill-crib: {prefix}" in out.stderr
    assert str(library) not in out.stderr and library.as_posix() not in out.stderr
    assert "private OS detail" not in out.stderr

    allowed = call_index(monkeypatch, library, "--allow-unavailable")
    assert allowed.code == 0
    assert allowed.stderr == out.stderr
    assert set(json.loads(paths.index_path.read_bytes())["skills"]) == {"alpha"}


def test_index_reports_and_omits_collisions(monkeypatch, index_library):
    library, paths = index_library
    write_skill(library, "first")
    write_skill(library, "second")
    collision_key = rules.collision_key
    monkeypatch.setattr(rules, "collision_key", lambda value: "first" if value == "second" else collision_key(value))
    out = call_index(monkeypatch, library)
    assert out.code == 5
    assert not paths.root.exists()
    assert [line.split(": ")[1:3] for line in out.stderr.splitlines()] == [["collision", "first"], ["collision", "second"]]
    allowed = call_index(monkeypatch, library, "--allow-unavailable")
    assert allowed.code == 0 and allowed.stderr == out.stderr
    assert set(json.loads(paths.index_path.read_bytes())["skills"]) == {"alpha"}


def test_index_accepts_repeatable_lexicon_selections(monkeypatch, index_library):
    library, paths = index_library
    assert call_index(monkeypatch, library, "--lexicon", "en").code == 0
    assert json.loads(paths.index_path.read_bytes())["lexicons"] == []
    assert call_index(monkeypatch, library, "--lexicon", "en", "--lexicon", "RU").code == 0
    assert [pack["language"] for pack in json.loads(paths.index_path.read_bytes())["lexicons"]] == ["ru"]


def test_index_escapes_surrogates_in_stems_and_preserves_utf8(monkeypatch, tmp_path, index_library):
    library, paths = index_library
    write_skill(library, "café", name="Café", description="Coffee")
    pack = tmp_path / "custom.json"
    pack.write_text(json.dumps({
        "schema_version": 1,
        "language": "fr",
        "script": "Latn",
        "min_stem_length": 1,
        "stopwords": [],
        "stems": {"ee": "\ud800"},
        "synonyms": {},
    }), encoding="utf-8")

    out = call_index(monkeypatch, library, "--lexicon", str(pack))
    assert out.code == 0 and out.stderr == ""
    payload = paths.index_path.read_bytes().decode("utf-8", errors="strict")
    assert "café" in payload and r"coff\ud800" in payload
    document = index.read_index(paths.index_path, expected_key=paths.key)
    assert document["skills"]["café"]["terms"]["description"] == {"coffee": 1, "coff\ud800": 1}


@pytest.mark.parametrize(("builtin", "code"), [(False, 1), (True, 7)], ids=["user", "builtin"])
def test_index_maps_invalid_language_packs_to_the_correct_exit_code(monkeypatch, tmp_path, index_library, builtin, code):
    library, paths = index_library
    pack = tmp_path / "lexicons" / "ru.json"
    pack.parent.mkdir()
    pack.write_bytes(b"{")
    if builtin:
        monkeypatch.setattr(lexicon.resources, "files", lambda _: tmp_path)
    out = call_index(monkeypatch, library, "--lexicon", "ru" if builtin else str(pack))
    assert out.code == code
    assert out.stderr.splitlines()[0] == "skill-crib: lexicon-invalid: ru.json: is not valid JSON"
    assert str(tmp_path) not in out.stderr and tmp_path.as_posix() not in out.stderr
    assert not paths.root.exists()


def test_index_refuses_missing_library_without_creating_state(monkeypatch, tmp_path, index_library):
    _, paths = index_library
    out = call_index(monkeypatch, tmp_path / "missing")
    assert out.code == 5
    assert out.stderr == "skill-crib: library-unavailable: the library root is missing\n"
    assert not paths.root.exists()


@pytest.mark.parametrize("damage", ["missing", "unreadable"], ids=["missing", "unreadable"])
def test_index_leaves_existing_state_when_the_library_root_is_unavailable(monkeypatch, index_library, damage):
    library, paths = index_library
    assert call_index(monkeypatch, library).code == 0
    before = snapshot(paths.root)
    if damage == "missing":
        library.rename(library.with_name("moved"))
        reason = catalog.ROOT_MISSING
    else:
        scandir = os.scandir

        def refuse(candidate):
            if Path(candidate) == library:
                raise PermissionError("cannot list library")
            return scandir(candidate)

        monkeypatch.setattr(os, "scandir", refuse)
        reason = catalog.ROOT_UNREADABLE

    out = call_index(monkeypatch, library)
    assert out.code == 5
    assert out.stderr == f"skill-crib: library-unavailable: {reason}\n"
    assert snapshot(paths.root) == before


def test_index_refuses_state_overlap_without_creating_state(monkeypatch, index_library):
    library, _ = index_library
    root = library / "state"
    monkeypatch.setenv("SKILL_CRIB_HOME", str(root))
    out = call_index(monkeypatch, library)
    assert out.code == 5
    assert out.stderr == "skill-crib: library-unavailable: a state path is inside the library\n"
    assert not root.exists()


@pytest.mark.parametrize("blocking_path", ["libraries", "library-key"], ids=["libraries", "key"])
def test_index_refuses_a_file_in_place_of_a_state_directory(monkeypatch, index_library, blocking_path):
    library, paths = index_library
    blocker = paths.library_dir.parent if blocking_path == "libraries" else paths.library_dir
    blocker.parent.mkdir(parents=True)
    blocker.write_bytes(b"existing file")

    out = call_index(monkeypatch, library)
    assert out.code == 5
    assert out.stderr == "skill-crib: index-unavailable: the index cannot be written\n"
    assert blocker.read_bytes() == b"existing file"
    assert sorted(path for path in paths.root.rglob("*") if path.is_file()) == [blocker]


@pytest.mark.parametrize("module", [index, state], ids=["index", "registry"])
def test_index_guards_both_temporary_paths_before_any_state_write(monkeypatch, index_library, module):
    library, paths = index_library
    if not can_make_symlinks(library):
        pytest.skip("requires symlink support")
    identifier = UUID(int=1)
    monkeypatch.setattr(module, "uuid4", lambda: identifier)
    temporary = (
        paths.library_dir / f".index-{identifier.hex}.tmp"
        if module is index else paths.root / f".config-{identifier.hex}.tmp"
    )
    temporary.parent.mkdir(parents=True)
    make_symlink(temporary, library / "untouched", directory=False)
    with Watching([paths.root, library]) as watch:
        out = call_index(monkeypatch, library)
    assert out.code == 5
    assert out.stderr == "skill-crib: library-unavailable: a state path is inside the library\n"
    assert writing_opens(watch["touched"]) == []
    assert not paths.index_path.exists() and not paths.config_path.exists()
    assert not (library / "untouched").exists()


def test_index_refuses_a_registry_collision_before_using_sidecars(monkeypatch, tmp_path, index_library):
    library, _ = index_library
    monkeypatch.setattr(rules, "library_key_from_identity", lambda _: "collision-0000000000000000")
    paths = LibraryState(library)
    assert call_index(monkeypatch, library).code == 0
    previous = paths.index_path.read_bytes()
    registry = paths.config_path.read_bytes()
    paths.aliases_path.write_bytes(b"bad aliases")
    second = tmp_path / "second"
    second.mkdir()
    out = call_index(monkeypatch, second)
    assert out.code == 5
    assert out.stderr == "skill-crib: library-unavailable: the library key is already registered for a different identity\n"
    assert paths.index_path.read_bytes() == previous
    assert paths.config_path.read_bytes() == registry
    assert paths.aliases_path.read_bytes() == b"bad aliases"


@pytest.mark.parametrize("target_name", ["config.json", "index.json"], ids=["config", "index"])
def test_index_cleans_its_temp_files_and_preserves_the_index_on_write_failure(monkeypatch, index_library, target_name):
    library, paths = index_library
    assert call_index(monkeypatch, library).code == 0
    previous = paths.index_path.read_bytes()
    replace = os.replace

    def refuse(source, target):
        if target.name == target_name:
            assert source.parent == target.parent and source != target
            assert json.loads(source.read_bytes())["schema_version"] == 1
            raise PermissionError(f"private OS detail at {target}")
        replace(source, target)

    monkeypatch.setattr(os, "replace", refuse)
    out = call_index(monkeypatch, library)
    assert out.code == 5
    assert out.stderr.strip() in {
        "skill-crib: library-unavailable: the library registry cannot be used",
        "skill-crib: index-unavailable: the index cannot be written",
    }
    assert paths.index_path.read_bytes() == previous
    assert not list(paths.root.rglob("*.tmp"))


@pytest.mark.parametrize(("exception", "code"), [(KeyboardInterrupt, 130), (RuntimeError, 7)], ids=["interrupt", "defect"])
def test_index_maps_interrupts_and_defects(monkeypatch, index_library, exception, code):
    library, _ = index_library

    def fail(*args, **kwargs):
        raise exception(f"private detail at {library}")

    monkeypatch.setattr(index, "build_index", fail)
    out = call_index(monkeypatch, library)
    assert out.code == code
    assert "private detail" not in out.stderr


def test_index_tolerates_absent_stderr(monkeypatch, index_library):
    library, _ = index_library
    monkeypatch.setattr(sys, "stderr", None)
    assert cli.main(["index", "--library", str(library)]) == 0
    assert cli.main(["index"]) == 1
    assert cli.main(["index", "--library", str(library / "missing")]) == 5


@pytest.fixture
def eval_queries(tmp_path):
    path = tmp_path / "queries.json"
    path.write_text(
        '{"schema_version":1,"queries":[{"query":"coffee","expected_skill_ids":["alpha"]}]}', encoding="utf-8",
    )
    return path


def eval_args(library, queries, *flags):
    return ["eval", "--library", str(library), "--queries", str(queries), *flags]


def call_eval(capsys, library, queries, *flags):
    code = cli.main(eval_args(library, queries, *flags))
    out = capsys.readouterr()
    for path in (library, queries):
        for spelling in (str(path), path.as_posix()):
            assert spelling not in out.out and spelling not in out.err
    if code != 0:
        assert out.out == ""
    return code, out.out, out.err


@pytest.mark.parametrize("flag", ["--library", "--queries"], ids=["library", "queries"])
def test_eval_requires_both_flags(flag, tmp_path, capsys):
    assert cli.main(["eval", flag, str(tmp_path)]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "the arguments are not valid" in out.err
    assert str(tmp_path) not in out.err and tmp_path.as_posix() not in out.err


@pytest.mark.parametrize("mode", ["indexed", "no-state", "ignore-index"], ids=["index", "absent", "bypass"])
def test_eval_report_is_read_only_in_both_search_modes(mode, index_library, eval_queries, capsys, tmp_path):
    library, paths = index_library
    flags = ("--lexicon", "en", "--lexicon", "RU")
    if mode != "no-state":
        index.build_index(library)
    if mode == "ignore-index":
        paths.index_path.write_bytes(b"{")
    if mode != "indexed":
        flags += ("--no-index",)
    before = snapshot(tmp_path)

    with Watching([library, paths.root]) as watch:
        assert call_eval(capsys, library, eval_queries, *flags) == (0, "Recall: 1\nFalse answers: 0\nMean rank: 1\n", "")

    assert {event for event, *_ in watch["touched"]} <= {"open", "os.scandir", "os.listdir"}
    assert writing_opens(watch["touched"]) == []
    touched = {Path(path).resolve() for _, path, _, _ in watch["touched"]}
    assert (library / "alpha" / "SKILL.md").resolve() in touched
    assert (paths.index_path.resolve() in touched) == (mode == "indexed")
    assert paths.root.exists() == (mode != "no-state")
    assert snapshot(tmp_path) == before


def test_eval_prints_undefined_positive_metrics_for_negative_only_input(index_library, eval_queries, capsys):
    library, _ = index_library
    eval_queries.write_text(
        '{"schema_version":1,"queries":[{"query":"coffee","expected_skill_ids":[]}]}', encoding="utf-8",
    )
    assert call_eval(capsys, library, eval_queries, "--no-index") == (0, "Recall: n/a\nFalse answers: 1\nMean rank: n/a\n", "")


def test_eval_prints_exact_fractions(index_library, eval_queries, capsys):
    library, _ = index_library
    eval_queries.write_text(json.dumps({"schema_version": 1, "queries": [
        {"query": "coffee", "expected_skill_ids": ["alpha", "missing"]},
        {"query": "xylophone", "expected_skill_ids": ["alpha"]},
        {"query": "coffee", "expected_skill_ids": ["alpha"]},
    ]}), encoding="utf-8")
    assert call_eval(capsys, library, eval_queries, "--no-index") == (0, "Recall: 1/2\nFalse answers: 0\nMean rank: 13/3\n", "")


@pytest.mark.parametrize(("damage", "reason"), [
    pytest.param("missing", "there is no index", id="missing"),
    pytest.param("broken", "is not valid JSON", id="broken"),
    pytest.param("wrong-key", "library key mismatch", id="key"),
    pytest.param("lexicon-bytes", "the index is stale", id="lexicon-bytes"),
    pytest.param("lexicon-selection", "the index is stale", id="lexicon-selection"),
    pytest.param("aliases", "the index is stale", id="aliases"),
])
def test_eval_requires_a_usable_index_with_matching_inputs(damage, reason, index_library, eval_queries, capsys):
    library, paths = index_library
    flags = ()
    if damage != "missing":
        index.build_index(library)
    if damage == "broken":
        paths.index_path.write_bytes(b'{"private":' + json.dumps(str(library)).encode())
    elif damage == "wrong-key":
        document = json.loads(paths.index_path.read_bytes())
        document["library_key"] = "different-0000000000000000"
        paths.index_path.write_text(json.dumps(document), encoding="utf-8")
    elif damage == "lexicon-bytes":
        paths.lexicons_dir.mkdir()
        shipped = lexicon.resources.files("skill_crib").joinpath("lexicons", "ru.json")
        (paths.lexicons_dir / "ru.json").write_bytes(shipped.read_bytes() + b"\n")
    elif damage == "lexicon-selection":
        flags = ("--lexicon", "en")
    elif damage == "aliases":
        paths.aliases_path.write_bytes(b'{"schema_version":1,"aliases":{"alpha":["brew coffee"]}}')
        index.build_index(library)
        paths.aliases_path.write_bytes(paths.aliases_path.read_bytes() + b"\n")

    assert call_eval(capsys, library, eval_queries, *flags) == (
        5, "", f"skill-crib: index-unavailable: {reason}; rebuild with skill-crib index\n",
    )


@pytest.mark.parametrize(("change", "expected"), [
    pytest.param("modified", [["alpha"], [], ["anchor"]], id="modified"),
    pytest.param("added", [["new"], ["alpha"], ["anchor"]], id="added"),
    pytest.param("deleted", [[], [], ["anchor"]], id="deleted"),
])
def test_eval_matches_serve_after_a_skill_changes(change, expected, index_library, eval_queries, capsys, monkeypatch):
    library, _ = index_library
    skill_md = library / "alpha" / "SKILL.md"
    skill_md.write_bytes(skill_md.read_bytes() + b"\n# Moonglow\n")
    write_skill(library, "anchor", body="# Temperature\n")
    index.build_index(library)
    if change == "modified":
        skill_md.write_bytes(skill_md.read_bytes().replace(b"name: Coffee", b"name: Starlight"))
    elif change == "added":
        write_skill(library, "new", name="Starlight")
    else:
        skill_md.unlink()

    queries = ("starlight", "moonglow", "temperature")
    requests = lines_of(INITIALIZE, *(search_call(i, query) for i, query in enumerate(queries, 1)))
    with monkeypatch.context() as patch:
        served = call_main(patch, ["serve", "--library", str(library)], requests)
    assert served.code == 0
    assert served.stderr.splitlines() == [
        "skill-crib: index-stale: 1 skill(s) differ from the index; rebuild with skill-crib index",
    ]
    found = [[skill["id"] for skill in tool_object(reply)["skills"]] for reply in served.replies[1:]]
    assert found == expected

    eval_queries.write_text(json.dumps({"schema_version": 1, "queries": [
        {"query": query, "expected_skill_ids": ids} for query, ids in zip(queries, found, strict=True)
    ]}), encoding="utf-8")
    assert call_eval(capsys, library, eval_queries) == (0, "Recall: 1\nFalse answers: 0\nMean rank: 1\n", "")


def test_eval_accepts_indexes_that_do_not_record_an_alias_digest(index_library, eval_queries, capsys):
    library, paths = index_library
    index.build_index(library)
    document = json.loads(paths.index_path.read_bytes())
    del document["aliases_sha256"]
    paths.index_path.write_text(json.dumps(document), encoding="utf-8")
    paths.aliases_path.write_bytes(b"{")
    assert call_eval(capsys, library, eval_queries)[0] == 0


@pytest.mark.parametrize(("damage", "reason"), [
    pytest.param("missing", "the library root is missing", id="library"),
    pytest.param("overlap", "a state path is inside the library", id="overlap"),
    pytest.param("config", "the library registry cannot be used", id="config"),
    pytest.param("collision", "the library key is already registered for a different identity", id="collision"),
])
def test_eval_checks_library_and_state_even_without_index(damage, reason, index_library, eval_queries, capsys, monkeypatch):
    library, paths = index_library
    if damage == "missing":
        library = library / "missing"
    elif damage == "overlap":
        monkeypatch.setenv("SKILL_CRIB_HOME", str(library / "state"))
    elif damage == "config":
        paths.root.mkdir()
        paths.config_path.write_bytes(b"{")
    elif damage == "collision":
        monkeypatch.setattr(rules, "library_key_from_identity", lambda _: paths.key)
        LibraryState(library.parent / "other").register_library()

    assert call_eval(capsys, library, eval_queries, "--no-index") == (5, "", f"skill-crib: library-unavailable: {reason}\n")


def test_eval_refuses_invalid_query_file(index_library, eval_queries, capsys):
    library, _ = index_library
    eval_queries.write_bytes(b'{"private":' + json.dumps(str(eval_queries)).encode())
    assert call_eval(capsys, library, eval_queries, "--no-index") == (
        1, "", "skill-crib: eval-queries-invalid: the --queries file cannot be read or is invalid\n",
    )


@pytest.mark.parametrize(("builtin", "code"), [(False, 1), (True, 7)], ids=["user", "builtin"])
def test_eval_maps_lexicon_errors(builtin, code, index_library, eval_queries, tmp_path, capsys, monkeypatch):
    library, paths = index_library
    pack = tmp_path / "lexicons" / "ru.json"
    pack.parent.mkdir()
    pack.write_bytes(b"{")
    if builtin:
        monkeypatch.setattr(lexicon.resources, "files", lambda _: tmp_path)
    status, _, stderr = call_eval(capsys, library, eval_queries, "--no-index", "--lexicon", "ru" if builtin else str(pack))
    assert status == code
    assert stderr.splitlines()[0] == "skill-crib: lexicon-invalid: ru.json: is not valid JSON"
    assert ("BuiltinLexiconError" in stderr) == builtin
    assert str(tmp_path) not in stderr and tmp_path.as_posix() not in stderr
    assert not paths.root.exists()


@pytest.mark.parametrize(("exception", "code"), [(KeyboardInterrupt, 130), (RuntimeError, 7)], ids=["interrupt", "defect"])
def test_eval_maps_interruptions_and_defects(exception, code, index_library, eval_queries, capsys, monkeypatch):
    library, _ = index_library

    def fail(*args, **kwargs):
        raise exception(f"private detail at {library}")

    monkeypatch.setattr(evaluation, "evaluate_library", fail)
    status, _, stderr = call_eval(capsys, library, eval_queries, "--no-index")
    assert status == code
    assert "private detail" not in stderr
    assert ("RuntimeError" in stderr) == (code == 7)


def test_eval_tolerates_absent_stderr(index_library, eval_queries, capsys, monkeypatch):
    library, _ = index_library
    monkeypatch.setattr(sys, "stderr", None)
    assert call_eval(capsys, library, eval_queries, "--no-index")[0] == 0
    assert call_eval(capsys, library, eval_queries) == (5, "", "")
    assert call_eval(capsys, library, eval_queries.with_name("missing")) == (1, "", "")
    assert cli.main(["eval"]) == 1


def test_serve_writes_start_up_diagnostics_relative_and_then_serves(library, tmp_path, monkeypatch):
    out = call_main(monkeypatch, ["serve", "--library", str(library)], full_session())
    assert out.code == 0
    assert out.stderr.splitlines() == [
        *catalog.scan(library).diagnostics,
        SEARCH_LINE,
    ]
    assert any(line.startswith("skill-crib: unavailable: broken: ") for line in out.stderr.splitlines())
    assert str(tmp_path) not in out.stderr and tmp_path.as_posix() not in out.stderr
    assert [reply["id"] for reply in out.replies] == [0, 1, 2, 3, 4]
    assert len(out.replies[1]["result"]["tools"]) == 3
    assert tool_object(out.replies[2])["unavailable_skill_ids"] == ["broken"]
    assert tool_object(out.replies[3])["id"] == "alpha"
    assert tool_object(out.replies[4]) == {"content": "plain text\n"}


class ChangeBetweenCalls(io.BytesIO):
    """Apply a disk change after a complete session prefix, within one serve process."""

    def __init__(self, prefix, change, suffix):
        super().__init__(prefix + suffix)
        self.boundary = len(prefix)
        self.change = change

    def readline(self):
        if self.tell() == self.boundary and self.change is not None:
            change, self.change = self.change, None
            change()
        return super().readline()


def search_call(id_, query="alpha", **arguments):
    return rpc("tools/call", id_, {"name": "search_skills", "arguments": {"query": query, **arguments}})


@pytest.mark.parametrize(("damage", "reason"), [
    pytest.param("json", "is not valid JSON", id="bad-json"),
    pytest.param("denied", "cannot be read", id="unreadable"),
    pytest.param("directory", "not a regular file", id="directory"),
    pytest.param("version", "unsupported schema version", id="wrong-version"),
    pytest.param("identity", "library key mismatch", id="wrong-key"),
])
def test_serve_keeps_reading_and_recovers_after_an_index_rebuild(monkeypatch, index_library, damage, reason):
    library, paths = index_library
    alpha = library / "alpha"
    skill_md = alpha / "SKILL.md"
    skill_md.write_bytes(skill_md.read_bytes() + b"\nMoonglow\n")
    (alpha / "notes.txt").write_bytes(b"note")
    assert call_index(monkeypatch, library).code == 0

    deny_read = damage == "denied"
    if damage == "json":
        paths.index_path.write_bytes(b"{")
    elif damage == "directory":
        paths.index_path.unlink()
        paths.index_path.mkdir()
    elif damage in ("version", "identity"):
        document = json.loads(paths.index_path.read_bytes())
        if damage == "version":
            document["schema_version"] = 2
        else:
            document["library_key"] = "other-library"
        paths.index_path.write_text(json.dumps(document), encoding="utf-8")
    else:
        real_open = builtins.open

        def open_index(file, *args, **kwargs):
            if deny_read and isinstance(file, (str, Path)) and Path(file) == paths.index_path:
                raise PermissionError(f"denied at {paths.index_path}")
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", open_index)

    def repair():
        nonlocal deny_read
        deny_read = False
        if damage == "directory":
            paths.index_path.rmdir()
        with monkeypatch.context() as patch:
            assert call_index(patch, library).code == 0

    requests = ChangeBetweenCalls(full_session(), repair, lines_of(search_call(5, "moonglow")))
    out = call_main(monkeypatch, ["serve", "--library", str(library)], requests)
    assert out.code == 0
    assert out.stderr == f"skill-crib: index-unavailable: {reason}; rebuild with skill-crib index\n"
    error = tool_object(out.replies[2])
    assert error["code"] == "library_unavailable" and "skill-crib index" in error["message"]
    assert str(paths.root) not in error["message"] and paths.root.as_posix() not in error["message"]
    assert tool_object(out.replies[3])["id"] == "alpha"
    assert tool_object(out.replies[4]) == {"content": "note"}
    assert [skill["id"] for skill in tool_object(out.replies[5])["skills"]] == ["alpha"]


def test_serve_recovers_after_a_user_pack_is_fixed(monkeypatch, library, tmp_path):
    write_skill(library, "cache", name="Cache", description="Storage")
    pack = tmp_path / "selected.json"
    pack.write_bytes(b"{")

    def repair():
        pack.write_bytes(lexicon.resources.files("skill_crib").joinpath("lexicons", "ru.json").read_bytes())

    requests = ChangeBetweenCalls(full_session(), repair, lines_of(search_call(5, "кэш")))
    out = call_main(monkeypatch, ["serve", "--library", str(library), "--lexicon", "en", "--lexicon", str(pack)], requests)
    assert out.code == 0
    assert out.stderr.splitlines() == [
        *catalog.scan(library).diagnostics,
        "skill-crib: lexicon-invalid: selected.json: is not valid JSON",
        SEARCH_LINE,
    ]
    error = tool_object(out.replies[2])
    assert error["code"] == "library_unavailable" and "language pack" in error["message"]
    assert tool_object(out.replies[3])["id"] == "alpha"
    assert tool_object(out.replies[4]) == {"content": "plain text\n"}
    assert [skill["id"] for skill in tool_object(out.replies[5])["skills"]] == ["cache"]
    assert str(tmp_path) not in out.stderr and tmp_path.as_posix() not in out.stderr


def test_serve_with_a_broken_builtin_pack_reports_an_internal_tool_error(monkeypatch, library, tmp_path):
    pack = tmp_path / "lexicons" / "ru.json"
    pack.parent.mkdir()
    pack.write_bytes(b"{")
    monkeypatch.setattr(lexicon.resources, "files", lambda _: tmp_path)
    out = call_main(monkeypatch, ["serve", "--library", str(library)], full_session())
    assert out.code == 0
    assert out.stderr.splitlines() == [
        *catalog.scan(library).diagnostics,
        "skill-crib: lexicon-invalid: ru.json: is not valid JSON",
        SEARCH_LINE,
        "skill-crib: the search_skills call failed with an unexpected BuiltinLexiconError",
    ]
    assert tool_object(out.replies[2])["code"] == "internal_error"
    assert tool_object(out.replies[3])["id"] == "alpha"
    assert tool_object(out.replies[4]) == {"content": "plain text\n"}


def test_serve_blocks_overlapping_state_but_checks_independent_packs(monkeypatch, library, tmp_path):
    state_root = library / "state"
    monkeypatch.setenv("SKILL_CRIB_HOME", str(state_root))
    paths = LibraryState(library)
    paths.library_dir.mkdir(parents=True)
    paths.index_path.write_bytes(b"{")
    paths.lexicons_dir.mkdir()
    inaccessible = paths.lexicons_dir / "blocked.json"
    inaccessible.write_bytes(b"{")
    external = tmp_path / "selected.json"
    external.write_bytes(b"{")

    with Watching([state_root]) as watch:
        out = call_main(monkeypatch, [
            "serve", "--library", str(library), "--lexicon", str(inaccessible),
            "--lexicon", str(external), "--lexicon", "fr",
        ], full_session())

    assert out.code == 0
    assert out.stderr.splitlines() == [
        *catalog.scan(library).diagnostics,
        "skill-crib: library-unavailable: a state path is inside the library",
        "skill-crib: lexicon-invalid: selected.json: is not valid JSON",
        "skill-crib: index-unavailable: cannot be read; rebuild with skill-crib index",
    ]
    assert not any(event == "open" for event, *_ in watch["touched"])
    assert tool_object(out.replies[2]) == {"code": "library_unavailable", "message": "a state path is inside the library"}
    assert tool_object(out.replies[3])["id"] == "alpha"
    assert tool_object(out.replies[4]) == {"content": "plain text\n"}


def test_serve_reports_all_independent_failures_in_startup_order(monkeypatch, tmp_path):
    library = tmp_path / "missing"
    paths = LibraryState(library)
    paths.library_dir.mkdir(parents=True)
    paths.index_path.write_bytes(b"{")
    paths.lexicons_dir.mkdir()
    (paths.lexicons_dir / "ru.json").write_bytes(b"{")
    requests = lines_of(INITIALIZE, search_call(1, limit=0), search_call(2))
    out = call_main(monkeypatch, ["serve", "--library", str(library)], requests)
    assert out.code == 0
    assert out.stderr.splitlines() == [
        "skill-crib: library-unavailable: the library root is missing",
        "skill-crib: lexicon-invalid: ru.json: is not valid JSON",
        "skill-crib: index-unavailable: is not valid JSON; rebuild with skill-crib index",
    ]
    assert tool_object(out.replies[1])["code"] == "limit_out_of_range"
    assert "the library root is missing" in tool_object(out.replies[2])["message"]


@pytest.mark.parametrize(("refusal", "reason"), [
    pytest.param("invalid", "the library registry cannot be used", id="bad-config"),
    pytest.param("collision", "the library key is already registered for a different identity", id="collision"),
])
def test_serve_skips_explicit_packs_in_a_blocked_library_directory(monkeypatch, tmp_path, library, refusal, reason):
    if refusal == "collision":
        monkeypatch.setattr(rules, "library_key_from_identity", lambda _: "colliding-key")
        LibraryState(tmp_path / "other").register_library()
    paths = LibraryState(library)
    paths.library_dir.mkdir(parents=True)
    if refusal == "invalid":
        paths.config_path.write_bytes(b"{")
    paths.index_path.write_bytes(b"{")
    blocked_pack = paths.library_dir / "blocked.json"
    blocked_pack.write_bytes(b"{")
    selections = ["--lexicon", str(blocked_pack), "--lexicon", "ru", "--lexicon", "fr"]
    if can_make_symlinks(tmp_path):
        link = tmp_path / "link.json"
        make_symlink(link, blocked_pack, directory=False)
        selections += ["--lexicon", str(link)]
    paths.lexicons_dir.mkdir()
    (paths.lexicons_dir / "ru.json").write_bytes(b"{")

    with Watching([paths.library_dir, tmp_path]) as watch:
        out = call_main(monkeypatch, ["serve", "--library", str(library), *selections], full_session())
    assert out.code == 0
    assert not any(
        event == "open" and Path(path).name in {"index.json", "blocked.json", "link.json"}
        for event, path, _, _ in watch["touched"]
    )
    assert out.stderr.splitlines() == [
        *catalog.scan(library).diagnostics,
        f"skill-crib: library-unavailable: {reason}",
        "skill-crib: lexicon-invalid: ru.json: is not valid JSON",
        "skill-crib: index-unavailable: cannot be read; rebuild with skill-crib index",
    ]
    assert tool_object(out.replies[2]) == {"code": "library_unavailable", "message": reason}


@pytest.mark.parametrize("explicit", [False, True], ids=["discovered", "explicit"])
def test_serve_leaves_selected_tag_unresolved_when_a_pack_is_blocked(monkeypatch, tmp_path, library, explicit):
    if not explicit and not can_make_symlinks(tmp_path):
        pytest.skip("needs file symlinks")
    paths = LibraryState(library)
    paths.library_dir.mkdir(parents=True)
    paths.config_path.write_bytes(b"{")
    pack = paths.library_dir / "french.json"
    pack.write_text(json.dumps({
        "schema_version": 1, "language": "fr", "script": "Latn", "min_stem_length": 3,
        "stopwords": [], "stems": {}, "synonyms": {},
    }), encoding="utf-8")
    argv = ["serve", "--library", str(library), "--lexicon", "fr"]
    blocked_paths = {pack}
    if explicit:
        argv.extend(("--lexicon", str(pack)))
    else:
        paths.lexicons_dir.mkdir()
        link = paths.lexicons_dir / "fr.json"
        make_symlink(link, pack, directory=False)
        blocked_paths.add(link)

    library_lines = list(catalog.scan(library).diagnostics)
    with Watching([paths.root]) as watch:
        blocked = call_main(monkeypatch, argv, full_session())
    assert blocked.code == 0
    assert not any(event == "open" and Path(path) in blocked_paths for event, path, _, _ in watch["touched"])
    assert blocked.stderr.splitlines() == [
        *library_lines,
        "skill-crib: library-unavailable: the library registry cannot be used",
        "skill-crib: index-unavailable: cannot be read; rebuild with skill-crib index",
    ]
    assert tool_object(blocked.replies[2])["code"] == "library_unavailable"

    paths.config_path.write_text('{"schema_version": 1, "libraries": {}}', encoding="utf-8")
    repaired = call_main(monkeypatch, argv, full_session())
    assert repaired.code == 0
    assert repaired.stderr.splitlines() == [*library_lines, SEARCH_LINE]
    assert [skill["id"] for skill in tool_object(repaired.replies[2])["skills"]] == ["alpha"]


def test_serve_on_a_missing_library_behaves_as_q2_decided(tmp_path, monkeypatch):
    """Q2 (a), "The library", Start-up: start, report once, answer `library_unavailable`, do not exit."""
    missing = tmp_path / "absent"
    out = call_main(monkeypatch, ["serve", "--library", str(missing)], full_session())
    assert out.code == 0
    assert out.stderr.splitlines() == ["skill-crib: library-unavailable: the library root is missing", SEARCH_LINE]
    assert str(tmp_path) not in out.stderr and tmp_path.as_posix() not in out.stderr
    assert out.replies[1]["result"]["tools"]  # the tools are listed all the same
    for reply in out.replies[2:]:
        assert reply["result"]["isError"] is True and tool_object(reply)["code"] == "library_unavailable"
        assert str(tmp_path) not in tool_object(reply)["message"]


def test_serve_on_a_file_instead_of_a_directory_says_so(tmp_path, monkeypatch):
    file = tmp_path / "file.txt"
    file.write_text("x", encoding="utf-8")
    out = call_main(monkeypatch, ["serve", "--library", str(file)])
    assert out.code == 0
    assert out.stderr.splitlines()[0] == "skill-crib: library-unavailable: the library root is not a directory"


def test_the_skill_root_is_exposed_only_under_the_flag(library, monkeypatch):
    call = lines_of(INITIALIZE, rpc("tools/call", 1, {"name": "read_skill", "arguments": {"skill_id": "alpha"}}))
    off = call_main(monkeypatch, ["serve", "--library", str(library)], call)
    on = call_main(monkeypatch, ["serve", "--library", str(library), "--expose-skill-root"], call)
    assert "skill_root" not in tool_object(off.replies[1])
    assert os.path.isabs(tool_object(on.replies[1])["skill_root"])


def test_stdin_closing_exits_0(library, monkeypatch):
    out = call_main(monkeypatch, ["serve", "--library", str(library)], b"")
    assert out.code == 0 and out.stdout == b""


def test_an_escaping_exception_exits_7_with_no_path(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError(f"defect at {tmp_path} and C:\\secret")

    monkeypatch.setattr(protocol, "serve_stdio", boom)
    out = call_main(monkeypatch, ["serve", "--library", str(tmp_path)])
    assert out.code == 7
    lines = out.stderr.splitlines()
    assert lines[-1].startswith("skill-crib: internal error: RuntimeError")
    assert str(tmp_path) not in out.stderr and tmp_path.as_posix() not in out.stderr and "secret" not in out.stderr
    assert "Traceback" not in out.stderr


def test_an_exception_in_the_start_up_scan_exits_7_too(tmp_path, monkeypatch):
    def boom(root, **kwargs):
        raise OSError(f"cannot read {tmp_path}")

    monkeypatch.setattr(catalog, "scan", boom)
    out = call_main(monkeypatch, ["serve", "--library", str(tmp_path)])
    assert out.code == 7
    assert str(tmp_path) not in out.stderr and tmp_path.as_posix() not in out.stderr


@pytest.mark.parametrize("where", ["serve", "scan"], ids=str)
def test_keyboard_interrupt_exits_130(where, tmp_path, monkeypatch):
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(protocol if where == "serve" else catalog, "serve_stdio" if where == "serve" else "scan", interrupt)
    out = call_main(monkeypatch, ["serve", "--library", str(tmp_path)])
    assert out.code == 130


class RefusingWriter(io.RawIOBase):
    def writable(self) -> bool:
        return True

    def write(self, data):
        raise BrokenPipeError("the reader has gone")


def test_a_stdout_that_stops_accepting_bytes_exits_4_after_one_fixed_line(library, monkeypatch):
    """N2: "Exit codes", 4: a remote or host failure.  The MCP host is the process that stopped reading."""
    out = call_main(monkeypatch, ["serve", "--library", str(library)], full_session(), stdout=RefusingWriter())
    assert out.code == 4
    assert out.stderr.splitlines().count(OUTPUT_LOST_LINE) == 1
    assert out.stderr.splitlines()[-1] == OUTPUT_LOST_LINE


# ---------------------------------------------------------------------------
# The real pipe (Review Focus 1).
# ---------------------------------------------------------------------------


def clean_environment() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8", "VIRTUAL_ENV")}


@pytest.mark.parametrize("flags", [(), ("-u",)], ids=["buffered", "unbuffered"])
def test_eval_exits_4_when_stdout_reader_is_gone(flags, index_library, eval_queries, tmp_path):
    library, _ = index_library
    env = clean_environment()
    env.pop("PYTHONUNBUFFERED", None)
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "wb") as stdout:
        done = subprocess.run(
            [sys.executable, *flags, "-m", "skill_crib", *eval_args(library, eval_queries, "--no-index")],
            stdout=stdout, stderr=subprocess.PIPE, cwd=tmp_path, env=env, timeout=30,
        )
    assert done.stderr == b""
    assert done.returncode == 4


@pytest.mark.parametrize(("launcher", "setup"), [
    pytest.param((), "sys.stdout.close()", id="closed-stream"),
    pytest.param(
        ("-c", "import os, sys; os.close(1); os.execv(sys.executable, [sys.executable, *sys.argv[1:]])"),
        "assert sys.stdout is None",
        marks=pytest.mark.skipif(os.name != "posix", reason="needs POSIX exec with descriptor 1 closed"),
        id="closed-fd",
    ),
])
def test_eval_exits_4_when_stdout_is_unavailable(launcher, setup, index_library, eval_queries, tmp_path):
    library, _ = index_library
    runner = f"import runpy, sys; {setup}; runpy.run_module('skill_crib', run_name='__main__', alter_sys=True)"
    done = subprocess.run(
        [sys.executable, *launcher, "-c", runner, *eval_args(library, eval_queries, "--no-index")],
        capture_output=True, cwd=tmp_path, env=clean_environment(), timeout=30,
    )
    assert done.returncode == 4, done.stderr
    assert done.stdout == done.stderr == b""


def test_a_real_pipe_round_trips_cyrillic_on_this_platform(tmp_path):
    library = make_library(tmp_path / "library")
    write_skill(library, "сломан", raw="без заголовка\n".encode())
    requests = lines_of(INITIALIZE, rpc("tools/call", 1, {"name": "search_skills", "arguments": {"query": "навык"}}))
    done = subprocess.run(
        [sys.executable, "-m", "skill_crib", "serve", "--library", str(library)],
        input=requests,
        capture_output=True,
        cwd=tmp_path,
        env=clean_environment(),
        timeout=120,
    )
    assert done.returncode == 0
    assert b"\r" not in done.stdout and done.stdout.endswith(b"\n")
    assert "навык".encode() in done.stdout  # UTF-8 bytes, not the console code page, not \u escapes
    replies = [json.loads(line.decode("utf-8")) for line in done.stdout.split(b"\n") if line]
    assert [reply["id"] for reply in replies] == [0, 1]
    found = json.loads(replies[1]["result"]["content"][0]["text"])
    assert [skill["name"] for skill in found["skills"]] == ["навык"]
    assert sorted(found["unavailable_skill_ids"]) == ["broken", "сломан"]
    stderr = done.stderr.decode("utf-8")  # the diagnostics are UTF-8 too
    assert "skill-crib: unavailable: сломан: " in stderr
    assert str(tmp_path) not in stderr and tmp_path.as_posix() not in stderr


def start_server(library: Path, cwd: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "skill_crib", "serve", "--library", str(library)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=clean_environment(),
    )


def test_a_reader_that_has_gone_ends_the_process_with_exit_4_and_nothing_else(tmp_path):
    """I1: the unwritten bytes must not make the interpreter's own flush at exit turn 4 into 120."""
    library = make_library(tmp_path / "library")
    server = start_server(library, tmp_path)
    server.stdout.close()  # the host has gone: nobody reads the server's output
    server.stdout = None  # so that communicate() reads only stderr
    server.stdin.write(lines_of(INITIALIZE))
    server.stdin.close()
    server.stdin = None
    try:
        _, stderr_bytes = server.communicate(timeout=120)  # a stuck server fails here, it does not hang CI
    except subprocess.TimeoutExpired:
        server.kill()
        server.communicate()
        raise
    stderr = stderr_bytes.decode("utf-8")
    code = server.returncode
    assert "Exception ignored" not in stderr, stderr
    assert OUTPUT_LOST_LINE in stderr.splitlines()
    assert all(line.startswith("skill-crib: ") for line in stderr.splitlines()), stderr
    assert code == 4


def test_a_closed_stderr_never_stops_the_server(tmp_path):
    """I1b: a diagnostic is never allowed to stop the server, nor to turn a normal exit into 120."""
    library = make_library(tmp_path / "library")
    server = start_server(library, tmp_path)
    server.stderr.close()  # nobody reads the diagnostics
    server.stderr = None  # so that communicate() reads only stdout
    server.stdin.write(lines_of(INITIALIZE, rpc("tools/list", 1)))
    server.stdin.close()
    server.stdin = None
    try:
        stdout, _ = server.communicate(timeout=120)  # a stuck server fails here, it does not hang CI
    except subprocess.TimeoutExpired:
        server.kill()
        server.communicate()
        raise
    code = server.returncode
    replies = [json.loads(line.decode("utf-8")) for line in stdout.split(b"\n") if line]
    assert [reply["id"] for reply in replies] == [0, 1]
    assert code == 0


@pytest.mark.skipif(os.name != "posix", reason="needs POSIX exec with descriptor 2 closed")
def test_serve_without_a_stderr_descriptor(tmp_path, library):
    index.build_index(library, allow_unavailable=True)
    write_skill(library, "new", name="Alpha", description="Example")
    launcher = "import os, sys; os.close(2); os.execv(sys.executable, [sys.executable, *sys.argv[1:]])"
    server = (
        "import runpy, sys; assert sys.stderr is None; "
        "runpy.run_module('skill_crib', run_name='__main__', alter_sys=True)"
    )
    ignored_response = {"jsonrpc": "2.0", "id": 9, "result": {}}
    done = subprocess.run(
        [sys.executable, "-c", launcher, "-c", server, "serve", "--library", str(library)],
        input=lines_of(INITIALIZE, ignored_response, rpc("tools/list", 1), search_call(2)),
        capture_output=True,
        cwd=tmp_path,
        env=clean_environment(),
        timeout=120,
    )

    assert done.returncode == 0
    assert done.stderr == b""
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert [reply["id"] for reply in replies] == [0, 1, 2]
    assert [skill["id"] for skill in tool_object(replies[2])["skills"]] == ["alpha", "new"]


def test_a_stderr_that_cannot_write_is_swallowed_by_emit():
    class Gone(io.StringIO):
        def write(self, text):
            raise BrokenPipeError("the reader has gone")

    cli._emit(Gone(), "skill-crib: anything")  # must not raise


def test_an_unencodable_character_on_stderr_is_escaped_not_an_error():
    """M5: switching to UTF-8 keeps `backslashreplace`, so a lone surrogate is escaped."""
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1251", errors="strict", newline="\n")
    cli._use_utf8(stream)
    stream.write("a\ud800b\n")  # a lone surrogate: UTF-8 cannot encode it
    stream.flush()
    assert raw.getvalue() == b"a\\ud800b\n"


@pytest.mark.parametrize("command", ["doctor", "doctor-findings", "install"])
@pytest.mark.parametrize("failure", ["missing", "closed", "write", "flush"])
def test_stage_4a_required_stdout_failure_is_exit_4(tmp_path, monkeypatch, command, failure):
    library = tmp_path / "library"
    library.mkdir()
    if command == "install":
        args = ["install", "--client", "codex", "--library", str(library),
                "--config", str(tmp_path / "settings.toml"), "--dry-run"]
    elif command == "doctor-findings":
        args = ["doctor", "--library", str(library)]
    else:
        args = ["doctor"]

    class Pipe(io.StringIO):
        def write(self, value):
            if failure == "write":
                raise BrokenPipeError
            return super().write(value)

        def flush(self):
            if failure == "flush":
                raise BrokenPipeError
            super().flush()

    stream = None if failure == "missing" else Pipe()
    if failure == "closed":
        stream.close()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", stream)
        code = cli.main(args)
    assert code == 4


@pytest.mark.parametrize("command", ["doctor", "install"])
def test_stage_4a_invalid_arguments_stay_exit_1_with_closed_stderr(monkeypatch, command):
    stream = io.StringIO()
    stream.close()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stderr", stream)
        code = cli.main([command, "--unexpected"])
    assert code == 1


def test_doctor_alias_error_outranks_missing_stdout(tmp_path, monkeypatch):
    from skill_crib.state import LibraryState

    library = tmp_path / "library"
    library.mkdir()
    paths = LibraryState(library)
    paths.aliases_path.parent.mkdir(parents=True)
    paths.aliases_path.write_bytes(b"invalid")
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", None)
        code = cli.main(["doctor", "--library", str(library)])
    assert code == 1


def test_doctor_registry_error_with_gone_stdout_is_exit_4(tmp_path, monkeypatch):
    from skill_crib.state import resolve_state_root

    root = resolve_state_root()
    root.mkdir()
    (root / "config.json").write_bytes(b"invalid")
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", None)
        code = cli.main(["doctor"])
    assert code == 4


# ---------------------------------------------------------------------------
# Stage 3 importer commands: argument validation and stream handling.
# ---------------------------------------------------------------------------

_STREAM_DEFAULT = object()


def stream_text(stream) -> str:
    if stream is None or not hasattr(stream, "getvalue"):
        return ""
    try:
        return stream.getvalue()
    except (OSError, ValueError):
        return ""


def call_command(monkeypatch: pytest.MonkeyPatch, argv: list[str], stdout=_STREAM_DEFAULT, stderr=_STREAM_DEFAULT):
    """Run a non-server command over text streams and return (code, stdout, stderr)."""
    out_stream = io.StringIO() if stdout is _STREAM_DEFAULT else stdout
    err_stream = io.StringIO() if stderr is _STREAM_DEFAULT else stderr
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)
    code = cli.main(argv)
    assert type(code) is int
    return code, stream_text(out_stream), stream_text(err_stream)


def importer_argv(command: str, library="library", sources="sources.json", *flags: str) -> list[str]:
    return [command, "--library", str(library), "--sources", str(sources), *flags]


def assert_preflight_is_clean(library: Path, state_root: Path) -> None:
    assert not state_root.exists()
    assert list(library.iterdir()) == []


@pytest.mark.parametrize("argv", [
    pytest.param(["build"], id="build-empty"),
    pytest.param(["build", "--library", "library"], id="build-no-sources"),
    pytest.param(["build", "--sources", "sources.json"], id="build-no-library"),
    pytest.param(["check"], id="check-empty"),
    pytest.param(["check", "--library", "library"], id="check-no-sources"),
    pytest.param(["check", "--sources", "sources.json"], id="check-no-library"),
    pytest.param(["build", "--library"], id="build-library-value"),
    pytest.param(["check", "--sources"], id="check-sources-value"),
    pytest.param(["build", "--library", "library", "--sources", "sources.json", "--bogus"], id="build-bad-flag"),
    pytest.param(["check", "--library", "library", "--sources", "sources.json", "--bogus"], id="check-bad-flag"),
])
def test_build_and_check_usage_errors_exit_1(argv, monkeypatch):
    code, stdout, stderr = call_command(monkeypatch, argv)
    assert code == 1
    assert stdout == ""
    assert "the arguments are not valid" in stderr


@pytest.mark.parametrize("command", ["build", "check"])
@pytest.mark.parametrize("case", ["both-empty", "empty-library", "empty-sources"])
def test_build_and_check_reject_empty_paths_before_any_state(command, case, tmp_path, monkeypatch):
    library = tmp_path / "library"
    library.mkdir()
    sources = tmp_path / "sources.json"
    sources.write_bytes(b"not JSON: empty path validation precedes reads")
    state_root = tmp_path / "state"
    library_arg = "" if case in ("both-empty", "empty-library") else str(library)
    sources_arg = "" if case in ("both-empty", "empty-sources") else str(sources)
    code, stdout, stderr = call_command(
        monkeypatch, [command, "--library", library_arg, "--sources", sources_arg],
    )
    assert code == 1
    assert stdout == ""
    assert stderr != ""
    assert_preflight_is_clean(library, state_root)


@pytest.mark.parametrize("command", ["build", "check"])
def test_build_and_check_usage_errors_stay_exit_1_with_closed_stderr(command, monkeypatch):
    closed = io.StringIO()
    closed.close()
    code, stdout, _ = call_command(monkeypatch, [command, "--unexpected"], stderr=closed)
    assert code == 1
    assert stdout == ""


@pytest.mark.parametrize("flag", ["--discard", "--replay", "--adopt", "--relocate", "--release", "--remove"])
def test_build_deferred_flags_are_usage_errors_before_any_state(flag, tmp_path, monkeypatch):
    library = tmp_path / "library"
    library.mkdir()
    sources = tmp_path / "sources.json"
    sources.write_bytes(b"not JSON: deferred flags are rejected before reads")
    code, stdout, stderr = call_command(monkeypatch, importer_argv("build", library, sources, flag))
    assert code == 1
    assert stdout == ""
    assert "the arguments are not valid" in stderr
    assert_preflight_is_clean(library, tmp_path / "state")


@pytest.mark.parametrize("flags", [
    pytest.param(("--dry-run", "--no-review"), id="dry-no-review"),
    pytest.param(("--dry-run", "--keep"), id="dry-keep"),
    pytest.param(("--dry-run", "--approve", "a" * 64), id="dry-approve"),
    pytest.param(("--dry-run", "--by", "alice"), id="dry-by"),
    pytest.param(("--approve", "a" * 64, "--no-review"), id="approve-no-review"),
    pytest.param(("--approve", "a" * 64, "--keep"), id="approve-keep"),
    pytest.param(("--approve", "a" * 64, "--approve", "a" * 64), id="repeat-approve"),
    pytest.param(("--by", "alice"), id="by-alone"),
    pytest.param(("--approve", "a" * 64, "--by", ""), id="empty-by"),
    pytest.param(("--approve", "a" * 64, "--by", "alice", "--by", "bob"), id="repeat-by"),
    pytest.param(("--lexicon", "en"), id="lexicon"),
])
def test_build_invalid_flag_combinations_exit_1_before_any_state(flags, tmp_path, monkeypatch):
    library = tmp_path / "library"
    library.mkdir()
    sources = tmp_path / "sources.json"
    sources.write_bytes(b"not JSON: flag validation precedes reads")
    code, stdout, stderr = call_command(monkeypatch, importer_argv("build", library, sources, *flags))
    assert code == 1
    assert stdout == ""
    assert "alice" not in stderr and str(tmp_path) not in stderr and tmp_path.as_posix() not in stderr
    assert_preflight_is_clean(library, tmp_path / "state")


@pytest.mark.parametrize("flags", [
    pytest.param(("--dry-run",), id="dry-run"),
    pytest.param(("--no-review",), id="no-review"),
    pytest.param(("--keep",), id="keep"),
    pytest.param(("--approve", "a" * 64), id="approve"),
    pytest.param(("--by", "alice"), id="by"),
    pytest.param(("--lexicon", "en"), id="lexicon"),
])
def test_check_accepts_no_mode_flags(flags, tmp_path, monkeypatch):
    library = tmp_path / "library"
    library.mkdir()
    sources = tmp_path / "sources.json"
    sources.write_bytes(b"not JSON: argument parsing precedes reads")
    code, stdout, stderr = call_command(monkeypatch, importer_argv("check", library, sources, *flags))
    assert code == 1
    assert stdout == ""
    assert "the arguments are not valid" in stderr
    assert_preflight_is_clean(library, tmp_path / "state")


@pytest.mark.parametrize("command", ["build", "check"])
def test_build_and_check_help_exit_0(command, monkeypatch):
    code, stdout, stderr = call_command(monkeypatch, [command, "--help"])
    assert code == 0
    assert stderr == ""
    assert f"usage: skill-crib {command}" in stdout
    assert "--library" in stdout and "--sources" in stdout
    if command == "build":
        for flag in ("--discard", "--replay", "--adopt", "--relocate", "--release", "--remove", "--lexicon"):
            assert flag not in stdout
    else:
        for flag in ("--dry-run", "--approve", "--by", "--no-review", "--keep", "--lexicon"):
            assert flag not in stdout


def fake_importer_result(monkeypatch: pytest.MonkeyPatch, command: str, result) -> None:
    from skill_crib import importer

    if command == "build":
        monkeypatch.setattr(importer, "run_build", lambda *args: result)
    else:
        monkeypatch.setattr(importer, "run_check", lambda *args: result)


class PipeFailure(io.StringIO):
    def __init__(self, failure: str) -> None:
        super().__init__()
        self.failure = failure

    def write(self, value):
        if self.failure == "write":
            raise BrokenPipeError("the reader has gone")
        return super().write(value)

    def flush(self):
        if self.failure == "flush":
            raise BrokenPipeError("the reader has gone")
        return super().flush()


def failing_stdout(failure: str):
    if failure == "missing":
        return None
    stream = PipeFailure(failure)
    if failure == "closed":
        stream.close()
    return stream


@pytest.mark.parametrize("failure", ["missing", "closed", "write", "flush"])
@pytest.mark.parametrize(("command", "result_code"), [("build", 0), ("check", 0), ("check", 3)])
def test_build_and_check_stdout_loss_maps_successful_results_to_4(command, result_code, failure, monkeypatch):
    from skill_crib import importer

    result = importer.CommandResult(result_code, stdout_lines=["result"], stderr_lines=["diagnostic"])
    fake_importer_result(monkeypatch, command, result)
    code, stdout, stderr = call_command(
        monkeypatch, importer_argv(command), stdout=failing_stdout(failure),
    )
    assert code == 4
    assert stderr == "diagnostic\n"


@pytest.mark.parametrize("result_code", [1, 2, 5, 6, 7, 130])
@pytest.mark.parametrize("command", ["build", "check"])
def test_build_and_check_refusals_and_failures_outrank_stdout_loss(command, result_code, monkeypatch):
    from skill_crib import importer

    result = importer.CommandResult(result_code, stdout_lines=["result"], stderr_lines=["diagnostic"])
    fake_importer_result(monkeypatch, command, result)
    code, _, stderr = call_command(monkeypatch, importer_argv(command), stdout=None)
    assert code == result_code
    assert stderr == "diagnostic\n"


@pytest.mark.parametrize("command", ["build", "check"])
def test_build_and_check_without_stdout_lines_keep_input_error_with_gone_stdout(command, monkeypatch):
    from skill_crib import importer

    fake_importer_result(monkeypatch, command, importer.CommandResult(1, stderr_lines=["input error"]))
    code, _, stderr = call_command(monkeypatch, importer_argv(command), stdout=None)
    assert code == 1
    assert stderr == "input error\n"


@pytest.mark.parametrize("result_code", [0, 1])
@pytest.mark.parametrize("command", ["build", "check"])
def test_build_and_check_tolerate_closed_stderr(command, result_code, monkeypatch):
    from skill_crib import importer

    result = importer.CommandResult(result_code, stdout_lines=["result"], stderr_lines=["diagnostic"])
    fake_importer_result(monkeypatch, command, result)
    closed = io.StringIO()
    closed.close()
    code, stdout, _ = call_command(monkeypatch, importer_argv(command), stderr=closed)
    assert code == result_code
    assert stdout == "result\n"


@pytest.mark.parametrize("command", ["build", "check"])
def test_build_and_check_keyboard_interrupt_exits_130(command, monkeypatch):
    from skill_crib import importer

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(importer, "run_build" if command == "build" else "run_check", interrupt)
    code, _, _ = call_command(monkeypatch, importer_argv(command))
    assert code == 130


@pytest.mark.parametrize("command", ["build", "check"])
def test_build_and_check_unexpected_errors_exit_7_without_paths(command, tmp_path, monkeypatch):
    from skill_crib import importer

    def defect(*args):
        raise RuntimeError(f"private detail at {tmp_path}")

    monkeypatch.setattr(importer, "run_build" if command == "build" else "run_check", defect)
    code, stdout, stderr = call_command(monkeypatch, importer_argv(command))
    assert code == 7
    assert stdout == ""
    assert "internal error: RuntimeError" in stderr
    assert "private detail" not in stderr
    assert str(tmp_path) not in stderr and tmp_path.as_posix() not in stderr
    assert "Traceback" not in stderr


# ---------------------------------------------------------------------------
# Stage 3 end-to-end command runs against local bare Git remotes.
# ---------------------------------------------------------------------------


def clean_git_env() -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        LC_ALL="C",
    )
    return env


def git(repo: Path, *args: str, input_data: bytes | None = None) -> bytes:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], input=input_data, capture_output=True, env=clean_git_env(), check=False,
    )
    assert done.returncode == 0, done.stderr.decode(errors="replace")
    return done.stdout.strip()


def commit_remote(repo: Path, files: dict[str, bytes]) -> str:
    probe = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        env=clean_git_env(),
        check=False,
    )
    previous = probe.stdout.strip() if probe.returncode == 0 else None
    data = b"commit refs/heads/main\ncommitter Fixture <fixture@example.test> 1700000000 +0000\ndata 4\ntest\n"
    if previous:
        data += b"from " + previous + b"\n"
    data += b"deleteall\n"
    for path, content in sorted(files.items()):
        data += f'M 100644 inline "{path}"\ndata {len(content)}\n'.encode() + content + b"\n"
    git(repo, "fast-import", "--quiet", input_data=data + b"\ndone\n")
    return git(repo, "rev-parse", "HEAD").decode("ascii")


def make_bare_remote(path: Path, files: dict[str, bytes]) -> str:
    path.mkdir()
    git(path, "init", "--bare", "--template=", "--object-format=sha1", "--initial-branch=main", str(path))
    git(path, "config", "uploadpack.allowFilter", "true")
    return commit_remote(path, files)


def write_sources(path: Path, *sources: dict) -> None:
    path.write_text(json.dumps({"schema_version": 1, "sources": list(sources)}), encoding="utf-8")


def cli_child_env(tmp_path: Path, remotes: dict[str, Path]) -> dict[str, str]:
    """Map declarative remote URLs to local bare repositories in the child only.

    Production accepts only remote Git locators. The importer tests patch this mapping in
    process; a sitecustomize module is the smallest way to make the same substitution in a
    `python -m skill_crib` child without changing production code.
    """
    patch_dir = tmp_path / "sitecustomize-path"
    patch_dir.mkdir()
    (patch_dir / "sitecustomize.py").write_text(
        '''"""Test-only redirection of declarative HTTPS URLs to local bare repositories."""
import json
import os
from functools import partial

from skill_crib import fetcher

remotes = json.loads(os.environ.get("SKILL_CRIB_TEST_REPOS", "{}"))
original_url = fetcher._git_url


def mapped_url(url, *, allow_local=False):
    replacement = remotes.get(url)
    if replacement is not None:
        return original_url(replacement, allow_local=True)
    return original_url(url, allow_local=allow_local)


fetcher._git_url = mapped_url
for function_name in ("resolve_revision", "inventory", "fetch_review"):
    setattr(fetcher, function_name, partial(getattr(fetcher, function_name), allow_local=True))
''',
        encoding="utf-8",
    )
    env = clean_environment()
    env["SKILL_CRIB_HOME"] = str(tmp_path / "state")
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        os.pathsep.join([str(patch_dir), existing_pythonpath]) if existing_pythonpath else str(patch_dir)
    )
    env["SKILL_CRIB_TEST_REPOS"] = json.dumps({url: repo.as_uri() for url, repo in remotes.items()})
    return env


def run_cli_child(tmp_path: Path, env: dict[str, str], *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "skill_crib", *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        env=env,
        timeout=180,
    )


def importer_command(command: str, library: Path, sources: Path, *flags: str) -> tuple[str, ...]:
    return (command, "--library", str(library), "--sources", str(sources), *flags)


def manifest_id_from(output: str) -> str:
    found = re.search(r"\b[0-9a-f]{64}\b", output)
    assert found is not None, output
    return found.group(0)


def assert_no_absolute_paths(output: str, *paths: Path) -> None:
    for path in paths:
        assert str(path) not in output
        assert path.as_posix() not in output


def require_git() -> None:
    if shutil.which("git") is None:
        pytest.skip("Git is unavailable")


CLI_SKILL = b"---\nname: Example\ndescription: Example skill\n---\n"


def test_git_test_fixtures_ignore_host_git_config_and_env(tmp_path, monkeypatch):
    require_git()
    host_config = tmp_path / "host.gitconfig"
    host_config.write_text(
        "[safe]\n\tbareRepository = explicit\n[init]\n\tdefaultObjectFormat = sha256\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(host_config))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "bogus-git-dir"))
    repo = tmp_path / "remote.git"
    first = make_bare_remote(repo, {"alpha/SKILL.md": CLI_SKILL})
    second = commit_remote(repo, {"alpha/SKILL.md": CLI_SKILL + b"v2\n"})
    assert len(first) == 40 and len(second) == 40 and first != second

    monkeypatch.setenv("PYTHONPATH", "existing-entry")
    env = cli_child_env(tmp_path, {})
    assert env["PYTHONPATH"].split(os.pathsep) == [str(tmp_path / "sitecustomize-path"), "existing-entry"]


def test_cli_build_and_check_complete_the_import_workflow(tmp_path):
    require_git()
    from skill_crib import fetcher, lockfile, manifest

    library = tmp_path / "library"
    library.mkdir()
    sources = tmp_path / "sources.json"
    state_root = tmp_path / "state"
    url = "https://cli-fixture.invalid/alpha.git"
    repo = tmp_path / "alpha.git"
    first_revision = make_bare_remote(repo, {"SKILL.md": CLI_SKILL})
    source = {"id": "alpha", "url": url, "destination": "vendor/alpha"}
    write_sources(sources, source)
    env = cli_child_env(tmp_path, {url: repo})

    def run(command: str, *flags: str) -> subprocess.CompletedProcess:
        done = run_cli_child(tmp_path, env, *importer_command(command, library, sources, *flags))
        combined = done.stdout + done.stderr
        assert_no_absolute_paths(combined, tmp_path, library, sources, state_root, repo)
        return done

    before_import = run("check")
    assert before_import.returncode == 3, before_import.stderr
    assert "not-imported: source alpha" in before_import.stdout
    assert before_import.stderr == ""
    assert not state_root.exists()
    assert list(library.iterdir()) == []

    unapproved = run("build")
    assert unapproved.returncode == 2
    assert "approval required" in unapproved.stdout
    assert list(library.iterdir()) == []

    review = run("build", "--dry-run")
    assert review.returncode == 0
    assert "review: source alpha" in review.stdout
    manifest_id = manifest_id_from(review.stdout)
    assert list(library.iterdir()) == []

    state = LibraryState(library, root=state_root)
    live = manifest.read_manifest(state, "alpha")
    assert live is not None and live["manifest_id"] == manifest_id
    assert live["revision"] == first_revision

    approved = run("build", "--approve", manifest_id, "--by", "reviewer")
    assert approved.returncode == 0
    assert "approved: source alpha" in approved.stdout
    assert manifest.read_manifest(state, "alpha")["approval"]["approved_by"] == "reviewer"
    repeat_approval = run("build", "--approve", manifest_id, "--by", "reviewer")
    assert repeat_approval.returncode == 0

    imported = run("build")
    assert imported.returncode == 0
    assert "imported: source alpha" in imported.stdout
    assert (library / "vendor/alpha/SKILL.md").read_bytes() == CLI_SKILL
    locked = lockfile.read_lockfile(state)
    assert locked is not None and locked["sources"][0]["revision"] == first_revision
    assert not fetcher.review_directory(state, "alpha", first_revision).exists()

    current = run("check")
    assert current.returncode == 0
    assert "up-to-date: source alpha" in current.stdout

    indexed = run_cli_child(tmp_path, env, "index", "--library", str(library))
    assert indexed.returncode == 0, indexed.stderr
    diagnosis = run_cli_child(tmp_path, env, "doctor", "--library", str(library))
    assert diagnosis.returncode == 0, diagnosis.stderr
    assert "healthy" in diagnosis.stdout

    second_revision = commit_remote(repo, {"SKILL.md": CLI_SKILL + b"updated upstream\n"})
    drift = run("check")
    assert drift.returncode == 3
    assert "drift: source alpha" in drift.stdout

    # A writing build applies the pinned live manifest by contract; dry-run first pins the new flow.
    update_review = run("build", "--dry-run")
    assert update_review.returncode == 0
    updated_id = manifest_id_from(update_review.stdout)
    assert updated_id != manifest_id
    updated_live = manifest.read_manifest(state, "alpha")
    assert updated_live is not None and updated_live["revision"] == second_revision

    updated = run("build", "--no-review", "--keep")
    assert updated.returncode == 0
    assert "imported: source alpha" in updated.stdout
    assert (library / "vendor/alpha/SKILL.md").read_bytes() == CLI_SKILL + b"updated upstream\n"
    assert fetcher.review_directory(state, "alpha", second_revision).is_dir()
    assert lockfile.read_lockfile(state)["sources"][0]["revision"] == second_revision


def test_cli_build_keep_preserves_review_material(tmp_path):
    require_git()
    from skill_crib import fetcher, manifest

    library = tmp_path / "library"
    library.mkdir()
    sources = tmp_path / "sources.json"
    url = "https://cli-fixture.invalid/keep.git"
    repo = tmp_path / "keep.git"
    revision = make_bare_remote(repo, {"SKILL.md": CLI_SKILL})
    write_sources(sources, {"id": "alpha", "url": url, "destination": "vendor/alpha"})
    env = cli_child_env(tmp_path, {url: repo})

    done = run_cli_child(
        tmp_path, env, *importer_command("build", library, sources, "--no-review", "--keep"),
    )
    assert done.returncode == 0, done.stderr
    state = LibraryState(library, root=tmp_path / "state")
    live = manifest.read_manifest(state, "alpha")
    assert live is not None and live["revision"] == revision
    assert fetcher.review_directory(state, "alpha", revision).is_dir()


def test_cli_multi_source_partial_success_omits_absolute_paths(tmp_path):
    require_git()
    library = tmp_path / "library"
    library.mkdir()
    sources = tmp_path / "sources.json"
    state_root = tmp_path / "state"
    alpha_url = "https://cli-fixture.invalid/alpha.git"
    beta_url = "https://cli-fixture.invalid/beta.git"
    alpha_repo = tmp_path / "alpha.git"
    beta_repo = tmp_path / "beta.git"
    make_bare_remote(alpha_repo, {"SKILL.md": CLI_SKILL})
    make_bare_remote(beta_repo, {"SKILL.md": CLI_SKILL})
    write_sources(
        sources,
        {"id": "alpha", "url": alpha_url, "destination": "vendor/alpha"},
        {"id": "beta", "url": beta_url, "destination": "vendor/beta", "source_path": ".git"},
    )
    env = cli_child_env(tmp_path, {alpha_url: alpha_repo, beta_url: beta_repo})

    done = run_cli_child(tmp_path, env, *importer_command("build", library, sources, "--no-review"))
    assert done.returncode == 6, done.stderr + done.stdout
    assert "imported: source alpha" in done.stdout
    assert "refused: source beta" in done.stdout
    assert (library / "vendor/alpha/SKILL.md").read_bytes() == CLI_SKILL
    assert not (library / "vendor/beta").exists()
    assert_no_absolute_paths(done.stdout + done.stderr, tmp_path, library, sources, state_root, alpha_repo, beta_repo)


# ---------------------------------------------------------------------------
# Side effects forbidden during a serve session.
# ---------------------------------------------------------------------------

_NETWORK_EVENTS = frozenset(
    {
        "socket.connect",
        "socket.bind",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyname_ex",  # CPython raises "socket.gethostbyname" for it; named in case a version raises its own
        "socket.gethostbyaddr",
        "socket.getnameinfo",
        "socket.sendto",
        "socket.sendmsg",
    }
)
_WRITING_EVENTS = frozenset(
    {"open", "os.listdir", "os.scandir", "os.mkdir", "os.rename", "os.remove", "os.rmdir", "os.truncate", "os.chmod", "os.utime"}
)
# A child process could open the socket the watch cannot see: serve starts no process at all.
_PROCESS_EVENTS = frozenset(
    {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.startfile", "os.fork", "os.forkpty"}
)
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_watch: dict | None = None  # set while a session runs: {"roots": [...], "network": [...], "process": [...], "touched": [...]}


def _inside(argument: object, roots: list[str]) -> bool:
    if not isinstance(argument, (str, bytes, os.PathLike)):
        return False
    candidate = os.path.normcase(os.path.abspath(os.fsdecode(argument)))
    return any(candidate == root or candidate.startswith(root + os.sep) for root in roots)


def _audit(event: str, arguments: tuple) -> None:
    watch = _watch
    if watch is None:
        return
    if event in _NETWORK_EVENTS:
        watch["network"].append(event)
        raise RuntimeError("a network event during a session")
    if event in _PROCESS_EVENTS:
        watch["process"].append(event)
        raise RuntimeError("a process started during a session")
    if (event in _WRITING_EVENTS or event.startswith("shutil.")) and any(_inside(a, watch["roots"]) for a in arguments):
        mode = arguments[1] if event == "open" and len(arguments) > 1 else None
        flags = arguments[2] if event == "open" and len(arguments) > 2 else None
        watch["touched"].append((event, arguments[0], mode, flags))


sys.addaudithook(_audit)


class Watching:
    def __init__(self, roots: list[Path]) -> None:
        normal = []
        for root in roots:
            normal += [os.path.normcase(os.path.abspath(root)), os.path.normcase(os.path.realpath(root))]
        self.watch = {"roots": sorted(set(normal)), "network": [], "process": [], "touched": []}

    def __enter__(self) -> dict:
        global _watch
        _watch = self.watch
        return self.watch

    def __exit__(self, *exc) -> None:
        global _watch
        _watch = None


def test_serve_opens_no_socket(library, monkeypatch):
    with Watching([]) as watch:
        out = call_main(monkeypatch, ["serve", "--library", str(library)], full_session())
    assert out.code == 0 and len(out.replies) == 5
    assert watch["network"] == []
    assert watch["process"] == []  # and no child process, which could open one the watch cannot see


def test_the_network_watch_would_see_a_socket(monkeypatch):
    import socket

    with Watching([]) as watch:
        with pytest.raises(RuntimeError):
            socket.getaddrinfo("example.test", 80)
    assert watch["network"] == ["socket.getaddrinfo"]


def test_the_process_watch_would_see_a_child_process():
    with Watching([]) as watch:
        with pytest.raises(RuntimeError):
            subprocess.run([sys.executable, "-c", "pass"])
        with pytest.raises(RuntimeError):
            os.system("exit 0")
    assert watch["process"] == ["subprocess.Popen", "os.system"]


def test_process_creation_is_restricted():
    banned_calls = {"system", "popen", "startfile", "fork", "forkpty", "posix_spawn", "posix_spawnp"}
    banned_prefixes = ("exec", "spawn")
    offenders = []
    for path in sorted(SOURCE.glob("*.py")):
        banned_imports = {"subprocess", "multiprocessing", "pty"}
        if path.name == "fetcher.py":
            banned_imports.remove("subprocess")  # The importer runs Git.
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.name for alias in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
                offenders += [(path.name, name) for name in names if name.split(".")[0] in banned_imports]
            elif isinstance(node, ast.Attribute) and (node.attr in banned_calls or node.attr.startswith(banned_prefixes)):
                if isinstance(node.value, ast.Name) and node.value.id == "os":
                    offenders.append((path.name, "os." + node.attr))
    assert offenders == []


def snapshot(root: Path) -> dict[str, tuple]:
    """Every path under ``root``: a directory by name, a file by content hash and mtime."""
    found: dict[str, tuple] = {}
    for current, directories, files in os.walk(root):
        for name in directories:
            found[os.path.relpath(os.path.join(current, name), root)] = ("dir",)
        for name in files:
            path = os.path.join(current, name)
            found[os.path.relpath(path, root)] = ("file", hashlib.sha256(Path(path).read_bytes()).hexdigest(), os.stat(path).st_mtime_ns)
    return found


def test_serve_reads_only_the_selected_state_root(tmp_path, monkeypatch):
    library = make_library(tmp_path / "library")
    home = tmp_path / "home"
    default_root = home / ".skill-crib"
    own_root = tmp_path / "own-state"
    xdg_home = tmp_path / "xdg"
    xdg_root = xdg_home / "skill-crib"
    roots = [default_root, own_root, xdg_root]
    for root in (default_root, xdg_root):
        (root / "libraries" / "key").mkdir(parents=True)
        (root / "config.json").write_text('{"decoy": true}\n', encoding="utf-8")
        (root / "libraries" / "key" / "index.json").write_text('{"decoy": true}\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    monkeypatch.setenv("SKILL_CRIB_HOME", str(own_root))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_home))
    paths = LibraryState(library)
    paths.library_dir.mkdir(parents=True)
    paths.aliases_path.write_text('{"schema_version": 1, "aliases": {}}', encoding="utf-8")
    index.build_index(library, allow_unavailable=True)
    before = {str(root): snapshot(root) for root in roots}
    tree_before = snapshot(tmp_path)

    with Watching([library, *roots]) as watch:
        out = call_main(monkeypatch, ["serve", "--library", str(library)], full_session())

    assert out.code == 0 and len(out.replies) == 5
    assert tool_object(out.replies[2])["skills"][0]["id"] == "alpha"
    assert {event for event, *_ in watch["touched"]} <= {"open", "os.scandir", "os.listdir"}
    assert writing_opens(watch["touched"]) == []
    assert watch["network"] == watch["process"] == []
    touched = {Path(path).resolve() for _, path, _, _ in watch["touched"]}
    assert {paths.config_path, paths.index_path, paths.aliases_path} <= touched
    assert paths.root / "config.lock" not in touched
    assert not any(path.is_relative_to(root.resolve()) for path in touched for root in (default_root, xdg_root))
    assert {str(root): snapshot(root) for root in roots} == before  # the decoys are unchanged
    assert snapshot(tmp_path) == tree_before  # and no directory was created anywhere beside them


def test_the_watch_would_see_a_read_of_a_decoy(tmp_path):
    decoy = tmp_path / "state" / "config.json"
    decoy.parent.mkdir()
    decoy.write_text("{}", encoding="utf-8")
    with Watching([tmp_path / "state"]) as watch:
        decoy.read_bytes()
        list(os.scandir(decoy.parent))
    assert [event for event, _, _, _ in watch["touched"]] == ["open", "os.scandir"]


def writing_opens(touched: list) -> list:
    """The `open` events that are for writing: by the `mode` of the builtin, or by the `flags` of `os.open`."""
    found = []
    for event, path, mode, flags in touched:
        if event != "open":
            continue
        if mode not in (None, "r", "rb") or (isinstance(flags, int) and flags & _WRITE_FLAGS):
            found.append((path, mode, flags))
    return found


@pytest.mark.parametrize(
    "flags", [os.O_WRONLY, os.O_RDWR, os.O_WRONLY | os.O_APPEND, os.O_RDONLY | os.O_CREAT, os.O_WRONLY | os.O_TRUNC],
    ids=["write", "readwrite", "append", "create", "truncate"],
)
def test_the_watch_would_see_an_os_open_for_writing(tmp_path, flags):
    target = tmp_path / "SKILL.md"
    target.write_bytes(b"x")
    with Watching([tmp_path]) as watch:
        os.close(os.open(target, flags))
    assert len(writing_opens(watch["touched"])) == 1


def test_the_watch_does_not_flag_a_read_only_os_open(tmp_path):
    target = tmp_path / "SKILL.md"
    target.write_bytes(b"x")
    with Watching([tmp_path]) as watch:
        os.close(os.open(target, os.O_RDONLY))
        target.read_bytes()
    assert watch["touched"] and writing_opens(watch["touched"]) == []


@pytest.mark.parametrize("name", STATE_ROOT_NAMES, ids=str)
def test_only_state_module_resolves_the_home_directory(name):
    """Keep state-root environment and home-directory resolution in state.py."""
    allowed_modules = {"state.py"}
    if name == "environ":
        allowed_modules.add("fetcher.py")  # The importer constructs Git's child environment.
    offenders = [
        path.name for path in sorted(SOURCE.glob("*.py"))
        if path.name not in allowed_modules and name in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_serve_writes_nothing_to_the_library(library, tmp_path, monkeypatch):
    before = snapshot(tmp_path)
    with Watching([library]) as watch:
        out = call_main(monkeypatch, ["serve", "--library", str(library), "--expose-skill-root"], full_session())
    assert out.code == 0
    events = {event for event, _, _, _ in watch["touched"]}
    assert events and events <= {"open", "os.scandir", "os.listdir"}, events  # reading is the point; nothing else happens
    assert any(event == "open" for event, _, _, _ in watch["touched"])
    assert writing_opens(watch["touched"]) == []  # and no open is for writing, by mode or by flags
    assert snapshot(tmp_path) == before


# ---------------------------------------------------------------------------
# Imports: no networking, and no more than PyYAML at run time.
# ---------------------------------------------------------------------------


def imported_roots(path: Path, *, allowed_import: str | None = None) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names if alias.name != allowed_import)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module != allowed_import:
                found.add(node.module.split(".")[0])
    return found


def test_no_module_imports_a_network_library():
    import yaml

    ours = {
        path.name: imported_roots(
            path, allowed_import="urllib.parse" if path.name == "fetcher.py" else None
        ) & NETWORK_MODULES
        for path in sorted(SOURCE.glob("*.py"))
    }
    assert {name: found for name, found in ours.items() if found} == {}
    assert "cli.py" in ours and "__main__.py" in ours  # the scan reaches this task's modules
    theirs = {
        str(path.relative_to(Path(yaml.__file__).parent)): imported_roots(path) & NETWORK_MODULES
        for path in sorted(Path(yaml.__file__).parent.rglob("*.py"))
    }
    assert theirs and {name: found for name, found in theirs.items() if found} == {}


# ---------------------------------------------------------------------------
# The built wheel.
# ---------------------------------------------------------------------------


def run_tool(*command: str, cwd: Path) -> subprocess.CompletedProcess:
    done = subprocess.run(command, capture_output=True, text=True, cwd=cwd, env=clean_environment(), timeout=600)
    assert done.returncode == 0, (command, done.stdout[-2000:], done.stderr[-2000:])
    return done


def test_package_version_matches_pyproject_and_metadata():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = pyproject["project"]["version"]
    assert skill_crib.__version__ == declared
    assert importlib.metadata.version("skill-crib") == skill_crib.__version__
    assert skill_crib.__version__ != "0.0.0"


def test_the_built_wheel_declares_only_pyyaml_and_serves(tmp_path):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not on PATH; CI provides it")
    dist = tmp_path / "dist"
    run_tool(uv, "build", "--wheel", "--out-dir", str(dist), str(ROOT), cwd=tmp_path)
    (wheel,) = dist.glob("skill_crib-*.whl")
    assert wheel.name == f"skill_crib-{skill_crib.__version__}-py3-none-any.whl"

    with zipfile.ZipFile(wheel) as archive:
        members = set(archive.namelist())
        metadata = next(archive.read(name).decode("utf-8") for name in members if name.endswith(".dist-info/METADATA"))
        entry_points = next(archive.read(name).decode("utf-8") for name in members if name.endswith(".dist-info/entry_points.txt"))
    assert f"Version: {skill_crib.__version__}" in metadata.splitlines()
    lines = metadata.splitlines()
    assert "License-Expression: MIT" in lines
    assert "License-File: LICENSE" in lines
    assert not any(line.startswith("Classifier: License :: OSI Approved") for line in lines)
    # Task 1, I1: what the editable install hides, the wheel must carry.
    for member in (
        "skill_crib/LICENSE-UNICODE.txt", "skill_crib/unicode_scripts.py", "skill_crib/rules.py",
        "skill_crib/eval.py", "skill_crib/doctor.py", "skill_crib/embed.py", "skill_crib/install.py",
        "skill_crib/conflicts.py", "skill_crib/fetcher.py", "skill_crib/importer.py", "skill_crib/journal.py",
        "skill_crib/library_lock.py", "skill_crib/lockfile.py", "skill_crib/manifest.py", "skill_crib/sources.py",
    ):
        assert member in members, member
    assert "skill-crib = skill_crib.cli:main" in entry_points

    requires = [line.partition(": ")[2] for line in metadata.splitlines() if line.startswith("Requires-Dist: ")]
    assert len(requires) == 1, requires
    requirement = requires[0].lower().replace(" ", "")
    assert requirement.startswith("pyyaml") and set(requirement[len("pyyaml") :].split(",")) == {">=6.0.3", "<7"}
    assert not any(line.lower().partition(": ")[2].startswith("mcp") for line in metadata.splitlines() if line.startswith("Requires-Dist"))

    venv = tmp_path / "venv"
    run_tool(uv, "venv", "--python", sys.executable, str(venv), cwd=tmp_path)  # the interpreter the suite runs on
    python = venv / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
    run_tool(uv, "pip", "install", "--python", str(python), str(wheel), cwd=tmp_path)  # the installer may use the network
    command = python.parent / ("skill-crib.exe" if os.name == "nt" else "skill-crib")
    versioned = subprocess.run(
        [str(command), "--version"], capture_output=True, cwd=tmp_path, env=clean_environment(), timeout=60
    )
    assert versioned.returncode == 0
    assert versioned.stdout == b"skill-crib 0.2.3" + bytes([10])
    library = make_library(tmp_path / "library")
    listed = subprocess.run(
        [str(command), "list", "--library", str(library), "--json"],
        capture_output=True,
        cwd=tmp_path,
        env=clean_environment(),
        timeout=60,
    )
    assert listed.returncode == 0, listed.stderr
    assert listed.stderr == b""
    assert listed.stdout.endswith(b"\n") and b"\r\n" not in listed.stdout
    listed_lines = listed.stdout.decode("utf-8").splitlines()
    assert len(listed_lines) == 1
    listing = json.loads(listed_lines[0])
    assert listing["schema_version"] == 1
    assert [item["id"] for item in listing["skills"]] == ["alpha", "навык"]
    assert listing["unavailable_skill_ids"] == ["broken"]
    assert listing["scope_prefixes"] == []

    plain_listed = subprocess.run(
        [str(command), "list", "--library", str(library)],
        capture_output=True,
        cwd=tmp_path,
        env=clean_environment(),
        timeout=60,
    )
    assert plain_listed.returncode == 0, plain_listed.stderr
    assert plain_listed.stdout.endswith(b"\n") and b"\r\n" not in plain_listed.stdout
    assert plain_listed.stdout.splitlines() == [b"alpha", "навык".encode("utf-8")]

    diagnosed = subprocess.run(
        [str(command), "doctor", "--library", str(library), "--json"],
        capture_output=True,
        cwd=tmp_path,
        env=clean_environment(),
        timeout=60,
    )
    assert diagnosed.returncode in (0, 5), diagnosed.stderr
    assert diagnosed.stdout.endswith(b"\n") and b"\r\n" not in diagnosed.stdout
    assert json.loads(diagnosed.stdout.decode("utf-8"))["schema_version"] == 1

    sources_file = tmp_path / "sources.json"
    sources_file.write_text(json.dumps({
        "schema_version": 1,
        "sources": [{"id": "alpha", "url": "https://example.test/repo.git", "destination": "vendor/alpha"}],
    }), encoding="utf-8")
    checked = subprocess.run(
        [str(command), "check", "--library", str(library), "--sources", str(sources_file), "--json"],
        capture_output=True,
        cwd=tmp_path,
        env=clean_environment(),
        timeout=60,
    )
    assert checked.returncode == 3, checked.stderr
    assert checked.stdout.endswith(b"\n") and b"\r\n" not in checked.stdout
    assert json.loads(checked.stdout.decode("utf-8"))["exit_code"] == 3
    done = subprocess.run(
        [str(command), "serve", "--library", str(library)],
        input=lines_of(INITIALIZE, rpc("tools/list", 1)),
        capture_output=True,
        cwd=tmp_path,
        env=clean_environment(),
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    replies = [json.loads(line) for line in done.stdout.split(b"\n") if line]
    assert replies[0]["result"]["serverInfo"] == {"name": "skill-crib", "version": skill_crib.__version__}
    assert [tool["name"] for tool in replies[1]["result"]["tools"]] == ["search_skills", "read_skill", "read_skill_resource"]

    embedding_probe = (
        "import sys;"
        "from skill_crib.embed import EMBED_API_VERSION, SkillLibrary;"
        "assert EMBED_API_VERSION == 1;"
        "library=SkillLibrary(sys.argv[1], immutable=True);"
        "result=library.call_tool('search_skills', {'query': 'alpha'});"
        "assert not result.is_error, result;"
        "assert result.payload['skills'], result"
    )
    run_tool(str(python), "-c", embedding_probe, str(library), cwd=tmp_path)

    diagnosis = run_tool(str(command), "doctor", cwd=tmp_path)
    assert diagnosis.stdout == "skill-crib: doctor: healthy\n"
    config = tmp_path / "client-config" / "config.toml"
    installation = run_tool(
        str(command), "install", "--client", "codex", "--library", str(library),
        "--config", str(config), "--dry-run", cwd=tmp_path,
    )
    assert "[mcp_servers.skill_crib]" in installation.stdout
    assert not config.parent.exists()

    for subcommand in ("build", "check"):
        help_result = run_tool(str(command), subcommand, "--help", cwd=tmp_path)
        assert f"usage: skill-crib {subcommand}" in help_result.stdout

    wheel_sources = tmp_path / "wheel-sources.json"
    write_sources(
        wheel_sources,
        {
            "id": "alpha",
            "url": "https://example.invalid/repo.git",
            "destination": "vendor/alpha",
        },
    )
    wheel_env = clean_environment()
    wheel_env["SKILL_CRIB_HOME"] = str(tmp_path / "wheel-state")
    wheel_check = subprocess.run(
        [str(command), "check", "--library", str(library), "--sources", str(wheel_sources)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        env=wheel_env,
        timeout=120,
    )
    assert wheel_check.returncode == 3, (wheel_check.stdout, wheel_check.stderr)
    assert "not-imported: source alpha" in wheel_check.stdout


def test_version_prints_exactly_and_exits_zero(monkeypatch):
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    assert cli.main(["--version"]) == 0
    assert stdout.getvalue() == "skill-crib 0.2.3\n"


def test_version_reports_lost_stdout_as_host_failure(monkeypatch):
    class Lost:
        def write(self, text):
            raise OSError("closed")
        def flush(self):
            raise OSError("closed")
        def fileno(self):
            raise OSError("closed")

    monkeypatch.setattr(sys, "stdout", Lost())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    assert cli.main(["--version"]) == 4


def test_serve_rejects_invalid_scope_aliases_and_instructions_note_before_start(monkeypatch, library, tmp_path):
    for argv, line in (
        (["serve", "--library", str(library), "--scope", "core/"], "skill-crib: serve: invalid --scope\n"),
        (["serve", "--library", str(library), "--aliases", ""], "skill-crib: serve: invalid --aliases\n"),
        (["serve", "--library", str(library), "--instructions-note", "two\nlines"], "skill-crib: serve: invalid --instructions-note\n"),
    ):
        out = call_main(monkeypatch, argv)
        assert out.code == 1
        assert out.stdout == b""
        assert out.stderr == line
        assert str(tmp_path) not in out.stderr


def test_index_explicit_aliases_replace_the_state_file_and_missing_input_is_invalid(monkeypatch, index_library, tmp_path):
    library, paths = index_library
    paths.aliases_path.parent.mkdir(parents=True, exist_ok=True)
    paths.aliases_path.write_text(
        '{"schema_version":1,"aliases":{"alpha":["stateonly"]}}', encoding="utf-8"
    )
    external = tmp_path / "aliases.json"
    external.write_text('{"schema_version":1,"aliases":{"alpha":["externalonly"]}}', encoding="utf-8")
    assert call_index(monkeypatch, library, "--aliases", str(external)).code == 0
    document = json.loads(paths.index_path.read_bytes())
    assert document["skills"]["alpha"]["terms"]["aliases"] == {"externalonly": 1}
    assert document["aliases_sha256"] == hashlib.sha256(external.read_bytes()).hexdigest()
    previous = paths.index_path.read_bytes()
    external.unlink()
    out = call_index(monkeypatch, library, "--aliases", str(external))
    assert out.code == 1
    assert out.stderr == "skill-crib: aliases-invalid: aliases.json: is missing\n"
    assert paths.index_path.read_bytes() == previous


def test_eval_validates_explicit_aliases_even_without_the_index(index_library, eval_queries, capsys, tmp_path):
    library, _ = index_library
    missing = tmp_path / "missing-aliases.json"
    assert call_eval(capsys, library, eval_queries, "--no-index", "--aliases", str(missing)) == (
        1,
        "",
        "skill-crib: aliases-invalid: aliases.json: is missing\n",
    )


def test_eval_rejects_invalid_scope_without_a_path(index_library, eval_queries, capsys, tmp_path):
    library, _ = index_library
    assert call_eval(capsys, library, eval_queries, "--scope", "core/") == (
        1,
        "",
        "skill-crib: eval: invalid --scope\n",
    )


def test_doctor_aliases_requires_a_library(capsys, tmp_path):
    assert cli.main(["doctor", "--aliases", str(tmp_path / "aliases.json")]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "skill-crib: doctor: --aliases requires --library\n"


def test_doctor_explicit_aliases_inside_the_library_is_healthy_then_stale_or_invalid(monkeypatch, index_library, capsys):
    library, paths = index_library
    external = library / "aliases.json"
    external.write_text(
        '{"schema_version":1,"aliases":{"alpha":["externalonly"]}}', encoding="utf-8"
    )
    assert cli.main(["index", "--library", str(library), "--aliases", str(external)]) == 0
    capsys.readouterr()

    argv = ["doctor", "--library", str(library), "--aliases", str(external)]
    assert cli.main(argv) == 0
    healthy = capsys.readouterr()
    assert healthy.err == ""
    assert "healthy" in healthy.out

    external.write_bytes(external.read_bytes() + bytes([10]))
    assert cli.main(argv) == 5
    stale = capsys.readouterr()
    assert "index-stale" in stale.out

    external.unlink()
    assert cli.main(argv) == 1
    missing = capsys.readouterr()
    assert missing.err.endswith(": aliases-invalid: aliases.json: is missing" + chr(10))

    external.write_text("{", encoding="utf-8")
    assert cli.main(argv) == 1
    broken = capsys.readouterr()
    assert broken.err.endswith(": aliases-invalid: aliases.json: is not valid JSON" + chr(10))
    assert paths.root.exists()


def test_serve_explicit_aliases_matches_and_missing_or_broken_files_fall_back_live(monkeypatch, index_library):
    library, _paths = index_library
    external = library / "aliases.json"
    external.write_text(
        '{"schema_version":1,"aliases":{"alpha":["externalonly"]}}', encoding="utf-8"
    )
    assert call_index(monkeypatch, library, "--aliases", str(external)).code == 0

    argv = ["serve", "--library", str(library), "--aliases", str(external)]
    out = call_main(monkeypatch, argv, lines_of(INITIALIZE, search_call(1, "externalonly")))
    assert out.code == 0
    assert tool_object(out.replies[1])["skills"][0]["id"] == "alpha"
    assert not any("aliases-invalid" in line for line in out.stderr.splitlines())

    external.unlink()
    out = call_main(monkeypatch, argv, lines_of(INITIALIZE, search_call(1, "externalonly")))
    assert out.code == 0
    assert out.stderr.startswith("skill-crib: aliases-invalid: aliases.json: is missing\n")
    assert tool_object(out.replies[1])["skills"] == []
    assert "index-stale" in out.stderr

    external.write_text("{", encoding="utf-8")
    out = call_main(monkeypatch, argv, lines_of(INITIALIZE, search_call(1, "coffee")))
    assert out.code == 0
    assert out.stderr.startswith("skill-crib: aliases-invalid: aliases.json: is not valid JSON\n")
    assert tool_object(out.replies[1])["skills"][0]["id"] == "alpha"


def test_serve_missing_explicit_aliases_never_matches_null_or_legacy_index(monkeypatch, index_library):
    library, paths = index_library
    skill_md = library / "alpha" / "SKILL.md"
    skill_md.write_bytes(skill_md.read_bytes() + b"\nneedleonly\n")
    external = library / "aliases.json"
    argv = ["serve", "--library", str(library), "--aliases", str(external)]

    assert call_index(monkeypatch, library).code == 0
    document = json.loads(paths.index_path.read_text(encoding="utf-8"))
    assert document["aliases_sha256"] is None
    out = call_main(monkeypatch, argv, lines_of(INITIALIZE, search_call(1, "needleonly")))
    assert out.code == 0
    assert out.stderr.startswith("skill-crib: aliases-invalid: aliases.json: is missing\n")
    assert tool_object(out.replies[1])["skills"] == []

    external.write_text(
        '{"schema_version":1,"aliases":{"alpha":["externalonly"]}}', encoding="utf-8"
    )
    assert call_index(monkeypatch, library, "--aliases", str(external)).code == 0
    document = json.loads(paths.index_path.read_text(encoding="utf-8"))
    del document["aliases_sha256"]
    paths.index_path.write_text(json.dumps(document), encoding="utf-8")
    out = call_main(monkeypatch, argv, lines_of(INITIALIZE, search_call(1, "externalonly")))
    assert out.code == 0
    assert not any("aliases-invalid" in line for line in out.stderr.splitlines())
    assert tool_object(out.replies[1])["skills"] == []
    assert "index-stale" in out.stderr


# --- skill-crib list and machine-readable command output ---------------------


def one_json_line(stdout: str):
    assert stdout.endswith("\n")
    lines = stdout.splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert lines[0] == json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return payload


def make_list_library(root: Path) -> None:
    write_skill(root, "core/ui/forms", name="Forms", description="Form handling")
    write_skill(root, "core/ui/actions", name="Actions", description="UI actions")
    write_skill(root, "core-extra/tool", name="Tool", description="Neighbor")
    write_skill(root, "shared/tool", name="Shared", description="Shared tool")
    write_skill(root, "alpha", name="Alpha", description="Root skill")
    write_skill(root, "broken/nested", raw=b"not front matter")


def list_payload_entry(library: Path, skill_id: str, name: str, description: str) -> dict:
    return {
        "id": skill_id,
        "name": name,
        "description": description,
        "skill_bytes": len((library / skill_id / "SKILL.md").read_bytes()),
    }


def test_list_plain_output_is_sorted_and_never_touches_state(tmp_path, monkeypatch):
    library = tmp_path / "library"
    make_list_library(library)

    def forbidden_state(*args, **kwargs):
        raise AssertionError("list must not use local state")

    monkeypatch.setattr(state, "LibraryState", forbidden_state)
    monkeypatch.setattr(state, "resolve_state_root", forbidden_state)
    before = snapshot(tmp_path)
    code, stdout, stderr = call_command(monkeypatch, ["list", "--library", str(library)])
    assert (code, stderr) == (0, "")
    assert stdout.splitlines() == [
        "alpha", "core-extra/tool", "core/ui/actions", "core/ui/forms", "shared/tool",
    ]
    assert stdout.endswith("\n")
    assert snapshot(tmp_path) == before


def test_list_json_output_is_one_compact_contract_line(tmp_path, monkeypatch):
    library = tmp_path / "library"
    make_list_library(library)
    code, stdout, stderr = call_command(monkeypatch, ["list", "--library", str(library), "--json"])
    assert (code, stderr) == (0, "")
    payload = one_json_line(stdout)
    assert list(payload) == ["schema_version", "skills", "unavailable_skill_ids", "scope_prefixes"]
    assert payload == {
        "schema_version": 1,
        "skills": [
            list_payload_entry(library, "alpha", "Alpha", "Root skill"),
            list_payload_entry(library, "core-extra/tool", "Tool", "Neighbor"),
            list_payload_entry(library, "core/ui/actions", "Actions", "UI actions"),
            list_payload_entry(library, "core/ui/forms", "Forms", "Form handling"),
            list_payload_entry(library, "shared/tool", "Shared", "Shared tool"),
        ],
        "unavailable_skill_ids": ["broken/nested"],
        "scope_prefixes": ["core", "core-extra", "core/ui", "shared"],
    }
    for item in payload["skills"]:
        assert list(item) == ["id", "name", "description", "skill_bytes"]


@pytest.mark.parametrize(
    ("scopes", "expected"),
    [
        (["core"], ["core/ui/actions", "core/ui/forms"]),
        (["core/ui", "alpha", "core/ui"], ["alpha", "core/ui/actions", "core/ui/forms"]),
        (["core/ui/forms"], ["core/ui/forms"]),
        (["absent"], []),
    ],
)
def test_list_scope_filtering_and_prefix_derivation(tmp_path, monkeypatch, scopes, expected):
    library = tmp_path / "library"
    make_list_library(library)
    argv = ["list", "--library", str(library), "--json"]
    for scope in scopes:
        argv.extend(["--scope", scope])
    code, stdout, stderr = call_command(monkeypatch, argv)
    assert (code, stderr) == (0, "")
    payload = one_json_line(stdout)
    assert [item["id"] for item in payload["skills"]] == expected
    assert payload["unavailable_skill_ids"] == []
    assert payload["scope_prefixes"] == sorted({
        "/".join(skill_id.split("/")[:end])
        for skill_id in expected
        for end in range(1, len(skill_id.split("/")))
    })


def test_list_empty_library_plain_and_json(tmp_path, monkeypatch):
    library = tmp_path / "library"
    library.mkdir()
    code, stdout, stderr = call_command(monkeypatch, ["list", "--library", str(library)])
    assert (code, stdout, stderr) == (0, "", "")
    code, stdout, stderr = call_command(monkeypatch, ["list", "--library", str(library), "--json"])
    assert (code, stderr) == (0, "")
    assert one_json_line(stdout) == {
        "schema_version": 1, "skills": [], "unavailable_skill_ids": [], "scope_prefixes": [],
    }


@pytest.mark.parametrize(
    ("argv", "code", "stderr"),
    [
        (["list", "--library", "library", "--scope", "bad//scope"], 1, "skill-crib: list: invalid --scope\n"),
        (["list", "--library", "missing-library"], 5, "skill-crib: library-unavailable: the library root is missing\n"),
    ],
)
def test_list_input_and_library_failures(tmp_path, monkeypatch, argv, code, stderr):
    argv = [str(tmp_path / item) if item in {"library", "missing-library"} else item for item in argv]
    if argv[2].endswith("library") and not argv[2].endswith("missing-library"):
        (tmp_path / "library").mkdir()
    assert call_command(monkeypatch, argv) == (code, "", stderr)


@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_list_stdout_loss_exits_4(tmp_path, monkeypatch, json_flag):
    library = tmp_path / "library"
    make_list_library(library)
    code, stdout, stderr = call_command(
        monkeypatch, ["list", "--library", str(library), *json_flag], stdout=failing_stdout("missing")
    )
    assert (code, stdout, stderr) == (4, "", "")


def run_check_json(monkeypatch, result):
    from skill_crib import importer

    monkeypatch.setattr(importer, "run_check", lambda library, sources: result)
    return call_command(monkeypatch, ["check", "--library", "library", "--sources", "sources.json", "--json"])


def test_check_json_exact_up_to_date_payload(monkeypatch):
    from skill_crib import importer

    revision = "a" * 40
    result = importer.CommandResult(
        exit_code=0,
        outcomes=[importer.SourceOutcome(
            "alpha", "up-to-date", 0, locked_revision=revision, remote_revision=revision,
        )],
    )
    code, stdout, stderr = run_check_json(monkeypatch, result)
    assert (code, stderr) == (0, "")
    payload = one_json_line(stdout)
    assert list(payload) == ["schema_version", "exit_code", "sources", "errors"]
    assert payload == {
        "schema_version": 1,
        "exit_code": 0,
        "sources": [{
            "id": "alpha", "status": "up-to-date", "exit_code": 0,
            "locked_revision": revision, "remote_revision": revision,
        }],
        "errors": [],
    }


@pytest.mark.parametrize(
    ("outcome", "aggregate", "expected"),
    [
        (("beta", "drift", 3, "", "1" * 40, "2" * 40), 3, {
            "id": "beta", "status": "drift", "exit_code": 3,
            "locked_revision": "1" * 40, "remote_revision": "2" * 40,
        }),
        (("beta", "not-imported", 3, "", None, None), 3, {
            "id": "beta", "status": "not-imported", "exit_code": 3,
        }),
        (("beta", "refused-policy", 2, "policy detail", None, None), 2, {
            "id": "beta", "status": "refused-policy", "exit_code": 2, "detail": "policy detail",
        }),
        (("beta", "remote-error", 4, "remote detail", "1" * 40, None), 4, {
            "id": "beta", "status": "remote-error", "exit_code": 4, "detail": "remote detail",
            "locked_revision": "1" * 40,
        }),
    ],
)
def test_check_json_optional_fields_and_failure_exits(monkeypatch, outcome, aggregate, expected):
    from skill_crib import importer

    source, status, code, detail, locked, remote = outcome
    result = importer.CommandResult(
        exit_code=aggregate,
        outcomes=[importer.SourceOutcome(
            source, status, code, detail, locked_revision=locked, remote_revision=remote,
        )],
    )
    got_code, stdout, stderr = run_check_json(monkeypatch, result)
    assert (got_code, stderr) == (aggregate, "")
    payload = one_json_line(stdout)
    assert payload["exit_code"] == aggregate
    assert payload["sources"] == [expected]
    assert payload["errors"] == []


def test_check_json_errors_mirror_stderr(monkeypatch):
    from skill_crib import importer

    result = importer.CommandResult(exit_code=1, stderr_lines=["input error"])
    code, stdout, stderr = run_check_json(monkeypatch, result)
    assert (code, stderr) == (1, "input error\n")
    assert one_json_line(stdout) == {"schema_version": 1, "exit_code": 1, "sources": [], "errors": ["input error"]}


def test_check_json_preflight_error_and_local_state_error(tmp_path, monkeypatch):
    library = tmp_path / "library"
    library.mkdir()
    sources = tmp_path / "sources.json"
    sources.write_text("{", encoding="utf-8")
    code, stdout, stderr = call_command(
        monkeypatch, ["check", "--library", str(library), "--sources", str(sources), "--json"]
    )
    assert code == 1
    payload = one_json_line(stdout)
    assert payload["exit_code"] == 1 and payload["sources"] == []
    assert payload["errors"] == stderr.splitlines() and stderr

    sources.write_text(json.dumps({
        "schema_version": 1,
        "sources": [{"id": "alpha", "url": "https://example.test/repo.git", "destination": "vendor/alpha"}],
    }), encoding="utf-8")
    code, stdout, stderr = call_command(
        monkeypatch, ["check", "--library", str(tmp_path / "missing"), "--sources", str(sources), "--json"]
    )
    assert code == 5
    payload = one_json_line(stdout)
    assert payload["exit_code"] == 5 and payload["errors"] == stderr.splitlines() and stderr


@pytest.mark.parametrize("result_code", [0, 3])
def test_check_json_stdout_loss_maps_successful_results_to_4(monkeypatch, result_code):
    from skill_crib import importer

    outcome = importer.SourceOutcome("alpha", "up-to-date" if result_code == 0 else "drift", result_code)
    result = importer.CommandResult(exit_code=result_code, outcomes=[outcome])
    monkeypatch.setattr(importer, "run_check", lambda library, sources: result)
    code, stdout, stderr = call_command(
        monkeypatch,
        ["check", "--library", "library", "--sources", "sources.json", "--json"],
        stdout=failing_stdout("missing"),
    )
    assert (code, stdout, stderr) == (4, "", "")


def test_check_json_interrupted_writes_no_stdout(monkeypatch):
    from skill_crib import importer

    result = importer.CommandResult(exit_code=130, stderr_lines=["interrupted"])
    code, stdout, stderr = run_check_json(monkeypatch, result)
    assert (code, stdout, stderr) == (130, "", "interrupted\n")


def test_doctor_json_healthy_and_prune(monkeypatch, index_library):
    library, _ = index_library
    assert call_index(monkeypatch, library).code == 0
    for extra in ([], ["--prune"]):
        code, stdout, stderr = call_command(monkeypatch, ["doctor", "--library", str(library), *extra, "--json"])
        assert (code, stderr) == (0, "")
        assert one_json_line(stdout) == {
            "schema_version": 1, "healthy": True, "findings": [], "input_errors": [],
        }


def test_doctor_json_findings_exit_5(monkeypatch, index_library):
    library, _ = index_library
    code, stdout, stderr = call_command(monkeypatch, ["doctor", "--library", str(library), "--json"])
    assert (code, stderr) == (5, "")
    payload = one_json_line(stdout)
    assert payload["schema_version"] == 1
    assert payload["healthy"] is False
    assert payload["input_errors"] == []
    assert payload["findings"] and all(type(line) is str for line in payload["findings"])


def test_doctor_json_aliases_error_is_input_error(monkeypatch, index_library):
    library, paths = index_library
    paths.aliases_path.parent.mkdir(parents=True, exist_ok=True)
    paths.aliases_path.write_text("{", encoding="utf-8")
    code, stdout, stderr = call_command(monkeypatch, ["doctor", "--library", str(library), "--json"])
    assert code == 1
    payload = one_json_line(stdout)
    assert payload["healthy"] is False
    assert payload["input_errors"] == stderr.splitlines()
    assert any("aliases-invalid" in line for line in payload["input_errors"])


def test_doctor_json_user_lexicon_error_shape(tmp_path, monkeypatch):
    library = tmp_path / "library"
    write_skill(library, "alpha")
    pack = tmp_path / "bad.json"
    pack.write_text("{", encoding="utf-8")
    code, stdout, stderr = call_command(
        monkeypatch, ["doctor", "--library", str(library), "--lexicon", str(pack), "--json"]
    )
    assert code == 1
    payload = one_json_line(stdout)
    assert payload["schema_version"] == 1
    assert payload["healthy"] is False
    assert payload["findings"] == []
    assert payload["input_errors"] == stderr.splitlines() and stderr


def test_doctor_json_aliases_without_library_has_no_stdout(monkeypatch):
    code, stdout, stderr = call_command(monkeypatch, ["doctor", "--aliases", "aliases.json", "--json"])
    assert (code, stdout, stderr) == (1, "", "skill-crib: doctor: --aliases requires --library\n")


def test_doctor_json_output_and_input_error_priorities(monkeypatch, index_library):
    library, paths = index_library
    assert call_index(monkeypatch, library).code == 0
    code, stdout, stderr = call_command(
        monkeypatch, ["doctor", "--library", str(library), "--json"], stdout=failing_stdout("missing")
    )
    assert (code, stdout, stderr) == (4, "", "")

    paths.aliases_path.parent.mkdir(parents=True, exist_ok=True)
    paths.aliases_path.write_text("{", encoding="utf-8")
    code, stdout, stderr = call_command(
        monkeypatch, ["doctor", "--library", str(library), "--json"], stdout=failing_stdout("missing")
    )
    assert code == 1
    assert stdout == "" and "aliases-invalid" in stderr


def test_doctor_json_builtin_lexicon_error_has_no_stdout(monkeypatch, index_library):
    library, _ = index_library
    monkeypatch.setitem(lexicon._SHIPPED, "ru", "missing.json")
    code, stdout, stderr = call_command(monkeypatch, ["doctor", "--library", str(library), "--json"])
    assert code == 7
    assert stdout == ""
    assert "internal error: BuiltinLexiconError" in stderr


def test_doctor_json_unknown_lexicon_is_input_error(monkeypatch, index_library):
    library, _ = index_library
    code, stdout, stderr = call_command(
        monkeypatch, ["doctor", "--library", str(library), "--lexicon", "zz", "--json"]
    )
    assert code == 1
    payload = one_json_line(stdout)
    assert payload == {
        "schema_version": 1, "healthy": False, "findings": [], "input_errors": stderr.splitlines(),
    }
    assert payload["input_errors"]


def test_doctor_json_unhealthy_library_stdout_loss_exits_4(monkeypatch, index_library):
    library, _ = index_library
    code, stdout, stderr = call_command(
        monkeypatch, ["doctor", "--library", str(library), "--json"], stdout=failing_stdout("missing")
    )
    assert (code, stdout, stderr) == (4, "", "")


def test_doctor_json_global_mode_healthy_and_unhealthy_registered_library(tmp_path, monkeypatch):
    code, stdout, stderr = call_command(monkeypatch, ["doctor", "--json"])
    assert (code, stderr) == (0, "")
    assert one_json_line(stdout) == {
        "schema_version": 1, "healthy": True, "findings": [], "input_errors": [],
    }

    library = tmp_path / "library"
    write_skill(library, "alpha")
    LibraryState(library).register_library()
    code, stdout, stderr = call_command(monkeypatch, ["doctor", "--json"])
    assert (code, stderr) == (5, "")
    payload = one_json_line(stdout)
    assert payload["schema_version"] == 1
    assert payload["healthy"] is False
    assert payload["input_errors"] == []
    assert payload["findings"]


@pytest.mark.parametrize("result_code", [1, 2, 5])
def test_check_json_stdout_loss_keeps_failure_exit_codes(monkeypatch, result_code):
    from skill_crib import importer

    result = importer.CommandResult(exit_code=result_code, stderr_lines=["diagnostic"])
    monkeypatch.setattr(importer, "run_check", lambda library, sources: result)
    code, stdout, stderr = call_command(
        monkeypatch,
        ["check", "--library", "library", "--sources", "sources.json", "--json"],
        stdout=failing_stdout("missing"),
    )
    assert (code, stdout, stderr) == (result_code, "", "diagnostic\n")
