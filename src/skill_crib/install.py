"""Register a library as an MCP server in one client config."""

import json
import math
import os
import re
import stat
import sys
import tempfile
import time
import tomllib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from decimal import Decimal, DecimalException
from pathlib import Path

from skill_crib import catalog, index, lexicon, protocol, state
from skill_crib.journal import _Entry, _is_link, _open_regular
from skill_crib.library_lock import (
    DEFAULT_LOCK_TIMEOUT, LibraryLockError, _check_current_lock, _remove_empty_lock, _try_lock, _unlock_windows,
)

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_HEADERS = re.compile(r"^[ \t]*\[[^\n]*", re.MULTILINE)
_TOML_TOKENS = re.compile(
    r'''"{3}(?:\\[\s\S]|"(?!"")|[^"\\])*"{3,5}|'{3}(?:'(?!'')|[^'])*'{3,5}'''
    r'''|"(?:\\.|[^"\\])*"|'[^']*'|(?P<comment>#[^\n]*)|[^\s"'#]+'''
)


class InstallInputError(ValueError):
    """An invalid argument or client config, with a fixed diagnostic."""


class InstallStateError(state.StateError):
    message = "the client config or backup cannot be read or written"

    def __init__(self, message: str | None = None) -> None:
        if message is not None:
            self.message = message
        super().__init__()


def _from_value(value: str) -> str:
    if not value or catalog.has_surrogate(value) or "\0" in value:
        raise InstallInputError("invalid --from value")
    try:
        path = Path(value)
        wheel = value.lower().endswith(".whl")
        if wheel or "/" in value or "\\" in value or path.exists():
            if not (path.is_file() if wheel else path.exists()):
                raise InstallInputError("--from path does not exist or is not a wheel file")
            return os.path.realpath(value, strict=True)
    except OSError:
        raise InstallInputError("--from path cannot be accessed") from None
    return value


def _json_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError
    return result


def _refuse_constant(token: str) -> None:
    raise InstallInputError("the client JSON config contains a non-finite number")


def _exact_json_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        _refuse_constant(token)
    if value == 0:
        exact = not any(character in "123456789" for character in re.split("[eE]", token, maxsplit=1)[0])
    else:
        exact = Decimal(str(value)) == Decimal(token)
    if not exact:
        raise InstallInputError("the client JSON config contains a number that would lose precision")
    return value


def _json_config(text: str, client: str, name: str, argv: list[str]) -> tuple[str, str]:
    document = json.loads(
        text, object_pairs_hook=_json_object, parse_constant=_refuse_constant, parse_float=_exact_json_float,
    ) if text else {}
    key = "mcpServers" if client == "claude-code" else "mcp"
    if not isinstance(document, dict):
        raise InstallInputError("the client JSON config must be an object")
    servers = document.setdefault(key, {})
    if not isinstance(servers, dict):
        raise InstallInputError(f"{key} must be a JSON object")
    entry = (
        {"command": argv[0], "args": argv[1:]} if client == "claude-code"
        else {"type": "local", "command": argv, "enabled": True}
    )
    servers[name] = entry
    updated = json.dumps(document, indent=2, allow_nan=False) + "\n"
    if json.loads(updated) != document:
        raise InstallInputError("the JSON config update could not be verified")
    return updated, json.dumps({key: {name: entry}}, indent=2)


def _toml_loads(text: str) -> dict:
    # One NaN object makes equality of unchanged NaN fields meaningful.
    return tomllib.loads(text, parse_float=lambda value: math.nan if value.lstrip("+-") == "nan" else float(value))


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def _table_header(text: str, start: int = 0, *, expected: dict | None = None) -> re.Match | None:
    for match in _HEADERS.finditer(text, start):
        try:
            header = _toml_loads(match[0])
            if expected is not None and header != expected:
                continue
            # Header-shaped text can occur inside multiline values.
            _toml_loads(text[:match.start()])
        except tomllib.TOMLDecodeError:
            continue
        return match
    return None


def _table_comments(body: str) -> str:
    comments = []
    end = 0
    for token in _TOML_TOKENS.finditer(body):
        if token.lastgroup == "comment":
            comments.append(token)
        else:
            end = token.end()
    if not end:
        return body
    newline = body.find("\n", end)
    tail = len(body) if newline < 0 else newline + 1
    return "".join(comment[0] + "\n" for comment in comments if comment.start() < tail) + body[tail:]


def _toml_config(text: str, name: str, argv: list[str]) -> tuple[str, str]:
    original = _toml_loads(text)
    servers = original.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise InstallInputError("mcp_servers must be a TOML table")
    entry = {"command": argv[0], "args": argv[1:], "startup_timeout_sec": 30}
    rows = (
        f"command = {_toml_string(argv[0])}\n"
        f"args = [{', '.join(map(_toml_string, argv[1:]))}]\n"
        "startup_timeout_sec = 30\n"
    )
    planned = f"[mcp_servers.{name}]\n{rows}"
    if name in servers:
        match = _table_header(text, expected={"mcp_servers": {name: {}}})
        if match is None:
            raise InstallInputError("the server entry requires a standard TOML table")
        body_start = min(len(text), match.end() + 1)
        following = _table_header(text, body_start)
        end = len(text) if following is None else following.start()
        updated = text[:match.end()] + "\n" + rows + _table_comments(text[body_start:end]) + text[end:]
    else:
        separator = "" if not text or text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n"
        updated = text + separator + planned

    expected = {**original, "mcp_servers": {**servers, name: entry}}
    if _toml_loads(updated) != expected:
        raise InstallInputError("the TOML config update could not be verified")
    return updated, planned.rstrip("\n")


def _check_paths(config: Path, backup: Path, lock: Path, library: Path) -> None:
    for path in (config, backup, lock):
        info = _Entry(path).stat()
        if info is not None:
            if _is_link(info):
                raise InstallStateError("a config, backup or lock path is a link; use --config <real-path>")
            if not stat.S_ISREG(info.st_mode) or (path == lock and info.st_nlink != 1):
                raise InstallStateError("a config, backup or lock path is not a regular file with safe ownership")
            if path == lock and info.st_size != 0:
                raise InstallStateError("the client config lock is not empty")
        if state.path_is_within_directory(path, library):
            raise InstallStateError("a config, backup or lock path is inside the library")
    for parent in config.parents:
        _check_config_parent(parent)


def _check_config_parent(parent: Path) -> bool:
    info = _Entry(parent).stat()
    if info is None:
        return False
    if _is_link(info):
        if (
            sys.platform == "darwin" and str(parent) in ("/var", "/tmp", "/etc")
            and os.path.realpath(parent, strict=True) == "/private" + str(parent)
        ):
            return True
        raise InstallStateError("the config parent is a link; use --config <real-path>")
    if not stat.S_ISDIR(info.st_mode):
        raise InstallStateError("the config parent is not a regular directory; use --config <real-path>")
    return True


def _normalize_config_target(raw: Path) -> Path:
    raw = raw.absolute()
    path = Path(raw.anchor)
    _check_config_parent(path)
    missing = False
    for position, part in enumerate(raw.parts[1:], start=1):
        if part == "..":
            if missing:
                raise InstallStateError("the config path traverses a missing directory before '..'")
            path = Path(os.path.realpath(path, strict=True)).parent
        else:
            path /= part
            if position < len(raw.parts) - 1 and not missing:
                missing = not _check_config_parent(path)
    return path


@contextmanager
def _config_lock(path: Path) -> Iterator[None]:
    deadline = time.monotonic() + DEFAULT_LOCK_TIMEOUT
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    while True:
        info = _Entry(path).stat()
        if info is not None and (
            _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 0
        ):
            raise InstallStateError("the client config lock cannot be used")
        fd = os.open(path, flags, 0o600)
        locked = False
        current = None
        try:
            while not (locked := _try_lock(fd)):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise InstallStateError("the client config lock is held")
                time.sleep(min(0.05, remaining))
            try:
                current = _check_current_lock(fd, path, empty=True)
            except (FileNotFoundError, LibraryLockError):
                # A POSIX waiter can acquire the old inode after its owner unlinks it.
                if os.name == "nt" or os.fstat(fd).st_nlink != 0:
                    raise InstallStateError("the client config lock changed") from None
            else:
                yield
                return
        finally:
            try:
                if current is not None and os.name != "nt":
                    with suppress(LibraryLockError):
                        _remove_empty_lock(path, current)
            finally:
                try:
                    if locked:
                        with suppress(OSError):
                            _unlock_windows(fd)
                finally:
                    os.close(fd)
                if current is not None and os.name == "nt":
                    with suppress(OSError, LibraryLockError):
                        _remove_empty_lock(path, current)
        if time.monotonic() >= deadline:
            raise InstallStateError("the client config lock could not be acquired")


def _read_config(path: Path) -> bytes | None:
    try:
        with _open_regular(_Entry(path)) as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def _atomic_replace(path: Path, data: bytes) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def _display_path(path: Path) -> str:
    value = str(path)
    return value if value.isprintable() else catalog.escape_for_diagnostic(value)


def _render(original: bytes | None, client: str, name: str, argv: list[str]) -> tuple[bytes, str]:
    try:
        source = "" if original is None else original.decode("utf-8")
        if client == "codex":
            updated, planned = _toml_config(source.replace("\r\n", "\n"), name, argv)
        else:
            if original == b"":
                raise InstallInputError("the client JSON config is empty")
            updated, planned = _json_config(source, client, name, argv)
        return updated.encode("utf-8"), planned
    except InstallInputError:
        raise
    except (ValueError, RecursionError, OverflowError, DecimalException):
        raise InstallInputError("the client config is malformed or uses an unsupported structure") from None


def install(
    client: str, library: str, *, name: str | None, config: str | None, package: str | None,
    expose_skill_root: bool, selections: list[str], dry_run: bool,
    project: str | None = None,
    scopes: Sequence[str] | None = None,
    aliases: str | None = None,
    instructions_note: str | None = None,
) -> str:
    if config is not None and project is not None:
        raise InstallInputError("--config and --project cannot be combined")
    if name is None:
        name = "skill_crib" if client == "codex" else "skill-crib"
    if not _NAME.fullmatch(name):
        raise InstallInputError("invalid --name")
    try:
        normalized_scopes = catalog.normalize_scopes(scopes)
    except (TypeError, ValueError):
        raise InstallInputError("invalid --scope") from None

    resolved_aliases = None
    if aliases is not None:
        if not aliases or catalog.has_surrogate(aliases) or "\0" in aliases:
            raise InstallInputError("invalid --aliases")
        try:
            index.read_aliases(aliases, required=True)
        except index.AliasesInvalid as error:
            raise InstallInputError(f"invalid --aliases: {error.reason}") from None
        try:
            resolved_aliases = os.path.realpath(aliases, strict=True)
        except OSError:
            raise InstallInputError("--aliases path cannot be resolved") from None

    cleaned_note = None
    if instructions_note is not None:
        try:
            cleaned_note = protocol.validate_instructions_note(instructions_note)
        except ValueError:
            raise InstallInputError("invalid --instructions-note") from None

    argv = ["uvx"]
    if package is not None:
        argv.extend(("--from", _from_value(package)))

    paths = state.LibraryState(library)
    catalog._check_root(library)
    try:
        with os.scandir(library) as entries:
            next(entries, None)
        library = Path(os.path.realpath(library, strict=True))
    except OSError:
        raise catalog.LibraryUnavailable(catalog.ROOT_UNREADABLE) from None
    argv.extend(("skill-crib", "serve", "--library", str(library)))
    if expose_skill_root:
        argv.append("--expose-skill-root")
    lexicon.load_lexicons(paths.lexicons_dir, selections)
    for selection in selections:
        try:
            value = selection if lexicon.is_language_tag(selection) else os.path.realpath(selection, strict=True)
        except OSError:
            raise InstallInputError("the selected language pack path cannot be resolved") from None
        argv.extend(("--lexicon", value))

    if normalized_scopes is not None:
        for scope in normalized_scopes:
            argv.extend(("--scope", scope))
    if resolved_aliases is not None:
        argv.extend(("--aliases", resolved_aliases))
    if cleaned_note is not None:
        argv.extend(("--instructions-note", cleaned_note))

    if project is not None:
        if not project or catalog.has_surrogate(project) or "\0" in project:
            raise InstallInputError("invalid --project path")
        target = state.resolve_project_config_path(client, Path(project))
    else:
        try:
            target = state.resolve_client_config_path(client) if config is None else Path(config)
        except (OSError, RuntimeError):
            raise InstallStateError() from None
    try:
        if project is not None:
            project_info = _Entry(Path(project).absolute()).stat()
            if project_info is None or (not _is_link(project_info) and not stat.S_ISDIR(project_info.st_mode)):
                raise InstallInputError("--project must be an existing directory")
        if project is None and (catalog.has_surrogate(str(target)) or "\0" in str(target) or config == ""):
            raise InstallInputError("invalid --config path")
        target = _normalize_config_target(target)
        if (
            client == "opencode"
            and project is not None
            and _Entry(target.with_name("opencode.jsonc")).stat() is not None
            and _Entry(target).stat() is None
        ):
            raise InstallInputError(
                "opencode.jsonc already exists in the project; update it manually or pass --config"
            )
        if not target.name:
            raise InstallStateError("the config path is not a regular file")
        backup = state.client_config_backup(target)
        lock = state.client_config_lock(target)
        _check_paths(target, backup, lock, library)
        _, planned = _render(_read_config(target), client, name, argv)

        description = f"{client} server {name} in {_display_path(target)}"
        if dry_run:
            return f"Would install {description}\n{planned}"

        target.parent.mkdir(parents=True, exist_ok=True)
        _check_paths(target, backup, lock, library)
        with _config_lock(lock):
            _check_paths(target, backup, lock, library)
            if (
                client == "opencode"
                and project is not None
                and _Entry(target.with_name("opencode.jsonc")).stat() is not None
                and _Entry(target).stat() is None
            ):
                raise InstallInputError(
                    "opencode.jsonc already exists in the project; update it manually or pass --config"
                )
            original = _read_config(target)
            data, _ = _render(original, client, name, argv)
            if original is not None:
                _atomic_replace(backup, original)
                description += f" (backup: {_display_path(backup)})"
            _atomic_replace(target, data)
        return f"Installed {description}"
    except OSError:
        raise InstallStateError() from None
