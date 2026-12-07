"""Where the moved files live: the package carries the rules module and the Unicode table.

Implements the spec, "Repository and release", What travels.
"""

import hashlib
import importlib
import importlib.resources
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOVED = ["rules.py", "unicode_scripts.py", "LICENSE-UNICODE.txt"]
# The SHA-256 of license.txt that tools/generate_unicode_scripts.py verifies.
LICENSE_SHA256 = "e7a93b009565cfce55919a381437ac4db883e9da2126fa28b91d12732bc53d96"


def test_the_rules_module_is_the_packages():
    module = importlib.import_module("skill_crib.rules")
    package_dir = importlib.import_module("skill_crib").__file__
    assert Path(module.__file__).resolve().parent == Path(package_dir).resolve().parent


def test_there_is_one_copy_of_each_moved_file():
    for name in MOVED:
        assert not (ROOT / "contracts" / name).exists(), f"contracts/{name} still exists"
        assert (ROOT / "src" / "skill_crib" / name).is_file(), f"src/skill_crib/{name} is missing"


def test_the_licence_travels_with_the_table():
    data = importlib.resources.files("skill_crib").joinpath("LICENSE-UNICODE.txt").read_bytes()
    assert hashlib.sha256(data).hexdigest() == LICENSE_SHA256


def test_gitattributes_names_the_moved_files():
    lines = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
    rules = [line.strip() for line in lines if line.strip() and not line.startswith("#")]
    assert "src/skill_crib/LICENSE-UNICODE.txt -text" in rules
    assert "src/skill_crib/unicode_scripts.py text eol=lf" in rules
    # Stage 1, Task 4: the one contracts/ file whose bytes a test compares with a generator's output.
    assert "contracts/mcp-input-schemas.json text eol=lf" in rules
    # Stage 1, Task 11: the embedded copy of those schemas, compared with its generator's output.
    assert "src/skill_crib/input_schemas.py text eol=lf" in rules
    assert [line for line in rules if line.startswith("contracts/")] == ["contracts/mcp-input-schemas.json text eol=lf"]


# Every file a generator writes and a test compares byte for byte (or by hash) with that
# output. Each must be pinned by .gitattributes (eol=lf, or -text), or a checkout with
# core.autocrlf=true changes its bytes.
BYTE_COMPARED_GENERATED_FILES = (
    "src/skill_crib/LICENSE-UNICODE.txt",
    "src/skill_crib/unicode_scripts.py",
    "contracts/mcp-input-schemas.json",
    "src/skill_crib/input_schemas.py",
)


def test_every_byte_compared_generated_file_is_pinned_by_gitattributes():
    lines = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
    pinned = {}
    for line in lines:
        if line.strip() and not line.startswith("#"):
            path, *attributes = line.split()
            pinned[path] = attributes
    for path in BYTE_COMPARED_GENERATED_FILES:
        assert (ROOT / path).is_file(), path
        attributes = pinned.get(path)
        assert attributes is not None, f"{path} has no .gitattributes entry"
        assert "eol=lf" in attributes or "-text" in attributes, f"{path}: {attributes}"
    # Every tools/generate_*.py is accounted for: the list above names what each writes.
    assert sorted(p.name for p in (ROOT / "tools").glob("generate_*.py")) == [
        "generate_advertised_input_schemas.py",
        "generate_input_schemas.py",
        "generate_unicode_scripts.py",
    ]
