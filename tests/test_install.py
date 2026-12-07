"""Client registration, config preservation and filesystem refusals."""

import json
import os
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, local

import pytest

from skill_crib import catalog, cli, install, lexicon, state
from test_cli import Watching, snapshot, writing_opens
from test_lexicon import write_pack

CLIENTS = [
    pytest.param("claude-code", "mcpServers", "skill-crib", id="claude"),
    pytest.param("codex", "mcp_servers", "skill_crib", id="codex"),
    pytest.param("opencode", "mcp", "skill-crib", id="opencode"),
]


@pytest.fixture
def library(tmp_path):
    path = tmp_path / "skill library"
    path.mkdir()
    return path


def run(capsys, library, client, config, *args, expected=0):
    argv = ["install", "--client", client, "--library", str(library)]
    if config is not None:
        argv.extend(("--config", str(config)))
    assert cli.main([*argv, *args]) == expected
    return capsys.readouterr()


def read_config(client, path):
    text = path.read_text(encoding="utf-8")
    return tomllib.loads(text) if client == "codex" else json.loads(text)


def entry(client, library, *args, package=None):
    argv = ["uvx"]
    if package is not None:
        argv.extend(("--from", package))
    argv.extend(("skill-crib", "serve", "--library", os.path.realpath(library, strict=True), *args))
    if client == "opencode":
        return {"type": "local", "command": argv, "enabled": True}
    result = {"command": argv[0], "args": argv[1:]}
    if client == "codex":
        result["startup_timeout_sec"] = 30
    return result


@pytest.mark.parametrize(("client", "table", "default"), CLIENTS)
def test_fresh_install_and_multiple_libraries(library, tmp_path, capsys, client, table, default):
    config = tmp_path / "config-dir" / "settings"
    result = run(capsys, library, client, config)
    assert client in result.out and default in result.out and str(config) in result.out
    assert read_config(client, config) == {table: {default: entry(client, library)}}
    assert b"\r\n" not in config.read_bytes()
    backup = state.client_config_backup(config)
    assert not backup.exists()
    prior = config.read_bytes()

    other = tmp_path / "other library"
    other.mkdir()
    run(capsys, other, client, config, "--name", "SECOND-2")
    assert read_config(client, config) == {table: {
        default: entry(client, library), "SECOND-2": entry(client, other),
    }}
    assert backup.read_bytes() == prior
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(("client", "table", "default"), CLIENTS)
def test_update_preserves_other_settings_and_exact_backup(library, tmp_path, capsys, client, table, default):
    config = tmp_path / "settings"
    if client == "codex":
        initial = (
            '# global comment\nmodel = "example"\n'
            '\n# target comment\n[mcp_servers . "skill_crib"] # header comment\n'
            '  # target body comment\ncommand = "old" # command comment\n'
            'args = [\n  # array comment\n  "old",\n]\n'
            '\n# sibling comment\n[mcp_servers.other]\ncommand = "other"\n'
            '\n[features]\n# feature comment\nenabled = true\n'
        )
    else:
        initial = json.dumps({
            "model": "example", table: {default: {"command": "old"}, "other": {"command": "other"}},
            "features": {"enabled": True},
        }, indent=4) + "\n"
    prior = initial.replace("\n", "\r\n").encode("utf-8")
    config.write_bytes(prior)
    result = run(capsys, library, client, config)
    assert read_config(client, config) == {
        "model": "example", table: {default: entry(client, library), "other": {"command": "other"}},
        "features": {"enabled": True},
    }
    backup = state.client_config_backup(config)
    assert backup.read_bytes() == prior and str(backup) in result.out
    assert b"\r\n" not in config.read_bytes()
    if client == "codex":
        updated = config.read_text(encoding="utf-8")
        assert updated.startswith('# global comment\nmodel = "example"\n\n# target comment\n')
        assert updated.endswith(initial[initial.index("\n# sibling comment"):])
        for label in ("header", "target body", "command", "array"):
            assert f"# {label} comment" in updated


def test_codex_ignores_header_shaped_text_in_multiline_values(library, tmp_path, capsys):
    config = tmp_path / "settings.toml"
    prefix = 'note = """\n[mcp_servers.skill_crib]\n"""\n\n'
    target = (
        '[mcp_servers.skill_crib]\n'
        "obsolete = '''\n[mcp_servers.fake]\n# not a comment\n'''''\n"
        'other = """\n[mcp_servers.also_fake]\n# not a comment either\n""""\n'
    )
    suffix = '\n# keep\n[mcp_servers.other]\ncommand = "other"\n'
    config.write_text(prefix + target + suffix, encoding="utf-8")
    run(capsys, library, "codex", config)
    updated = config.read_text(encoding="utf-8")
    assert updated.startswith(prefix) and updated.endswith(suffix)
    assert "# not a comment" not in updated
    assert tomllib.loads(updated)["mcp_servers"]["skill_crib"] == entry("codex", library)


def test_codex_escapes_windows_paths_and_controls():
    argv = ["uvx", r"C:\path with spaces\skills", 'quote" and \b\f\n\r\t\x00\x1f\x7f', "café"]
    updated, planned = install._toml_config("metric = -nan\n", "skill_crib", argv)
    assert tomllib.loads(updated)["mcp_servers"]["skill_crib"]["args"] == argv[1:]
    assert tomllib.loads(planned)["mcp_servers"]["skill_crib"]["args"] == argv[1:]


@pytest.mark.parametrize(("client", "literal"), [
    pytest.param("codex", b"[unclosed", id="malformed-toml"),
    pytest.param("codex", b"\xff", id="malformed-utf8"),
    pytest.param("codex", b"mcp_servers = 1", id="non-table"),
    pytest.param("codex", b"mcp_servers = { skill_crib = {command='old'} }", id="inline-existing"),
    pytest.param("codex", b"mcp_servers = { other = {command='old'} }", id="inline-new"),
    pytest.param("codex", b"mcp_servers.skill_crib.command = 'old'", id="dotted-target"),
    pytest.param("codex", b"[mcp_servers.skill_crib.env]\nKEY = 'value'", id="implicit-parent"),
    pytest.param("codex", b"[mcp_servers.skill_crib]\n[mcp_servers.skill_crib.env]\nKEY = 'value'", id="subtable"),
    pytest.param("codex", b"[mcp_servers.skill_crib]\n[mcp_servers.skill_crib]", id="duplicate"),
    pytest.param("claude-code", b"{oops", id="malformed-claude-json"),
    pytest.param("claude-code", b'{"mcpServers":false}', id="non-object-mcpservers"),
    pytest.param("opencode", b"[]", id="non-object-document"),
    pytest.param("opencode", b'{"mcp":["other"]}', id="non-object-mcp"),
    pytest.param("opencode", b"", id="empty-json"),
    pytest.param("opencode", b'{"mcp":{},"mcp":{}}', id="duplicate-json"),
    pytest.param("opencode", b'{"precise":0.1234567890123456789012345}', id="json-precision"),
    pytest.param("opencode", b'{"precise":1e-999}', id="json-underflow"),
    pytest.param("opencode", b'{"precise":1e999}', id="json-overflow"),
    pytest.param("opencode", b'{"mcp":{"skill-crib":{"bad":NaN}}}', id="json-nan"),
    pytest.param("opencode", b'{"mcp":{"skill-crib":{"bad":Infinity}}}', id="json-infinity"),
    pytest.param("opencode", b'{"mcp":{"skill-crib":{"bad":-Infinity}}}', id="json-negative-infinity"),
])
def test_bad_configs_leave_no_writes(library, tmp_path, capsys, client, literal):
    config = tmp_path / "settings"
    config.write_bytes(literal)
    backup = state.client_config_backup(config)
    backup.write_bytes(b"old backup")
    before = snapshot(tmp_path)
    with Watching([tmp_path]) as watch:
        result = run(capsys, library, client, config, expected=1)
    assert not result.out and "skill-crib: install:" in result.err
    assert writing_opens(watch["touched"]) == []
    assert snapshot(tmp_path) == before
    assert not state.client_config_lock(config).exists()


def test_discovery_precedence_and_explicit_override(library, tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    for key in ("CODEX_HOME", "OPENCODE_CONFIG", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, "")
    for client, expected in (
        ("claude-code", home / ".claude.json"),
        ("codex", home / ".codex" / "config.toml"),
        ("opencode", home / ".config" / "opencode" / "opencode.json"),
    ):
        run(capsys, library, client, None)
        assert expected.is_file()
    codex = tmp_path / "codex"
    xdg = tmp_path / "xdg"
    explicit = tmp_path / "oc.json"
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    run(capsys, library, "codex", None)
    run(capsys, library, "opencode", None)
    assert (codex / "config.toml").is_file()
    assert (xdg / "opencode" / "opencode.json").is_file()
    monkeypatch.setenv("OPENCODE_CONFIG", str(explicit))
    run(capsys, library, "opencode", None)
    assert explicit.is_file()
    override = tmp_path / "override.json"
    run(capsys, library, "opencode", override)
    assert override.is_file()
    assert not state.client_config_backup(explicit).exists()


def test_serve_arguments_for_wheel_spec_and_lexicons(library, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "settings.toml"
    wheel = tmp_path / "local package.WHL"
    wheel.touch()
    pack = write_pack(tmp_path / "custom pack.json")
    run(capsys, Path(library.name), "codex", config, "--from", wheel.name, "--expose-skill-root",
        "--lexicon", "EN", "--lexicon", pack.name)
    assert read_config("codex", config)["mcp_servers"]["skill_crib"] == entry(
        "codex", library, "--expose-skill-root", "--lexicon", "EN", "--lexicon", str(pack.resolve()),
        package=str(wheel.resolve()),
    )
    run(capsys, library, "codex", config, "--from", "skill-crib==0.1.0")
    assert read_config("codex", config)["mcp_servers"]["skill_crib"] == entry(
        "codex", library, package="skill-crib==0.1.0",
    )


@pytest.mark.parametrize("args", [
    pytest.param(("--from", "missing.whl"), id="missing-wheel"),
    pytest.param(("--from", "missing/path"), id="missing-path"),
    pytest.param(("--from", "directory.whl"), id="wheel-directory"),
    pytest.param(("--from", ""), id="empty-from"),
    pytest.param(("--from", "\ud800"), id="surrogate-from"),
    pytest.param(("--name", "bad.name"), id="bad-name"),
    pytest.param(("--name", ""), id="empty-name"),
    pytest.param(("--name", "a" * 65), id="long-name"),
    pytest.param(("--lexicon", "zz"), id="bad-lexicon"),
])
def test_input_validation_precedes_writes(library, tmp_path, monkeypatch, capsys, args):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "directory.whl").mkdir()
    config = tmp_path / "new" / "settings"
    assert run(capsys, library, "codex", config, *args, expected=1).err
    assert not config.parent.exists() and not (tmp_path / "state").exists()


@pytest.mark.parametrize("existing", [False, True], ids=["new-parent", "existing-config"])
def test_dry_run_prints_plan_and_writes_nothing(library, tmp_path, capsys, existing):
    config = tmp_path / "config-dir" / "settings.json"
    if existing:
        config.parent.mkdir()
        config.write_bytes(b'{"private":"not printed","mcpServers":{}}')
    before = snapshot(tmp_path)
    with Watching([tmp_path]) as watch:
        result = run(capsys, library, "claude-code", config, "--dry-run")
    title, planned = result.out.split("\n", 1)
    assert title.startswith("Would install") and str(config) in title
    assert json.loads(planned) == {"mcpServers": {"skill-crib": entry("claude-code", library)}}
    assert writing_opens(watch["touched"]) == [] and snapshot(tmp_path) == before
    assert not state.client_config_lock(config).exists()


def test_refuses_config_inside_library_and_unavailable_library(library, tmp_path, monkeypatch, capsys):
    config = library / "new" / "settings"
    assert "inside the library" in run(capsys, library, "codex", config, expected=5).err
    assert not config.parent.exists()
    config = tmp_path / "new" / "settings"
    assert "missing" in run(capsys, tmp_path / "missing", "codex", config, expected=5).err
    path = tmp_path / "file"
    path.touch()
    assert "not a directory" in run(capsys, path, "codex", config, expected=5).err
    scandir = catalog.os.scandir

    def inaccessible(path):
        if Path(path) == library:
            raise PermissionError("PRIVATE")
        return scandir(path)

    monkeypatch.setattr(catalog.os, "scandir", inaccessible)
    result = run(capsys, library, "codex", config, expected=5)
    assert "cannot be read" in result.err and "PRIVATE" not in result.err
    assert not config.parent.exists() and not (tmp_path / "state").exists()


@pytest.mark.parametrize("backup", [False, True], ids=["config", "backup"])
@pytest.mark.parametrize("kind", ["directory", "link"])
def test_refuses_unsafe_config_or_backup(library, tmp_path, capsys, backup, kind):
    config = tmp_path / "settings"
    blocked = state.client_config_backup(config) if backup else config
    if kind == "link":
        try:
            blocked.symlink_to(tmp_path / "missing")
        except OSError:
            pytest.skip("symlinks unavailable")
    else:
        blocked.mkdir()
    result = run(capsys, library, "codex", config, "--dry-run", expected=5)
    assert ("--config <real-path>" if kind == "link" else "not a regular file") in result.err
    assert blocked.is_dir() if kind == "directory" else blocked.is_symlink()
    assert not (tmp_path / "missing").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions")
def test_refuses_config_junction(library, tmp_path, capsys):
    config = tmp_path / "config"
    target = tmp_path / "real"
    target.mkdir()
    made = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(config), str(target)], capture_output=True)
    if made.returncode:
        pytest.skip("junction creation unavailable")
    child = target / "child"
    child.mkdir()
    assert config.is_junction()
    assert "--config <real-path>" in run(capsys, library, "codex", config, expected=5).err
    assert "--config <real-path>" in run(capsys, library, "codex", config / "settings", expected=5).err
    assert "--config <real-path>" in run(capsys, library, "codex", config / "child" / "settings", expected=5).err
    assert list(child.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX symbolic link semantics")
def test_refuses_config_with_linked_ancestor(library, tmp_path, capsys):
    real = tmp_path / "real"
    child = real / "child"
    child.mkdir(parents=True)
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    result = run(capsys, library, "opencode", linked / "child" / "settings", expected=5)
    assert "--config <real-path>" in result.err
    assert not list(child.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="POSIX link followed by parent traversal")
def test_resolves_link_then_parent_in_library_wheel_and_lexicon(tmp_path, capsys, monkeypatch):
    real = tmp_path / "real"
    library = real / "lib"
    library.mkdir(parents=True)
    anchor = real / "anchor"
    anchor.mkdir()
    wheel = real / "local.whl"
    wheel.touch()
    pack = write_pack(real / "pack.json")
    link = tmp_path / "link"
    link.symlink_to(anchor, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.toml"
    run(capsys, "link/../lib", "codex", config, "--from", "link/../local.whl", "--lexicon", "link/../pack.json")
    assert read_config("codex", config)["mcp_servers"]["skill_crib"] == entry(
        "codex", library, "--lexicon", str(pack.resolve()), package=str(wheel.resolve()),
    )
    assert "inside the library" in run(
        capsys, "link/../lib", "codex", library / "settings.toml", expected=5,
    ).err


def test_concurrent_installs_preserve_both_servers(library, tmp_path, monkeypatch):
    config = tmp_path / "settings.toml"
    config.write_text('model = "example"\n', encoding="utf-8")
    before_lock = Barrier(2)
    thread = local()
    read = install._read_config

    def synchronize_first_reads(path):
        result = read(path)
        if not getattr(thread, "read", False):
            thread.read = True
            before_lock.wait(timeout=10)
        return result

    def register(name):
        return install.install(
            "codex", str(library), name=name, config=str(config), package=None,
            expose_skill_root=False, selections=[], dry_run=False,
        )

    monkeypatch.setattr(install, "_read_config", synchronize_first_reads)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(result.startswith("Installed") for result in pool.map(register, ("one", "two")))
    assert read_config("codex", config) == {
        "model": "example", "mcp_servers": {name: entry("codex", library) for name in ("one", "two")},
    }
    assert len(read_config("codex", state.client_config_backup(config))["mcp_servers"]) == 1
    assert not state.client_config_lock(config).exists()


def test_install_refuses_non_regular_config_lock(library, tmp_path, capsys):
    config = tmp_path / "settings.toml"
    lock = state.client_config_lock(config)
    lock.mkdir()
    for args in ((), ("--dry-run",)):
        assert "not a regular file" in run(capsys, library, "codex", config, *args, expected=5).err
    assert set(tmp_path.iterdir()) == {library, lock}


def test_install_preserves_existing_nonempty_lock(library, tmp_path, capsys):
    config = tmp_path / "settings.toml"
    config.write_bytes(b'model = "example"\n')
    lock = state.client_config_lock(config)
    lock.write_bytes(b"foreign data")
    before = snapshot(tmp_path)
    for args in ((), ("--dry-run",)):
        assert "lock is not empty" in run(capsys, library, "codex", config, *args, expected=5).err
        assert snapshot(tmp_path) == before


def test_install_rechecks_lock_size_after_acquisition(library, tmp_path, capsys, monkeypatch):
    config = tmp_path / "settings.toml"
    config.write_bytes(b'model = "example"\n')
    lock = state.client_config_lock(config)
    try_lock = install._try_lock

    def fill_lock_then_acquire(fd):
        lock.write_bytes(b"foreign data")
        return try_lock(fd)

    monkeypatch.setattr(install, "_try_lock", fill_lock_then_acquire)
    assert "lock changed" in run(capsys, library, "codex", config, expected=5).err
    assert config.read_bytes() == b'model = "example"\n'
    assert lock.read_bytes() == b"foreign data"
    assert not state.client_config_backup(config).exists()


def test_install_refuses_parent_traversal_from_missing_component(library, tmp_path, capsys):
    config = library / "new" / ".." / ".." / "client.toml"
    before = snapshot(tmp_path)
    for args in ((), ("--dry-run",)):
        result = run(capsys, library, "codex", config, *args, expected=5)
        assert "traverses a missing directory" in result.err
        assert snapshot(tmp_path) == before


def test_install_normalizes_relative_config_with_parent_traversal(library, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(library)
    run(capsys, library, "codex", Path("../client/settings.toml"))
    config = tmp_path / "client" / "settings.toml"
    assert read_config("codex", config)["mcp_servers"]["skill_crib"] == entry("codex", library)
    assert not list(library.iterdir())


def test_atomic_replace_failure_preserves_original_and_cleans_temp(library, tmp_path, monkeypatch, capsys):
    config = tmp_path / "settings"
    original = b"model = 'example'\r\n"
    config.write_bytes(original)
    replace = os.replace

    def fail_config(source, destination):
        if destination == config:
            raise PermissionError("PRIVATE")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_config)
    result = run(capsys, library, "codex", config, expected=5)
    assert "PRIVATE" not in result.out + result.err
    backup = state.client_config_backup(config)
    assert config.read_bytes() == backup.read_bytes() == original
    assert set(tmp_path.iterdir()) == {library, config, backup}


def test_internal_and_interrupt_exit_codes(library, tmp_path, capsys, monkeypatch):
    config = tmp_path / "settings"
    monkeypatch.setitem(lexicon._SHIPPED, "ru", "missing.json")
    assert "internal error: BuiltinLexiconError" in run(capsys, library, "codex", config, expected=7).err

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(install, "install", interrupt)
    result = run(capsys, library, "codex", config, expected=130)
    assert result.out == result.err == ""
    assert not config.exists()


def aliases_file(tmp_path):
    path = tmp_path / "aliases.json"
    path.write_text(json.dumps({"schema_version": 1, "aliases": {}}), encoding="utf-8")
    return path


@pytest.mark.parametrize("client,relative", [
    pytest.param("claude-code", ".mcp.json", id="claude"),
    pytest.param("opencode", "opencode.json", id="opencode"),
    pytest.param("codex", ".codex/config.toml", id="codex"),
])
def test_install_project_writes_the_client_project_config_and_passes_new_flags(
    client, relative, capsys, library, tmp_path
):
    project = tmp_path / "project"
    project.mkdir()
    aliases = aliases_file(tmp_path)
    result = run(
        capsys,
        library,
        client,
        None,
        "--project",
        str(project),
        "--scope",
        "core",
        "--scope",
        "shared/tool",
        "--aliases",
        str(aliases),
        "--instructions-note",
        " Project note ",
    )
    assert result.err == ""
    target = project / relative
    assert target.exists()
    assert not (project / ".mcp.json.skill-crib.bak").exists()
    document = read_config(client, target)
    key = "mcpServers" if client == "claude-code" else "mcp_servers" if client == "codex" else "mcp"
    name = "skill_crib" if client == "codex" else "skill-crib"
    command = document[key][name]["command"] if client == "opencode" else document[key][name]["args"]
    if client == "opencode":
        argv = command
    else:
        argv = [document[key][name]["command"], *command]
    expected = [
        "uvx", "skill-crib", "serve", "--library", os.path.realpath(library, strict=True),
        "--scope", "core", "--scope", "shared/tool", "--aliases", os.path.realpath(aliases, strict=True),
        "--instructions-note", "Project note",
    ]
    assert argv == expected
    assert result.out.startswith("Installed ")


def test_install_project_dry_run_writes_nothing_and_jsonc_is_protected(capsys, library, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    args = ("--project", str(project), "--dry-run")
    result = run(capsys, library, "opencode", None, *args)
    assert result.out.startswith("Would install ")
    assert not (project / "opencode.json").exists()

    (project / "opencode.jsonc").write_text("{}\n", encoding="utf-8")
    result = run(capsys, library, "opencode", None, *args, expected=1)
    assert result.err == (
        "skill-crib: install: opencode.jsonc already exists in the project; update it manually or pass --config\n"
    )
    assert not (project / "opencode.json").exists()

    (project / "opencode.json").write_text("{}\n", encoding="utf-8")
    result = run(capsys, library, "opencode", None, *args)
    assert result.out.startswith("Would install ")


def test_install_project_input_refusals(capsys, library, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    result = run(capsys, library, "claude-code", tmp_path / "config.json", "--project", str(project), expected=1)
    assert result.err == "skill-crib: install: --config and --project cannot be combined\n"
    for value in (tmp_path / "missing", tmp_path / "file"):
        if value.name == "file":
            value.write_text("x", encoding="utf-8")
        result = run(capsys, library, "claude-code", None, "--project", str(value), expected=1)
        assert result.err == "skill-crib: install: --project must be an existing directory\n"
    result = run(capsys, library, "claude-code", None, "--project", str(project), "--scope", "core/", expected=1)
    assert result.err == "skill-crib: install: invalid --scope\n"
    result = run(
        capsys, library, "claude-code", None, "--project", str(project), "--aliases", str(tmp_path / "missing.json"), expected=1
    )
    assert result.err == "skill-crib: install: invalid --aliases: is missing\n"
    result = run(
        capsys, library, "claude-code", None, "--project", str(project), "--instructions-note", "x" * 301, expected=1
    )
    assert result.err == "skill-crib: install: invalid --instructions-note\n"


def test_project_parent_access_error_is_install_state_not_internal(capsys, library, tmp_path, monkeypatch):
    class BrokenEntry(install._Entry):
        def stat(self):
            raise PermissionError("private detail")

    monkeypatch.setattr(install, "_Entry", BrokenEntry)
    project = tmp_path / "project"
    project.mkdir()
    result = run(capsys, library, "claude-code", None, "--project", str(project), expected=5)
    assert "private detail" not in result.err
    assert "client config or backup" in result.err
