"""Stage 1, Task 8: listing and reading one skill's files.

The rules are docs/contracts.md, "The MCP surface" (Three fields exist so that a
failure cannot be silent; the checks of the `read_skill_resource` order) and, within
it, "Search, outline and resources" (The servable tree, Listing, Reading a resource,
in two phases).

The five tests of the test-file rule are carried over from an earlier implementation
and rewritten onto ``write_skill``.

A test that needs a capability the system lacks is skipped and names the probe. The
rules that a system cannot always exercise for real are also exercised, on every
system, through a patched file system.
"""

import ast
import builtins
import io
import os
import stat
import sys
import typing
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from library_builder import (
    can_deny_reading,
    can_make_junctions,
    can_make_non_utf8_names,
    can_make_symlinks,
    denied_reading,
    make_junction,
    make_symlink,
    write_skill,
)

from skill_crib import catalog, resources
from skill_crib.front_matter import MAX_SKILL_MD_BYTES
from skill_crib.resources import ResourceError

NO_DESCRIPTION = b"---\nname: n\n---\nBody\n"
VALID = b"---\nname: n\ndescription: d\n---\nBody\n"


def require(probe, directory: Path) -> None:
    if not probe(directory):
        pytest.skip(f"needs {probe.__name__}")


@pytest.fixture(autouse=True)
def fresh_reports():
    """The error-stream line of a name is written once per process: start each test clean."""
    resources._reported.clear()
    yield
    resources._reported.clear()


def skill_of(root: Path, skill_id: str = "s") -> catalog.Skill:
    return catalog.scan(root).skills[skill_id]


def names(listing: resources.Listing) -> list[str]:
    return [path for path, _ in listing.resources]


def code_of(skill: catalog.Skill, request: str) -> str:
    """The code a read of ``request`` is answered with, or "served"."""
    try:
        resources.read_resource(skill, request)
    except ResourceError as error:
        return error.code
    return "served"


def lines_of(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith("skill-crib: unrepresentable: ")]


def test_no_signature_uses_threading_lock_factories_as_runtime_annotations() -> None:
    """`threading.Lock` is a factory function on Python 3.12, so it cannot be evaluated in an annotation."""

    def is_threading_lock(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Attribute)
            and node.attr in {"Lock", "RLock"}
            and isinstance(node.value, ast.Name)
            and node.value.id == "threading"
        )

    offenders = []
    source = Path(__file__).parents[1] / "src" / "skill_crib"
    for path in sorted(source.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            annotation = None
            if isinstance(node, ast.arg):
                annotation = node.annotation
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                annotation = node.returns
            elif isinstance(node, ast.AnnAssign):
                annotation = node.annotation
            if annotation is not None and any(is_threading_lock(part) for part in ast.walk(annotation)):
                offenders.append(f"{path.name}:{getattr(node, 'lineno', '?')}")
    assert offenders == []
    assert typing.get_type_hints(resources.list_resources)
    assert typing.get_type_hints(resources._report_unrepresentable)


# ---------------------------------------------------------------------------
# A patched file system: the same rules, on every system.
# ---------------------------------------------------------------------------


class _Entry:
    def __init__(self, directory: str, name: str, kind: str, size: int = 0) -> None:
        self.name = name
        self.path = os.path.join(directory, name)
        self._kind = kind
        self._size = size

    def _fail(self) -> None:
        if self._kind == "broken":
            raise PermissionError(13, "SENTINEL denied", self.path)

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        self._fail()
        return self._kind == "dir"

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        self._fail()
        return self._kind in ("file", "nostat")

    def is_symlink(self) -> bool:
        self._fail()
        return self._kind == "link"

    def stat(self, *, follow_symlinks: bool = True) -> SimpleNamespace:
        self._fail()
        if self._kind == "nostat":
            raise PermissionError(13, "SENTINEL denied", self.path)
        return SimpleNamespace(
            st_size=self._size, st_mode=stat.S_IFREG | 0o644, st_file_attributes=0, st_reparse_tag=0
        )


class _Listing:
    def __init__(self, entries: list[_Entry]) -> None:
        self._entries = entries

    def __enter__(self):
        return iter(self._entries)

    def __exit__(self, *exc_info) -> bool:
        return False


def fake_directories(monkeypatch: pytest.MonkeyPatch, tree: dict[str, list[_Entry] | OSError]) -> None:
    """Make ``os.scandir`` answer from ``tree`` (a directory path to its entries, or to
    the error listing it raises); any other path goes to the real one."""
    real_scandir = os.scandir

    def scandir(path="."):
        listing = tree.get(os.fspath(path))
        if listing is None:
            return real_scandir(path)
        if isinstance(listing, OSError):
            raise listing
        return _Listing(listing)

    monkeypatch.setattr(os, "scandir", scandir)


# ---------------------------------------------------------------------------
# Spies
# ---------------------------------------------------------------------------

_recording: list[tuple[str, object]] | None = None
_WATCHED_EVENTS = {"open", "os.scandir", "os.listdir"}


def _audit(event: str, args: tuple) -> None:
    if _recording is not None and event in _WATCHED_EVENTS:
        _recording.append((event, args[0] if args else None))


sys.addaudithook(_audit)


class Spy:
    """Records, while active, every ``open``, ``os.scandir``, ``os.listdir`` (by audit
    event) and every following ``os.stat`` call."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.events: list[tuple[str, object]] = []
        self.stats: list[str] = []
        real_stat = os.stat

        def spy_stat(path, *args, **kwargs):
            if _recording is self.events:
                self.stats.append(os.fspath(path) if not isinstance(path, int) else str(path))
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", spy_stat)

    def __enter__(self) -> "Spy":
        global _recording
        _recording = self.events
        return self

    def __exit__(self, *exc_info) -> bool:
        global _recording
        _recording = None
        return False


def is_inside(path: object, directory: str) -> bool:
    if not isinstance(path, (str, os.PathLike)):
        return True  # a descriptor: not a path
    candidate = os.path.normcase(os.path.abspath(os.fspath(path)))
    base = os.path.normcase(directory)
    return candidate == base or candidate.startswith(base + os.sep)


# ---------------------------------------------------------------------------
# The five tests of the test-file rule, carried over
# ---------------------------------------------------------------------------


def test_resources_omit_a_skills_test_files(tmp_path: Path) -> None:
    """Without this filter the listing would advertise scripts/test_*.py and friends as skill material for the agent to read."""
    kept = [
        "scripts/tool.py",
        "references/testing-guide.md",
        "scripts/selfcheck.py",
        "examples/tests.md",
    ]
    dropped = [
        "scripts/test_tool.py",
        "scripts/tool_test.py",
        "scripts/conftest.py",
        "scripts/tests/helper.py",
        "scripts/tests/fixtures/case.json",
        "scripts/Test_Upper.py",
    ]
    write_skill(tmp_path, "personal/graphify", resources={path: b"content" for path in kept + dropped})

    listing = resources.list_resources(skill_of(tmp_path, "personal/graphify"))

    assert sorted(names(listing)) == sorted(kept)
    assert listing.hidden_test_files == len(dropped)


def test_read_resource_still_serves_an_unlisted_test_file_by_exact_path(tmp_path: Path) -> None:
    """A reference that tells the reader to run scripts/test_claims_integrity.py must still work even though the file is not advertised."""
    write_skill(tmp_path, "personal/graphify", resources={"scripts/test_tool.py": b"assert True"})
    skill = skill_of(tmp_path, "personal/graphify")

    assert resources.list_resources(skill).resources == ()
    assert resources.read_resource(skill, "scripts/test_tool.py") == "assert True"


def test_resources_unaffected_when_skill_itself_lives_under_a_tests_directory(tmp_path: Path) -> None:
    """Counting ancestor components above the skill directory, not just the skill-relative path, would blank out a skill that happens to live under a directory named tests."""
    write_skill(tmp_path, "tests/demo", resources={"scripts/tool.py": b"content"})

    listing = resources.list_resources(skill_of(tmp_path, "tests/demo"))

    assert listing.resources == (("scripts/tool.py", 7),)
    assert listing.hidden_test_files == 0


def test_list_resources_counts_hidden_test_files_from_the_same_pass(tmp_path: Path) -> None:
    """The count must come from the pass that builds the listing, not a second walk that could disagree with it."""
    write_skill(
        tmp_path,
        "personal/graphify",
        resources={
            "scripts/test_x.py": b"content",
            "tests/fixture.json": b"content",
            "conftest.py": b"content",
            "references/r.md": b"content",
        },
    )

    listing = resources.list_resources(skill_of(tmp_path, "personal/graphify"))

    assert listing.hidden_test_files == 3
    assert names(listing) == ["references/r.md"]


def test_list_resources_hidden_count_is_zero_with_no_test_files(tmp_path: Path) -> None:
    write_skill(tmp_path, "personal/graphify", resources={"references/r.md": b"content"})

    assert resources.list_resources(skill_of(tmp_path, "personal/graphify")).hidden_test_files == 0


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("conftest.py", True),
        ("CONFTEST.PY", True),
        ("a/test_x.py", True),
        ("a/x_test.py", True),
        ("a/TEST_X.PY", True),
        ("a/Tests/x.json", True),
        ("a/tests/b/c.md", True),
        ("a/test/x.py", False),
        ("a/__tests__/x.js", False),
        ("a/x.test.js", False),
        ("a/test_x.md", False),
        ("a/tests.md", False),
        ("a/testing-guide.md", False),
        ("tests", False),  # a file named tests, not a directory above one
    ],
)
def test_is_test_file(path: str, expected: bool) -> None:
    assert resources.is_test_file(PurePosixPath(path)) is expected


# ---------------------------------------------------------------------------
# The checks, in their order
# ---------------------------------------------------------------------------


def test_each_resource_check_answers_its_own_code(tmp_path: Path) -> None:
    write_skill(
        tmp_path,
        "s",
        resources={"ok.md": b"fine", "big.md": b"a" * (MAX_SKILL_MD_BYTES + 1), "dir/x.md": b"x"},
    )
    (tmp_path / "outside.md").write_bytes(b"outside")
    skill = skill_of(tmp_path)

    assert resources.read_resource(skill, "ok.md") == "fine"
    cases = {
        "../outside.md": "resource_outside_skill",
        "missing.md": "unknown_resource",
        "dir": "resource_not_a_file",
        "big.md": "unreadable_resource",
    }
    for request, code in cases.items():
        with pytest.raises(ResourceError) as raised:
            resources.read_resource(skill, request)
        assert raised.value.code == code, request
        assert raised.value.message == str(raised.value)
        assert str(tmp_path) not in raised.value.message
        assert request not in raised.value.message


def test_the_skill_directory_itself_is_not_a_file(tmp_path: Path) -> None:
    write_skill(tmp_path, "s", resources={"sub/x.md": b"x"})
    skill = skill_of(tmp_path)
    for request in (".", "sub", "sub/", "sub/.."):
        assert code_of(skill, request) == "resource_not_a_file", request


def test_phase_one_answers_before_anything_in_phase_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_skill(tmp_path, "s")
    (tmp_path / "exists.md").write_bytes(b"outside")
    skill = skill_of(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("phase two ran")

    monkeypatch.setattr(resources, "_phase_two", forbidden)
    for request in ("../exists.md", "../missing.md", "/etc/passwd", "SKILL.md", ".env"):
        with pytest.raises(ResourceError) as raised:
            resources.read_resource(skill, request)
        assert raised.value.code == "resource_outside_skill", request


def check_contained(skill: catalog.Skill, requests: list[str], spy: Spy) -> None:
    real_dir = os.path.realpath(skill.directory)
    with spy:
        for request in requests:
            with pytest.raises(ResourceError) as raised:
                resources.read_resource(skill, request)
            assert raised.value.code == "resource_outside_skill", request
    assert spy.events == []
    assert [path for path in spy.stats if not is_inside(path, real_dir)] == []


def test_containment_touches_metadata_only_and_reads_nothing_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through a patched resolution, on every system: a link to a file outside, a link to
    a directory outside, and an escaping ``../`` path to an existing outside file."""
    write_skill(tmp_path / "lib", "s")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    skill = skill_of(tmp_path / "lib")
    real_dir = os.path.realpath(skill.directory)
    link_file = os.path.join(real_dir, "link-file")
    link_dir = os.path.join(real_dir, "link-dir")
    real_realpath = os.path.realpath

    def fake_realpath(path, *args, **kwargs):
        text = os.path.normpath(os.fspath(path))
        if text == link_file:
            return str(outside / "secret.txt")
        if text == link_dir or text.startswith(link_dir + os.sep):
            return str(outside) + text[len(link_dir) :]
        return real_realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    check_contained(skill, ["link-file", "link-dir", "link-dir/secret.txt", "../../outside/secret.txt"], Spy(monkeypatch))


def test_containment_touches_metadata_only_through_real_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    require(can_make_symlinks, tmp_path)
    write_skill(tmp_path / "lib", "s")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    skill = skill_of(tmp_path / "lib")
    make_symlink(skill.directory / "link-file", outside / "secret.txt", directory=False)
    make_symlink(skill.directory / "link-dir", outside, directory=True)

    check_contained(
        skill, ["link-file", "link-dir", "link-dir/secret.txt", "../../outside/secret.txt"], Spy(monkeypatch)
    )


def test_phase_two_runs_only_inside(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_skill(tmp_path, "s", resources={"sub/ok.md": b"inside text", "sub/other.md": b"other"})
    skill = skill_of(tmp_path)
    resolved = resources.resolve_inside(skill, "sub/../sub/ok.md")
    assert resolved == Path(os.path.realpath(skill.directory / "sub" / "ok.md"))

    stats: list[str] = []
    opens: list[str] = []
    real_stat = os.stat

    def spy_stat(path, *args, **kwargs):
        stats.append(os.fspath(path))
        return real_stat(path, *args, **kwargs)

    def spy_open(path, *args, **kwargs):
        opens.append(os.fspath(path))
        return builtins.open(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", spy_stat)
    monkeypatch.setattr(resources, "open", spy_open, raising=False)
    text = resources._phase_two(resolved)

    assert text == "inside text"
    assert stats == [os.fspath(resolved)]
    assert opens == [os.fspath(resolved)]


@pytest.mark.parametrize(
    "request_text",
    [
        "/etc/passwd",
        "C:/x",
        "C:x",
        "c:\\x",
        "\\\\example.test\\share\\x",
        "\\x",
        "a\\..\\..\\x",
        "a\\b",
        "a\nb",
        "a\x00b",
        "a\x1fb",
        "a\x7fb",
        "a\ud800b",
        "a\udcffb",
    ],
)
def test_a_spelling_that_is_outside_calls_the_file_system_not_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_text: str
) -> None:
    write_skill(tmp_path, "s", resources={"a/f.md": b"x"})
    skill = skill_of(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("a file-system call")

    with monkeypatch.context() as patched:
        for owner, attribute in (
            (os.path, "realpath"),
            (os, "lstat"),
            (os, "stat"),
            (os, "scandir"),
            (os, "listdir"),
            (os, "open"),
            (builtins, "open"),
        ):
            patched.setattr(owner, attribute, forbidden)
        with pytest.raises(ResourceError) as raised:
            resources.resolve_inside(skill, request_text)
    assert raised.value.code == "resource_outside_skill"


def test_traversal_spellings_are_outside_the_skill(tmp_path: Path) -> None:
    write_skill(tmp_path / "lib", "s", resources={"a/f.md": b"x"})
    (tmp_path / "lib" / "x").write_bytes(b"an existing file beside the skill")
    (tmp_path / "x").write_bytes(b"an existing file two levels up")
    skill = skill_of(tmp_path / "lib")
    for request in ("../x", "a/../../x", "a/../../../x", "../../x", "./../x"):
        assert code_of(skill, request) == "resource_outside_skill", request


def test_a_link_pointing_out_is_outside_the_skill(tmp_path: Path) -> None:
    require(can_make_symlinks, tmp_path)
    write_skill(tmp_path / "lib", "s")
    (tmp_path / "secret.md").write_bytes(b"secret")
    skill = skill_of(tmp_path / "lib")
    make_symlink(skill.directory / "out.md", tmp_path / "secret.md", directory=False)
    assert code_of(skill, "out.md") == "resource_outside_skill"


def test_dotdot_resolving_inside(tmp_path: Path) -> None:
    """Q15: containment is by resolution, so ``sub/../reference.md`` is ``reference.md``."""
    write_skill(tmp_path, "s", resources={"reference.md": b"the reference", "sub/other.md": b"o"})
    skill = skill_of(tmp_path)
    for request in ("sub/../reference.md", "./reference.md", "sub/./../reference.md", "sub/../sub/../reference.md"):
        assert resources.read_resource(skill, request) == "the reference", request


# ---------------------------------------------------------------------------
# The servable tree
# ---------------------------------------------------------------------------


def test_dotted_components(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Q3 amend: a path through a dotted component is outside, not listed, not reported."""
    files = {
        ".env": b"secret",
        ".git/config": b"c",
        "a/.hidden/x.md": b"x",
        ".hidden-dir/y.md": b"y",
        "..double/z.md": b"z",
        "a/ok.md": b"fine",
        "dotted.in.middle.md": b"fine",
    }
    if os.name != "nt":
        files[".bad\\name"] = b"w"  # dotted and unrepresentable: dotted wins, and nothing is reported
    write_skill(tmp_path, "s", resources=files)
    skill = skill_of(tmp_path)

    listing = resources.list_resources(skill)

    assert names(listing) == ["a/ok.md", "dotted.in.middle.md"]
    assert listing.hidden_test_files == 0 and listing.unavailable_paths == ()
    assert capsys.readouterr().err == ""  # a dotted name is never a resource, so never reported
    for request in (".env", ".git/config", "a/.hidden/x.md", ".hidden-dir/y.md", "..double/z.md", "a/../.env"):
        assert code_of(skill, request) == "resource_outside_skill", request
    # `.` and `..` are not dotted components once resolved
    assert resources.read_resource(skill, "a/./ok.md") == "fine"
    assert resources.read_resource(skill, ".hidden-dir/../a/ok.md") == "fine"


def test_a_link_to_a_dotted_path_is_not_listed_and_not_served(tmp_path: Path) -> None:
    require(can_make_symlinks, tmp_path)
    write_skill(tmp_path, "s", resources={".env": b"secret", "ok.md": b"ok"})
    skill = skill_of(tmp_path)
    make_symlink(skill.directory / "alias.md", skill.directory / ".env", directory=False)

    assert names(resources.list_resources(skill)) == ["ok.md"]
    assert code_of(skill, "alias.md") == "resource_outside_skill"


def test_nested_skill_files(tmp_path: Path) -> None:
    """Q12 and the 2026-10-20 "2a": an inner skill directory and everything below it are
    not resources of the outer skill and cannot be read through it."""
    write_skill(tmp_path, "outer", resources={"outer.md": b"o", "plain/z.md": b"z"})
    write_skill(tmp_path, "outer/inner", resources={"x.md": b"x", "deep/y.md": b"y"})
    write_skill(tmp_path, "outer/unavailable-inner", raw=NO_DESCRIPTION, resources={"w.md": b"w"})
    # a directory *named* SKILL.md holds no SKILL.md, so it is an ordinary directory
    holder = tmp_path / "outer" / "holder" / "SKILL.md"
    holder.mkdir(parents=True)
    (holder / "q.md").write_bytes(b"q")
    snapshot = catalog.scan(tmp_path)
    outer, inner = snapshot.skills["outer"], snapshot.skills["outer/inner"]
    assert "outer/unavailable-inner" in snapshot.unavailable

    assert names(resources.list_resources(outer)) == ["holder/SKILL.md/q.md", "outer.md", "plain/z.md"]
    for request in (
        "inner",
        "inner/x.md",
        "inner/deep/y.md",
        "inner/SKILL.md",
        "unavailable-inner/w.md",
        "plain/../inner/x.md",
    ):
        assert code_of(outer, request) == "resource_outside_skill", request
    assert resources.read_resource(outer, "holder/SKILL.md/q.md") == "q"
    assert resources.read_resource(outer, "plain/z.md") == "z"
    # they are read through the inner skill's id
    assert resources.read_resource(inner, "x.md") == "x"
    assert names(resources.list_resources(inner)) == ["deep/y.md", "x.md"]


def test_nested_skill_rule_through_a_patched_file_system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """"Holds a SKILL.md" is the one definition of "The library", Finding skills: an
    entry of that exact name that is a regular file or a link, as listed, or whose type
    cannot be told."""
    write_skill(tmp_path, "s", resources={"lowercase/skill.md": b"low", "lowercase/x.md": b"x", "plain/x.md": b"x"})
    skill = skill_of(tmp_path)
    top = str(skill.directory)
    sub = lambda name: os.path.join(top, name)  # noqa: E731
    fake_directories(
        monkeypatch,
        {
            top: [
                _Entry(top, "by-link", "dir"),
                _Entry(top, "by-unknown", "dir"),
                _Entry(top, "by-file", "dir"),
                _Entry(top, "lowercase", "dir"),
                _Entry(top, "plain", "dir"),
                _Entry(top, "SKILL.md", "file", 10),
            ],
            sub("by-link"): [_Entry(sub("by-link"), "SKILL.md", "link"), _Entry(sub("by-link"), "x.md", "file", 1)],
            sub("by-unknown"): [_Entry(sub("by-unknown"), "SKILL.md", "broken"), _Entry(sub("by-unknown"), "x.md", "file", 1)],
            sub("by-file"): [_Entry(sub("by-file"), "SKILL.md", "file", 3), _Entry(sub("by-file"), "x.md", "file", 1)],
            sub("lowercase"): [_Entry(sub("lowercase"), "skill.md", "file", 3), _Entry(sub("lowercase"), "x.md", "file", 1)],
            sub("plain"): [_Entry(sub("plain"), "x.md", "file", 1)],
        },
    )

    listing = resources.list_resources(skill)

    assert listing.resources == (("lowercase/skill.md", 3), ("lowercase/x.md", 1), ("plain/x.md", 1))
    assert listing.unavailable_paths == ()


def test_the_skills_own_skill_md_is_outside_its_servable_tree(tmp_path: Path) -> None:
    write_skill(tmp_path, "s", resources={"sub/x.md": b"x", "ok.md": b"ok"})
    skill = skill_of(tmp_path)

    assert names(resources.list_resources(skill)) == ["ok.md", "sub/x.md"]
    for request in ("SKILL.md", "./SKILL.md", "sub/../SKILL.md"):
        assert code_of(skill, request) == "resource_outside_skill", request


def test_the_file_a_skill_md_link_leads_to_is_outside_too(tmp_path: Path) -> None:
    require(can_make_symlinks, tmp_path)
    directory = tmp_path / "s"
    directory.mkdir()
    (directory / "real.md").write_bytes(VALID)
    (directory / "ok.md").write_bytes(b"ok")
    make_symlink(directory / "SKILL.md", directory / "real.md", directory=False)
    skill = skill_of(tmp_path)

    assert names(resources.list_resources(skill)) == ["ok.md"]
    assert code_of(skill, "real.md") == "resource_outside_skill"
    assert code_of(skill, "SKILL.md") == "resource_outside_skill"


def test_links_in_the_listing_and_in_reading(tmp_path: Path) -> None:
    require(can_make_symlinks, tmp_path)
    write_skill(tmp_path, "s", resources={"inside.md": b"12345", "sub/inner.md": b"i", ".env": b"e"})
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_bytes(b"secret")
    skill = skill_of(tmp_path)
    make_symlink(skill.directory / "alias.md", skill.directory / "inside.md", directory=False)
    make_symlink(skill.directory / "out.md", outside / "secret.md", directory=False)
    make_symlink(skill.directory / "dirlink", skill.directory / "sub", directory=True)
    make_symlink(skill.directory / "outdir", outside, directory=True)
    make_symlink(skill.directory / "gone.md", skill.directory / "missing.md", directory=False)

    listing = resources.list_resources(skill)

    assert listing.resources == (("alias.md", 5), ("inside.md", 5), ("sub/inner.md", 1))
    assert listing.unavailable_paths == ("gone.md",)  # found, could not be statted: never dropped
    assert resources.read_resource(skill, "alias.md") == "12345"
    assert code_of(skill, "out.md") == "resource_outside_skill"
    assert code_of(skill, "outdir/secret.md") == "resource_outside_skill"
    assert code_of(skill, "gone.md") == "unknown_resource"
    # by resolution: a link to a directory inside leads to a file inside
    assert resources.read_resource(skill, "dirlink/inner.md") == "i"


def test_a_junction_is_not_descended(tmp_path: Path) -> None:
    require(can_make_junctions, tmp_path)
    write_skill(tmp_path, "s", resources={"ok.md": b"ok"})
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_bytes(b"secret")
    skill = skill_of(tmp_path)
    make_junction(skill.directory / "junction", outside)

    listing = resources.list_resources(skill)

    assert names(listing) == ["ok.md"] and listing.unavailable_paths == ()
    assert code_of(skill, "junction/secret.md") == "resource_outside_skill"


def test_link_rules_through_a_patched_file_system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file that is a link is listed only when it resolves inside the servable tree."""
    write_skill(tmp_path, "s", resources={"sub/x.md": b"x", "inside.md": b"abc", "plain.md": b"abcd"})
    skill = skill_of(tmp_path)
    top = str(skill.directory)
    real_dir = os.path.realpath(top)
    outside = os.path.join(os.path.realpath(tmp_path), "outside.md")

    def at(name: str) -> str:
        return os.path.join(top, name)

    targets = {
        at("alias.md"): os.path.join(real_dir, "inside.md"),
        at("out.md"): outside,
        at("dot.md"): os.path.join(real_dir, ".env"),
        at("dirlink"): os.path.join(real_dir, "sub"),
        at("dangling.md"): os.path.join(real_dir, "missing.md"),
        at("toskill.md"): os.path.join(real_dir, "SKILL.md"),
        at("to-inner.md"): os.path.join(real_dir, "inner", "y.md"),
    }
    real_realpath, real_stat = os.path.realpath, os.stat

    def fake_realpath(path, *args, **kwargs):
        return targets.get(os.fspath(path), real_realpath(path, *args, **kwargs))

    def fake_stat(path, *args, **kwargs):
        if os.fspath(path) == targets[at("dangling.md")]:
            raise FileNotFoundError(2, "gone", os.fspath(path))
        return real_stat(path, *args, **kwargs)

    # `inner` holds a SKILL.md for real, so a link into it is a link out of the tree
    (skill.directory / "inner").mkdir()
    (skill.directory / "inner" / "SKILL.md").write_bytes(VALID)
    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    monkeypatch.setattr(os, "stat", fake_stat)
    fake_directories(
        monkeypatch,
        {
            top: [
                _Entry(top, name, "link")
                for name in ("alias.md", "out.md", "dot.md", "dirlink", "dangling.md", "toskill.md", "to-inner.md")
            ]
            + [_Entry(top, "SKILL.md", "file", 5), _Entry(top, "plain.md", "file", 4)],
        },
    )

    listing = resources.list_resources(skill)

    assert listing.resources == (("alias.md", 3), ("plain.md", 4))
    assert listing.unavailable_paths == ("dangling.md",)


# ---------------------------------------------------------------------------
# Size, encoding and bytes
# ---------------------------------------------------------------------------


def test_large_or_non_utf8_resource(tmp_path: Path) -> None:
    """Q13 amend: listed, and reading it is `unreadable_resource`, the message saying which."""
    write_skill(
        tmp_path,
        "s",
        resources={
            "exact.md": b"a" * MAX_SKILL_MD_BYTES,
            "big.md": b"a" * (MAX_SKILL_MD_BYTES + 1),
            "latin.md": b"caf\xe9",
            "ok.md": b"ok",
        },
    )
    skill = skill_of(tmp_path)

    listing = resources.list_resources(skill)

    assert dict(listing.resources) == {
        "big.md": MAX_SKILL_MD_BYTES + 1,
        "exact.md": MAX_SKILL_MD_BYTES,
        "latin.md": 4,
        "ok.md": 2,
    }
    assert len(resources.read_resource(skill, "exact.md")) == MAX_SKILL_MD_BYTES
    with pytest.raises(ResourceError) as large:
        resources.read_resource(skill, "big.md")
    with pytest.raises(ResourceError) as latin:
        resources.read_resource(skill, "latin.md")
    assert large.value.code == latin.value.code == "unreadable_resource"
    assert "1 MiB" in large.value.message and "UTF-8" not in large.value.message
    assert "UTF-8" in latin.value.message and "1 MiB" not in latin.value.message


def test_resources_keep_their_bytes(tmp_path: Path) -> None:
    payload = "line one\r\nline two\rthree\n\u2028four\u00a0\ufeffend, no newline"
    write_skill(tmp_path, "s", resources={"text.md": payload.encode("utf-8"), "empty.md": b""})
    skill = skill_of(tmp_path)

    assert resources.read_resource(skill, "text.md") == payload
    assert resources.read_resource(skill, "text.md").encode("utf-8") == payload.encode("utf-8")
    assert resources.read_resource(skill, "empty.md") == ""
    assert dict(resources.list_resources(skill).resources)["text.md"] == len(payload.encode("utf-8"))


def test_a_resource_holding_encoded_surrogate_bytes_is_not_text(tmp_path: Path) -> None:
    write_skill(tmp_path, "s", resources={"surrogate.md": b"ab\xed\xa0\x80cd"})
    skill = skill_of(tmp_path)

    with pytest.raises(ResourceError) as raised:
        resources.read_resource(skill, "surrogate.md")

    assert raised.value.code == "unreadable_resource"
    assert "UTF-8" in raised.value.message


# ---------------------------------------------------------------------------
# What cannot be listed, and names no result can carry
# ---------------------------------------------------------------------------


def test_unrepresentable_name_and_unreadable_subtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Q16 (a) and Q19 (a)."""
    write_skill(tmp_path, "s", resources={"ok.md": b"bytes", "sub/inner.md": b"abc"})
    skill = skill_of(tmp_path)
    top = str(skill.directory)
    sub = os.path.join(top, "sub")
    fake_directories(
        monkeypatch,
        {
            top: [
                _Entry(top, "ok.md", "file", 5),
                _Entry(top, "bad\\name.md", "file", 1),
                _Entry(top, "bad\udcffdir", "dir"),
                _Entry(top, "C:top.md", "file", 1),
                _Entry(top, ".hid\\x", "file", 1),
                _Entry(top, "locked", "dir"),
                _Entry(top, "sub", "dir"),
            ],
            os.path.join(top, "locked"): PermissionError(13, "SENTINEL denied"),
            sub: [_Entry(sub, "inner.md", "file", 3)],
        },
    )

    listing = resources.list_resources(skill)

    assert listing.resources == (("ok.md", 5), ("sub/inner.md", 3))
    assert listing.hidden_test_files == 0
    assert listing.unavailable_paths == ("locked",)  # the directory itself, standing for what it may hold
    expected = [
        f"skill-crib: unrepresentable: s/{catalog.escape_for_diagnostic(name)}: {resources.UNREPRESENTABLE_REASON}"
        for name in ("C:top.md", "bad\\name.md", "bad\udcffdir")
    ]
    assert lines_of(capsys.readouterr().err) == expected  # once for the directory, none for its files

    resources.list_resources(skill)
    assert capsys.readouterr().err == ""  # once for the same path while the process runs


def test_the_unrepresentable_line_goes_to_the_writer_it_is_given_not_to_the_process_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """M7."""
    write_skill(tmp_path, "s", resources={"ok.md": b"bytes"})
    skill = skill_of(tmp_path)
    top = str(skill.directory)
    fake_directories(monkeypatch, {top: [_Entry(top, "ok.md", "file", 5), _Entry(top, "bad\\name.md", "file", 1)]})
    given: list[str] = []

    listing = resources.list_resources(skill, given.append)

    assert listing.resources == (("ok.md", 5),)
    assert given == [
        f"skill-crib: unrepresentable: s/{catalog.escape_for_diagnostic('bad\\name.md')}: {resources.UNREPRESENTABLE_REASON}"
    ]
    assert capsys.readouterr().err == ""


def test_a_file_that_cannot_be_read_is_in_unavailable_paths_not_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_skill(tmp_path, "s", resources={"readable.md": b"ok", "deep/y.md": b"y", "locked.md": b"x"})
    skill = skill_of(tmp_path)
    top = str(skill.directory)
    deep = os.path.join(top, "deep")
    locked = os.path.join(top, "locked.md")
    real_open = os.open

    def denied_open(path, flags, *args, **kwargs):
        if os.fspath(path) == locked:
            raise PermissionError(13, "SENTINEL denied", path)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", denied_open)
    fake_directories(
        monkeypatch,
        {
            top: [
                _Entry(top, "readable.md", "file", 2),
                _Entry(top, "locked.md", "file", 1),
                _Entry(top, "secret.md", "nostat"),
                _Entry(top, "deep", "dir"),
                _Entry(top, "typeless", "broken"),
            ],
            deep: [_Entry(deep, "x.md", "nostat"), _Entry(deep, "y.md", "file", 1)],
        },
    )

    listing = resources.list_resources(skill)

    assert listing.resources == (("deep/y.md", 1), ("readable.md", 2))
    assert listing.unavailable_paths == ("deep/x.md", "locked.md", "secret.md", "typeless")
    assert listing.hidden_test_files == 0


def test_an_unlistable_directory_is_listed_by_a_real_denial(tmp_path: Path) -> None:
    require(can_deny_reading, tmp_path)
    write_skill(tmp_path, "s", resources={"ok.md": b"ok", "locked/f.md": b"f"})
    skill = skill_of(tmp_path)

    with denied_reading(skill.directory / "locked"):
        listing = resources.list_resources(skill)

    assert names(listing) == ["ok.md"]
    assert listing.unavailable_paths == ("locked",)


def test_a_regular_file_with_no_read_permission_is_unavailable(tmp_path: Path) -> None:
    require(can_deny_reading, tmp_path)
    write_skill(tmp_path, "s", resources={"locked.md": b"secret", "ok.md": b"ok"})
    skill = skill_of(tmp_path)

    with denied_reading(skill.directory / "locked.md"):
        listing = resources.list_resources(skill)

    assert listing.resources == (("ok.md", 2),)
    assert listing.unavailable_paths == ("locked.md",)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo")
def test_a_fifo_is_skipped_without_opening_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_skill(tmp_path, "s", resources={"ok.md": b"ok"})
    skill = skill_of(tmp_path)
    fifo = skill.directory / "pipe"
    os.mkfifo(fifo)

    with Spy(monkeypatch) as spy:
        listing = resources.list_resources(skill)

    assert listing == resources.Listing((("ok.md", 2),), 0, ())
    assert ("open", str(fifo)) not in spy.events


def test_a_resource_name_that_is_not_unicode_text_follows_q19(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    require(can_make_non_utf8_names, tmp_path)
    write_skill(tmp_path, "s", resources={"ok.md": b"ok"})
    skill = skill_of(tmp_path)
    with open(os.path.join(os.fsencode(skill.directory), b"\xff-name.md"), "wb") as handle:
        handle.write(b"y")

    listing = resources.list_resources(skill)

    assert listing.resources == (("ok.md", 2),)
    assert listing.hidden_test_files == 0 and listing.unavailable_paths == ()
    assert lines_of(capsys.readouterr().err) == [
        "skill-crib: unrepresentable: s/\\udcff-name.md: " + resources.UNREPRESENTABLE_REASON
    ]
    # the name cannot be asked for: a lone surrogate in a request is outside, with no file-system call
    assert code_of(skill, "\udcff-name.md") == "resource_outside_skill"


def test_the_listing_is_sorted_by_code_point_and_excludes_skill_md(tmp_path: Path) -> None:
    write_skill(tmp_path, "s", resources={"b.md": b"1", "Z.md": b"1", "a/z.md": b"1", "a.md": b"1", "\u00e9.md": b"1"})

    listing = resources.list_resources(skill_of(tmp_path))

    assert names(listing) == sorted(names(listing))
    assert names(listing) == ["Z.md", "a.md", "a/z.md", "b.md", "\u00e9.md"]
    assert all(isinstance(size, int) for _, size in listing.resources)


# ---------------------------------------------------------------------------
# Fix round 1
# ---------------------------------------------------------------------------


def read_every_listed_path(skill: catalog.Skill) -> None:
    """The listing shows no path that phase 1 would refuse ("Listing")."""
    listing = resources.list_resources(skill)
    assert listing.resources
    for path, _ in listing.resources:
        assert code_of(skill, path) != "resource_outside_skill", path


def test_a_directory_holding_a_lower_case_skill_md_is_not_an_inner_skill(tmp_path: Path) -> None:
    """"Holds a SKILL.md" is the entry named exactly SKILL.md, as listed, in discovery, the
    listing and phase 1 alike; a file system that matches `skill.md` to it does not matter."""
    write_skill(tmp_path, "s", resources={"lower/skill.md": b"s", "lower/x.md": b"x", "top.md": b"t"})
    skill = skill_of(tmp_path)

    assert names(resources.list_resources(skill)) == ["lower/skill.md", "lower/x.md", "top.md"]
    read_every_listed_path(skill)
    assert resources.read_resource(skill, "lower/x.md") == "x"


def test_read_every_listed_path_on_a_patched_case_insensitive_file_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_skill(tmp_path, "s", resources={"lower/skill.md": b"low", "lower/x.md": b"x"})
    skill = skill_of(tmp_path)
    tree: dict[str, list[_Entry] | OSError] = {}
    for top in {str(skill.directory), os.path.realpath(skill.directory)}:
        lower = os.path.join(top, "lower")
        tree[top] = [_Entry(top, "lower", "dir"), _Entry(top, "SKILL.md", "file", 9)]
        tree[lower] = [_Entry(lower, "skill.md", "file", 3), _Entry(lower, "x.md", "file", 1)]
    real_lstat = os.lstat

    def insensitive_lstat(path, *args, **kwargs):
        directory, name = os.path.split(os.fspath(path))
        if name == "SKILL.md" and directory in tree and any(e.name.casefold() == "skill.md" for e in tree[directory]):
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o644)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", insensitive_lstat)
    fake_directories(monkeypatch, tree)

    assert names(resources.list_resources(skill)) == ["lower/skill.md", "lower/x.md"]
    read_every_listed_path(skill)


def test_a_skill_md_spelled_in_another_case_is_the_skills_own_file(tmp_path: Path) -> None:
    require_insensitive(tmp_path)
    write_skill(tmp_path, "s", resources={"ok.md": b"ok"})
    skill = skill_of(tmp_path)
    for request in ("skill.md", "Skill.MD", "./skill.md"):
        assert code_of(skill, request) == "resource_outside_skill", request


def require_insensitive(directory: Path) -> None:
    from library_builder import file_system_is_case_sensitive

    if file_system_is_case_sensitive(directory):
        pytest.skip("needs a case-insensitive file system (not file_system_is_case_sensitive)")


def test_a_skill_md_spelled_in_another_case_through_a_patched_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file system that keeps the case of the request (macOS): the identity of the file decides."""
    write_skill(tmp_path, "s", resources={"ok.md": b"ok"})
    skill = skill_of(tmp_path)
    real_dir = os.path.realpath(skill.directory)
    lower = os.path.join(real_dir, "skill.md")
    real_realpath, real_samefile = os.path.realpath, os.path.samefile
    monkeypatch.setattr(
        os.path, "realpath", lambda p, *a, **k: lower if os.path.normpath(os.fspath(p)) == lower else real_realpath(p, *a, **k)
    )
    monkeypatch.setattr(
        os.path, "samefile", lambda a, b: True if os.fspath(a) == lower else real_samefile(a, b)
    )

    assert code_of(skill, "skill.md") == "resource_outside_skill"
    assert code_of(skill, "ok.md") == "served"


def test_a_skill_directory_that_cannot_be_listed_is_unreadable_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The skill's own directory: `ResourceError` with the code `unreadable_skill` and the fixed message."""
    write_skill(tmp_path, "s")
    skill = skill_of(tmp_path)
    fake_directories(monkeypatch, {str(skill.directory): PermissionError(13, "SENTINEL denied")})

    with pytest.raises(ResourceError) as raised:
        resources.list_resources(skill)

    assert raised.value.code == "unreadable_skill"
    assert raised.value.message == catalog.UNLISTED_MESSAGE
    assert str(tmp_path) not in raised.value.message and "SENTINEL" not in raised.value.message


@pytest.mark.parametrize("request_text", ["ok.md::$DATA", "ok.md:secret", "a/b:c", "ok.md:", ":x"])
def test_on_windows_a_colon_is_outside_with_no_file_system_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_text: str
) -> None:
    """An alternate data stream (``ok.md::$DATA``) is decided on the spelling alone."""
    write_skill(tmp_path, "s", resources={"ok.md": b"ok"})
    skill = skill_of(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("a file-system call")

    with monkeypatch.context() as patched:
        patched.setattr(resources, "_ON_WINDOWS", True)
        for owner, attribute in ((os.path, "realpath"), (os, "lstat"), (os, "stat"), (os, "scandir")):
            patched.setattr(owner, attribute, forbidden)
        with pytest.raises(ResourceError) as raised:
            resources.resolve_inside(skill, request_text)
    assert raised.value.code == "resource_outside_skill"


def test_a_colon_is_an_ordinary_character_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resources, "_ON_WINDOWS", False)
    assert resources._spelled_outside("ab:c.md") is False
    assert resources._spelled_outside("C:x") is True  # a drive prefix, on every platform


@pytest.mark.skipif(os.name != "nt", reason="alternate data streams exist on Windows only")
def test_a_real_alternate_data_stream_is_outside(tmp_path: Path) -> None:
    write_skill(tmp_path, "s", resources={"ok.md": b"ok"})
    skill = skill_of(tmp_path)
    for request in ("ok.md::$DATA", "ok.md:secret"):
        assert code_of(skill, request) == "resource_outside_skill", request


def test_the_default_error_stream_writer_ignores_a_stream_that_cannot_be_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """Carried from Task 13 (m1): every other writer of a diagnostic swallows a closed stream, so this one does too."""

    class Gone:
        def write(self, text):
            raise BrokenPipeError("the reader has gone")

        def flush(self):
            raise BrokenPipeError("the reader has gone")

    monkeypatch.setattr(sys, "stderr", Gone())
    resources.write_process_stderr("skill-crib: anything")  # must not raise


def test_the_default_error_stream_writer_escapes_a_line_the_stream_cannot_encode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 14 review (m1): a line the stream cannot encode is written escaped, never dropped."""
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1251", errors="strict", newline="\n", write_through=True)
    monkeypatch.setattr(sys, "stderr", stream)
    resources.write_process_stderr("skill-crib: 漢 x")
    assert raw.getvalue() == b"skill-crib: \\u6f22 x\n"
    resources.write_process_stderr("skill-crib: навык")  # what the stream can encode stays as it is
    assert raw.getvalue().endswith("skill-crib: навык\n".encode("cp1251"))


def test_the_default_error_stream_writer_writes_nothing_when_there_is_no_error_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 14 review (m1): `print(file=None)` would write to standard output; with no error stream nothing is written at all."""
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", None)
    resources.write_process_stderr("skill-crib: anything")  # must not raise
    assert out.getvalue() == ""


def test_the_default_error_stream_writer_ignores_a_closed_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 14 review (m7): a closed file raises ValueError, the second branch of the guard."""
    stream = io.StringIO()
    stream.close()
    monkeypatch.setattr(sys, "stderr", stream)
    resources.write_process_stderr("skill-crib: anything")  # must not raise
