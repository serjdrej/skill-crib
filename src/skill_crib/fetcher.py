"""Resolve and fetch pinned Git trees for review without checking them out."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from array import array
from collections import Counter
from collections.abc import Generator, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager, ExitStack, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import DecimalException
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, NotRequired, TypedDict
from urllib.parse import unquote
from uuid import uuid4

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

from skill_crib import rules
from skill_crib.library_lock import LibraryLock, _format_utc, _utc_timestamp, _windows_link
from skill_crib.lockfile import LockFileUnusable, _atomic_replace, _entry_path, _REVISION, _SHA256
from skill_crib.markdown import is_markdown
from skill_crib.sources import Source, _fields, _is_current_version, _matches, _read_json_file, _REMOTE_URL, _SOURCE_ID
from skill_crib.state import LibraryState, StateError

COPY_POLICY_REVISION = "policy-v5"
MAX_FETCH_RECORD_BYTES = 4096

# Entries are checked before any blobs are materialized. These budgets also
# bound the table retained in memory and each individual blob read from Git.
_MAX_ENTRIES = rules.MAX_REVIEW_ENTRIES
_MAX_DEPTH = 64
_MAX_BLOB_BYTES = 16 * 1024 * 1024
_MAX_TREE_BYTES = 256 * 1024 * 1024
_MAX_TREE_OUTPUT_BYTES = 16 * 1024 * 1024
_MAX_PACK_BYTES = _MAX_TREE_BYTES + 32 * 1024 * 1024
_MAX_REMOTE_STDOUT_BYTES = 1024 * 1024
_MAX_FETCH_DIAGNOSTIC_BYTES = 1024 * 1024
_FETCH_POLL_SECONDS = 0.01
_REMOTE_TIMEOUT_SECONDS = 120.0
_MAX_BATCH_BYTES = 16 * 1024 * 1024
_MODES = ("100644", "100755", "120000", "160000")
_REGULAR_MODES = _MODES[:2]
_SCRIPT_SUFFIXES = frozenset({
    ".bash", ".bat", ".cmd", ".fish", ".js", ".jsx", ".lua", ".mjs", ".cjs",
    ".pl", ".ps1", ".py", ".rb", ".sh", ".ts", ".tsx", ".zsh",
})
_COPY_SUFFIXES = _SCRIPT_SUFFIXES | frozenset({
    ".cfg", ".conf", ".csv", ".css", ".html", ".ini", ".json", ".jsonl", ".markdown",
    ".md", ".rst", ".sql", ".svg", ".toml", ".tsv", ".txt", ".xml", ".yaml", ".yml",
})
_CONNECTOR_FILES = frozenset({".mcp.json", "mcp.json", "mcp-config.json", "connector.json", "connectors.json"})
_NOTICE = re.compile(
    r"(?:third-party-|third_party_)?(?:licen[cs]es?|copying|notices?|authors|attribution|credits)(?:\.(?:md|rst|txt))?\Z"
)
_METADATA_FILES = frozenset({"version"})
_WINDOWS_NAME = re.compile(
    r'[<>:"|?*]|[. ]\Z|^(?:aux|con|conin\$|conout\$|nul|prn|(?:com|lpt)[1-9¹²³]) *(?:\.|\Z)',
    re.IGNORECASE,
)
_TEXT_OMISSION = "content is not UTF-8 text without NUL or BOM"

_MD_BRACKET = re.compile(r"\\[^\n]|[\[\]]")
_MD_DESTINATION_START = re.compile(r"\(\s*(<(?:\\[^\n]|[^\\<>\n])*>)?")
_MD_DESTINATION_PART = re.compile(r"\\[^\n]|[^\s()\\]+|[()]")
_MD_DESTINATION_END = re.compile(
    r"""(?:[ \t]+(?:"(?:\\[^\n]|[^\\"\n])*"|'(?:\\[^\n]|[^\\'\n])*'"""
    r"""|\((?:\\[^\n]|[^\\()\n])*\)))?\s*\)"""
)
_MD_DEFINITION = re.compile(r"^[ ]{0,3}\[[^\]\n]+\]:[ \t]*(<(?:\\[^\n]|[^\\<>\n])+>|[^\s]+)", re.MULTILINE)
_MD_GROUP_TOKEN = re.compile(r"\\[^\n]|[()]|\s+")
_MD_ATX = re.compile(r"[ ]{0,3}#{1,6}(?:[ \t]|$)")
_MD_SETEXT = re.compile(r"[ ]{0,3}(?:=+|-+)[ \t]*$")
_MD_THEMATIC = re.compile(r"[ ]{0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$")
_MD_LIST = re.compile(r"([ ]{0,3})([-+*]|\d{1,9}[.)])(?:([ \t]+)|$)")
_MD_QUOTE = re.compile(r"[ ]{0,3}>[ \t]?")
_MD_FENCE = re.compile(r"[ ]{0,3}(`{3,}|~{3,})")
# shortcut: content past 100 nested containers is read as paragraph text to keep parsing linear
_MAX_MD_CONTAINERS = 100
_BACKTICKS = re.compile(r"(?<!\\)(\\*)`+")
_URI = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*:|//)")
_EXPLICIT_HELPER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+.-]*::")
_BLOB_LIMIT_REFUSAL = re.compile(
    rb"^(?:fatal: remote error: |remote: (?:error: )?)filter 'blob:limit(?:=[0-9]+)?' "
    rb"(?:not supported|not allowed|disabled|forbidden)\r?$",
    re.MULTILINE,
)
_GIT = ("git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.longpaths=true")


class RemoteFetchError(Exception):
    exit_code = 4

    def __init__(self) -> None:
        super().__init__("Git could not resolve or fetch the pinned revision")


class _BlobLimitRefused(RemoteFetchError):
    """The server explicitly rejected the requested blob size filter."""


class InternalError(Exception):
    exit_code = 7

    def __init__(self) -> None:
        super().__init__("the local Git executable or importer could not process the revision")


class FetchRecordUnusable(StateError):
    message = "the review material or fetch record cannot be used"
    exit_code = 5


class SourcePathRefused(ValueError):
    exit_code = 2


class FetchRecord(TypedDict):
    schema_version: int
    source: str
    revision: str
    status: str
    started_at: str
    completed_at: NotRequired[str]


class Entry(TypedDict):
    path: str
    mode: str
    matched: list[str]
    size: NotRequired[int]
    sha256: NotRequired[str]
    commit: NotRequired[str]


class Omission(TypedDict):
    path: str
    reason: str


class Selection(TypedDict):
    imported: list[str]
    omitted: list[Omission]


class DanglingReference(TypedDict):
    skill: str
    file: str
    reference: str


@dataclass(frozen=True)
class InventoryEntry:
    path: str
    mode: str
    size: int | None
    object_id: str
    matched: tuple[str, ...]


@dataclass(frozen=True)
class FetchResult:
    directory: Path
    entries: list[Entry]
    selection: Selection
    excluded_skills: list[str]
    dangling_references: list[DanglingReference]


def validate_fetch_record(document: Any) -> FetchRecord:
    """Validate the fetch record schema and return its normalized record."""
    if not (
        _fields(document, {"schema_version", "source", "revision", "status", "started_at"}, {"completed_at"})
        and _is_current_version(document["schema_version"])
        and _matches(_SOURCE_ID, document["source"])
        and _matches(_REVISION, document["revision"])
        and document["status"] in ("fetching", "complete", "failed")
        and _utc_timestamp(document["started_at"])
        and ("completed_at" not in document
             or (document["status"] != "fetching" and _utc_timestamp(document["completed_at"])))
    ):
        raise FetchRecordUnusable()
    return {**document, "schema_version": 1}


def _stat(path: Path, *, directory: bool) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if _windows_link(info) or not check(info.st_mode):
        raise FetchRecordUnusable()
    return info


def _long_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def _check_state_paths(state: LibraryState, directory: Path, *files: Path) -> bool:
    """Check containment and reject links or special files along state paths."""
    try:
        state.check_paths(directory, *files)
        directory = _long_path(directory)
        parent = _long_path(state.root)
        for part in (None, *directory.relative_to(parent).parts):
            if part is not None:
                parent /= part
            if _stat(parent, directory=True) is None:
                return False
        for path in files:
            _stat(_long_path(path), directory=False)
    except (OSError, ValueError, StateError):
        raise FetchRecordUnusable() from None
    return True


def review_directory(state: LibraryState, source_id: str, revision: str) -> Path:
    """Return the per-revision review directory."""
    if not _matches(_SOURCE_ID, source_id) or not _matches(_REVISION, revision):
        raise FetchRecordUnusable()
    return _long_path(state.library_dir / "review" / f"{source_id}@{revision}")


def read_fetch_record(state: LibraryState, source_id: str, revision: str) -> FetchRecord | None:
    """Read the record for the requested material, or return None when absent."""
    directory = review_directory(state, source_id, revision)
    return _read_fetch_record(state, directory, source_id, revision)


def _read_fetch_record(state: LibraryState, directory: Path, source_id: str, revision: str) -> FetchRecord | None:
    path = directory / ".fetched.json"
    try:
        if not _check_state_paths(state, directory, path):
            return None
        result = _read_json_file(path, limit=MAX_FETCH_RECORD_BYTES)
        if result is None:
            return None
        record = validate_fetch_record(result[0])
        if (record["source"], record["revision"]) == (source_id, revision):
            return record
    except (OSError, ValueError, DecimalException, RecursionError, FetchRecordUnusable):
        pass
    raise FetchRecordUnusable()


def _record_time() -> str:
    return _format_utc(datetime.now(UTC))


def _write_record(state: LibraryState, directory: Path, record: FetchRecord) -> None:
    path = directory / ".fetched.json"
    temporary = directory / f".record-{uuid4().hex}.tmp"
    _check_state_paths(state, directory, path, temporary)
    data = (json.dumps(validate_fetch_record(record)) + "\n").encode("utf-8")
    try:
        if len(data) > MAX_FETCH_RECORD_BYTES:
            raise FetchRecordUnusable()
        _atomic_replace(temporary, path, data)
    except LockFileUnusable:
        raise FetchRecordUnusable() from None


def _git_env(*, allow_local: bool = False) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ALLOW_PROTOCOL="https:ssh:file" if allow_local else "https:ssh",
        GIT_NO_LAZY_FETCH="1",
        GIT_SSH_COMMAND="ssh -oBatchMode=yes",
        SSH_ASKPASS_REQUIRE="never",
        LC_ALL="C",
    )
    env.pop("SSH_ASKPASS", None)
    return env


def _git_cwd(path: Path) -> str:
    cwd = str(path)
    if os.name == "nt":
        if cwd[:8].lower() == "\\\\?\\unc\\":
            return "\\\\" + cwd[8:]
        if cwd.startswith("\\\\?\\") and cwd[5:7] == ":\\":
            return cwd[4:]
    return cwd


def _git(
    *args: str, cwd: Path, remote: bool = False, allow_local: bool = False, input_data: bytes | None = None
) -> bytes:
    if remote:
        return _git_remote(args, cwd, allow_local=allow_local, input_data=input_data)
    windows_init = os.name == "nt" and args[:1] == ("init",)
    try:
        result = subprocess.run(
            [*_GIT, *args], cwd=_git_cwd(cwd), env=_git_env(allow_local=allow_local),
            stdin=subprocess.DEVNULL if input_data is None else None, input=input_data,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
        )
    except (OSError, ValueError) as error:
        if windows_init and isinstance(error, OSError) and (
            error.errno == errno.ENAMETOOLONG or getattr(error, "winerror", None) in (206, 267)
        ):
            raise FetchRecordUnusable() from None
        raise InternalError() from None
    # shortcut: Windows cwd and Git's $GIT_DIR hit limits near 250 characters even with core.longpaths.
    if windows_init and result.returncode:
        diagnostic = result.stderr.lower()
        if b"filename too long" in diagnostic or (b"$git_dir" in diagnostic and b"too big" in diagnostic):
            raise FetchRecordUnusable()
    _check_git_result(result.returncode, result.stderr, remote=False)
    return result.stdout


def _git_remote(args: tuple[str, ...], cwd: Path, *, allow_local: bool, input_data: bytes | None) -> bytes:
    try:
        with ExitStack() as files:
            stdout = files.enter_context(tempfile.TemporaryFile())
            stderr = files.enter_context(tempfile.TemporaryFile())
            stdin = subprocess.DEVNULL
            if input_data is not None:
                stdin = files.enter_context(tempfile.TemporaryFile())
                stdin.write(input_data)
                stdin.seek(0)
            with _remote_process(args, cwd, allow_local=allow_local, stdin=stdin, stdout=stdout, stderr=stderr) as (
                process, job,
            ):
                returncode = _wait_remote(process, (stdout, _MAX_REMOTE_STDOUT_BYTES),
                                          (stderr, _MAX_FETCH_DIAGNOSTIC_BYTES), job=job)
            _check_git_result(returncode, _read_remote_output(stderr, _MAX_FETCH_DIAGNOSTIC_BYTES), remote=True)
            return _read_remote_output(stdout, _MAX_REMOTE_STDOUT_BYTES)
    except OSError:
        raise FetchRecordUnusable() from None


def _check_git_result(returncode: int, stderr: bytes, *, remote: bool) -> None:
    if returncode:
        diagnostic = stderr.partition(b"\n")[0]
        missing_helper = diagnostic.startswith(b"git: '") and b"' is not a git command." in diagnostic
        if not remote or returncode in (126, 127, 129) or returncode < 0 or missing_helper:
            raise InternalError()
        if _BLOB_LIMIT_REFUSAL.search(stderr):
            raise _BlobLimitRefused()
        raise RemoteFetchError()


def _rmtree(directory: Path) -> None:
    def onexc(remove, path, error):
        if os.name != "nt" or remove not in (os.unlink, os.rmdir) or not isinstance(error, OSError):
            raise error
        with suppress(FileNotFoundError):
            for _ in range(25):
                winerror = getattr(error, "winerror", None)
                if winerror == 5:  # Access denied, a read-only object, or delete-pending.
                    try:
                        info = os.lstat(path)
                    except PermissionError as stat_error:
                        if getattr(stat_error, "winerror", None) != 5:
                            raise
                        time.sleep(_FETCH_POLL_SECONDS)
                    else:
                        # A link can point outside the tree. Never chmod or retry it.
                        if _windows_link(info) or stat.S_ISLNK(info.st_mode):
                            raise error
                        if info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
                            os.chmod(path, stat.S_IWRITE)
                        else:
                            time.sleep(_FETCH_POLL_SECONDS)
                elif winerror in (32, 145):
                    # Sharing violation, or a directory whose child is still delete-pending.
                    time.sleep(_FETCH_POLL_SECONDS)
                else:
                    raise error
                try:
                    remove(path)
                    return
                except FileNotFoundError:
                    return
                except OSError as retry_error:
                    error = retry_error
            raise error

    shutil.rmtree(_long_path(directory), onexc=onexc)


@contextmanager
def _object_directory(*, parent: Path | None = None) -> Iterator[Path]:
    try:
        prefix = "skill-crib-git-" if parent is None else "g-"
        directory = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    except OSError:
        raise FetchRecordUnusable() from None
    failed = False
    try:
        _git("init", "--bare", "--quiet", "--template=", "--object-format=sha1", cwd=directory)
        yield directory
    except BaseException:
        failed = True
        raise
    finally:
        try:
            _rmtree(directory)
        except OSError:
            if not failed and os.path.lexists(_long_path(directory)):
                raise FetchRecordUnusable() from None


def _pack_bytes(repository: Path) -> int:
    total = 0
    seen = set()
    with os.scandir(_long_path(repository) / "objects" / "pack") as files:
        for entry in files:
            if entry.name.startswith("tmp_pack_") or entry.name.endswith(".pack"):
                # index-pack may finalize a temporary pack between scandir and stat.
                try:
                    info = os.stat(entry.path, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                identity = info.st_dev, info.st_ino
                if not info.st_ino or identity not in seen:
                    total += info.st_size
                    seen.add(identity)
    return total


if os.name == "nt":
    class _BasicJobLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedJobLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicJobLimits), ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _JobBasicAccounting(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
            ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
            ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    _kernel32 = ctypes.windll.kernel32
    _kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.QueryInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD,
    )
    _kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _resume_process = ctypes.windll.ntdll.NtResumeProcess
    _resume_process.argtypes = (wintypes.HANDLE,)
    _resume_process.restype = wintypes.LONG

    _CREATE_SUSPENDED = 0x00000004
    _JOB_BASIC_ACCOUNTING_INFORMATION = 1
    _JOB_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

    def _job_active_processes(job: int) -> int | None:
        """Active processes in the job, or None when the query fails."""
        info = _JobBasicAccounting()
        try:
            queried = _kernel32.QueryInformationJobObject(
                job, _JOB_BASIC_ACCOUNTING_INFORMATION, ctypes.byref(info), ctypes.sizeof(info), None,
            )
        except OSError:
            return None
        if not queried:
            return None
        return int(info.ActiveProcesses)

    def _wait_job_empty(job: int, *, timeout: float = 5.0) -> None:
        # TerminateJobObject returns before helpers close handles. Poll until
        # none remain so the object directory can be removed.
        deadline = time.monotonic() + timeout
        while True:
            active = _job_active_processes(job)
            if active is None or active <= 0 or time.monotonic() >= deadline:
                return
            time.sleep(_FETCH_POLL_SECONDS)


def _create_fetch_job() -> int | None:
    handle = _kernel32.CreateJobObjectW(None, None)
    if not handle:
        return None
    configured = False
    try:
        limits = _ExtendedJobLimits()
        limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        configured = _kernel32.SetInformationJobObject(
            handle, _JOB_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits),
        )
        return handle if configured else None
    finally:
        if not configured:
            _kernel32.CloseHandle(handle)


def _abandon_suspended(process: subprocess.Popen) -> None:
    with suppress(OSError):
        process.kill()
    with suppress(OSError, subprocess.TimeoutExpired):
        process.wait(timeout=5)


@contextmanager
def _remote_process(
    args: Iterable[str], cwd: Path, *, allow_local: bool,
    stdin: int | BinaryIO, stdout: int | BinaryIO, stderr: BinaryIO,
) -> Iterator[tuple[subprocess.Popen, int | None]]:
    # On Windows the kill-on-close job has to own Git before any thread runs.
    # Otherwise a helper can outlive the parent, so a failed job is a refusal.
    job = None
    if os.name == "nt":
        try:
            job = _create_fetch_job()
        except OSError:
            raise InternalError() from None
        if not job:
            raise InternalError()
    try:
        try:
            process = subprocess.Popen(
                [*_GIT, *args], cwd=_git_cwd(cwd), env=_git_env(allow_local=allow_local),
                stdin=stdin, stdout=stdout, stderr=stderr, start_new_session=os.name != "nt",
                creationflags=_CREATE_SUSPENDED if job else 0,
            )
        except (OSError, ValueError):
            raise InternalError() from None
        if job:
            handle = getattr(process, "_handle", None)
            try:
                assigned = handle is not None and bool(_kernel32.AssignProcessToJobObject(job, int(handle)))
            except OSError:
                assigned = False
            if not assigned:
                _abandon_suspended(process)
                raise InternalError()
            if _resume_process(int(handle)) < 0:
                _stop_fetch(process, job)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
                raise InternalError()
        yield process, job
    finally:
        if job:
            # A helper can outlive the parent and still hold the directory.
            with suppress(OSError):
                if _job_active_processes(job):
                    if _kernel32.TerminateJobObject(job, 1):
                        _wait_job_empty(job)
            _kernel32.CloseHandle(job)


def _stop_fetch(process: subprocess.Popen, job: int | None = None) -> None:
    # Stop transport and index-pack with the parent. An orphaned index-pack can
    # still write into the object directory or prevent its removal on Windows.
    if os.name == "nt":
        if job:
            with suppress(OSError):
                if _kernel32.TerminateJobObject(job, 1):
                    # The call returns before helpers release the directory.
                    _wait_job_empty(job)
                    return
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                ["taskkill.exe", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=5,
            )
    else:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
            return
    with suppress(ProcessLookupError):
        process.kill()


def _read_remote_output(stream: BinaryIO, limit: int) -> bytes:
    stream.seek(0)
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise RemoteFetchError()
    return data


def _wait_remote(
    process: subprocess.Popen, *outputs: tuple[BinaryIO, int],
    repository: Path | None = None, job: int | None = None,
) -> int:
    deadline = time.monotonic() + _REMOTE_TIMEOUT_SECONDS
    try:
        while True:
            if any(os.fstat(stream.fileno()).st_size > limit for stream, limit in outputs):
                raise RemoteFetchError()
            if repository is not None and _pack_bytes(repository) > _MAX_PACK_BYTES:
                raise RemoteFetchError()
            if process.returncode is not None:
                return process.returncode
            if process.poll() is not None:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RemoteFetchError()
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=min(remaining, _FETCH_POLL_SECONDS))
    except BaseException:
        with suppress(OSError):
            _stop_fetch(process, job)
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=5)
        raise


def _bounded_fetch(repository: Path, args: list[str], *, allow_local: bool) -> None:
    try:
        with tempfile.TemporaryFile(dir=_long_path(repository)) as diagnostic:
            with _remote_process(
                args, repository, allow_local=allow_local,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=diagnostic,
            ) as (process, job):
                returncode = _wait_remote(
                    process, (diagnostic, _MAX_FETCH_DIAGNOSTIC_BYTES), repository=repository, job=job,
                )
            _check_git_result(
                returncode, _read_remote_output(diagnostic, _MAX_FETCH_DIAGNOSTIC_BYTES), remote=True,
            )
    except OSError:
        raise FetchRecordUnusable() from None


def _fetch_object(
    repository: Path, url: str, object_id: str, *, allow_local: bool, blob_filter: str | None = None,
) -> None:
    options = []
    if blob_filter is not None:
        # Git needs a named promisor remote to accept a pack with missing
        # blobs. Servers without the filter capability send an ordinary pack.
        _git("remote", "add", "--", "inventory", url, cwd=repository)
        url = "inventory"
        options.append("--filter=" + blob_filter)
    # --keep forces a pack even for small transfers, so the watcher sees the
    # incoming bytes before Git can expand them into loose objects.
    _bounded_fetch(repository, [
        "fetch", "--quiet", "--keep", "--no-auto-maintenance", "--no-tags",
        "--no-recurse-submodules", "--no-write-fetch-head", "--depth=1", *options, "--", url, object_id,
    ], allow_local=allow_local)


def resolve_revision(url: str, ref: str | None = None, *, allow_local: bool = False) -> tuple[str, str]:
    """Pin a branch, tag, HEAD or commit. Local repositories require opt-in."""
    url = _git_url(url, allow_local=allow_local)
    if _matches(_REVISION, ref.lower() if isinstance(ref, str) else None):
        return ref.lower(), ref
    requested = "HEAD" if ref is None else ref
    names = (requested,) if requested == "HEAD" or requested.startswith("refs/") else (
        f"refs/heads/{requested}", f"refs/tags/{requested}",
    )
    try:
        remote_names = {name: name.encode("utf-8") for name in names}
    except UnicodeError:
        raise RemoteFetchError() from None
    with _object_directory() as repository:
        output = _git("ls-remote", "--", url, *names, cwd=repository, remote=True, allow_local=allow_local)
        refs = {}
        for line in output.splitlines():
            oid, separator, name = line.partition(b"\t")
            revision = oid.decode("ascii", errors="replace")
            if separator and _matches(_REVISION, revision):
                refs[name] = revision
        for name in names:
            if oid := refs.get(remote_names[name]):
                if name.startswith("refs/tags/"):
                    # Both lightweight and annotated tags can point at non-commits.
                    _fetch_object(repository, url, oid, allow_local=allow_local, blob_filter="blob:none")
                    oid = _commit(repository, oid)
                return oid, requested
    raise RemoteFetchError()


def _git_url(url: str, *, allow_local: bool = False) -> str:
    if _EXPLICIT_HELPER.match(url):
        raise RemoteFetchError()
    if url.lower().startswith("file://"):
        if allow_local:
            return url
        raise RemoteFetchError()
    if "\\" not in url and _matches(_REMOTE_URL, url):
        return url
    if allow_local and "://" not in url and (":" not in url or os.path.isabs(url)):
        return os.path.abspath(url)
    raise RemoteFetchError()


def _commit(repository: Path, object_id: str) -> str:
    output = _git("rev-parse", "--verify", "--end-of-options", object_id + "^{commit}", cwd=repository, remote=True)
    revision = output.rstrip(b"\n").decode("ascii", errors="replace")
    if not _matches(_REVISION, revision):
        raise InternalError()
    return revision


def _path_parts(path: str) -> tuple[str, ...]:
    return PurePosixPath(path).parts


def _tree_entry_path(path: object) -> bool:
    return _entry_path(path) and bool(_path_parts(path))


def _within(path: tuple[str, ...], directory: tuple[str, ...]) -> bool:
    return path[: len(directory)] == directory


def _check_source_path(path: str, dotted: bool) -> None:
    try:
        rules.check_source_path(path, dotted_source_path=dotted)
    except ValueError:
        raise SourcePathRefused("source_path is blocked by the copy policy") from None


def _metadata_matches(path: str, mode: str) -> tuple[str, ...]:
    matches = []
    if PurePosixPath(path).suffix.lower() in _SCRIPT_SUFFIXES:
        matches.append("suffix")
    if mode == "100755":
        matches.append("executable_bit")
    if mode not in _REGULAR_MODES:
        matches.append("git_mode")
    return tuple(matches)


def _tree_rows(repository: Path, revision: str) -> Generator[bytes, None, None]:
    command = [*_GIT, "ls-tree", "--full-tree", "-r", "-l", "-z", revision, "--"]
    try:
        with subprocess.Popen(
            command, cwd=_git_cwd(repository), env=_git_env(), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as process:
            assert process.stdout is not None
            try:
                remaining = _MAX_TREE_OUTPUT_BYTES
                pending = bytearray()
                while chunk := process.stdout.read1(min(64 * 1024, remaining + 1)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise SourcePathRefused("the Git tree exceeds the review limits")
                    pending.extend(chunk)
                    start = 0
                    while (end := pending.find(b"\x00", start)) != -1:
                        yield bytes(pending[start:end])
                        start = end + 1
                    del pending[:start]
                if process.wait() != 0 or pending:
                    raise InternalError()
            finally:
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        process.kill()
    except (OSError, ValueError) as error:
        if isinstance(error, SourcePathRefused):
            raise
        raise InternalError() from None


def _inventory(repository: Path, revision: str, *, filtered: bool = False) -> tuple[InventoryEntry, ...]:
    if _commit(repository, revision) != revision:
        raise RemoteFetchError()
    entries = []
    total = 0
    with closing(_tree_rows(repository, revision)) as rows:
        for row in rows:
            if len(entries) >= _MAX_ENTRIES:
                raise SourcePathRefused("the Git tree exceeds the review limits")
            try:
                metadata, name = row.split(b"\t", 1)
                mode, kind, oid, size = metadata.decode("ascii").split()
            except ValueError:
                raise InternalError() from None
            try:
                path = name.decode("utf-8")
            except UnicodeDecodeError:
                raise SourcePathRefused("the Git tree contains a path outside the review profile") from None
            if not _tree_entry_path(path) or len(_path_parts(path)) > _MAX_DEPTH:
                raise SourcePathRefused("the Git tree contains a path outside the review profile")
            if not _matches(_REVISION, oid) or mode not in _MODES:
                raise InternalError()
            if mode == "160000" and kind == "commit" and size == "-":
                byte_size = None
            elif mode != "160000" and kind == "blob":
                if filtered and size in ("BAD", "-"):
                    raise SourcePathRefused("a Git tree entry exceeds the review size limit")
                try:
                    byte_size = int(size)
                except ValueError:
                    raise InternalError() from None
                if not 0 <= byte_size <= _MAX_BLOB_BYTES:
                    raise SourcePathRefused("a Git tree entry exceeds the review size limit")
                total += byte_size
            else:
                raise InternalError()
            if total > _MAX_TREE_BYTES:
                raise SourcePathRefused("the Git tree exceeds the review limits")
            entries.append(InventoryEntry(path, mode, byte_size, oid, _metadata_matches(path, mode)))
    if not entries:
        raise SourcePathRefused("the Git tree is empty")
    entries.sort(key=lambda entry: entry.path)
    if any(a.path == b.path for a, b in zip(entries, entries[1:])):
        raise SourcePathRefused("the Git tree contains duplicate paths")
    return tuple(entries)


def inventory(
    url: str, revision: str, *, source_path: str = ".", dotted_source_path: bool = False, allow_local: bool = False,
) -> tuple[InventoryEntry, ...]:
    """Read pinned tree metadata, including the size of each blob within the review limits."""
    _check_source_path(source_path, dotted_source_path)
    if not _matches(_REVISION, revision):
        raise RemoteFetchError()
    url = _git_url(url, allow_local=allow_local)
    try:
        with _object_directory() as repository:
            # Git excludes blobs whose size is greater than or equal to the filter.
            blob_filter = f"blob:limit={_MAX_BLOB_BYTES + 1}"
            _fetch_object(repository, url, revision, allow_local=allow_local, blob_filter=blob_filter)
            return _inventory(repository, revision, filtered=True)
    except _BlobLimitRefused:
        # Retry in a fresh repository. The unfiltered fetch has the same pack limit.
        with _object_directory() as repository:
            _fetch_object(repository, url, revision, allow_local=allow_local)
            return _inventory(repository, revision)


def _portable(parts: tuple[str, ...]) -> bool:
    return all(not _WINDOWS_NAME.search(part) for part in parts)


def _allowed_copy_name(filename: str, mode: str, matched: object) -> bool:
    suffix = PurePosixPath(filename).suffix
    if suffix in _COPY_SUFFIXES or _NOTICE.fullmatch(filename):
        return True
    if suffix:
        return False
    if filename in _METADATA_FILES:
        return True
    checks = matched if isinstance(matched, (list, tuple)) else ()
    return mode == "100755" and "shebang" in checks


def _copy_candidates(
    entries: Iterable[Mapping[str, Any]], source_path: str, exclude: Iterable[str]
) -> tuple[dict[str, tuple[str, ...]], dict[str, str]]:
    base = _path_parts(source_path)
    exclusions = tuple(map(_path_parts, exclude))
    candidates = {}
    omitted = {}
    for entry in entries:
        path, mode = entry["path"], entry["mode"]
        if not _tree_entry_path(path):
            raise FetchRecordUnusable()
        parts = _path_parts(path)
        relative = parts[len(base):]
        filename = parts[-1].lower()
        if mode == "120000":
            reason = "symlink entries are never imported"
        elif mode == "160000":
            reason = "gitlink entries are never imported"
        elif not relative or not _within(parts, base):
            reason = "outside source_path"
        elif any(_within(parts, exclusion) for exclusion in exclusions):
            reason = "excluded"
        elif filename in _CONNECTOR_FILES:
            reason = "connector configuration"
        elif any(part.startswith(".") for part in relative):
            reason = "leading-dot component below source_path"
        elif any(part in rules._BLOCKED_SOURCE_COMPONENTS for part in relative[:-1]):
            blocked = [part for part in relative[:-1] if part in rules._BLOCKED_SOURCE_COMPONENTS]
            agents_copyable = all(part == "agents" for part in blocked) and PurePosixPath(filename).suffix in {
                ".md",
                ".markdown",
            }
            if not agents_copyable:
                reason = "blocked directory below source_path"
            elif not _portable(relative):
                reason = "nonportable path"
            else:
                candidates[path] = relative
                continue
        elif not _portable(relative):
            reason = "nonportable path"
        elif not _allowed_copy_name(filename, mode, entry.get("matched", ())):
            reason = "suffix is not allowed"
        else:
            candidates[path] = relative
            continue
        omitted[path] = reason
    return candidates, omitted


def _colliding_components(paths: Iterable[tuple[str, ...]]) -> set[str]:
    seen = {}
    collisions = set()
    for parts in paths:
        for depth in range(1, len(parts) + 1):
            path = "/".join(parts[:depth])
            key = rules.collision_key(path)
            if seen.setdefault(key, path) != path:
                collisions.add(key)
    return collisions


def select_entries(
    entries: Iterable[Mapping[str, Any]],
    *,
    source_path: str = ".",
    exclude: Iterable[str] = (),
    dotted_source_path: bool = False,
    text_files: Mapping[str, bool],
) -> Selection:
    """Apply the copy policy to repository paths and verified content facts."""
    _check_source_path(source_path, dotted_source_path)
    candidates, omitted = _copy_candidates(entries, source_path, exclude)
    collisions = _colliding_components(candidates.values())
    imported = []
    for path, parts in candidates.items():
        if any(rules.collision_key("/".join(parts[:depth])) in collisions for depth in range(1, len(parts) + 1)):
            omitted[path] = "portable path collision"
        elif not text_files.get(path, True):
            omitted[path] = _TEXT_OMISSION
        else:
            imported.append(path)
    return {
        "imported": sorted(imported),
        "omitted": [{"path": path, "reason": omitted[path]} for path in sorted(omitted)],
    }


def _is_copyable_text(data: bytes) -> bool:
    if b"\x00" in data or data.startswith(b"\xef\xbb\xbf"):
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def review_blob_path(state: LibraryState, source_id: str, revision: str, sha256: str) -> Path:
    """Locate a reviewed blob by manifest SHA-256 (including a symlink's target bytes)."""
    return _blob_path(state, review_directory(state, source_id, revision), sha256)


def _blob_path(state: LibraryState, directory: Path, sha256: str) -> Path:
    if not _matches(_SHA256, sha256):
        raise FetchRecordUnusable()
    path = directory / "blobs" / sha256
    _check_state_paths(state, path.parent, path)
    return path


def _read_blob(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BLOB_BYTES:
            raise FetchRecordUnusable()
        return stream.read(_MAX_BLOB_BYTES + 1)


@dataclass(frozen=True)
class _ReviewInspection:
    missing: bool
    changed: bool
    text_files: dict[str, bool]


def _inspect_review_material(
    state: LibraryState, directory: Path, entries: Iterable[Mapping[str, Any]]
) -> _ReviewInspection:
    checked: dict[str, tuple[int, bool, bool] | None] = {}
    missing = set()
    text_files = {}
    changed = False
    for entry in entries:
        matched = entry.get("matched")
        expected_meta = set(_metadata_matches(entry["path"], entry["mode"]))
        matched_ok = isinstance(matched, (list, tuple))
        if entry["mode"] == "160000":
            if not matched_ok or set(matched) != expected_meta:
                changed = True
            continue
        if not matched_ok or (set(matched) - {"shebang"}) != expected_meta:
            changed = True
        digest = entry["sha256"]
        if digest not in checked:
            checked[digest] = None
            try:
                data = _read_blob(_blob_path(state, directory, digest))
            except FileNotFoundError:
                missing.add(digest)
            except (OSError, FetchRecordUnusable):
                pass
            else:
                if hashlib.sha256(data).hexdigest() == digest:
                    checked[digest] = len(data), _is_copyable_text(data), data.startswith(b"#!")
        if digest in missing:
            continue
        details = checked[digest]
        claimed = set(matched) if matched_ok else set()
        if details is None or details[0] != entry["size"] or (("shebang" in claimed) != details[2]):
            changed = True
        else:
            text_files[entry["path"]] = details[1]
    return _ReviewInspection(bool(missing), changed, text_files)


def inspect_review_material(
    state: LibraryState, source_id: str, revision: str, entries: Iterable[Mapping[str, Any]]
) -> tuple[bool, dict[str, bool]]:
    """Verify every stored blob and return text facts only for verified bytes."""
    inspection = _inspect_review_material(state, review_directory(state, source_id, revision), entries)
    return not (inspection.missing or inspection.changed), inspection.text_files


def _without_code_spans(paragraph: str) -> str:
    remaining = Counter(match.end() - match.end(1) for match in _BACKTICKS.finditer(paragraph))
    chunks = []
    opening = None
    cursor = 0
    for match in _BACKTICKS.finditer(paragraph):
        start = match.end(1)
        width = match.end() - start
        remaining[width] -= 1
        if opening is None:
            escaped = (start - match.start()) % 2
            if remaining[width - escaped]:
                opening = start + escaped, width - escaped
        elif width == opening[1]:
            chunks.extend((paragraph[cursor:opening[0]], " "))
            cursor = match.end()
            opening = None
    chunks.append(paragraph[cursor:])
    return "".join(chunks)


def _bare_group_ends(body: str) -> array:
    # Index balanced groups once. Whitespace ends a bare destination.
    ends = array("i", [0]) * len(body)
    opening = -1
    for token in _MD_GROUP_TOKEN.finditer(body):
        if token[0] == "(":
            ends[token.start()], opening = opening, token.start()
        elif token[0] == ")" and opening >= 0:
            ends[opening], opening = token.end(), ends[opening]
        elif token[0][0].isspace():
            opening = -1
    return ends


def _markdown_destination(body: str, cursor: int, group_ends: array) -> tuple[str, int] | None:
    start = _MD_DESTINATION_START.match(body, cursor)
    if start is None:
        return None
    cursor = start.end()
    if start[1] is not None:
        target = start[1]
    else:
        while part := _MD_DESTINATION_PART.match(body, cursor):
            if part[0] == "(":
                end = group_ends[cursor]
                if end <= cursor:
                    return None
                cursor = end
            elif part[0] == ")":
                break
            else:
                cursor = part.end()
        if cursor == start.end():
            return None
        target = body[start.end():cursor]
    if end := _MD_DESTINATION_END.match(body, cursor):
        return target, end.end()
    return None


def _content_column(line: str, start: int = 0) -> int:
    """Width of leading whitespace. Tab stops are measured from `start`."""
    column = start
    for char in line:
        if char not in " \t":
            return column - start
        column += 4 - column % 4 if char == "\t" else 1
    return column - start


def _only_space(raw: str, cursor: int) -> bool:
    while cursor < len(raw):
        if raw[cursor] not in " \t":
            return False
        cursor += 1
    return True


def _block_separator_start(raw: str) -> int:
    """Where a thematic break or setext underline can start, or `len + 1` if never.

    One backward scan: a suffix matches only when every character up to the
    last non-space is that marker or whitespace. Callers then test in O(1).
    """
    end = len(raw)
    while end and raw[end - 1] in " \t":
        end -= 1
    if not end or raw[end - 1] not in "-*_=":
        return len(raw) + 1
    tail = raw[end - 1]
    start = end
    while start and raw[start - 1] in (tail, " ", "\t"):
        start -= 1
    return start


def _skip_columns(raw: str, cursor: int, width: int) -> tuple[int, int] | None:
    """Advance `width` columns. The second value is spaces owed by a split tab."""
    column = 0
    while cursor < len(raw) and raw[cursor] in " \t" and column < width:
        step = 4 - column % 4 if raw[cursor] == "\t" else 1
        if raw[cursor] == "\t" and column + step > width:
            return cursor + 1, column + step - width
        column += step
        cursor += 1
    if column < width and cursor < len(raw):
        return None
    return cursor, 0


def _list_at(raw: str, cursor: int) -> tuple[int, int, bool] | None:
    match = _MD_LIST.match(raw, cursor)
    if match is None:
        return None
    indent, marker, padding = match.group(1), match.group(2), match.group(3)
    marker_column = len(indent) + len(marker)
    if padding is None:
        return marker_column + 1, match.end(), False
    # Five or more columns after the marker are one separator plus indented code.
    width = _content_column(padding, marker_column)
    if width >= 5:
        return marker_column + 1, match.end(), True
    return marker_column + width, match.end(), False


def _closing_fence(raw: str, cursor: int, fence: str) -> bool:
    match = _MD_FENCE.match(raw, cursor)
    if match is None:
        return False
    marker = match.group(1)
    return marker[0] == fence[0] and len(marker) >= len(fence) and _only_space(raw, match.end())


def _indented_code(raw: str, cursor: int) -> bool:
    return raw.startswith("    ", cursor) or raw.startswith("\t", cursor)


def _markdown_references(text: str) -> Iterator[str]:
    lines: list[str] = []
    fence = None
    in_paragraph = False
    # ("quote", 0) or ("list", content column relative to its parent).
    containers: list[tuple[str, int]] = []

    def break_block() -> None:
        nonlocal in_paragraph
        lines.append("")
        in_paragraph = False

    for raw in text.splitlines():
        cursor = 0
        sep_start = _block_separator_start(raw)
        matched = 0
        for kind, width in containers:
            if kind == "quote":
                if (quote := _MD_QUOTE.match(raw, cursor)) is None:
                    break
                cursor = quote.end()
            else:
                advanced = _skip_columns(raw, cursor, width)
                if advanced is None:
                    break
                cursor, owed = advanced
                if owed:
                    raw = (" " * owed) + raw[cursor:]
                    cursor = 0
                    sep_start = _block_separator_start(raw)
            matched += 1
        if matched < len(containers):
            removed = containers[matched:]
            del containers[matched:]
            # A block quote ends the paragraph. A list can continue lazily, so
            # "- [a" / "b](guide.md)" stays one paragraph.
            if fence is not None:
                fence = None
            if any(kind == "quote" for kind, _width in removed):
                break_block()
        if _only_space(raw, cursor):
            if fence is None:
                break_block()
            continue
        if fence is not None:
            if _closing_fence(raw, cursor, fence):
                fence = None
            continue
        while cursor < len(raw):
            if _only_space(raw, cursor):
                break
            if len(containers) >= _MAX_MD_CONTAINERS:
                lines.append(raw[cursor:])
                in_paragraph = True
                break
            if quote := _MD_QUOTE.match(raw, cursor):
                containers.append(("quote", 0))
                break_block()
                cursor = quote.end()
                continue
            # "=" closes a paragraph only as a setext underline. Thematic breaks always do.
            if cursor >= sep_start and (
                _MD_THEMATIC.match(raw, cursor) or (in_paragraph and _MD_SETEXT.match(raw, cursor))
            ):
                break_block()
                break
            if marker := _MD_FENCE.match(raw, cursor):
                fence = marker.group(1)
                break_block()
                break
            if _MD_ATX.match(raw, cursor):
                lines.extend(("", raw[cursor:], ""))
                in_paragraph = False
                break
            if item := _list_at(raw, cursor):
                content_column, content_cursor, indented = item
                containers.append(("list", content_column))
                break_block()
                if indented:
                    break
                cursor = content_cursor
                continue
            if not in_paragraph and _indented_code(raw, cursor):
                break
            lines.append(raw[cursor:])
            in_paragraph = True
            break
    for paragraph in re.split(r"\n\n+", "\n".join(lines)):
        body = _without_code_spans(paragraph)
        for raw in _markdown_targets(body):
            if raw.startswith("<"):
                raw = raw[1:-1]
            if raw and not raw.startswith(("#", "?")) and not _URI.match(raw):
                yield raw


def _markdown_targets(body: str) -> Iterator[str]:
    for definition in _MD_DEFINITION.finditer(body):
        yield definition[1]

    if "](" not in body:
        return
    group_ends = _bare_group_ends(body)
    # Match destinations as labels close, so an image inside a link yields
    # both the image destination and the enclosing link's destination.
    open_labels = 0
    cursor = 0
    while bracket := _MD_BRACKET.search(body, cursor):
        cursor = bracket.end()
        if bracket[0] == "[":
            open_labels += 1
        elif bracket[0] == "]" and open_labels:
            open_labels -= 1
            if destination := _markdown_destination(body, cursor, group_ends):
                target, cursor = destination
                yield target


def _parent(path: str) -> str:
    return posixpath.dirname(path) or "."


def _reports(
    entries: list[Entry], selection: Selection, source: Source, directory: Path
) -> tuple[list[str], list[DanglingReference]]:
    imported = set(selection["imported"])
    base = _path_parts(source.get("source_path", "."))
    exclusions = tuple(map(_path_parts, source.get("exclude", ())))
    excluded_skills = []
    skills = set()
    for entry in entries:
        path = entry["path"]
        if PurePosixPath(path).name != "SKILL.md" or entry["mode"] not in (*_REGULAR_MODES, "120000"):
            continue
        parts = _path_parts(path)
        if _within(parts[:-1], base) and any(_within(parts, exclusion) for exclusion in exclusions):
            excluded_skills.append(_parent(path))
        if path in imported:
            skills.add(_parent(path))

    dangling = set()
    for entry in entries:
        path = entry["path"]
        if path not in imported or not is_markdown(path):
            continue
        skill = _parent(path)
        while skill not in skills and skill != ".":
            skill = _parent(skill)
        if skill not in skills:
            continue
        data = _read_blob(directory / "blobs" / entry["sha256"])
        for reference in _markdown_references(data.decode("utf-8")):
            target = unquote(re.split(r"[?#]", reference, maxsplit=1)[0])
            target = re.sub(r"\\([^\w\s])", r"\1", target)
            normalized = posixpath.normpath(posixpath.join(_parent(path), target))
            if normalized not in imported:
                dangling.add((skill, path, reference))
    return sorted(excluded_skills), [
        {"skill": skill, "file": file, "reference": reference}
        for skill, file, reference in sorted(dangling)
    ]


def _read_git_blobs(repository: Path, objects: dict[str, int]) -> Iterator[tuple[str, bytes]]:
    batch: dict[str, int] = {}
    total = 0
    for oid, size in objects.items():
        # Include a conservative allowance for the batch response headers.
        if batch and total + size + 128 > _MAX_BATCH_BYTES:
            yield from _cat_file(repository, batch)
            batch.clear()
            total = 0
        batch[oid] = size
        total += size + 128
    if batch:
        yield from _cat_file(repository, batch)


def _cat_file(repository: Path, batch: dict[str, int]) -> Iterator[tuple[str, bytes]]:
    queries = ("\n".join(batch) + "\n").encode("ascii")
    response = io.BytesIO(_git("cat-file", "--batch", cwd=repository, input_data=queries))
    for oid, size in batch.items():
        if response.readline() != f"{oid} blob {size}\n".encode("ascii"):
            raise InternalError()
        data = response.read(size)
        if len(data) != size or response.read(1) != b"\n":
            raise InternalError()
        yield oid, data
    if response.read(1):
        raise InternalError()


def _fetch_entries(
    state: LibraryState, url: str, revision: str, directory: Path, *, allow_local: bool,
) -> tuple[list[Entry], dict[str, bool]]:
    blobs = directory / "blobs"
    _check_state_paths(state, blobs)
    blobs.mkdir(mode=0o700)
    entries = []
    text_files = {}
    with _object_directory(parent=directory) as repository:
        _fetch_object(repository, url, revision, allow_local=allow_local)
        inventory_entries = _inventory(repository, revision)
        objects = {item.object_id: item.size for item in inventory_entries if item.size is not None}
        saved = {}
        for oid, data in _read_git_blobs(repository, objects):
            digest = hashlib.sha256(data).hexdigest()
            path = blobs / digest
            _check_state_paths(state, blobs, path)
            with open(path, "xb", opener=_private_file) as stream:
                stream.write(data)
            saved[oid] = digest, data.startswith(b"#!"), _is_copyable_text(data)
    for item in inventory_entries:
        entry: Entry = {"path": item.path, "mode": item.mode, "matched": list(item.matched)}
        if item.size is None:
            entry["commit"] = item.object_id
        else:
            digest, shebang, is_text = saved[item.object_id]
            entry.update(size=item.size, sha256=digest)
            if shebang:
                entry["matched"].append("shebang")
            text_files[item.path] = is_text
        entries.append(entry)
    return entries, text_files


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def _finish_fetch(directory: Path, entries: list[Entry], text_files: dict[str, bool], source: Source) -> FetchResult:
    selection = select_entries(
        entries, source_path=source.get("source_path", "."), exclude=source.get("exclude", ()),
        dotted_source_path=source.get("dotted_source_path", False), text_files=text_files,
    )
    excluded, dangling = _reports(entries, selection, source, directory)
    return FetchResult(directory, entries, selection, excluded, dangling)


def _publish_review(work: Path, directory: Path, backup: Path | None) -> None:
    if work == directory:
        return
    if backup is None:
        os.replace(work, directory)
        return
    os.replace(directory, backup)
    try:
        os.replace(work, directory)
    except BaseException:
        os.replace(backup, directory)
        raise
    with suppress(OSError):
        _rmtree(backup)


def _verified_review(
    state: LibraryState, directory: Path, source_id: str, revision: str, entries: list[Entry],
) -> dict[str, bool] | None:
    directory = _long_path(directory)
    try:
        record = _read_fetch_record(state, directory, source_id, revision)
        if not record or record["status"] != "complete" or not _check_state_paths(state, directory / "blobs"):
            return None
    except FetchRecordUnusable:
        return None
    inspection = _inspect_review_material(state, directory, entries)
    return None if inspection.missing or inspection.changed else inspection.text_files


def _restore_review(
    state: LibraryState, directory: Path, source_id: str, revision: str, entries: list[Entry],
) -> dict[str, bool] | None:
    if not _check_state_paths(state, directory.parent):
        return None
    verified = None
    for backup in directory.parent.iterdir():
        if backup.name.startswith(".previous-"):
            text_files = _verified_review(state, backup, source_id, revision, entries)
            if text_files is not None:
                if verified is not None:
                    return None
                verified = backup, text_files
    if verified is None:
        return None
    backup, text_files = verified
    os.replace(backup, directory)
    return text_files


def _remove_attempt(state: LibraryState, work: Path, record: FetchRecord) -> None:
    failed: FetchRecord = {**record, "status": "failed", "completed_at": _record_time()}
    with suppress(FetchRecordUnusable):
        _write_record(state, work, failed)
    try:
        _rmtree(work)
    except OSError:
        # A partial rmtree may already have removed the record.
        with suppress(FetchRecordUnusable, OSError):
            if work.is_dir():
                _write_record(state, work, failed)


def fetch_review(
    lock: LibraryLock, source: Source, revision: str, *,
    previous_manifest: Mapping[str, Any] | None = None, allow_local: bool = False,
) -> FetchResult:
    """Fetch all review bytes under the writer lock, or reuse a verified live manifest's bytes."""
    state = lock.state
    _check_source_path(source.get("source_path", "."), source.get("dotted_source_path", False))
    url = _git_url(source["url"], allow_local=allow_local)
    directory = review_directory(state, source["id"], revision)
    try:
        exists = _check_state_paths(state, directory)
        if not exists:
            from skill_crib.manifest import ManifestUnusable, read_manifest

            live = None
            with suppress(ManifestUnusable):
                live = read_manifest(state, source["id"])
            if live is not None and previous_manifest is not None and (
                live["manifest_id"] != previous_manifest.get("manifest_id")
                or live["entries"] != previous_manifest.get("entries")
            ):
                live = None
            previous_manifest = live
        if previous_manifest is not None and (
            previous_manifest["source"] == source["id"]
            and previous_manifest["revision"] == revision
            and previous_manifest["declaration"]["url"] == source["url"]
        ):
            entries = previous_manifest["entries"]
            verify = _verified_review if exists else _restore_review
            text_files = verify(state, directory, source["id"], revision, entries)
            if text_files is not None:
                return _finish_fetch(directory, entries, text_files, source)

        # A short attempt name leaves room for Git's working directory on Windows.
        work = directory.with_name(f".fetch-{uuid4().hex[:12]}") if exists or os.name == "nt" else directory
        backup = directory.with_name(f".previous-{uuid4().hex}")
        state.check_paths(work, work / ".fetched.json", work / "blobs", backup)
        _check_state_paths(state, directory.parent)
        directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        work.mkdir(mode=0o700)
        started: FetchRecord = {
            "schema_version": 1, "source": source["id"], "revision": revision,
            "status": "fetching", "started_at": _record_time(),
        }
        try:
            _write_record(state, work, started)
            entries, text_files = _fetch_entries(state, url, revision, work, allow_local=allow_local)
            result = _finish_fetch(work, entries, text_files, source)
            _write_record(state, work, {**started, "status": "complete", "completed_at": _record_time()})
            _publish_review(work, directory, backup if exists else None)
        except (RemoteFetchError, SourcePathRefused, InternalError, FetchRecordUnusable, OSError):
            _remove_attempt(state, work, started)
            raise
        return FetchResult(directory, result.entries, result.selection, result.excluded_skills, result.dangling_references)
    except (OSError, StateError):
        raise FetchRecordUnusable() from None
