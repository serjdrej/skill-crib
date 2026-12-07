import pytest


@pytest.fixture(autouse=True)
def isolated_state_root(tmp_path):
    """Keep tool calls and their child servers off the developer's state."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("SKILL_CRIB_HOME", str(tmp_path / "state"))
        yield
