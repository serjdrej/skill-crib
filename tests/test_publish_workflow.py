"""The publish workflow releases only the public repository through PyPI OIDC."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "publish.yml"

CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_UV = "astral-sh/setup-uv@1c37ad07a6a961277cf70c0d37d6f313000f5884"
PUBLISH_COMMAND = "uv publish --trusted-publishing always dist/*"


def workflow_text() -> str:
    assert WORKFLOW.is_file(), f"missing {WORKFLOW.relative_to(ROOT)}"
    return WORKFLOW.read_text(encoding="utf-8")


def workflow_data() -> dict:
    data = yaml.safe_load(workflow_text())
    assert isinstance(data, dict)
    return data


def publish_job() -> dict:
    jobs = workflow_data()["jobs"]
    assert set(jobs) == {"publish"}
    return jobs["publish"]


def steps() -> list[dict]:
    return publish_job()["steps"]


def run_blocks() -> list[str]:
    return [step["run"] for step in steps() if "run" in step]


def run_block_containing(needle: str) -> str:
    blocks = [block for block in run_blocks() if needle in block]
    assert len(blocks) == 1, needle
    return blocks[0]


def test_name_and_triggers() -> None:
    data = workflow_data()
    assert data["name"] == "publish"
    assert data[True] == {"release": {"types": ["published"]}, "workflow_dispatch": None}


def test_publish_job_permissions_environment_and_repository_guard() -> None:
    data = workflow_data()
    job = publish_job()
    assert data["permissions"] == {"contents": "read"}
    assert job["permissions"] == {"id-token": "write", "contents": "read"}
    assert job["if"] == "github.repository == 'serjdrej/skill-crib'"
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["environment"] == {"name": "pypi", "url": "https://pypi.org/p/skill-crib"}


def test_actions_are_the_two_pinned_hardened_actions() -> None:
    all_steps = steps()
    uses = [step["uses"] for step in all_steps if "uses" in step]
    assert uses == [CHECKOUT, SETUP_UV]
    for use in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", use), use

    checkout, setup_uv = all_steps[0], all_steps[1]
    assert checkout["with"] == {"persist-credentials": False}
    assert setup_uv["with"] == {"version": "0.13.1", "python-version": "3.13", "enable-cache": False}
    assert re.fullmatch(r"\d+\.\d+\.\d+", setup_uv["with"]["version"])


def test_lock_build_and_oidc_publish_steps_carry_no_token() -> None:
    assert "uv lock --check --offline" in run_blocks()
    assert "uv build --sdist --wheel --out-dir dist" in run_blocks()
    publish_steps = [step for step in steps() if step.get("run") == PUBLISH_COMMAND]
    assert len(publish_steps) == 1
    assert publish_steps[0]["name"] == "Publish to PyPI"

    text = workflow_text()
    assert "uv publish --trusted-publishing always" in text
    for forbidden in ("secrets.", "UV_PUBLISH_TOKEN", "PYPI_API_TOKEN"):
        assert forbidden not in text, forbidden


def test_version_guard_compares_project_init_and_release_tag() -> None:
    block = run_block_containing("tomllib")
    assert block.startswith("uv run --no-project python -c ")
    for needle in (
        "pyproject.toml",
        "src/skill_crib/__init__.py",
        "__version__",
        "GITHUB_EVENT_NAME",
        "GITHUB_REF_NAME",
        '"v"+v',
    ):
        assert needle in block, needle


def test_archive_guard_checks_counts_cleanliness_and_embed_module() -> None:
    block = run_block_containing("tarfile")
    assert block.startswith("uv run --no-project python - <<'PY'\n")
    for needle in (
        "zipfile",
        'dist.glob("*.tar.gz")',
        'dist.glob("*.whl")',
        "len(sdists) != 1",
        "len(wheels) != 1",
        '".dev"',
        '".git"',
        '".uv-cache"',
        '".uv-tmp"',
        '"AGENTS.md"',
        "pathlib.PurePosixPath",
        '"skill_crib/embed.py"',
    ):
        assert needle in block, needle
