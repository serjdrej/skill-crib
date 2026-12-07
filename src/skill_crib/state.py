"""State paths and the local library registry, as defined in docs/contracts.md."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import NotRequired, TypedDict
from uuid import uuid4

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from skill_crib import rules

MAX_CONFIG_BYTES = 1_048_576

_Path = str | os.PathLike[str]
_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_IDENTITY = re.compile(r"/|[a-z]:/|(?:/{1,2}|[a-z]:/)[^/]+(?:/[^/]+)*")
_ABSOLUTE_PATH = re.compile(r"^(?:/|[A-Za-z]:[\\/]|\\\\)")
_FORBIDDEN_IDENTITY = re.compile(r"[\x00-\x1f\x7f]|/\.{1,2}(?:/|\Z)")


class StateError(Exception):
    """A fixed, path-free diagnostic for callers to report."""

    message = "the library registry cannot be used"

    def __init__(self) -> None:
        super().__init__(self.message)


class LibraryPathNotUnicode(StateError):
    message = "the library path is not Unicode text"


class LibraryIdentityError(StateError):
    message = "the library path cannot be recorded in the registry"


class StatePathOverlap(StateError):
    message = "a state path is inside the library"


class RegistryError(StateError):
    message = "the library registry cannot be used"


class LibraryKeyCollision(StateError):
    message = "the library key is already registered for a different identity"


class LibraryRecord(TypedDict):
    canonical_identity: str
    original_path: str
    resolved_path: NotRequired[str]


class Config(TypedDict):
    schema_version: int
    libraries: dict[str, LibraryRecord]


def _has_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(character) <= 0xDFFF for character in text)


def _is_within(path: str, root: str) -> bool:
    """Compare two canonical paths by component, counting equality."""
    return path == root or path.startswith(root.rstrip("/") + "/")


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _open_regular(path: _Path, flags: int) -> int:
    """Open a regular file without waiting on a FIFO."""
    descriptor = os.open(path, flags | getattr(os, "O_NONBLOCK", 0), 0o666)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise RegistryError()
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


@contextmanager
def _registry_lock(path: Path) -> Iterator[None]:
    """Serialize writers on a file that stays in place across registry replacements."""
    try:
        existing = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(existing.st_mode) or (
            os.name == "nt"
            and existing.st_reparse_tag in (stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT)
        ):
            raise RegistryError()

    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = _open_regular(path, flags)
    try:
        if os.name == "nt":
            msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(descriptor)


def _resolve_state_path(path: _Path) -> str:
    try:
        spelling = os.fspath(path)
        if _has_surrogate(spelling):
            raise RegistryError()
        resolved = os.path.realpath(spelling, strict=False)
    except (OSError, ValueError):
        raise RegistryError() from None
    if _has_surrogate(resolved):
        raise RegistryError()
    return resolved


def resolve_state_root() -> Path:
    """Resolve the first nonempty override, or the default under the user's home.

    Relative overrides are relative to the working directory. Only the default
    uses home expansion. This does not create the directory.
    """
    if root := os.environ.get("SKILL_CRIB_HOME"):
        return Path(_resolve_state_path(root))
    if xdg := os.environ.get("XDG_DATA_HOME"):
        return Path(_resolve_state_path(os.path.join(xdg, "skill-crib")))
    try:
        home = Path.home()
    except (OSError, RuntimeError, ValueError):
        raise RegistryError() from None
    return Path(_resolve_state_path(home / ".skill-crib"))


def resolve_client_config_path(client: str) -> Path:
    """Find the client's user config without creating or resolving it."""
    if client == "codex":
        if root := os.environ.get("CODEX_HOME"):
            return Path(root) / "config.toml"
        return Path.home() / ".codex" / "config.toml"
    if client == "opencode":
        if override := os.environ.get("OPENCODE_CONFIG"):
            return Path(override)
        if root := os.environ.get("XDG_CONFIG_HOME"):
            return Path(root) / "opencode" / "opencode.json"
        return Path.home() / ".config" / "opencode" / "opencode.json"
    return Path.home() / ".claude.json"


def client_config_backup(path: Path) -> Path:
    return path.with_name(path.name + ".skill-crib.bak")


def client_config_lock(path: Path) -> Path:
    return path.with_name(path.name + ".skill-crib.lock")


def resolve_project_config_path(client: str, project: Path) -> Path:
    """The conventional project-local config path for a supported client."""
    if client == "claude-code":
        return project / ".mcp.json"
    if client == "opencode":
        return project / "opencode.json"
    if client == "codex":
        return project / ".codex" / "config.toml"
    raise ValueError("unknown client")


def canonicalize_resolved_path(resolved: str, *, windows: bool, macos: bool) -> str:
    """Apply the platform's identity spelling to an already resolved path."""
    if _has_surrogate(resolved):
        raise LibraryPathNotUnicode()
    if windows:
        resolved = resolved.replace("\\", "/")
        if resolved[:8].lower() == "//?/unc/":
            resolved = "//" + resolved[8:]
        elif re.match(r"//\?/[A-Za-z]:/", resolved):
            resolved = resolved[4:]

    trimmed = resolved.rstrip("/")
    if not trimmed:
        trimmed = "/"
    elif windows and re.fullmatch(r"[A-Za-z]:", trimmed) and resolved.endswith("/"):
        trimmed += "/"

    if windows or macos:
        return rules.collision_key(trimmed)
    return unicodedata.normalize("NFC", trimmed)


def _canonicalize(resolved: str) -> str:
    return canonicalize_resolved_path(resolved, windows=os.name == "nt", macos=sys.platform == "darwin")


def _resolve_library_path(path: _Path) -> tuple[str, str]:
    try:
        resolved = os.path.realpath(os.fspath(path), strict=False)
    except UnicodeError:
        raise LibraryPathNotUnicode() from None
    except (OSError, ValueError):
        raise LibraryIdentityError() from None
    return resolved, _canonicalize(resolved)


def library_key(path: _Path) -> tuple[str, str]:
    """Return the derived key and canonical identity of a library path."""
    _, identity = _resolve_library_path(path)
    return rules.library_key_from_identity(identity), identity


def path_is_within_directory(path: Path, directory: Path) -> bool:
    """Compare both the path spellings and their resolved targets by component."""
    return _is_within(
        _canonicalize(os.path.abspath(path)), _canonicalize(os.path.abspath(directory))
    ) or _is_within(
        _canonicalize(_resolve_state_path(path)), _canonicalize(_resolve_state_path(directory))
    )


def _valid_identity(identity: str) -> bool:
    return _IDENTITY.fullmatch(identity) is not None and not _FORBIDDEN_IDENTITY.search(identity)


def _validate_config(document: object) -> None:
    """Check the config schema shape before applying its cross-rules."""
    if not isinstance(document, dict) or document.keys() != {"schema_version", "libraries"}:
        raise RegistryError()
    version = document["schema_version"]
    libraries = document["libraries"]
    # JSON Schema compares numbers by value. A bool is not a JSON number.
    if type(version) not in (int, Decimal) or version != 1 or not isinstance(libraries, dict):
        raise RegistryError()

    for key, record in libraries.items():
        if (not _KEY.fullmatch(key) or not isinstance(record, dict)
                or not {"canonical_identity", "original_path"} <= record.keys()
                or record.keys() - {"canonical_identity", "original_path", "resolved_path"}):
            raise RegistryError()
        identity = record["canonical_identity"]
        original = record["original_path"]
        if not isinstance(identity, str) or not _valid_identity(identity):
            raise RegistryError()
        if not isinstance(original, str) or not original:
            raise RegistryError()
        if "resolved_path" in record:
            resolved = record["resolved_path"]
            if (not isinstance(resolved, str) or not _ABSOLUTE_PATH.match(resolved)
                    or "\x00" in resolved or _has_surrogate(resolved)):
                raise RegistryError()
    if rules.violations("config", document):
        raise RegistryError()
    document["schema_version"] = 1


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise RegistryError()
        result[key] = value
    return result


def _invalid_constant(_: str) -> None:
    raise RegistryError()


def read_config(root: Path) -> Config:
    """Read the registry without selecting a library."""
    path = root / "config.json"
    try:
        try:
            with open(path, "rb", opener=_open_regular) as handle:
                data = handle.read(MAX_CONFIG_BYTES + 1)
        except FileNotFoundError:
            # A dangling link is a present but unreadable registry.
            try:
                path.lstat()
            except FileNotFoundError:
                return {"schema_version": 1, "libraries": {}}
            raise RegistryError() from None
        if len(data) > MAX_CONFIG_BYTES:
            raise RegistryError()
        document = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_float=Decimal,
            parse_constant=_invalid_constant,
        )
        _validate_config(document)
    except (OSError, ValueError, RecursionError, DecimalException, OverflowError):
        raise RegistryError() from None
    return document


def _directory_exists(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _record_anchor(record: LibraryRecord) -> Path:
    original = Path(record["original_path"])
    if "resolved_path" not in record:
        return original
    anchor = Path(record["resolved_path"])
    if not anchor.is_absolute() or _canonicalize(os.path.realpath(anchor)) != record["canonical_identity"]:
        raise RegistryError()
    if original.is_absolute() and _directory_exists(original):
        if not _directory_exists(anchor) or not original.samefile(anchor):
            raise RegistryError()
    return anchor


def _registered_path(record: LibraryRecord, *, allow_partial: bool = False) -> Path | None:
    try:
        return _find_registered_path(record, allow_partial=allow_partial)
    except OSError:
        raise RegistryError() from None


def _require_same_physical_library(record: LibraryRecord, candidate: Path) -> None:
    registered = _registered_path(record, allow_partial=True)
    if registered is not None and not registered.samefile(candidate):
        raise LibraryKeyCollision()


def _find_registered_path(record: LibraryRecord, *, allow_partial: bool) -> Path | None:
    identity = record["canonical_identity"]
    canonical = Path(identity)
    anchor = _record_anchor(record)
    if not canonical.is_absolute():
        raise ValueError("the identity is not absolute on this platform")

    # A live absolute anchor is this library only while its real path is still
    # the recorded identity. A retargeted junction must refuse: returning None
    # makes doctor --prune delete the index and the registry record. An anchor
    # that still matches stays in the result, and the scan below still rejects
    # a second physical directory with the same identity.
    found = None
    if anchor.is_absolute() and _directory_exists(anchor):
        if _canonicalize(os.path.realpath(anchor)) != identity:
            raise RegistryError()
        found = anchor
    partial = False
    pending = [(Path(canonical.anchor), 1)]
    while pending:
        path, depth = pending.pop()
        try:
            if depth == len(canonical.parts):
                if _canonicalize(os.path.realpath(path, strict=True)) == identity:
                    if found is not None and not found.samefile(path):
                        raise LibraryKeyCollision()
                    found = path
                continue
            with os.scandir(path) as entries:
                pending.extend(
                    (path / entry.name, depth + 1) for entry in entries
                    if not _has_surrogate(entry.name) and _canonicalize(entry.name) == canonical.parts[depth]
                    and entry.is_dir()
                )
        except (FileNotFoundError, NotADirectoryError):
            continue
        except PermissionError:
            if (
                not allow_partial or partial or not anchor.is_absolute()
                or path not in anchor.parent.parents
                or _canonicalize(os.path.realpath(anchor.parent)) != _canonicalize(str(canonical.parent))
            ):
                raise
            partial = True
            pending.append((anchor.parent, len(canonical.parts) - 1))
            continue
    if partial and found is None:
        raise RegistryError()
    return found


@dataclass(frozen=True, init=False)
class LibraryState:
    """The paths for one library. Construct again to resolve a new library path."""

    root: Path
    key: str
    canonical_identity: str
    original_path: str
    resolved_path: str

    def __init__(self, library: _Path, *, root: _Path | None = None) -> None:
        original_path = os.fspath(library)
        resolved, identity = _resolve_library_path(original_path)
        key = rules.library_key_from_identity(identity)
        record = {"canonical_identity": identity, "original_path": original_path, "resolved_path": resolved}
        try:
            _validate_config({"schema_version": 1, "libraries": {key: record}})
        except RegistryError:
            raise LibraryIdentityError() from None
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "canonical_identity", identity)
        object.__setattr__(self, "original_path", original_path)
        object.__setattr__(self, "resolved_path", resolved)
        object.__setattr__(self, "root", resolve_state_root() if root is None else Path(_resolve_state_path(root)))

    @property
    def config_path(self) -> Path:
        return self.root / "config.json"

    @property
    def library_dir(self) -> Path:
        return self.root / "libraries" / self.key

    @property
    def index_path(self) -> Path:
        return self.library_dir / "index.json"

    @property
    def aliases_path(self) -> Path:
        return self.library_dir / "aliases.json"

    @property
    def lexicons_dir(self) -> Path:
        return self.root / "lexicons"

    def check_paths(self, *paths: _Path) -> None:
        """Check the required paths and any additional targets before state I/O."""
        library = self.canonical_identity
        root = _canonicalize(_resolve_state_path(self.root))
        if _is_within(root, library) or _is_within(library, root):
            raise StatePathOverlap()
        for path in (self.config_path, self.library_dir, self.index_path, *paths):
            resolved = _canonicalize(_resolve_state_path(path))
            if _is_within(resolved, library):
                raise StatePathOverlap()

    def read_config(self) -> Config:
        """Read and validate the current registry, including this key's ownership."""
        self.check_paths()
        return self._read_config()

    def _read_config(self) -> Config:
        document = read_config(self.root)
        record = document["libraries"].get(self.key)
        candidate = Path(self.resolved_path)
        try:
            if record is None:
                if _directory_exists(candidate):
                    _require_same_physical_library({
                        "canonical_identity": self.canonical_identity,
                        "original_path": self.original_path,
                        "resolved_path": self.resolved_path,
                    }, candidate)
                return document
            if record["canonical_identity"] != self.canonical_identity:
                raise LibraryKeyCollision()
            if _directory_exists(candidate):
                _require_same_physical_library(record, candidate)
            else:
                _record_anchor(record)
        except (OSError, ValueError):
            raise RegistryError() from None
        return document

    def prepare_registry_update(self) -> Path:
        """Check the registry write paths before a caller creates any state."""
        temporary = self.root / f".config-{uuid4().hex}.tmp"
        self.check_paths(self.root / "config.lock", temporary)
        return temporary

    def register_library(self, *, temporary: Path | None = None) -> None:
        """Update this library's record and atomically publish the registry."""
        lock = self.root / "config.lock"
        if temporary is None:
            temporary = self.prepare_registry_update()
        else:
            if temporary.parent != self.root or not re.fullmatch(r"\.config-[0-9a-f]{32}\.tmp", temporary.name):
                raise RegistryError()
            self.check_paths(lock, temporary)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with _registry_lock(lock):
                self._register_library_locked(temporary)
        except OSError:
            raise RegistryError() from None

    def _register_library_locked(self, temporary: Path) -> None:
        document = self._read_config()
        document["libraries"][self.key] = {
            "canonical_identity": self.canonical_identity,
            "original_path": self.original_path,
            "resolved_path": self.resolved_path,
        }
        self._replace_config(temporary, document)

    @contextmanager
    def remove_registry_record(self, record: LibraryRecord) -> Iterator[Callable[[], None]]:
        """Check the orphan record under the registry lock and allow its removal."""
        temporary = self.prepare_registry_update()
        try:
            with _registry_lock(self.root / "config.lock"):
                document = self._read_config()
                if document["libraries"].get(self.key) != record:
                    raise RegistryError()

                def remove() -> None:
                    del document["libraries"][self.key]
                    self._replace_config(temporary, document)

                yield remove
        except OSError:
            raise RegistryError() from None

    def _replace_config(self, temporary: Path, document: Config) -> None:
        data = (json.dumps(document, indent=2) + "\n").encode("utf-8")
        if len(data) > MAX_CONFIG_BYTES:
            raise RegistryError()
        created = False
        try:
            with temporary.open("xb") as handle:
                created = True
                handle.write(data)
            os.replace(temporary, self.config_path)
            created = False
        finally:
            if created:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass  # Preserve the original failure if cleanup is also refused.
