"""Build fixture libraries at run time, and probe what the file system can do.

Fixtures whose bytes matter are built into a test's ``tmp_path``. A probe never
raises, creates its scratch files in a fresh subdirectory of the directory it is
given, and removes them before it returns.
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path


def write_skill(
    root: Path,
    relative: str,
    *,
    name: str = "…",
    description: str = "…",
    body: str = "# Title\n",
    raw: bytes | None = None,
    resources: dict[str, bytes] | None = None,
) -> Path:
    """Write the skill directory ``root/relative`` and return its ``SKILL.md`` path.

    With ``raw`` the ``SKILL.md`` holds exactly those bytes; otherwise it is built
    from ``name``, ``description`` and ``body`` as UTF-8 with LF line ends.
    ``resources`` maps a path relative to the skill directory to its bytes.
    """
    _refuse_escaping(relative)
    skill_dir = root / relative
    skill_dir.mkdir(parents=True, exist_ok=True)
    if raw is None:
        raw = f"---\nname: {name}\ndescription: {description}\n---\n{body}".encode()
    skill_md = skill_dir / "SKILL.md"
    # "xb" fails loudly when case or normalisation merged two skill directories.
    with open(skill_md, "xb") as handle:
        handle.write(raw)
    for resource, content in dict(resources or {}).items():
        _refuse_escaping(resource)
        target = skill_dir / resource
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return skill_md


def _refuse_escaping(relative: str) -> None:
    """Refuse an absolute path or one with a ``..`` part."""
    parts = relative.replace("\\", "/").split("/")
    if (
        Path(relative).is_absolute()
        or relative.startswith(("/", "\\"))
        or ".." in parts
        or (len(relative) > 1 and relative[1] == ":")
    ):
        raise ValueError(f"not a plain relative path: {relative!r}")


def _probe(directory: Path, check: Callable[[Path], bool]) -> bool:
    """Run ``check`` in a scratch subdirectory of ``directory``; never raise."""
    scratch: Path | None = None
    try:
        scratch = Path(tempfile.mkdtemp(prefix="probe-", dir=directory))
        return bool(check(scratch))
    except Exception:
        return False
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


def file_system_is_case_sensitive(directory: Path) -> bool:
    def check(scratch: Path) -> bool:
        (scratch / "Case").write_bytes(b"")
        return not (scratch / "case").exists()

    return _probe(directory, check)


def file_system_keeps_nfd(directory: Path) -> bool:
    """True when a name written in NFD is listed back unchanged."""

    def check(scratch: Path) -> bool:
        nfd = unicodedata.normalize("NFD", "é")
        (scratch / nfd).write_bytes(b"")
        return os.listdir(scratch) == [nfd]

    return _probe(directory, check)


def two_normalisation_forms_coexist(directory: Path) -> bool:
    """True when an NFC name and an NFD name of one word are two entries.

    False where the file system looks names up without regard to normalisation
    (APFS), even though it may keep the NFD spelling.
    """

    def check(scratch: Path) -> bool:
        for form in ("NFC", "NFD"):
            (scratch / unicodedata.normalize(form, "é")).write_bytes(b"")
        return len(os.listdir(scratch)) == 2

    return _probe(directory, check)


def make_symlink(link: Path, target: Path, *, directory: bool) -> None:
    """Make a symlink; on Windows the kind of target must be said."""
    os.symlink(target, link, target_is_directory=directory)


def can_make_symlinks(directory: Path) -> bool:
    def check(scratch: Path) -> bool:
        (scratch / "target").write_bytes(b"")
        (scratch / "dir").mkdir()
        make_symlink(scratch / "link", scratch / "target", directory=False)
        make_symlink(scratch / "dirlink", scratch / "dir", directory=True)
        return (scratch / "link").is_symlink() and (scratch / "dirlink").is_symlink()

    return _probe(directory, check)


def can_make_non_utf8_names(directory: Path) -> bool:
    """True when a file name that is not valid UTF-8 can be created. POSIX only."""
    if sys.platform == "win32":
        return False

    def check(scratch: Path) -> bool:
        name = os.path.join(os.fsencode(scratch), b"\xff-name")
        with open(name, "wb"):
            pass
        return os.path.exists(name)

    return _probe(directory, check)


_UNSAFE_FOR_CMD = '&|^<>%"'


def make_junction(link: Path, target: Path) -> None:
    """Make a directory junction ``link`` to ``target``. Windows only.

    ``mklink`` is a ``cmd`` built-in, so ``cmd`` parses the paths: any character
    it treats as syntax is refused before the call rather than escaped.
    """
    if sys.platform != "win32":
        raise OSError("directory junctions exist on Windows only")
    for path in (link, target):
        if any(char in str(path) for char in _UNSAFE_FOR_CMD):
            raise ValueError(f"path has a character cmd would interpret: {path}")
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        check=True,
        capture_output=True,
    )


def can_make_junctions(directory: Path) -> bool:
    if sys.platform != "win32":
        return False

    def check(scratch: Path) -> bool:
        (scratch / "target").mkdir()
        make_junction(scratch / "link", scratch / "target")
        found = os.path.isjunction(scratch / "link")
        os.rmdir(scratch / "link")  # remove the junction itself first
        return found

    return _probe(directory, check)


@contextmanager
def denied_reading(path: Path) -> Iterator[None]:
    """Remove all permissions from ``path``; always restore them. POSIX only."""
    original = stat.S_IMODE(path.stat().st_mode)
    path.chmod(0o000)
    try:
        yield
    finally:
        path.chmod(original)


def can_deny_reading(directory: Path) -> bool:
    """True when removing permissions stops this process reading a file and
    listing a directory. POSIX, not root."""
    if sys.platform == "win32" or os.geteuid() == 0:
        return False

    def check(scratch: Path) -> bool:
        file = scratch / "denied"
        file.write_bytes(b"x")
        folder = scratch / "denied-dir"
        folder.mkdir()
        denied = 0
        with denied_reading(file):
            try:
                file.read_bytes()
            except PermissionError:
                denied += 1
        with denied_reading(folder):
            try:
                os.listdir(folder)
            except PermissionError:
                denied += 1
        return denied == 2

    return _probe(directory, check)
