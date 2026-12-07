"""Tests of the fixture-library builder (plan, Stage 1, Task 5).

A test that needs a capability the system lacks is skipped and names the probe.
"""

import os
import sys
from pathlib import Path

import pytest
from library_builder import (
    can_deny_reading,
    can_make_junctions,
    can_make_non_utf8_names,
    can_make_symlinks,
    denied_reading,
    file_system_is_case_sensitive,
    file_system_keeps_nfd,
    make_junction,
    make_symlink,
    two_normalisation_forms_coexist,
    write_skill,
)

PROBES = [
    file_system_is_case_sensitive,
    file_system_keeps_nfd,
    two_normalisation_forms_coexist,
    can_make_symlinks,
    can_make_junctions,
    can_make_non_utf8_names,
    can_deny_reading,
]


def test_write_skill_refuses_to_overwrite(tmp_path: Path) -> None:
    write_skill(tmp_path, "s", raw=b"first")
    with pytest.raises(FileExistsError):
        write_skill(tmp_path, "s", raw=b"second")
    assert (tmp_path / "s" / "SKILL.md").read_bytes() == b"first"


@pytest.mark.parametrize("relative", ["../x", "a/../../x", "/abs", "\\abs", "C:/x"])
def test_write_skill_refuses_an_escaping_path(relative: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        write_skill(tmp_path, relative)
    with pytest.raises(ValueError):
        write_skill(tmp_path, "ok", resources={relative: b""})


def test_make_symlink_makes_file_and_directory_links(tmp_path: Path) -> None:
    if not can_make_symlinks(tmp_path):
        pytest.skip("needs the probe can_make_symlinks")
    (tmp_path / "f").write_bytes(b"x")
    (tmp_path / "d").mkdir()
    make_symlink(tmp_path / "fl", tmp_path / "f", directory=False)
    make_symlink(tmp_path / "dl", tmp_path / "d", directory=True)
    assert (tmp_path / "fl").read_bytes() == b"x"
    assert (tmp_path / "dl").is_dir()


def test_denied_reading_restores_the_mode(tmp_path: Path) -> None:
    if not can_deny_reading(tmp_path):
        pytest.skip("needs the probe can_deny_reading (POSIX, not root)")
    file = tmp_path / "f"
    file.write_bytes(b"x")
    before = file.stat().st_mode
    with pytest.raises(RuntimeError):
        with denied_reading(file):
            with pytest.raises(PermissionError):
                file.read_bytes()
            raise RuntimeError
    assert file.stat().st_mode == before
    assert file.read_bytes() == b"x"


def test_make_junction_refuses_characters_cmd_interprets(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("applies on Windows only")
    with pytest.raises(ValueError):
        make_junction(tmp_path / "a&b", tmp_path)


def test_the_probes_give_the_known_answer_on_ci(tmp_path: Path) -> None:
    if not os.environ.get("CI"):
        pytest.skip("runs only where the environment variable CI is set")
    if sys.platform == "linux":
        expected = {
            file_system_is_case_sensitive: True,
            file_system_keeps_nfd: True,
            two_normalisation_forms_coexist: True,
            can_make_symlinks: True,
            can_deny_reading: os.geteuid() != 0,
        }
    elif sys.platform == "darwin":
        expected = {
            file_system_is_case_sensitive: False,
            file_system_keeps_nfd: True,
            two_normalisation_forms_coexist: False,
            can_make_symlinks: True,
            can_deny_reading: True,
        }
    elif sys.platform == "win32":
        expected = {
            file_system_is_case_sensitive: False,
            two_normalisation_forms_coexist: True,
            can_make_junctions: True,
            can_make_symlinks: True,
        }
    else:
        pytest.skip(f"no known answers for {sys.platform}")
    for probe, answer in expected.items():
        assert probe(tmp_path) is answer, probe.__name__


def test_write_skill_writes_exactly_the_raw_bytes(tmp_path: Path) -> None:
    raw = b"\xef\xbb\xbf---\r\nname: x\r\n---\r\n\xff\xfe not text \x00\r\n"
    skill_md = write_skill(tmp_path, "a/b", raw=raw)
    assert skill_md == tmp_path / "a" / "b" / "SKILL.md"
    assert skill_md.read_bytes() == raw


def test_write_skill_builds_front_matter_and_resources(tmp_path: Path) -> None:
    skill_md = write_skill(
        tmp_path,
        "s",
        name="alpha",
        description="does a thing",
        body="# Alpha\n",
        resources={"refs/one.bin": b"\x00\x01", "two.txt": b"2"},
    )
    assert skill_md.read_bytes() == (
        b"---\nname: alpha\ndescription: does a thing\n---\n# Alpha\n"
    )
    assert (tmp_path / "s" / "refs" / "one.bin").read_bytes() == b"\x00\x01"
    assert (tmp_path / "s" / "two.txt").read_bytes() == b"2"


def test_write_skill_resources_are_not_shared_between_calls(tmp_path: Path) -> None:
    write_skill(tmp_path, "one")
    write_skill(tmp_path, "two")
    assert sorted(p.name for p in (tmp_path / "one").iterdir()) == ["SKILL.md"]
    assert sorted(p.name for p in (tmp_path / "two").iterdir()) == ["SKILL.md"]


@pytest.mark.parametrize("probe", PROBES, ids=lambda p: p.__name__)
def test_the_probes_answer_without_raising(probe, tmp_path: Path) -> None:
    answer = probe(tmp_path)
    assert isinstance(answer, bool)
    assert list(tmp_path.iterdir()) == []  # a probe cleans up what it creates


def test_the_junction_probe_is_false_off_windows(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("applies off Windows only")
    assert can_make_junctions(tmp_path) is False


def test_the_deny_reading_probe_is_false_on_windows(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("applies on Windows only")
    assert can_deny_reading(tmp_path) is False


def test_make_junction_makes_a_junction(tmp_path: Path) -> None:
    if not can_make_junctions(tmp_path):
        pytest.skip("needs the probe can_make_junctions (Windows only)")
    target = tmp_path / "target"
    target.mkdir()
    (target / "f.txt").write_bytes(b"x")
    link = tmp_path / "link"
    make_junction(link, target)
    assert os.path.isjunction(link)
    assert (link / "f.txt").read_bytes() == b"x"
    os.rmdir(link)  # removes the junction, not the target's contents
    assert (target / "f.txt").exists()
