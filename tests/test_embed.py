"""Contract tests for the versioned embedding facade."""

import builtins
import json
import os
import shutil
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from library_builder import write_skill

from skill_crib import catalog, embed, index, lexicon, resources, search, state, tools
from skill_crib.embed import EMBED_API_VERSION, EmbedInvalidParams, SkillLibrary, ToolCallResult, ToolSpec
from skill_crib.input_schemas import INPUT_SCHEMAS


def make_library(root: Path) -> Path:
    write_skill(
        root,
        "alpha",
        name="Alpha",
        description="Alpha guide",
        body="# Alpha\n\nAlpha body.\n",
        resources={"notes.txt": b"plain notes\n", "guide.md": b"# Guide\n\nGuide text.\n"},
    )
    write_skill(root, "beta", name="Beta", description="Beta guide", body="# Beta\n\nBeta body.\n")
    return root


@pytest.fixture
def library(tmp_path: Path) -> Path:
    return make_library(tmp_path / "library")


def call(library: SkillLibrary, name: str, arguments: dict) -> dict:
    result = library.call_tool(name, arguments)
    assert isinstance(result, ToolCallResult)
    assert not result.is_error, result.payload
    assert result.text == json.dumps(result.payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    assert json.loads(result.text) == result.payload
    return result.payload


def test_embed_api_version_and_exports() -> None:
    assert EMBED_API_VERSION == 1
    assert embed.__all__ == ["EMBED_API_VERSION", "EmbedInvalidParams", "SkillLibrary", "ToolCallResult", "ToolSpec"]


def test_default_tool_specs_are_canonical_and_defensively_copied(library: Path) -> None:
    library_api = SkillLibrary(library)
    specs = library_api.tool_specs()
    assert [spec.canonical_name for spec in specs] == ["search_skills", "read_skill", "read_skill_resource"]
    assert [spec.name for spec in specs] == ["search_skills", "read_skill", "read_skill_resource"]
    assert all(isinstance(spec, ToolSpec) for spec in specs)
    for spec in specs:
        assert spec.input_schema == INPUT_SCHEMAS[spec.canonical_name]
        assert spec.annotations == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
            "title": spec.title,
        }
    before = json.dumps(specs[0].input_schema, sort_keys=True)
    specs[0].input_schema["properties"]["query"]["description"] = "mutated"
    specs[0].annotations["readOnlyHint"] = False
    fresh = library_api.tool_specs()
    assert json.dumps(fresh[0].input_schema, sort_keys=True) == before
    assert fresh[0].annotations["readOnlyHint"] is True


def test_tool_name_substitution_is_one_pass_in_descriptions_and_schema(library: Path) -> None:
    library_api = SkillLibrary(
        library,
        tool_names={
            "search_skills": "find_skill",
            "read_skill": "open_skill",
            "read_skill_resource": "open_file",
        },
        tool_descriptions={"read_skill": "custom verbatim search_skills read_skill_resource"},
        tool_titles={"read_skill": "Open One"},
    )
    specs = {spec.canonical_name: spec for spec in library_api.tool_specs()}
    assert specs["search_skills"].name == "find_skill"
    assert specs["read_skill"].name == "open_skill"
    assert specs["read_skill_resource"].name == "open_file"
    assert specs["read_skill"].description == "custom verbatim search_skills read_skill_resource"
    assert specs["read_skill"].title == specs["read_skill"].annotations["title"] == "Open One"
    assert "exactly as find_skill returned it" in specs["read_skill"].input_schema["properties"]["skill_id"]["description"]
    assert "as open_skill lists it" in specs["read_skill_resource"].description
    assert "exactly as find_skill returned it" in specs["read_skill_resource"].input_schema["properties"]["skill_id"]["description"]
    assert "read_skill_resource" not in specs["read_skill_resource"].description


def test_tool_name_substitution_of_permuted_names_does_not_substitute_twice(library: Path) -> None:
    library_api = SkillLibrary(
        library,
        tool_names={"search_skills": "read_skill", "read_skill": "search_skills"},
    )
    specs = {spec.canonical_name: spec for spec in library_api.tool_specs()}
    assert "id read_skill returned" in specs["read_skill"].description
    assert "as search_skills lists it" in specs["read_skill_resource"].description


def test_call_tool_uses_only_public_names_and_fixed_invalid_params(library: Path) -> None:
    library_api = SkillLibrary(library, tool_names={"search_skills": "find_skill"})
    assert call(library_api, "find_skill", {"query": "alpha"})["skills"][0]["id"] == "alpha"
    with pytest.raises(EmbedInvalidParams) as unknown:
        library_api.call_tool("search_skills", {"query": "alpha"})
    assert unknown.value.message == str(unknown.value) == tools.UNKNOWN_TOOL_MESSAGE
    with pytest.raises(EmbedInvalidParams) as invalid:
        library_api.call_tool("find_skill", {"query": "alpha", "extra": "echo nothing"})
    assert invalid.value.message == str(invalid.value) == tools.INVALID_PARAMS_MESSAGE


def test_internal_error_names_the_public_tool_and_logs_neutrally(library: Path, monkeypatch, capsys) -> None:
    lines = []
    library_api = SkillLibrary(library, immutable=True, tool_names={"search_skills": "find_skill"}, log_line=lines.append)

    def broken(*args, **kwargs):
        raise RuntimeError("private detail")

    monkeypatch.setattr(embed.catalog, "scan", broken)
    library_api.refresh()
    result = library_api.call_tool("find_skill", {"query": "alpha"})
    assert result.is_error and result.payload["code"] == "internal_error"
    assert result.payload["message"].startswith("The find_skill call failed with an unexpected RuntimeError")
    assert lines == ["the find_skill call failed with an unexpected RuntimeError"]
    assert capsys.readouterr().err == ""


def test_surrogate_skill_root_becomes_internal_error_instead_of_escaping(library: Path, monkeypatch) -> None:
    library_api = SkillLibrary(library, immutable=True, expose_skill_root=True)
    skill = catalog.scan(library, target_skill_id="alpha").skills["alpha"]
    surrogate_skill = replace(skill, directory=Path("\udc80"))
    monkeypatch.setattr(
        library_api,
        "_read_skill_parts",
        lambda skill_id: (surrogate_skill, surrogate_skill.text, True),
    )
    monkeypatch.setattr(
        library_api,
        "_listing_for",
        lambda skill, cache_listing: resources.Listing((), 0, ()),
    )
    result = library_api.call_tool("read_skill", {"skill_id": "alpha"})
    assert result.is_error and result.payload["code"] == "internal_error"
    result.text.encode("utf-8")


def test_unserializable_payload_becomes_internal_error_instead_of_escaping(library: Path, monkeypatch) -> None:
    library_api = SkillLibrary(library, immutable=True)
    monkeypatch.setattr(library_api, "_search_payload", lambda arguments: {"unserializable": object()})
    result = library_api.call_tool("search_skills", {"query": "alpha"})
    assert result.is_error and result.payload["code"] == "internal_error"
    result.text.encode("utf-8")


def test_log_line_none_never_writes_stderr_and_a_throwing_logger_is_ignored(
    library: Path, monkeypatch, capsys
) -> None:
    library_api = SkillLibrary(library, immutable=True)

    def broken(*args, **kwargs):
        raise RuntimeError("private detail")

    monkeypatch.setattr(embed.catalog, "scan", broken)
    library_api.refresh()
    result = library_api.call_tool("search_skills", {"query": "alpha"})
    assert result.is_error and result.payload["code"] == "internal_error"
    assert capsys.readouterr().err == ""

    def throwing(_line: str) -> None:
        raise RuntimeError("logger failed")

    noisy = SkillLibrary(library, immutable=True, log_line=throwing)
    monkeypatch.setattr(embed.catalog, "scan", broken)
    noisy.refresh()
    assert noisy.call_tool("search_skills", {"query": "alpha"}).payload["code"] == "internal_error"
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"immutable": True, "index_mode": "state"}, ValueError),
        ({"aliases": {"alpha": ["x"]}, "index_mode": "state"}, ValueError),
        ({"state_root": "state", "index_mode": "memory"}, ValueError),
        ({"max_resource_bytes": 0}, ValueError),
        ({"max_resource_bytes": True}, ValueError),
        ({"index_mode": "other"}, ValueError),
        ({"immutable": 1}, TypeError),
        ({"expose_skill_root": 1}, TypeError),
        ({"tool_names": {"unknown": "x"}}, ValueError),
        ({"tool_names": {"search_skills": "same", "read_skill": "same"}}, ValueError),
        ({"tool_names": {"search_skills": "has space"}}, ValueError),
        ({"tool_names": {"search_skills": "bad\nname"}}, ValueError),
        ({"tool_descriptions": {"unknown": "x"}}, ValueError),
        ({"tool_titles": {"read_skill": ""}}, ValueError),
        ({"log_line": 1}, TypeError),
    ],
)
def test_invalid_constructor_combinations_fail_fast(library: Path, kwargs: dict, error: type[Exception]) -> None:
    with pytest.raises(error):
        SkillLibrary(library, **kwargs)


@pytest.mark.parametrize("root", ["", 0, b"bytes"])
def test_invalid_root_fails_fast(root) -> None:
    with pytest.raises((TypeError, ValueError)):
        SkillLibrary(root)


def test_multiline_tool_descriptions_are_accepted_verbatim(library: Path) -> None:
    description = "Line 1\n\tLine 2"
    library_api = SkillLibrary(library, tool_descriptions={"search_skills": description})
    spec = next(spec for spec in library_api.tool_specs() if spec.canonical_name == "search_skills")
    assert spec.description == description


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tool_titles", "   "),
        ("tool_titles", "\n"),
        ("tool_titles", "line\u2028separator"),
        ("tool_titles", "paragraph\u2029separator"),
        ("tool_descriptions", "contains\x00nul"),
        ("tool_descriptions", "contains\rcontrol"),
        ("tool_descriptions", "contains\u200bformat"),
        ("tool_descriptions", "   "),
    ],
)
def test_text_override_validation_rejects_whitespace_and_controls(library: Path, field: str, value: str) -> None:
    with pytest.raises(ValueError):
        SkillLibrary(library, **{field: {"search_skills": value}})


@pytest.mark.parametrize(
    "selection",
    ["ru", b"ru", ["./ru.json"], [Path("ru.json")], ["relative.json"], ["not-a-tag!"]],
    ids=["bare-string", "bare-bytes", "relative-slash", "relative-path", "relative-json", "bad-tag"],
)
def test_lexicon_selection_validation(library: Path, selection) -> None:
    with pytest.raises((TypeError, ValueError)):
        SkillLibrary(library, lexicons=selection)


def test_lexicon_tags_and_absolute_custom_pack_are_supported(library: Path, tmp_path: Path) -> None:
    for selections in ((), ("en",), ("ru",)):
        assert call(SkillLibrary(library, lexicons=selections), "search_skills", {"query": "alpha"})["skills"]
    pack = tmp_path / "ru.json"
    pack.write_bytes((Path(embed.__file__).parent / "lexicons" / "ru.json").read_bytes())
    assert call(SkillLibrary(library, lexicons=(pack,)), "search_skills", {"query": "alpha"})["skills"]


def test_aliases_rank_search_and_are_frozen_at_construction(library: Path) -> None:
    phrases = ["needlephrase"]
    aliases = {"beta": phrases}
    library_api = SkillLibrary(library, aliases=aliases)
    aliases["beta"].append("mutated")
    aliases["alpha"] = ["mutated"]
    found = call(library_api, "search_skills", {"query": "needlephrase"})["skills"]
    assert [skill["id"] for skill in found] == ["beta"]
    phrases[:] = ["mutated"]
    assert [skill["id"] for skill in call(library_api, "search_skills", {"query": "needlephrase"})["skills"]] == ["beta"]


@pytest.mark.parametrize(
    "aliases",
    [
        {"beta": []},
        {"beta": ["x", "x"]},
        {"beta": [""]},
        {"beta": "x"},
        {"Beta": ["x"], "beta": ["y"]},
        {"e\u0301": ["x"]},
        {"beta": ["\ud800"]},
    ],
)
def test_invalid_aliases_are_refused_at_construction(library: Path, aliases: dict) -> None:
    with pytest.raises(ValueError):
        SkillLibrary(library, aliases=aliases)


def test_memory_mode_never_constructs_library_state(library: Path, monkeypatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("default state resolution was used")

    monkeypatch.setattr(state, "resolve_state_root", forbidden)
    monkeypatch.setattr(search, "resolve_state_root", forbidden)
    monkeypatch.setattr(search, "LibraryState", forbidden)
    monkeypatch.setattr(index, "LibraryState", forbidden)
    library_api = SkillLibrary(library, immutable=True)
    assert call(library_api, "search_skills", {"query": "alpha"})["skills"]
    assert call(library_api, "read_skill", {"skill_id": "alpha"})["id"] == "alpha"
    assert library_api.startup_diagnostics() == ()


def test_immutable_search_and_repeated_read_have_no_file_system_access(library: Path, monkeypatch) -> None:
    library_api = SkillLibrary(library, immutable=True)
    assert call(library_api, "read_skill", {"skill_id": "alpha"})["id"] == "alpha"

    def refuse_scandir(*args, **kwargs):
        raise AssertionError("file system scan after warm-up")

    def refuse_open(*args, **kwargs):
        raise AssertionError("file open after warm-up")

    monkeypatch.setattr(os, "scandir", refuse_scandir)
    monkeypatch.setattr(builtins, "open", refuse_open)
    assert call(library_api, "search_skills", {"query": "alpha"})["skills"]
    assert call(library_api, "read_skill", {"skill_id": "alpha"})["id"] == "alpha"


def test_immutable_resource_reads_still_use_the_disk_and_containment(library: Path, monkeypatch) -> None:
    library_api = SkillLibrary(library, immutable=True)
    resource = library / "alpha" / "notes.txt"
    resource.write_bytes(b"changed after warm-up")
    assert call(
        library_api, "read_skill_resource", {"skill_id": "alpha", "relative_path": "notes.txt"}
    )["content"] == "changed after warm-up"
    result = library_api.call_tool(
        "read_skill_resource", {"skill_id": "alpha", "relative_path": "../beta/SKILL.md"}
    )
    assert result.is_error and result.payload["code"] == "resource_outside_skill"


def test_refresh_rebuilds_the_immutable_cache(library: Path) -> None:
    library_api = SkillLibrary(library, immutable=True)
    assert call(library_api, "search_skills", {"query": "gamma"})["skills"] == []
    write_skill(library, "gamma", name="Gamma", description="gamma added")
    assert call(library_api, "search_skills", {"query": "gamma"})["skills"] == []
    library_api.refresh()
    assert call(library_api, "search_skills", {"query": "gamma"})["skills"][0]["id"] == "gamma"


def test_refresh_immediately_rebuilds_the_immutable_snapshot(library: Path, monkeypatch) -> None:
    library_api = SkillLibrary(library, immutable=True)
    library_api.refresh()
    skill_md = library / "alpha" / "SKILL.md"
    skill_md.write_bytes(skill_md.read_bytes().replace(b"Alpha body.", b"changedafterrefresh"))
    assert call(library_api, "search_skills", {"query": "changedafterrefresh"})["skills"] == []

    def refuse_scandir(*args, **kwargs):
        raise AssertionError("file system scan after immutable refresh")

    def refuse_open(*args, **kwargs):
        raise AssertionError("file open after immutable refresh")

    monkeypatch.setattr(os, "scandir", refuse_scandir)
    monkeypatch.setattr(builtins, "open", refuse_open)
    assert call(library_api, "search_skills", {"query": "alpha"})["skills"][0]["id"] == "alpha"


def test_live_memory_mode_hot_reloads_added_removed_and_edited_skills(library: Path) -> None:
    library_api = SkillLibrary(library)
    write_skill(library, "gamma", name="Gamma", description="uniquehotword")
    assert call(library_api, "search_skills", {"query": "uniquehotword"})["skills"][0]["id"] == "gamma"
    skill = library / "gamma" / "SKILL.md"
    skill.write_bytes(skill.read_bytes().replace(b"uniquehotword", b"otherhotword"))
    assert call(library_api, "search_skills", {"query": "otherhotword"})["skills"][0]["id"] == "gamma"
    shutil.rmtree(library / "gamma")
    assert call(library_api, "search_skills", {"query": "otherhotword"})["skills"] == []


def test_live_memory_mode_does_not_reparse_when_the_fingerprint_is_unchanged(library: Path, monkeypatch) -> None:
    library_api = SkillLibrary(library)
    assert call(library_api, "search_skills", {"query": "alpha"})["skills"]
    real_scan = embed.catalog.scan
    calls = 0

    def counting_scan(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(embed.catalog, "scan", counting_scan)
    assert call(library_api, "search_skills", {"query": "alpha"})["skills"]
    assert calls == 0


def test_startup_diagnostics_raises_memory_fatal_error(library: Path, monkeypatch) -> None:
    library_api = SkillLibrary(library, immutable=True)

    def broken(*args, **kwargs):
        raise RuntimeError("catalog construction failed")

    monkeypatch.setattr(embed.catalog, "scan", broken)
    library_api.refresh()
    with pytest.raises(RuntimeError, match="catalog construction failed"):
        library_api.startup_diagnostics()


def test_live_memory_mode_does_not_cache_transient_fatal_errors(library: Path, monkeypatch) -> None:
    library_api = SkillLibrary(library)
    real_scan = embed.catalog.scan
    failing = True

    def sometimes_broken(*args, **kwargs):
        if failing:
            raise RuntimeError("transient scan failure")
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(embed.catalog, "scan", sometimes_broken)
    result = library_api.call_tool("search_skills", {"query": "alpha"})
    assert result.is_error and result.payload["code"] == "internal_error"

    failing = False
    assert call(library_api, "search_skills", {"query": "alpha"})["skills"][0]["id"] == "alpha"


def test_live_memory_mode_mode_change_invalidates_the_fingerprint(library: Path, monkeypatch) -> None:
    library_api = SkillLibrary(library)
    assert call(library_api, "search_skills", {"query": "alpha"})["skills"]
    real_scan = embed.catalog.scan
    calls = 0

    def counting_scan(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(embed.catalog, "scan", counting_scan)
    skill_md = library / "alpha" / "SKILL.md"
    original_mode = stat.S_IMODE(skill_md.stat().st_mode)
    try:
        os.chmod(skill_md, original_mode ^ stat.S_IWRITE)
        changed_mode = stat.S_IMODE(skill_md.stat().st_mode)
        if changed_mode == original_mode:
            pytest.skip("this file system does not reflect the write bit in st_mode")
        assert call(library_api, "search_skills", {"query": "alpha"})["skills"]
        assert calls == 1
    finally:
        os.chmod(skill_md, original_mode)


def test_max_resource_bytes_is_configurable_without_changing_the_cli_default(library: Path) -> None:
    large = library / "alpha" / "large.txt"
    large.write_bytes(b"x" * (1024 * 1024 + 123))
    assert len(call(
        SkillLibrary(library), "read_skill_resource", {"skill_id": "alpha", "relative_path": "large.txt"}
    )["content"]) == 1024 * 1024 + 123

    limited = SkillLibrary(library, max_resource_bytes=1024)
    result = limited.call_tool("read_skill_resource", {"skill_id": "alpha", "relative_path": "large.txt"})
    assert result.is_error
    assert result.payload["code"] == "unreadable_resource"
    assert result.payload["message"] == "The file is larger than 1024 bytes"

    skill = catalog.scan(library, target_skill_id="alpha").skills["alpha"]
    with pytest.raises(resources.ResourceError) as caught:
        resources.read_resource(skill, "large.txt")
    assert caught.value.code == "unreadable_resource"
    assert caught.value.message == resources.TOO_LARGE_MESSAGE


def test_state_mode_uses_the_explicit_state_root_and_neutral_diagnostics(library: Path, tmp_path: Path) -> None:
    explicit = tmp_path / "explicit-state"
    library_api = SkillLibrary(library, index_mode="state", state_root=explicit)
    assert library_api.startup_diagnostics() == (
        "search: there is no index; search matches skill names and descriptions only",
    )
    assert not explicit.exists()
    assert index.build_index(library, state_root=explicit) == ()
    library_api.refresh()  # a safe no-op in state mode
    assert library_api.startup_diagnostics() == ()
    assert call(library_api, "search_skills", {"query": "alpha"})["skills"][0]["id"] == "alpha"
    assert (explicit / "config.json").exists()
    assert all(line.startswith("skill-crib: ") is False for line in library_api.startup_diagnostics())


def test_missing_memory_library_is_cached_as_library_unavailable(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    library_api = SkillLibrary(missing, immutable=True)
    assert library_api.startup_diagnostics() == ("library-unavailable: the library root is missing",)
    for name, arguments in (
        ("search_skills", {"query": "x"}),
        ("read_skill", {"skill_id": "x"}),
    ):
        result = library_api.call_tool(name, arguments)
        assert result.is_error and result.payload["code"] == "library_unavailable"


def test_per_instance_unrepresentable_reporting_leaves_the_global_set_untouched(library: Path, monkeypatch) -> None:
    resources._reported.clear()
    library_api = SkillLibrary(library, immutable=True)
    real_in_grammar = resources.in_grammar
    monkeypatch.setattr(resources, "in_grammar", lambda path: False if path == "notes.txt" else real_in_grammar(path))
    library_api.refresh()
    lines = []
    library_api._log_line = lines.append
    payload = call(library_api, "read_skill", {"skill_id": "alpha"})
    assert payload["resources"] == [{"relative_path": "guide.md", "size_bytes": 21}]
    assert lines == ["unrepresentable: alpha/notes.txt: the name cannot be carried in a result"]
    assert resources._reported == set()


def test_concurrent_calls_are_thread_safe_in_memory_immutable_live_and_state_modes(
    library: Path, tmp_path: Path
) -> None:
    state_root = tmp_path / "stress-state"
    assert index.build_index(library, state_root=state_root) == ()
    instances = [
        SkillLibrary(library, immutable=True),
        SkillLibrary(library),
        SkillLibrary(library, index_mode="state", state_root=state_root),
    ]
    resources._reported.clear()
    barrier = threading.Barrier(9)
    errors = []

    def worker(number: int, library_api: SkillLibrary) -> None:
        try:
            barrier.wait(timeout=10)
            for round_ in range(8):
                assert call(library_api, "search_skills", {"query": "alpha"})["skills"]
                assert call(library_api, "read_skill", {"skill_id": "alpha"})["id"] == "alpha"
                assert call(
                    library_api,
                    "read_skill_resource",
                    {"skill_id": "alpha", "relative_path": "notes.txt"},
                )["content"] == "plain notes\n"
                assert isinstance(library_api.startup_diagnostics(), tuple)
                if round_ % 3 == number % 3:
                    library_api.refresh()
        except Exception as error:  # collected so every thread can be joined
            errors.append(error)

    with ThreadPoolExecutor(max_workers=9) as pool:
        futures = [
            pool.submit(worker, number, library_api)
            for number, library_api in enumerate(instances)
            for _ in range(3)
        ]
        for future in futures:
            future.result(timeout=60)
    assert errors == []
    assert resources._reported == set()


def test_scopes_filter_memory_search_reads_and_unavailable_without_changing_tool_descriptions(library: Path) -> None:
    write_skill(library, "core/tool", name="Core", description="Usage")
    write_skill(library, "core-extra/other", name="Other", description="Usage")
    write_skill(library, "outside/broken", raw=b"not front matter\n")
    library_api = SkillLibrary(library, scopes=["core", "core"])
    result = call(library_api, "search_skills", {"query": "usage"})
    assert [skill["id"] for skill in result["skills"]] == ["core/tool"]
    assert result["unavailable_skill_ids"] == []
    for skill_id in ("core-extra/other", "outside/broken"):
        refused = library_api.call_tool("read_skill", {"skill_id": skill_id})
        assert refused.is_error
        assert refused.payload == {"code": "unknown_skill", "message": "No skill has this id"}
        refused = library_api.call_tool(
            "read_skill_resource", {"skill_id": skill_id, "relative_path": "SKILL.md"}
        )
        assert refused.is_error and refused.payload["code"] == "unknown_skill"
    assert library_api.tool_specs()[0].description == SkillLibrary(library).tool_specs()[0].description


def test_aliases_path_memory_replaces_mapping_rules_and_hot_reloads_repairs(library: Path, tmp_path: Path) -> None:
    aliases_file = tmp_path / "aliases.json"
    aliases_file.write_text(json.dumps({"schema_version": 1, "aliases": {"alpha": ["cache"]}}), encoding="utf-8")
    library_api = SkillLibrary(library, aliases_path=aliases_file)
    assert call(library_api, "search_skills", {"query": "cache"})["skills"][0]["id"] == "alpha"
    aliases_file.write_text("{", encoding="utf-8")
    refused = library_api.call_tool("search_skills", {"query": "cache"})
    assert refused.is_error
    assert refused.payload == {"code": "library_unavailable", "message": "The aliases file cannot be used"}
    assert "aliases-invalid: aliases.json: is not valid JSON" in library_api.startup_diagnostics()
    assert call(library_api, "read_skill", {"skill_id": "alpha"})["id"] == "alpha"
    aliases_file.write_text(json.dumps({"schema_version": 1, "aliases": {"alpha": ["cache"]}}), encoding="utf-8")
    assert call(library_api, "search_skills", {"query": "cache"})["skills"][0]["id"] == "alpha"


def test_aliases_path_validation_and_immutable_memory_mode(library: Path, tmp_path: Path) -> None:
    aliases_file = tmp_path / "aliases.json"
    aliases_file.write_text(json.dumps({"schema_version": 1, "aliases": {"alpha": ["cache"]}}), encoding="utf-8")
    with pytest.raises(ValueError, match="cannot both"):
        SkillLibrary(library, aliases={"alpha": ["cache"]}, aliases_path=aliases_file)
    with pytest.raises(ValueError, match="absolute"):
        SkillLibrary(library, aliases_path="aliases.json")
    with pytest.raises(TypeError, match="path or a string"):
        SkillLibrary(library, aliases_path=1)
    immutable = SkillLibrary(library, aliases_path=aliases_file, immutable=True)
    assert call(immutable, "search_skills", {"query": "cache"})["skills"][0]["id"] == "alpha"


def test_aliases_path_state_mode_scopes_and_errors(library: Path, tmp_path: Path) -> None:
    write_skill(library, "core/tool", name="Core", description="Usage")
    state_root = tmp_path / "state"
    aliases_file = tmp_path / "aliases.json"
    aliases_file.write_text(json.dumps({"schema_version": 1, "aliases": {"core/tool": ["cache"]}}), encoding="utf-8")
    index.build_index(library, state_root=state_root, aliases_path=aliases_file)
    library_api = SkillLibrary(
        library, scopes=["core"], aliases_path=aliases_file, index_mode="state", state_root=state_root
    )
    result = call(library_api, "search_skills", {"query": "cache"})
    assert [skill["id"] for skill in result["skills"]] == ["core/tool"]
    aliases_file.unlink()
    refused = library_api.call_tool("search_skills", {"query": "cache"})
    assert refused.is_error and refused.payload["code"] == "library_unavailable"
    assert "aliases-invalid: aliases.json: is missing" in library_api.startup_diagnostics()
    assert call(library_api, "read_skill", {"skill_id": "core/tool"})["id"] == "core/tool"


def test_scoped_embed_silently_ignores_valid_out_of_scope_aliases(library: Path, tmp_path: Path) -> None:
    write_skill(library, "core/tool", name="Core", description="Usage")
    write_skill(library, "other/tool", name="Other", description="Usage")
    memory_api = SkillLibrary(
        library,
        scopes=["core"],
        aliases={"core/tool": ["sharedalias"], "other/tool": ["sharedalias"]},
    )
    result = call(memory_api, "search_skills", {"query": "sharedalias"})
    assert [skill["id"] for skill in result["skills"]] == ["core/tool"]

    aliases_file = tmp_path / "aliases.json"
    aliases_file.write_text(
        json.dumps({"schema_version": 1, "aliases": {"core/tool": ["sharedalias"], "other/tool": ["sharedalias"]}}),
        encoding="utf-8",
    )
    memory_file_api = SkillLibrary(library, scopes=["core"], aliases_path=aliases_file)
    result = call(memory_file_api, "search_skills", {"query": "sharedalias"})
    assert [skill["id"] for skill in result["skills"]] == ["core/tool"]

    state_root = tmp_path / "state"
    index.build_index(library, state_root=state_root, aliases_path=aliases_file)
    state_api = SkillLibrary(
        library, scopes=["core"], aliases_path=aliases_file, index_mode="state", state_root=state_root
    )
    result = call(state_api, "search_skills", {"query": "sharedalias"})
    assert [skill["id"] for skill in result["skills"]] == ["core/tool"]


def test_state_mode_builtin_lexicon_error_precedes_missing_aliases(library: Path, tmp_path: Path, monkeypatch) -> None:
    missing_aliases = tmp_path / "missing-aliases.json"

    def broken_builtin(*args, **kwargs):
        raise lexicon.BuiltinLexiconError(["skill-crib: lexicon-invalid: ru.json: test"])

    monkeypatch.setattr(lexicon, "load_lexicons", broken_builtin)
    library_api = SkillLibrary(
        library, aliases_path=missing_aliases, index_mode="state", state_root=tmp_path / "state"
    )
    result = library_api.call_tool("search_skills", {"query": "alpha"})
    assert result.is_error
    assert result.payload["code"] == "internal_error"
    assert "BuiltinLexiconError" in result.payload["message"]


def test_stat_fields_classifies_ok_missing_dangling_and_error(monkeypatch, tmp_path):
    status = SimpleNamespace(st_dev=1, st_ino=2, st_mtime_ns=3, st_size=4, st_mode=5, st_ctime_ns=6)

    monkeypatch.setattr(embed.os, "stat", lambda path: status)
    assert embed._stat_fields(tmp_path / "file") == ("ok", 1, 2, 3, 4, 5, 6)

    def missing_stat(path):
        raise FileNotFoundError(path)

    monkeypatch.setattr(embed.os, "stat", missing_stat)
    monkeypatch.setattr(embed.os, "lstat", lambda path: status)
    assert embed._stat_fields(tmp_path / "link") == ("dangling", 1, 2, 3, 6)

    def missing_lstat(path):
        raise FileNotFoundError(path)

    monkeypatch.setattr(embed.os, "lstat", missing_lstat)
    assert embed._stat_fields(tmp_path / "absent") == ("missing",)

    def denied_lstat(path):
        raise PermissionError(path)

    monkeypatch.setattr(embed.os, "lstat", denied_lstat)
    assert embed._stat_fields(tmp_path / "unreadable") == ("error",)

    def denied_stat(path):
        raise PermissionError(path)

    monkeypatch.setattr(embed.os, "stat", denied_stat)
    assert embed._stat_fields(tmp_path / "denied") == ("error",)
