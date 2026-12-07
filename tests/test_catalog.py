"""Stage 1, Task 7: one scan of a library root to a snapshot.

The rules are docs/contracts.md, "The library" (Identifier, NFC, A path outside the
grammar is never served and is always reported, Finding skills, Collisions, What the
server does about a collision, Start-up) and "The MCP surface" (library_unavailable).

A test that needs a capability the system lacks is skipped and names the probe. The
rules that a system cannot always exercise for real are also exercised, on every
system, through a patched ``os.scandir`` and ``open`` (``fake_library``).
"""

import base64
import io
import json
import os
import re
import stat
import sys
import time
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest
from library_builder import (
    can_deny_reading,
    can_make_junctions,
    can_make_non_utf8_names,
    can_make_symlinks,
    denied_reading,
    file_system_is_case_sensitive,
    make_junction,
    make_symlink,
    two_normalisation_forms_coexist,
    write_skill,
)

from skill_crib import catalog
from skill_crib.front_matter import MAX_SKILL_MD_BYTES

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_LIBRARY = Path(__file__).resolve().parent / "fixtures" / "library"
VALID = b"---\nname: n\ndescription: d\n---\nBody\n"
NO_DESCRIPTION = b"---\nname: n\n---\nBody\n"


def require(probe, directory: Path) -> None:
    if not probe(directory):
        pytest.skip(f"needs {probe.__name__}")


def lines_of(snapshot: catalog.Snapshot, kind: str) -> list[str]:
    return [line for line in snapshot.diagnostics if line.startswith(f"skill-crib: {kind}: ")]


# ---------------------------------------------------------------------------
# A patched file system: the same rules, on every system.
# ---------------------------------------------------------------------------


class _Entry:
    def __init__(self, directory: str, name: str, kind: str) -> None:
        self.name = name
        self.path = os.path.join(directory, name)
        self._kind = kind

    def _fail(self) -> None:
        if self._kind == "broken":
            raise PermissionError(13, "SENTINEL denied", self.path)

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        self._fail()
        return self._kind == "dir"

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        self._fail()
        return self._kind == "file"

    def is_symlink(self) -> bool:
        self._fail()
        return self._kind == "link"

    def stat(self, *, follow_symlinks: bool = True) -> SimpleNamespace:
        self._fail()
        return SimpleNamespace(st_file_attributes=0, st_reparse_tag=0)


class _Listing:
    def __init__(self, entries: list[_Entry]) -> None:
        self._entries = entries

    def __enter__(self):
        return iter(self._entries)

    def __exit__(self, *exc_info) -> bool:
        return False


def fake_library(monkeypatch: pytest.MonkeyPatch, root: Path, tree: dict) -> None:
    """Make ``os.scandir`` and the catalog's ``open`` answer from ``tree``.

    A value is ``bytes`` (a file), ``("link", bytes)`` (a link to a file), a ``dict``
    (a directory) or an ``OSError`` (a directory that cannot be listed). A path not in the tree goes to the real
    ``os.scandir``. The root itself must exist for real: ``scan`` stats it.
    """
    listings: dict[str, list[_Entry] | OSError] = {}
    contents: dict[str, bytes] = {}

    def build(path: str, node) -> None:
        if isinstance(node, OSError):
            listings[path] = node
            return
        entries = []
        for name, child in node.items():
            child_path = os.path.join(path, name)
            if isinstance(child, tuple) and child[0] == "broken":  # type tests raise OSError
                entries.append(_Entry(path, name, "broken"))
                contents[child_path] = VALID
            elif isinstance(child, tuple):  # ("link", bytes): a link to a file
                entries.append(_Entry(path, name, "link"))
                contents[child_path] = child[1]
            elif isinstance(child, bytes):
                entries.append(_Entry(path, name, "file"))
                contents[child_path] = child
            else:
                entries.append(_Entry(path, name, "dir"))
                build(child_path, child)
        listings[path] = entries

    build(os.fspath(root), tree)
    real_scandir = os.scandir

    def scandir(path="."):
        listing = listings.get(os.fspath(path))
        if listing is None:
            return real_scandir(path)
        if isinstance(listing, OSError):
            raise listing
        return _Listing(listing)

    def fake_open(path, mode="r", *args, **kwargs):
        data = contents.get(os.fspath(path))
        if data is None:
            raise FileNotFoundError(2, "missing", os.fspath(path))
        return io.BytesIO(data)

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(catalog, "open", fake_open, raising=False)


# ---------------------------------------------------------------------------
# Finding skills, identifiers
# ---------------------------------------------------------------------------


def test_a_skill_at_any_depth_is_found_and_the_root_is_not_a_skill(tmp_path: Path) -> None:
    (tmp_path / "SKILL.md").write_bytes(VALID)
    for relative in ("top", "a/b/c", ".dotted/deep", "top/inner"):
        write_skill(tmp_path, relative)
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"top", "a/b/c", ".dotted/deep", "top/inner"}
    assert "." not in snapshot.skills and "." not in snapshot.unavailable
    assert snapshot.unavailable == {}
    assert len(lines_of(snapshot, "outside-grammar")) == 1
    assert lines_of(snapshot, "outside-grammar")[0].startswith("skill-crib: outside-grammar: .: ")


def test_identifiers_are_posix_relative_nfc_and_case_preserved(tmp_path: Path) -> None:
    nfd = unicodedata.normalize("NFD", "café")
    write_skill(tmp_path, f"Upper/{nfd}")
    write_skill(tmp_path, "MixedCase/deep")
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"Upper/" + unicodedata.normalize("NFC", "café"), "MixedCase/deep"}
    for skill_id, skill in snapshot.skills.items():
        assert skill.id == skill_id
        assert unicodedata.is_normalized("NFC", skill_id)
        assert "\\" not in skill_id and not skill_id.startswith("/")
        assert catalog.SKILL_ID_PATTERN.match(skill_id)
        assert (skill.directory / "SKILL.md").is_file()
    assert snapshot.diagnostics == ()


def test_the_id_grammar_is_the_schemas_and_never_dot() -> None:
    schema = json.loads((ROOT / "contracts" / "sources.schema.json").read_text(encoding="utf-8"))
    assert catalog.SKILL_ID_PATTERN.pattern == schema["$defs"]["repository_relative_path"]["pattern"]
    for good in ("a", "a/b", ".hidden/x", "a b/ü", "a\u200bb"):
        assert catalog.in_grammar(good), good
    for bad in (".", "a\\b", "a\nb", "c:x", "/a", "a/../b", "a\x7f", "x\udcffy", "\ud800", ""):
        assert not catalog.in_grammar(bad), bad


def test_a_skill_that_fails_to_parse_is_unavailable_never_dropped(tmp_path: Path) -> None:
    write_skill(tmp_path, "good")
    write_skill(tmp_path, "bad", raw=NO_DESCRIPTION)
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"good"}
    assert set(snapshot.unavailable) == {"bad"}
    unavailable = snapshot.unavailable["bad"]
    assert unavailable.id == "bad"
    assert unavailable.message.startswith("front-matter.description-missing: ")
    assert snapshot.diagnostics == (f"skill-crib: unavailable: bad: {unavailable.message}",)


REFUSED_MERGE_CORPUS_FILES = (
    "refused-cyclic-merge-canonical.json",
    "refused-yaml-budget-exceeded-dag.json",
)


@pytest.mark.parametrize("corpus_filename", REFUSED_MERGE_CORPUS_FILES)
def test_refused_merge_corpus_isolates_bad_skill(tmp_path: Path, corpus_filename: str) -> None:
    corpus_file = ROOT / "contracts" / "examples" / "front-matter-text" / corpus_filename
    item = json.loads(corpus_file.read_text(encoding="utf-8"))
    raw = base64.b64decode(item["text_base64"])
    rule = item["reason"]
    message = item["message"]
    expected_unavailable_message = f"{rule}: {message}"

    write_skill(tmp_path, "good")
    write_skill(tmp_path, "bad", raw=raw)

    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"good"}
    assert set(snapshot.unavailable) == {"bad"}
    assert snapshot.unavailable["bad"].id == "bad"
    assert snapshot.unavailable["bad"].message == expected_unavailable_message
    assert snapshot.diagnostics == (f"skill-crib: unavailable: bad: {expected_unavailable_message}",)


@pytest.mark.parametrize(
    ("raw", "rule"),
    [
        (b"\xef\xbb\xbf" + VALID, "skill-md.bom"),
        (b"---\nname: n\ndescription: \xff\n---\n", "skill-md.not-utf8"),
        (b"no front matter", "skill-md.no-front-matter"),
        (VALID + b"x" * MAX_SKILL_MD_BYTES, "skill-md.too-large"),
        (b'---\nname: "\\uD800"\ndescription: d\n---\n', "front-matter.name-not-text"),
    ],
    ids=["bom", "not-utf8", "no-front-matter", "too-large", "name-not-text"],
)
def test_each_refusal_is_one_unavailable_skill_and_one_line(tmp_path: Path, raw: bytes, rule: str) -> None:
    write_skill(tmp_path, "s", raw=raw)
    snapshot = catalog.scan(tmp_path)
    assert snapshot.skills == {}
    assert snapshot.unavailable["s"].message.startswith(f"{rule}: ")
    assert len(snapshot.diagnostics) == 1
    assert snapshot.diagnostics[0] == f"skill-crib: unavailable: s: {snapshot.unavailable['s'].message}"


def test_a_directory_named_skill_md_or_in_another_case_is_not_a_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = {
        "dir-entry": {"SKILL.md": {"inner": {"SKILL.md": VALID}}},
        "lower": {"skill.md": VALID},
        "real": {"SKILL.md": VALID},
    }
    fake_library(monkeypatch, tmp_path, tree)
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"real", "dir-entry/SKILL.md/inner"}
    assert snapshot.unavailable == {}


# ---------------------------------------------------------------------------
# Collisions
# ---------------------------------------------------------------------------


def assert_collision(snapshot: catalog.Snapshot, ids: set[str], directories: set[str], root: Path) -> None:
    assert set(snapshot.unavailable) == ids
    assert not ids & set(snapshot.skills)
    for skill_id in ids:
        message = snapshot.unavailable[skill_id].message
        assert str(root) not in message
        for directory in directories:
            assert catalog.escape_for_diagnostic(directory) in message
    assert len(lines_of(snapshot, "collision")) == len(ids)
    for skill_id in ids:
        assert any(
            line.startswith(f"skill-crib: collision: {catalog.escape_for_diagnostic(skill_id)}: ")
            for line in lines_of(snapshot, "collision")
        )
    assert lines_of(snapshot, "unavailable") == []


def test_case_collision_makes_both_ids_unavailable_and_names_both_paths(tmp_path: Path) -> None:
    require(file_system_is_case_sensitive, tmp_path)
    write_skill(tmp_path, "grp/Foo")
    write_skill(tmp_path, "grp/foo")
    write_skill(tmp_path, "other")
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"other"}
    assert_collision(snapshot, {"grp/Foo", "grp/foo"}, {"grp/Foo", "grp/foo"}, tmp_path)


def test_normalisation_collision_is_one_id_listed_once(tmp_path: Path) -> None:
    require(two_normalisation_forms_coexist, tmp_path)
    nfc = unicodedata.normalize("NFC", "é")
    nfd = unicodedata.normalize("NFD", "é")
    write_skill(tmp_path, f"grp/{nfc}")
    write_skill(tmp_path, f"grp/{nfd}")
    write_skill(tmp_path, "other")
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"other"}
    assert_collision(snapshot, {f"grp/{nfc}"}, {f"grp/{nfc}", f"grp/{nfd}"}, tmp_path)


@pytest.mark.parametrize(
    ("names", "ids"),
    [
        (("Foo", "foo"), {"grp/Foo", "grp/foo"}),
        (("\u00e9", "e\u0301"), {"grp/\u00e9"}),
        (("Straße", "STRASSE"), {"grp/Straße", "grp/STRASSE"}),
    ],
    ids=["case", "normalisation", "case-fold"],
)
def test_collisions_hold_on_every_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: tuple[str, str], ids: set[str]
) -> None:
    tree = {"grp": {name: {"SKILL.md": VALID} for name in names}, "other": {"SKILL.md": VALID}}
    fake_library(monkeypatch, tmp_path, tree)
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"other"}
    assert_collision(snapshot, ids, {f"grp/{name}" for name in names}, tmp_path)
    for skill_id in ids:
        targeted = catalog.scan(tmp_path, target_skill_id=skill_id)
        assert targeted.skills == {}
        assert targeted.unavailable == snapshot.unavailable
        assert targeted.diagnostics == snapshot.diagnostics


def test_a_colliding_skill_is_not_also_reported_as_failing_to_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = {"Foo": {"SKILL.md": NO_DESCRIPTION}, "foo": {"SKILL.md": VALID}}
    fake_library(monkeypatch, tmp_path, tree)
    snapshot = catalog.scan(tmp_path)
    assert len(snapshot.diagnostics) == 2
    assert all(line.startswith("skill-crib: collision: ") for line in snapshot.diagnostics)


# ---------------------------------------------------------------------------
# A path outside the grammar
# ---------------------------------------------------------------------------


def test_a_path_outside_the_grammar_is_never_a_skill_and_is_diagnosed_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ["bad\nname", "back\\slash", "sur\udcffrogate", "c:drive", "tab\there"]
    tree = {name: {"SKILL.md": VALID} for name in names}
    tree["ok"] = {"SKILL.md": VALID}
    tree["bad\nname"]["below"] = {"SKILL.md": VALID}
    fake_library(monkeypatch, tmp_path, tree)
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"ok"}
    assert snapshot.unavailable == {}
    expected = [
        "skill-crib: outside-grammar: bad\\x0aname: ",
        "skill-crib: outside-grammar: bad\\x0aname/below: ",
        "skill-crib: outside-grammar: back\\x5cslash: ",
        "skill-crib: outside-grammar: sur\\udcffrogate: ",
        "skill-crib: outside-grammar: c:drive: ",
        "skill-crib: outside-grammar: tab\\x09here: ",
    ]
    lines = lines_of(snapshot, "outside-grammar")
    assert len(lines) == len(expected) == len(snapshot.diagnostics)
    for prefix in expected:
        assert any(line.startswith(prefix) for line in lines), prefix
    for line in snapshot.diagnostics:
        assert line.isprintable()
        line.encode("utf-8")  # no lone surrogate survives


@pytest.mark.skipif(sys.platform == "win32", reason="a control character in a file name needs a POSIX file system")
def test_a_real_directory_with_a_newline_in_its_name_is_outside_the_grammar(tmp_path: Path) -> None:
    write_skill(tmp_path, "line\nbreak")
    write_skill(tmp_path, "ok")
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"ok"}
    assert snapshot.diagnostics[0].startswith("skill-crib: outside-grammar: line\\x0abreak: ")


def test_a_path_that_is_not_unicode_text_follows_q19(tmp_path: Path) -> None:
    # Q19 (a): never a skill; reported at start-up with the code point escaped.
    if can_make_non_utf8_names(tmp_path):
        raw_root = os.fsencode(tmp_path)
        bad = os.path.join(raw_root, b"bad-\xff")
        os.mkdir(bad)
        with open(os.path.join(bad, b"SKILL.md"), "wb") as handle:
            handle.write(VALID)
        escaped = "bad-\\udcff"
    elif sys.platform == "win32":
        try:
            bad_dir = tmp_path / "bad-\ud800"
            bad_dir.mkdir()
            (bad_dir / "SKILL.md").write_bytes(VALID)
        except (OSError, UnicodeError, ValueError):
            pytest.skip("needs can_make_non_utf8_names (POSIX); this file system refused a lone-surrogate name")
        escaped = "bad-\\ud800"
    else:
        pytest.skip("needs can_make_non_utf8_names")
    write_skill(tmp_path, "ok")
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"ok"}
    assert snapshot.unavailable == {}
    lines = lines_of(snapshot, "outside-grammar")
    assert len(lines) == 1 and lines[0].startswith(f"skill-crib: outside-grammar: {escaped}: ")
    for line in snapshot.diagnostics:
        line.encode("utf-8")


@pytest.mark.parametrize(
    ("text", "escaped"),
    [
        ("plain é text", "plain é text"),
        ("a\\b", "a\\x5cb"),
        ("a\nb", "a\\x0ab"),
        ("\x7f", "\\x7f"),
        ("\x85", "\\x85"),
        ("\xa0", "\\xa0"),
        ("\u200b", "\\u200b"),
        ("\u2028", "\\u2028"),
        ("\U000e0001", "\\U000e0001"),
        ("\ud800", "\\ud800"),
        ("\udcff", "\\udcff"),
        ("\U0001f600", "\U0001f600"),
    ],
)
def test_escaping_is_the_shortest_lowercase_zero_padded_form(text: str, escaped: str) -> None:
    assert catalog.escape_for_diagnostic(text) == escaped


def test_a_zero_width_name_is_a_skill_and_is_reported_escaped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_library(monkeypatch, tmp_path, {"a\u200bb": {"SKILL.md": NO_DESCRIPTION}})
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.unavailable) == {"a\u200bb"}
    assert snapshot.diagnostics[0].startswith("skill-crib: unavailable: a\\u200bb: ")


# ---------------------------------------------------------------------------
# Links and junctions
# ---------------------------------------------------------------------------


def test_directory_symlinks_are_not_descended(tmp_path: Path) -> None:
    require(can_make_symlinks, tmp_path)
    outside = tmp_path / "outside"
    write_skill(outside, "away")
    library = tmp_path / "lib"
    write_skill(library, "real")
    make_symlink(library / "linked", outside, directory=True)
    make_symlink(library / "alias", library / "real", directory=True)
    snapshot = catalog.scan(library)
    assert set(snapshot.skills) == {"real"}
    assert snapshot.unavailable == {} and snapshot.diagnostics == ()


def test_a_skill_md_link_outside_its_directory_is_unavailable(tmp_path: Path) -> None:
    require(can_make_symlinks, tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_bytes(VALID)
    library = tmp_path / "lib"
    (library / "leaks").mkdir(parents=True)
    make_symlink(library / "leaks" / "SKILL.md", outside, directory=False)
    (library / "stays").mkdir()
    (library / "stays" / "real.md").write_bytes(VALID)
    make_symlink(library / "stays" / "SKILL.md", library / "stays" / "real.md", directory=False)
    (library / "dangling").mkdir()
    make_symlink(library / "dangling" / "SKILL.md", library / "dangling" / "nothing.md", directory=False)
    snapshot = catalog.scan(library)
    assert set(snapshot.skills) == {"stays"}
    assert snapshot.unavailable["leaks"].message == "SKILL.md is a link that leaves its skill directory"
    assert snapshot.unavailable["dangling"].message == "SKILL.md could not be read"
    assert set(snapshot.unavailable) == {"leaks", "dangling"}
    assert "skill-crib: unavailable: leaks: SKILL.md is a link that leaves its skill directory" in snapshot.diagnostics
    for line in snapshot.diagnostics:
        assert str(tmp_path) not in line


def test_a_skill_md_link_is_followed_only_inside_its_directory_on_every_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_library(
        monkeypatch,
        tmp_path,
        {"leaks": {"SKILL.md": ("link", VALID)}, "stays": {"SKILL.md": ("link", VALID)}},
    )
    real_realpath = os.path.realpath
    leaving = os.path.join(os.fspath(tmp_path), "leaks", "SKILL.md")
    outside = os.path.join(os.fspath(tmp_path.parent), "elsewhere.md")
    monkeypatch.setattr(os.path, "realpath", lambda p, **k: outside if os.fspath(p) == leaving else real_realpath(p))
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"stays"}
    assert snapshot.unavailable["leaks"].message == "SKILL.md is a link that leaves its skill directory"
    assert snapshot.diagnostics == ("skill-crib: unavailable: leaks: SKILL.md is a link that leaves its skill directory",)


def test_a_skill_md_link_that_cannot_be_resolved_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_library(monkeypatch, tmp_path, {"s": {"SKILL.md": ("link", VALID)}})

    def failing_realpath(path, **kwargs):
        raise PermissionError(13, "SENTINEL denied", os.fspath(path))

    monkeypatch.setattr(os.path, "realpath", failing_realpath)
    snapshot = catalog.scan(tmp_path)
    assert snapshot.skills == {}
    assert snapshot.unavailable["s"].message == "SKILL.md could not be read"


def test_an_entry_whose_type_tests_raise_is_never_a_crash_or_a_silent_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = {
        "holder": {"SKILL.md": ("broken",), "sub": {"SKILL.md": VALID}},
        "d": ("broken",),
        "ok": {"SKILL.md": VALID},
    }
    fake_library(monkeypatch, tmp_path, tree)
    snapshot = catalog.scan(tmp_path)
    # a SKILL.md entry of unknown type: a skill, unavailable, never a crash
    assert snapshot.unavailable["holder"].message == "SKILL.md could not be read"
    assert "holder/sub" in snapshot.skills and "ok" in snapshot.skills
    # a directory entry of unknown type: a directory that cannot be listed
    # (a SKILL.md entry of unknown type may be a directory, so it is listed as one too)
    assert set(snapshot.unlisted) == {"d", "holder/SKILL.md"}
    assert snapshot.is_under_unlisted("d/anything")
    assert snapshot.is_under_unlisted("holder/SKILL.md/below")
    lines = lines_of(snapshot, "unreadable-directory")
    assert len(lines) == 2 and lines[0].startswith("skill-crib: unreadable-directory: d: ")
    assert lines[1].startswith("skill-crib: unreadable-directory: holder/SKILL.md: ")
    assert len(lines_of(snapshot, "unavailable")) == 1
    assert "SENTINEL" not in " ".join(snapshot.diagnostics)


def test_what_cannot_be_shown_to_be_a_plain_directory_is_not_descended(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = _Entry("root", "d", "dir")
    assert catalog._descent(entry) == "descend"
    monkeypatch.setattr(os, "name", "nt")
    attribute = stat.FILE_ATTRIBUTE_REPARSE_POINT
    cases = (
        (0x9000601A, "descend"),
        (0x80000013, "descend"),
        (0xA000000C, "skip"),
        (0xA0000003, "skip"),
        (0xA0000019, "skip"),
        (0xA0000027, "skip"),
        (0, "descend"),
    )
    for tag, expected in cases:
        reparse = SimpleNamespace(st_file_attributes=attribute, st_reparse_tag=tag)
        monkeypatch.setattr(entry, "stat", lambda reparse=reparse, **k: reparse)
        assert catalog._descent(entry) == expected, hex(tag)

    def stat_fails(**kwargs):
        raise OSError(5, "SENTINEL")

    monkeypatch.setattr(entry, "stat", stat_fails)
    assert catalog._descent(entry) == "unlisted"
    monkeypatch.setattr(entry, "stat", lambda **k: SimpleNamespace(st_file_attributes=0, st_reparse_tag=0))

    def cannot_decide(path):
        raise OSError(5, "SENTINEL", path)

    monkeypatch.setattr(os.path, "isjunction", cannot_decide)
    assert catalog._descent(entry) == "unlisted"


def test_a_skill_md_that_is_not_a_regular_file_is_unavailable_and_never_waited_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_skill(tmp_path, "s")
    real_fstat = os.fstat
    monkeypatch.setattr(os, "fstat", lambda fd: SimpleNamespace(st_mode=stat.S_IFIFO))
    snapshot = catalog.scan(tmp_path)
    monkeypatch.setattr(os, "fstat", real_fstat)
    assert snapshot.unavailable["s"].message == "SKILL.md could not be read"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo (POSIX)")
def test_a_skill_md_link_to_a_fifo_does_not_block_the_scan(tmp_path: Path) -> None:
    require(can_make_symlinks, tmp_path)
    (tmp_path / "s").mkdir()
    os.mkfifo(tmp_path / "s" / "pipe")
    make_symlink(tmp_path / "s" / "SKILL.md", tmp_path / "s" / "pipe", directory=False)
    write_skill(tmp_path, "ok")
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"ok"}
    assert snapshot.unavailable["s"].message == "SKILL.md could not be read"


def test_the_unlisted_rule_wins_over_a_served_skill_of_the_same_identifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nfc = unicodedata.normalize("NFC", "café")
    nfd = unicodedata.normalize("NFD", "café")
    tree = {
        nfc: {"SKILL.md": VALID, "inner": {"SKILL.md": VALID}},
        nfd: PermissionError(13, "SENTINEL denied", "x"),
        "other": {"SKILL.md": VALID},
    }
    fake_library(monkeypatch, tmp_path, tree)
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"other"}
    assert snapshot.unlisted == (nfc,)
    assert snapshot.is_under_unlisted(nfc) and snapshot.is_under_unlisted(f"{nfc}/inner")
    targeted = catalog.scan(tmp_path, target_skill_id=f"{nfc}/inner")
    assert targeted.skills == {}
    assert targeted.unlisted == snapshot.unlisted
    assert targeted.diagnostics == snapshot.diagnostics


def test_a_real_windows_junction_is_not_descended(tmp_path: Path) -> None:
    require(can_make_junctions, tmp_path)
    outside = tmp_path / "outside"
    write_skill(outside, "away")
    library = tmp_path / "lib"
    write_skill(library, "real")
    make_junction(library / "junction", outside)
    try:
        snapshot = catalog.scan(library)
    finally:
        os.rmdir(library / "junction")  # the junction itself, never its target
    assert set(snapshot.skills) == {"real"}
    assert snapshot.unavailable == {} and snapshot.diagnostics == ()


# ---------------------------------------------------------------------------
# A scan error is never an empty result
# ---------------------------------------------------------------------------


def test_an_unreadable_root_is_library_unavailable_not_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_library(monkeypatch, tmp_path, PermissionError(13, "SENTINEL denied", os.fspath(tmp_path)))
    with pytest.raises(catalog.LibraryUnavailable) as caught:
        catalog.scan(tmp_path)
    assert caught.value.reason == "the library root cannot be read"
    assert caught.value.diagnostic == "skill-crib: library-unavailable: the library root cannot be read"
    assert "SENTINEL" not in str(caught.value) and str(tmp_path) not in str(caught.value)


def test_an_unreadable_root_on_a_real_file_system(tmp_path: Path) -> None:
    require(can_deny_reading, tmp_path)
    library = tmp_path / "lib"
    write_skill(library, "a")
    with denied_reading(library):
        with pytest.raises(catalog.LibraryUnavailable) as caught:
            catalog.scan(library)
    assert caught.value.reason == "the library root cannot be read"


def test_a_missing_or_non_directory_root_is_library_unavailable(tmp_path: Path) -> None:
    file = tmp_path / "file"
    file.write_bytes(b"x")
    cases = [
        (tmp_path / "nope", "the library root is missing"),
        (tmp_path / "nope" / "deeper", "the library root is missing"),
        (file, "the library root is not a directory"),
        (file / "below", "the library root is missing"),
    ]
    for root, reason in cases:
        with pytest.raises(catalog.LibraryUnavailable) as caught:
            catalog.scan(root)
        assert caught.value.reason == reason, root
        assert caught.value.diagnostic == f"skill-crib: library-unavailable: {reason}"
        assert str(tmp_path) not in caught.value.diagnostic


def test_an_empty_library_is_a_library_with_no_skills(tmp_path: Path) -> None:
    snapshot = catalog.scan(tmp_path)
    assert snapshot.skills == {} and snapshot.unavailable == {} and snapshot.diagnostics == ()


def test_an_unreadable_subtree_is_diagnosed_and_the_rest_is_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = os.fspath(tmp_path / "a" / "locked")
    tree = {
        "a": {
            "good": {"SKILL.md": VALID},
            "locked": PermissionError(13, "SENTINEL denied", secret),
        },
        "b": {"SKILL.md": VALID},
    }
    fake_library(monkeypatch, tmp_path, tree)
    snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"a/good", "b"}
    assert snapshot.unavailable == {}
    assert len(snapshot.diagnostics) == 1
    line = snapshot.diagnostics[0]
    assert line.startswith("skill-crib: unreadable-directory: a/locked: ")
    assert "SENTINEL" not in line and secret not in line
    assert snapshot.unlisted == ("a/locked",)
    assert snapshot.is_under_unlisted("a/locked")
    assert snapshot.is_under_unlisted("a/locked/x/y")
    assert not snapshot.is_under_unlisted("a/lockedx")
    assert not snapshot.is_under_unlisted("a/good")
    assert not snapshot.is_under_unlisted("a")
    assert catalog.UNLISTED_MESSAGE == (
        "A directory at or above this skill could not be listed, so the skill cannot be found or read"
    )


def test_an_unreadable_subtree_on_a_real_file_system(tmp_path: Path) -> None:
    require(can_deny_reading, tmp_path)
    write_skill(tmp_path, "a/locked/x")
    write_skill(tmp_path, "b")
    with denied_reading(tmp_path / "a" / "locked"):
        snapshot = catalog.scan(tmp_path)
    assert set(snapshot.skills) == {"b"}
    assert snapshot.unlisted == ("a/locked",)
    assert lines_of(snapshot, "unreadable-directory")[0].startswith("skill-crib: unreadable-directory: a/locked: ")


def test_a_directory_that_can_be_entered_but_not_listed_holds_no_skill_md(tmp_path: Path) -> None:
    # Task 3 m2: the SKILL.md entry comes from listing the directory, so a directory
    # that can be entered (opened by name) but not listed is unlisted, not a skill.
    require(can_deny_reading, tmp_path)
    write_skill(tmp_path, "enterable")
    write_skill(tmp_path, "b")
    directory = tmp_path / "enterable"
    original = stat.S_IMODE(directory.stat().st_mode)
    directory.chmod(0o111)
    try:
        assert (directory / "SKILL.md").read_bytes() == b"---\nname: \xe2\x80\xa6\ndescription: \xe2\x80\xa6\n---\n# Title\n"
        snapshot = catalog.scan(tmp_path)
    finally:
        directory.chmod(original)
    assert set(snapshot.skills) == {"b"}
    assert snapshot.unlisted == ("enterable",)
    assert snapshot.is_under_unlisted("enterable")


def test_the_skill_md_entry_comes_from_the_listing_not_from_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The file could be opened by name, but the listing does not hold it: not a skill.
    fake_library(monkeypatch, tmp_path, {"d": {"other.txt": b"x"}})
    contents_path = os.path.join(os.fspath(tmp_path), "d", "SKILL.md")
    real_open = catalog.open
    monkeypatch.setattr(
        catalog,
        "open",
        lambda path, *args, **kwargs: io.BytesIO(VALID) if os.fspath(path) == contents_path else real_open(path, *args),
        raising=False,
    )
    snapshot = catalog.scan(tmp_path)
    assert snapshot.skills == {} and snapshot.unavailable == {}


def test_a_skill_md_that_cannot_be_read_is_unavailable_with_the_fixed_phrase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_library(monkeypatch, tmp_path, {"s": {"SKILL.md": VALID}, "t": {"SKILL.md": VALID}})

    def failing_open(path, *args, **kwargs):
        raise PermissionError(13, "SENTINEL denied", os.fspath(path))

    monkeypatch.setattr(catalog, "open", failing_open, raising=False)
    snapshot = catalog.scan(tmp_path)
    assert {u.message for u in snapshot.unavailable.values()} == {"SKILL.md could not be read"}
    assert set(snapshot.unavailable) == {"s", "t"}
    assert "SENTINEL" not in " ".join(snapshot.diagnostics)


def test_one_bounded_read_of_one_more_byte_than_the_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_library(monkeypatch, tmp_path, {"s": {"SKILL.md": VALID}})
    requested: list[int] = []

    class Recording(io.BytesIO):
        def read(self, size=-1):
            requested.append(size)
            return super().read(size)

    monkeypatch.setattr(catalog, "open", lambda path, *a, **k: Recording(VALID), raising=False)
    catalog.scan(tmp_path)
    assert requested == [MAX_SKILL_MD_BYTES + 1]


# ---------------------------------------------------------------------------
# Cycles, size, messages
# ---------------------------------------------------------------------------


def test_a_cycle_does_not_hang_and_two_thousand_skills_scan(tmp_path: Path) -> None:
    library = tmp_path / "lib"
    write_skill(library, "real")
    if can_make_symlinks(tmp_path):
        make_symlink(library / "loop", library, directory=True)
        cleanup = None
    elif can_make_junctions(tmp_path):
        make_junction(library / "loop", library)
        cleanup = library / "loop"
    else:
        pytest.skip("needs can_make_symlinks or can_make_junctions")
    try:
        for index in range(2000):
            write_skill(library, f"group-{index // 50}/skill-{index}")
        started = time.monotonic()
        snapshot = catalog.scan(library)
        elapsed = time.monotonic() - started
    finally:
        if cleanup is not None:
            os.rmdir(cleanup)  # the junction itself, never its target
    assert len(snapshot.skills) == 2001
    assert snapshot.diagnostics == ()
    assert elapsed < 120, "a scan of 2000 skills is a hang guard, not a benchmark"


def all_text(snapshot: catalog.Snapshot) -> list[str]:
    return [*snapshot.diagnostics, *(u.message for u in snapshot.unavailable.values()), catalog.UNLISTED_MESSAGE]


def test_no_diagnostic_or_message_carries_an_absolute_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = {
        "good": {"SKILL.md": VALID},
        "nodesc": {"SKILL.md": NO_DESCRIPTION},
        "Foo": {"SKILL.md": VALID},
        "foo": {"SKILL.md": VALID},
        "locked": PermissionError(13, "SENTINEL denied", os.fspath(tmp_path / "locked")),
        "bad\nname": {"SKILL.md": VALID},
    }
    fake_library(monkeypatch, tmp_path, tree)
    snapshot = catalog.scan(tmp_path)
    assert len(snapshot.diagnostics) >= 5
    absolute = re.compile(r"[A-Za-z]:[\\/]|(?<![\w.])/(?:home|tmp|var|Users|private)/")
    for text in all_text(snapshot):
        assert os.fspath(tmp_path) not in text
        assert os.fspath(tmp_path.parent) not in text
        assert "SENTINEL" not in text
        assert not absolute.search(text), text


def test_a_real_library_carries_no_absolute_path_either(tmp_path: Path) -> None:
    write_skill(tmp_path, "nodesc", raw=NO_DESCRIPTION)
    write_skill(tmp_path, "bom", raw=b"\xef\xbb\xbf" + VALID)
    (tmp_path / "SKILL.md").write_bytes(VALID)
    snapshot = catalog.scan(tmp_path)
    assert len(snapshot.diagnostics) == 3
    for text in all_text(snapshot):
        assert os.fspath(tmp_path) not in text
        assert os.fspath(tmp_path.parent) not in text


# ---------------------------------------------------------------------------
# The fixture library, and the contract sentences this task changed
# ---------------------------------------------------------------------------


def test_the_fixture_library_scans_as_the_gate_expects() -> None:
    snapshot = catalog.scan(FIXTURE_LIBRARY)
    assert set(snapshot.skills) == {"alpha", "beta", "group/gamma"}
    assert set(snapshot.unavailable) == {"broken"}
    assert snapshot.unavailable["broken"].message.startswith("front-matter.description-missing: ")
    assert snapshot.diagnostics == (f"skill-crib: unavailable: broken: {snapshot.unavailable['broken'].message}",)
    assert snapshot.unlisted == ()
    for path in FIXTURE_LIBRARY.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            data.decode("ascii")
            assert b"\r" not in data, path


def test_the_fixture_library_is_marked_text_free() -> None:
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert "tests/fixtures/library/** -text" in attributes


def test_the_contract_says_the_skill_md_entry_is_taken_as_listed() -> None:
    text = " ".join((ROOT / "docs" / "contracts.md").read_text(encoding="utf-8").split())
    assert "its entry, as listed" in text


def test_unreadable_skill_is_described_as_a_skill_that_may_exist() -> None:
    schema = json.loads((ROOT / "contracts" / "mcp-tools.schema.json").read_text(encoding="utf-8"))
    holders = [schema["$defs"][name]["description"] for name in ("read_skill_error", "read_skill_resource_error")]
    for description in holders:
        assert "unreadable_skill: the skill may exist but cannot be served" in description
        assert "the skill exists but cannot be served" not in description


@pytest.mark.parametrize("scope", ["core", "core/a", "shared/tool", "é"])
def test_valid_scopes(scope):
    assert catalog.is_valid_scope(scope)


@pytest.mark.parametrize(
    "scope",
    ["", ".", "..", "a/", "/a", "a//b", "./a", "a/.", "a\\b", "e\u0301", "a\x00b", "\ud800", "a\u202eb"],
)
def test_invalid_scopes(scope):
    assert not catalog.is_valid_scope(scope)


def test_normalize_scopes_deduplicates_and_rejects_bad_shapes():
    assert catalog.normalize_scopes(None) is None
    assert catalog.normalize_scopes(["core", "shared/tool", "core"]) == ("core", "shared/tool")
    with pytest.raises(ValueError, match="not one string"):
        catalog.normalize_scopes("core")
    with pytest.raises(TypeError, match="must be a sequence"):
        catalog.normalize_scopes({"core": True})
    with pytest.raises(ValueError, match="must not be empty"):
        catalog.normalize_scopes([])
    with pytest.raises(TypeError, match="each scope"):
        catalog.normalize_scopes(["core", 1])
    with pytest.raises(ValueError, match="invalid scope"):
        catalog.normalize_scopes(["core", "core/"])


def test_scope_matching_is_segmented_and_filter_preserves_unlisted_ancestors(tmp_path):
    assert catalog.in_scopes("core", ("core",))
    assert catalog.in_scopes("core/a", ("core",))
    assert not catalog.in_scopes("core-extra", ("core",))
    assert not catalog.in_scopes("core-extra/a", ("core",))
    assert catalog.in_scopes("shared/tool", ("shared/tool",))
    assert not catalog.in_scopes("shared/tool-v2", ("shared/tool",))

    write_skill(tmp_path, "core/a", name="A", description="D")
    write_skill(tmp_path, "core-extra/b", name="B", description="D")
    scanned = catalog.scan(tmp_path)
    scoped = catalog.filter_snapshot(scanned, ("core",))
    assert set(scoped.skills) == {"core/a"}
    assert scoped.diagnostics == scanned.diagnostics
    assert catalog.filter_snapshot(scanned, None) is scanned

    unlisted = catalog.Snapshot(scanned.skills, scanned.unavailable, scanned.diagnostics, ("core", "outside"))
    scoped = catalog.filter_snapshot(unlisted, ("core/a",))
    assert scoped.unlisted == ("core",)
