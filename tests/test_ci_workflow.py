"""The CI workflow runs the suite and nothing else.

Implements the plan's Task 2 rules (spec, "Repository and release"). The
workflow is read as text, so the test needs no YAML parser. Each rule is a
function of the workflow text, so a second test can break the text in memory
and require that the rule's check then fails.
"""

import re
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"

SYNC_COMMAND = "uv sync --locked"
SUITE_COMMAND = "uv run python -m pytest -q -rA"

# Owner's answer to Q9: Linux on 3.12-3.15, macOS and Windows on 3.12 and 3.15.
EXPECTED_MATRIX = {
    ("ubuntu-24.04", "3.12"),
    ("ubuntu-24.04", "3.13"),
    ("ubuntu-24.04", "3.14"),
    ("ubuntu-24.04", "3.15"),
    ("macos-15", "3.12"),
    ("macos-15", "3.15"),
    ("windows-2025", "3.12"),
    ("windows-2025", "3.15"),
}


def workflow_text() -> str:
    assert WORKFLOW.is_file(), f"missing {WORKFLOW.relative_to(ROOT)}"
    return WORKFLOW.read_text(encoding="utf-8")


def code_of(text: str) -> str:
    """The workflow's lines with comments and blank lines removed."""
    lines = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        line = line.split(" #", 1)[0].rstrip()
        if line.strip():
            lines.append(line)
    return "\n".join(lines)


def run_values(code: str) -> list[str]:
    return [m.group(1).strip() for m in re.finditer(r"^\s*(?:-\s+)?run:\s*(.*)$", code, re.M)]


def step_block(code: str, action: str) -> str:
    """The `uses:` line of an action and the lines after it, up to the next step."""
    match = re.search(rf"^(\s*-\s+uses:\s*{re.escape(action)}@.*(?:\n(?!\s*-\s).*)*)", code, re.M)
    assert match, f"no step uses {action}"
    return match.group(1)


# --- the rules, each a check of the workflow text --------------------------


def check_runs_the_suite_command(text: str) -> None:
    code = code_of(text)
    assert run_values(code) == [SYNC_COMMAND, SUITE_COMMAND]
    for trigger in ("push:", "pull_request:", "workflow_dispatch:"):
        assert trigger in code, trigger
    assert "PYTHONIOENCODING" not in code
    assert "PYTHONUTF8" not in code


def check_no_step_can_hide_a_failure(text: str) -> None:
    code = code_of(text)
    assert "continue-on-error" not in code
    assert not re.search(r"^\s*(?:-\s+)?if:", code, re.M)
    assert not any("||" in value for value in run_values(code))


def check_concurrency_cancels_a_superseded_run(text: str) -> None:
    code = code_of(text)
    match = re.search(r"^concurrency:\n  group: (.*)\n  cancel-in-progress: true$", code, re.M)
    assert match, "concurrency must cancel a superseded run"
    assert "github.ref" in match.group(1)


def check_every_action_is_pinned_to_a_commit(text: str) -> None:
    uses = [line for line in code_of(text).splitlines() if re.match(r"\s*-?\s*uses:", line)]
    assert uses, "the workflow uses no action"
    for line in uses:
        assert re.search(r"uses:\s*[\w.-]+/[\w./-]+@[0-9a-f]{40}\s*$", line), line


def check_no_secret_no_write_permission_no_cache(text: str) -> None:
    code = code_of(text)
    assert "secrets" not in code
    assert "github.token" not in code
    assert re.search(r"^permissions:\n  contents: read$", code, re.M)
    assert len(re.findall(r"^\s*permissions:", code, re.M)) == 1
    assert not re.search(r":\s*write\b", code)
    for forbidden in ("upload-artifact", "actions/cache", "download-artifact", "publish", "deploy"):
        assert forbidden not in code, forbidden
    assert "enable-cache: false" in code
    assert not re.search(r"cache-python:\s*true", code)


def check_credentials_are_not_persisted(text: str) -> None:
    code = code_of(text)
    assert "persist-credentials: true" not in code
    assert "persist-credentials: false" in step_block(code, "actions/checkout")


def check_uv_is_pinned_to_a_version(text: str) -> None:
    block = step_block(code_of(text), "astral-sh/setup-uv")
    assert re.search(r'^\s*version:\s*"\d+\.\d+\.\d+"\s*$', block, re.M), "setup-uv needs a concrete semver version"


def check_the_matrix_is_the_owners_choice(text: str) -> None:
    code = code_of(text)
    cells = re.findall(r'^\s*-\s*\{\s*os:\s*(\S+?),\s*python:\s*"([\d.]+)"\s*\}\s*$', code, re.M)
    assert len(cells) == len(EXPECTED_MATRIX), cells
    assert set(cells) == EXPECTED_MATRIX
    assert "-latest" not in code


def check_the_matrix_starts_at_the_floor_the_package_claims(text: str) -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    floor = re.search(r'requires-python\s*=\s*">=(\d+\.\d+)"', pyproject)
    assert floor, "requires-python is not a simple lower bound"
    assert f'"{floor.group(1)}"' in code_of(text)


# --- the tests -------------------------------------------------------------


def test_the_workflow_exists_and_runs_the_suite_command() -> None:
    check_runs_the_suite_command(workflow_text())
    check_no_step_can_hide_a_failure(workflow_text())
    check_concurrency_cancels_a_superseded_run(workflow_text())


def test_every_action_is_pinned_to_a_commit() -> None:
    check_every_action_is_pinned_to_a_commit(workflow_text())
    check_uv_is_pinned_to_a_version(workflow_text())


def test_the_workflow_holds_no_secret_and_no_write_permission() -> None:
    check_no_secret_no_write_permission_no_cache(workflow_text())
    check_credentials_are_not_persisted(workflow_text())


def test_the_matrix_starts_at_the_floor_the_package_claims() -> None:
    check_the_matrix_starts_at_the_floor_the_package_claims(workflow_text())
    check_the_matrix_is_the_owners_choice(workflow_text())


MUTATIONS: list[tuple[str, Callable[[str], None], Callable[[str], str]]] = [
    ("collect-only", check_runs_the_suite_command, lambda t: t.replace(SUITE_COMMAND, SUITE_COMMAND + " --collect-only")),
    ("or-true", check_runs_the_suite_command, lambda t: t.replace(SUITE_COMMAND, SUITE_COMMAND + " || true")),
    ("sync-unlocked", check_runs_the_suite_command, lambda t: t.replace(SYNC_COMMAND, "uv sync")),
    ("suite-twice", check_runs_the_suite_command, lambda t: t + f"      - run: {SUITE_COMMAND}\n"),
    ("suite-removed", check_runs_the_suite_command, lambda t: t.replace(f"      - run: {SUITE_COMMAND}\n", "")),
    ("pythonutf8", check_runs_the_suite_command, lambda t: t.replace("jobs:", "env:\n  PYTHONUTF8: 1\njobs:")),
    ("continue-on-error", check_no_step_can_hide_a_failure, lambda t: t.replace(f"- run: {SUITE_COMMAND}", f"- run: {SUITE_COMMAND}\n        continue-on-error: true")),
    ("if-false", check_no_step_can_hide_a_failure, lambda t: t.replace(f"- run: {SUITE_COMMAND}", f"- if: false\n        run: {SUITE_COMMAND}")),
    ("or-in-sync", check_no_step_can_hide_a_failure, lambda t: t.replace(SYNC_COMMAND, SYNC_COMMAND + " || true")),
    ("concurrency-without-ref", check_concurrency_cancels_a_superseded_run, lambda t: t.replace("-${{ github.ref }}", "")),
    ("concurrency-no-cancel", check_concurrency_cancels_a_superseded_run, lambda t: t.replace("cancel-in-progress: true", "cancel-in-progress: false")),
    ("unpinned-action", check_every_action_is_pinned_to_a_commit, lambda t: t.replace("setup-uv@1c37ad07a6a961277cf70c0d37d6f313000f5884", "setup-uv@v10")),
    ("secrets", check_no_secret_no_write_permission_no_cache, lambda t: t.replace("enable-cache: false", "enable-cache: false\n          github-token: ${{ secrets.X }}")),
    ("github-token", check_no_secret_no_write_permission_no_cache, lambda t: t.replace("enable-cache: false", "enable-cache: false\n          github-token: ${{ github.token }}")),
    ("write-permission", check_no_secret_no_write_permission_no_cache, lambda t: t.replace("contents: read", "contents: write")),
    ("cache-enabled", check_no_secret_no_write_permission_no_cache, lambda t: t.replace("enable-cache: false", "enable-cache: true")),
    ("cache-python", check_no_secret_no_write_permission_no_cache, lambda t: t.replace("enable-cache: false", "enable-cache: false\n          cache-python: true")),
    ("persist-true", check_credentials_are_not_persisted, lambda t: t.replace("persist-credentials: false", "persist-credentials: true")),
    ("persist-absent", check_credentials_are_not_persisted, lambda t: t.replace("          persist-credentials: false\n", "")),
    ("uv-version-removed", check_uv_is_pinned_to_a_version, lambda t: t.replace('          version: "0.13.1"\n', "")),
    ("uv-version-latest", check_uv_is_pinned_to_a_version, lambda t: t.replace('version: "0.13.1"', 'version: "latest"')),
    ("matrix-drops-linux-3.14", check_the_matrix_is_the_owners_choice, lambda t: t.replace('          - { os: ubuntu-24.04, python: "3.14" }\n', "")),
    ("matrix-drops-windows", check_the_matrix_is_the_owners_choice, lambda t: re.sub(r"          - \{ os: windows-2025.*\n", "", t)),
    ("matrix-adds-cell", check_the_matrix_is_the_owners_choice, lambda t: t.replace("    steps:", '          - { os: macos-15, python: "3.13" }\n    steps:')),
    ("matrix-latest-label", check_the_matrix_is_the_owners_choice, lambda t: t.replace("macos-15", "macos-latest")),
    ("floor-dropped", check_the_matrix_starts_at_the_floor_the_package_claims, lambda t: t.replace('"3.12"', '"3.13"')),
]


@pytest.mark.parametrize(("name", "check", "mutate"), MUTATIONS, ids=[m[0] for m in MUTATIONS])
def test_a_check_fails_when_its_rule_is_broken(name: str, check: Callable[[str], None], mutate: Callable[[str], str]) -> None:
    original = workflow_text()
    check(original)
    broken = mutate(original)
    assert broken != original, f"mutation {name} changed nothing"
    with pytest.raises(AssertionError):
        check(broken)
