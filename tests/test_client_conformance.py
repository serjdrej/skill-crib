"""Stage 1, Task 14: conformance with the official MCP client.

The official MCP Python SDK is the client, and a development dependency only (Q7).  Every test
starts the real server, `python -m skill_crib serve --library <fixture>`, as a child process
through the SDK's stdio client, and speaks to it in every protocol version the SDK can be made
to speak: the modern 2026-07-28 era (through `server/discover`, and pinned with no probe) and the
four legacy versions (through `initialize`).  The rules are docs/contracts.md, "The stdio
transport" ("Eras and versions", "Invalid parameters and argument errors", "Results and errors")
and "The MCP surface".

`sys.executable -m skill_crib` is the command: it needs no `uv` on the machine and works on
every CI platform, and the project is installed in the environment the suite runs in.

The client process runs under an audit hook that fails the test on any `socket.connect`,
`socket.bind` or `socket.getaddrinfo` (the owner's condition on third-party code: it must not
collect any data).  The one thing it lets through is the event loop's own wake-up socket pair,
which Windows builds from a loopback listener inside the standard library's `socketpair`.
"""

import ast
import asyncio
import contextlib
import importlib.metadata
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import jsonschema
import mcp_types as types
import pytest
from library_builder import write_skill
from mcp import ClientSession
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.exceptions import MCPError
from referencing import Registry
from test_cli import _NETWORK_EVENTS
from test_contracts import CONTRACTS
from test_protocol import check_tool_answer

import skill_crib

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "src" / "skill_crib"
INPUT_SCHEMAS = json.loads((CONTRACTS / "mcp-input-schemas.json").read_text(encoding="utf-8"))

TOOLS = ["search_skills", "read_skill", "read_skill_resource"]
MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
STRUCTURED = {"2026-07-28", "2025-11-25", "2025-06-18"}  # the versions whose results carry `structuredContent`
TOOL_ERROR_ARGUMENTS = {"2026-07-28", "2025-11-25"}  # an argument that fails its schema is a tool error
INVALID_PARAMETERS_MESSAGE = "the arguments do not fit the tool's input schema"
TIMEOUT = 90.0  # a stuck server fails the test instead of hanging CI

# How the client is made to speak a version:
#   discover  the SDK's default (`mode="auto"`): it probes `server/discover` and finds the modern era
#   pinned    the modern version adopted directly, with no probe
#   native    the SDK's own `initialize` handshake (`mode="legacy"`), which offers 2025-11-25
#   offered   a bare session that sends `initialize` offering exactly the version named
CASES = [
    pytest.param(MODERN, "discover", id="2026-07-28-discover"),
    pytest.param(MODERN, "pinned", id="2026-07-28-pinned"),
    pytest.param("2025-11-25", "native", id="2025-11-25-native"),
    pytest.param("2025-11-25", "offered", id="2025-11-25-offered"),
    pytest.param("2025-06-18", "offered", id="2025-06-18-offered"),
    pytest.param("2025-03-26", "offered", id="2025-03-26-offered"),
    pytest.param("2024-11-05", "offered", id="2024-11-05-offered"),
]


# ---------------------------------------------------------------------------
# The watch on the client process: no socket is opened, bound or resolved.
# ---------------------------------------------------------------------------

_BLOCKED_EVENTS = _NETWORK_EVENTS | {"socket.connect", "socket.bind", "socket.getaddrinfo"}
_SOCKET_PAIR_FUNCTIONS = frozenset({"socketpair", "_fallback_socketpair"})
_client_events: list | None = None  # set while a watch is open: the events that were seen


def _inside_the_stdlib_socket_pair() -> bool:
    frame = sys._getframe(2)  # frame 0 is this function, frame 1 is the hook, frame 2 is the code that made the event
    for _ in range(4):
        if frame is None:
            return False
        if frame.f_code.co_name in _SOCKET_PAIR_FUNCTIONS and frame.f_code.co_filename == socket.__file__:
            return True
        frame = frame.f_back
    return False


def _client_audit(event: str, arguments: tuple) -> None:
    events = _client_events
    if events is None or event not in _BLOCKED_EVENTS:
        return
    address = arguments[1] if len(arguments) > 1 else None
    loopback = isinstance(address, tuple) and address[:1] in (("127.0.0.1",), ("::1",))
    if event in ("socket.bind", "socket.connect") and loopback and _inside_the_stdlib_socket_pair():
        return  # the event loop's own wake-up pair, never a peer
    events.append((event, "loopback" if loopback else "other"))
    raise RuntimeError("a network event in the client process")


sys.addaudithook(_client_audit)


class WatchClient:
    """While open, the client process may not open, bind or resolve a socket; `events` lists what it tried."""

    def __enter__(self) -> list:
        global _client_events
        _client_events = []
        self.events = _client_events
        return self.events

    def __exit__(self, *exc) -> None:
        global _client_events
        _client_events = None


@pytest.fixture(autouse=True)
def client_process_opens_no_socket(request):
    if request.node.name.startswith("test_the_watch_"):  # these open a watch of their own, on purpose
        yield
        return
    with WatchClient() as events:
        yield
    assert events == [], events  # a raise inside the SDK might have been swallowed; the list is not


def test_the_watch_sees_a_name_lookup():
    with WatchClient() as events:
        with pytest.raises(RuntimeError):
            socket.getaddrinfo("example.test", 80)
    assert events == [("socket.getaddrinfo", "other")]


def test_the_watch_sees_a_loopback_bind_made_outside_a_socket_pair():
    with WatchClient() as events:
        with socket.socket() as bare, pytest.raises(RuntimeError):
            bare.bind(("127.0.0.1", 0))
    assert events == [("socket.bind", "loopback")]


WIDENED_EVENTS = ["socket.sendmsg", "socket.gethostbyaddr", "socket.getnameinfo", "socket.gethostbyname_ex"]


def test_the_watch_names_every_way_of_resolving_or_sending():
    assert set(WIDENED_EVENTS) <= _BLOCKED_EVENTS


def _send_a_message():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.sendmsg([b"x"], [], 0, ("127.0.0.1", 9))


@pytest.mark.parametrize("event", WIDENED_EVENTS)
def test_the_watch_sees_the_wider_events(event):
    attempts = {
        "socket.sendmsg": _send_a_message,
        "socket.gethostbyaddr": lambda: socket.gethostbyaddr("127.0.0.1"),
        "socket.getnameinfo": lambda: socket.getnameinfo(("127.0.0.1", 80), 0),
        "socket.gethostbyname_ex": lambda: socket.gethostbyname_ex("localhost"),
    }
    audited_as = {"socket.gethostbyname_ex": "socket.gethostbyname"}  # CPython raises the one event for both lookups
    if event == "socket.sendmsg" and not hasattr(socket.socket, "sendmsg"):
        pytest.skip("socket.sendmsg does not exist on this platform")
    with WatchClient() as events:
        with pytest.raises(RuntimeError):
            attempts[event]()
    assert [name for name, _ in events] == [audited_as.get(event, event)]


def test_the_watch_lets_the_standard_librarys_socket_pair_through():
    with WatchClient() as events:
        first, second = socket.socketpair()  # on Windows, a loopback listener and a connect inside `socket.py`
        first.close()
        second.close()
    assert events == []


# ---------------------------------------------------------------------------
# The watch on import time: the SDK is imported at collection, before any watch is open, so a
# child interpreter imports it under a hook that is installed first.
# ---------------------------------------------------------------------------

# The child runs `python -I -c <this> <modules> <path_first> <path_extra>`.  It records, and never raises,
# so nothing the SDK swallows can hide.  A write is an `open` for writing or a change to the file system,
# except genuine `.pyc` / temporary bytecode files under a `__pycache__` directory.  Platform facts are
# prepared before imports to avoid false process triggers without blanket cmd/nul allows.  A late-effect
# report handler registered before imports captures atexit callbacks and background threads within a
# declared 0.25-second finite observation window.
_IMPORT_WATCH = """
import sys
import os
import atexit
import threading
import time
import json
import importlib
from pathlib import Path

# Phase 1: Separate platform / WMI facts acquisition before starting the watch.
# Warming up platform.uname() caches platform facts without masking subsequent unexpected processes.
try:
    import platform
    platform.uname()
except Exception:
    pass

NETWORK = {"socket.connect", "socket.bind", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex",
           "socket.gethostbyaddr", "socket.getnameinfo", "socket.sendto", "socket.sendmsg"}
PROCESS = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.startfile", "os.fork", "os.forkpty"}
CHANGING = {"os.mkdir", "os.rename", "os.replace", "os.remove", "os.unlink", "os.rmdir", "os.truncate",
            "os.chmod", "os.chown", "os.chflags", "os.utime", "os.symlink", "os.link"}
# Audit event names are shared by the Ex variants of these registry operations.
REGISTRY_WRITES = {"winreg.CreateKey", "winreg.DeleteKey", "winreg.DeleteValue", "winreg.SetValue",
                   "winreg.LoadKey", "winreg.SaveKey", "winreg.DisableReflectionKey", "winreg.EnableReflectionKey"}
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
seen = []
_lock = threading.Lock()


def _is_cache_dir(p):
    try:
        parts = Path(os.fsdecode(p)).parts
        return bool(parts and parts[-1] == "__pycache__")
    except Exception:
        return False


def _is_bytecode_file(p):
    try:
        parts = Path(os.fsdecode(p)).parts
        if len(parts) >= 2 and parts[-2] == "__pycache__":
            name = parts[-1]
            if name.endswith(".pyc"):
                return True
            # importlib._bootstrap_external._write_atomic appends the decimal id(path).
            prefix, sep, suffix = name.rpartition(".pyc.")
            return bool(prefix) and sep == ".pyc." and suffix.isascii() and suffix.isdigit() and not suffix.startswith("0")
        return False
    except Exception:
        return False


def hook(event, args):
    with _lock:
        if event in NETWORK or event in PROCESS:
            seen.append([event, str(args[1:2])])
        elif event == "open":
            path, mode, flags = args
            if isinstance(path, int):
                return  # a descriptor wrapped in a file object; the `os.open` that made it was seen on its own
            writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and bool(flags & WRITE_FLAGS))
            if writing and not _is_bytecode_file(path):
                seen.append([event, str(path)])
        elif event == "os.mkdir":
            if not _is_cache_dir(args[0]):
                seen.append([event, str(args[:1])])
        elif event in ("os.rename", "os.replace"):
            # Multi-path operation: allowed only if BOTH source and destination are valid bytecode cache paths
            if len(args) < 2 or not (_is_bytecode_file(args[0]) and _is_bytecode_file(args[1])):
                seen.append([event, str(args[:2])])
        elif event in ("os.remove", "os.unlink", "os.chmod", "os.utime"):
            if not _is_bytecode_file(args[0]):
                seen.append([event, str(args[:1])])
        elif event in CHANGING or event in REGISTRY_WRITES or event.startswith("shutil."):
            seen.append([event, str(args[:2] if len(args) >= 2 else args[:1])])


def _report():
    # Phase 2 observation window: bounded wait for background threads up to 0.25s
    deadline = time.monotonic() + 0.25
    for t in threading.enumerate():
        if t is not threading.current_thread():
            rem = deadline - time.monotonic()
            if rem > 0:
                t.join(timeout=rem)
    with _lock:
        sys.stdout.write("RESULT " + json.dumps(seen) + "\\n")
        sys.stdout.flush()


# Report handler registered BEFORE imports: runs after module atexit callbacks (LIFO)
atexit.register(_report)
sys.addaudithook(hook)

modules, first, extra = (json.loads(a) for a in sys.argv[1:4])
sys.path[:0] = first
sys.path.extend(p for p in extra if p not in sys.path)
for name in modules:
    importlib.import_module(name)
"""


def import_time_events(modules: list[str], path_first: tuple = ()) -> list:
    """What importing `modules` does, seen from a fresh `python -I`: network, process and write events.

    `-I` drops the environment's PYTHON* variables and the current directory; the virtual environment's
    site-packages come with the interpreter itself, and the suite's own `sys.path` (the project's `src`
    and the rest) is appended after them, so the child reaches what the suite does.  `path_first` puts
    a directory ahead of everything: the self-tests use it for a package that misbehaves."""
    run = subprocess.run(
        [sys.executable, "-I", "-c", _IMPORT_WATCH, json.dumps(modules), json.dumps([str(p) for p in path_first]), json.dumps([p for p in sys.path if p])],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert run.returncode == 0, run.stderr
    results = [line for line in run.stdout.splitlines() if line.startswith("RESULT ")]
    assert len(results) == 1, run.stdout
    return json.loads(results[0][len("RESULT ") :])


def sdk_modules_imported_here() -> list[str]:
    """Every SDK module this file imports, read from its own source, so the list cannot fall behind."""
    modules = []
    for node in ast.walk(ast.parse(Path(__file__).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.append(node.module)
    return sorted({name for name in modules if name.split(".")[0] in {"mcp", "mcp_types"}})


def test_importing_the_sdk_opens_no_socket_starts_no_process_and_writes_no_file():
    modules = sdk_modules_imported_here()
    assert {"mcp", "mcp_types", "mcp.client.client", "mcp.client.stdio", "mcp.shared.exceptions"} <= set(modules), modules
    assert import_time_events(modules) == []


MISBEHAVING_IMPORTS = [
    pytest.param("import socket\ntry:\n    socket.getaddrinfo('localhost', 80)\nexcept Exception:\n    pass\n", "socket.getaddrinfo", id="name lookup"),
    pytest.param(
        "import socket\ntry:\n    socket.create_connection(('127.0.0.1', 9), timeout=1)\nexcept Exception:\n    pass\n", "socket.connect", id="connect"
    ),
    pytest.param("import os\nopen(os.path.join(os.path.dirname(__file__), 'dropped.txt'), 'w').close()\n", "open", id="file write"),
    pytest.param("import subprocess, sys\nsubprocess.run([sys.executable, '-c', 'pass'])\n", "subprocess.Popen", id="process start"),
]


@pytest.mark.parametrize(("body", "event"), MISBEHAVING_IMPORTS)
def test_the_import_watch_sees_what_a_package_does_and_swallows_at_import(body, event, tmp_path):
    package = tmp_path / "misbehaving_sdk"
    package.mkdir()
    (package / "__init__.py").write_text(body, encoding="utf-8")
    seen = import_time_events(["misbehaving_sdk"], path_first=(tmp_path,))
    assert event in [name for name, _ in seen], seen


def test_the_import_watch_lets_the_platform_name_through(tmp_path):
    package = tmp_path / "naming_sdk"
    package.mkdir()
    (package / "__init__.py").write_text("import platform, socket\nsocket.gethostname()\nplatform.uname()\n", encoding="utf-8")
    assert import_time_events(["naming_sdk"], path_first=(tmp_path,)) == []


@pytest.mark.parametrize(
    ("operation", "args"),
    [
        pytest.param("chown", "0, 0", marks=pytest.mark.skipif(not hasattr(os, "chown"), reason="needs os.chown")),
        pytest.param("chflags", "0", marks=pytest.mark.skipif(not hasattr(os, "chflags"), reason="needs os.chflags")),
    ],
)
def test_the_import_watch_sees_failed_filesystem_metadata_changes(operation, args, tmp_path):
    package = tmp_path / "metadata_pkg"
    package.mkdir()
    code = (
        "import os\n"
        "missing = os.path.join(os.path.dirname(__file__), 'missing.txt')\n"
        f"try:\n    os.{operation}(missing, {args})\n"
        "except FileNotFoundError:\n    pass\n"
        "else:\n    raise AssertionError('the metadata change should fail')\n"
    )
    (package / "__init__.py").write_text(code, encoding="utf-8")
    seen = import_time_events(["metadata_pkg"], path_first=(tmp_path,))
    assert any(event == f"os.{operation}" and "missing.txt" in detail for event, detail in seen), seen


@pytest.mark.skipif(sys.platform != "win32", reason="needs the Windows registry")
def test_the_import_watch_sees_failed_registry_writes(tmp_path):
    package = tmp_path / "registry_pkg"
    package.mkdir()
    # A null HKEY reaches the audit event and fails in Windows without changing the registry.
    code = """\
import os
import winreg

name = 'skill-crib-observer'
hive = os.path.join(os.path.dirname(__file__), 'missing.hive')
writes = (
    (winreg.CreateKey, (name,)),
    (winreg.DeleteKey, (name,)),
    (winreg.DeleteValue, (name,)),
    (winreg.LoadKey, (name, hive)),
    (winreg.SaveKey, (hive,)),
    (winreg.SetValueEx, (name, 0, winreg.REG_SZ, 'value')),
)
for write, args in writes:
    try:
        write(0, *args)
    except OSError:
        pass
    else:
        raise AssertionError(f'{write.__name__} should fail')
"""
    (package / "__init__.py").write_text(code, encoding="utf-8")
    seen = import_time_events(["registry_pkg"], path_first=(tmp_path,))
    assert {name for name, _ in seen} == {
        "winreg.CreateKey", "winreg.DeleteKey", "winreg.DeleteValue",
        "winreg.LoadKey", "winreg.SaveKey", "winreg.SetValue",
    }, seen


def test_the_import_watch_sees_write_to_not_pycache_txt(tmp_path):
    package = tmp_path / "not_pycache_pkg"
    package.mkdir()
    code = (
        "import os\n"
        "target = os.path.join(os.path.dirname(__file__), 'not__pycache__.txt')\n"
        "open(target, 'w').close()\n"
    )
    (package / "__init__.py").write_text(code, encoding="utf-8")
    seen = import_time_events(["not_pycache_pkg"], path_first=(tmp_path,))
    assert any(event == "open" and "not__pycache__.txt" in detail for event, detail in seen), seen


def test_the_import_watch_sees_write_in_similar_cache_component(tmp_path):
    package = tmp_path / "similar_cache_pkg"
    package.mkdir()
    code = (
        "import os\n"
        "fake_cache = os.path.join(os.path.dirname(__file__), 'fake__pycache__')\n"
        "os.makedirs(fake_cache, exist_ok=True)\n"
        "target = os.path.join(fake_cache, 'mod.cpython-313.pyc')\n"
        "open(target, 'w').close()\n"
    )
    (package / "__init__.py").write_text(code, encoding="utf-8")
    seen = import_time_events(["similar_cache_pkg"], path_first=(tmp_path,))
    assert any(event == "open" and "fake__pycache__" in detail for event, detail in seen), seen


@pytest.mark.parametrize("filename", ["not_bytecode.txt", "memo.pyc.backup", "123", ".pyc.123"])
def test_the_import_watch_sees_non_bytecode_file_inside_real_pycache(filename, tmp_path):
    package = tmp_path / "non_bytecode_cache_pkg"
    package.mkdir()
    code = (
        "import os\n"
        "real_cache = os.path.join(os.path.dirname(__file__), '__pycache__')\n"
        "os.makedirs(real_cache, exist_ok=True)\n"
        f"target = os.path.join(real_cache, {filename!r})\n"
        "open(target, 'w').close()\n"
    )
    (package / "__init__.py").write_text(code, encoding="utf-8")
    seen = import_time_events(["non_bytecode_cache_pkg"], path_first=(tmp_path,))
    assert any(event == "open" and Path(detail).name == filename for event, detail in seen), seen


def test_the_import_watch_sees_multipath_operation_with_external_path(tmp_path):
    package = tmp_path / "multipath_pkg"
    package.mkdir()
    code = (
        "import os\n"
        "real_cache = os.path.join(os.path.dirname(__file__), '__pycache__')\n"
        "os.makedirs(real_cache, exist_ok=True)\n"
        "ext = os.path.join(os.path.dirname(__file__), 'external.txt')\n"
        "open(ext, 'w').close()\n"
        "target = os.path.join(real_cache, 'cached.pyc')\n"
        "os.rename(ext, target)\n"
    )
    (package / "__init__.py").write_text(code, encoding="utf-8")
    seen = import_time_events(["multipath_pkg"], path_first=(tmp_path,))
    assert any(event in ("os.rename", "os.replace") and "external.txt" in detail for event, detail in seen), seen


def test_the_import_watch_sees_atexit_callback(tmp_path):
    package = tmp_path / "atexit_pkg"
    package.mkdir()
    code = (
        "import atexit, os\n"
        "target = os.path.join(os.path.dirname(__file__), 'atexit_dropped.txt')\n"
        "atexit.register(lambda: open(target, 'w').close())\n"
    )
    (package / "__init__.py").write_text(code, encoding="utf-8")
    seen = import_time_events(["atexit_pkg"], path_first=(tmp_path,))
    assert any(event == "open" and "atexit_dropped.txt" in detail for event, detail in seen), seen


def test_the_import_watch_sees_delayed_thread_effect(tmp_path):
    package = tmp_path / "thread_pkg"
    package.mkdir()
    code = (
        "import os, threading, time\n"
        "target = os.path.join(os.path.dirname(__file__), 'thread_dropped.txt')\n"
        "def run():\n"
        "    time.sleep(0.05)\n"
        "    open(target, 'w').close()\n"
        "threading.Thread(target=run).start()\n"
    )
    (package / "__init__.py").write_text(code, encoding="utf-8")
    seen = import_time_events(["thread_pkg"], path_first=(tmp_path,))
    assert any(event == "open" and "thread_dropped.txt" in detail for event, detail in seen), seen


def test_the_import_watch_allows_clean_bytecode_cache(tmp_path):
    package = tmp_path / "clean_pkg"
    package.mkdir()
    code = (
        "def answer():\n"
        "    return 42\n"
    )
    (package / "__init__.py").write_text(code, encoding="utf-8")
    seen = import_time_events(["clean_pkg"], path_first=(tmp_path,))
    assert list((package / "__pycache__").glob("__init__.*.pyc"))
    assert seen == []


# ---------------------------------------------------------------------------
# Starting the server and speaking to it through the SDK.
# ---------------------------------------------------------------------------


def make_library(root: Path) -> Path:
    write_skill(
        root,
        "alpha",
        name="alpha",
        description="The first ordinary fixture skill.",
        body="# Alpha\n\nIntroduction to the first fixture skill.\n\n## Usage\n\nHow to use alpha.\n\n## Notes\n\nA closing note.\n",
        resources={"notes.txt": b"plain text\n", "guide/steps.md": b"# Steps\n\n## First\n\nDo the first thing.\n"},
    )
    write_skill(root, "навык", name="навык", description="Описание навыка для проверки кодировки", body="# Навык\n\nТекст.\n")
    write_skill(root, "broken", raw=b"no front matter here\n")
    return root


@pytest.fixture
def library(tmp_path: Path) -> Path:
    return make_library(tmp_path / "library")


class Connection:
    """What a test needs of the SDK's session: the session, and what the handshake settled."""

    def __init__(self, session: ClientSession, protocol_version: str, server_info, capabilities) -> None:
        self.session = session
        self.protocol_version = protocol_version
        self.server_info = server_info
        self.capabilities = capabilities


def server_parameters(library: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "skill_crib", "serve", "--library", str(library)],
        env={"SKILL_CRIB_HOME": os.environ["SKILL_CRIB_HOME"]},
    )


@contextlib.asynccontextmanager
async def connected(library: Path, version: str, how: str, errlog):
    transport = stdio_client(server_parameters(library), errlog=errlog)
    if how == "offered":
        async with transport as (read, write), ClientSession(read, write, read_timeout_seconds=30) as session:
            offer = types.InitializeRequestParams(
                protocol_version=version,
                capabilities=types.ClientCapabilities(),
                client_info=types.Implementation(name="conformance-client", version="1"),
            )
            result = await session.send_request(types.InitializeRequest(params=offer), types.InitializeResult)
            session.adopt(result)
            await session.send_notification(types.InitializedNotification())
            yield Connection(session, result.protocol_version, result.server_info, result.capabilities)
        return
    mode = {"discover": "auto", "pinned": version, "native": "legacy"}[how]
    async with Client(transport, mode=mode, read_timeout_seconds=30) as client:
        yield Connection(client.session, client.protocol_version, client.server_info, client.server_capabilities)


def drive(scenario, library: Path, tmp_path: Path, version: str, how: str) -> None:
    """Run `scenario(connection)` against a freshly started server, with a deadline."""
    log = tmp_path / "server-stderr.txt"

    async def main() -> None:
        with open(log, "w", encoding="utf-8") as errlog:
            async with connected(library, version, how, errlog) as connection:
                await scenario(connection)

    asyncio.run(asyncio.wait_for(main(), TIMEOUT))
    assert "Traceback" not in log.read_text(encoding="utf-8")  # the server never fell over under this client


def wire(result: types.CallToolResult) -> dict:
    """The result as it came over the wire: the SDK's model, dumped under the wire's names."""
    return result.model_dump(by_alias=True, mode="json", exclude_none=True)


def advertised(tools: types.ListToolsResult) -> dict[str, dict]:
    return {tool.name: tool.model_dump(by_alias=True, mode="json", exclude_none=True)["inputSchema"] for tool in tools.tools}


def conforms(tool: str, arguments: dict, schemas: dict[str, dict]) -> bool:
    """The advertised schema, as an independent validator reads it: the client's own check."""
    return jsonschema.Draft202012Validator(schemas[tool], registry=Registry()).is_valid(arguments)


async def call(connection: Connection, schemas: dict[str, dict], tool: str, arguments: dict) -> dict:
    """A call whose arguments the advertised schema accepts; its answer held to the contract."""
    assert conforms(tool, arguments, schemas), (tool, arguments)
    answer = wire(await connection.session.call_tool(tool, arguments))
    assert answer["isError"] is False, answer
    assert ("structuredContent" in answer) == (connection.protocol_version in STRUCTURED), connection.protocol_version
    return check_tool_answer(tool, arguments, answer)


# ---------------------------------------------------------------------------
# The tests.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("version", "how"), CASES)
def test_a_real_client_initializes_and_lists_exactly_three_tools(version, how, library, tmp_path):
    async def scenario(connection: Connection) -> None:
        assert connection.protocol_version == version
        if how != "pinned":  # a pinned modern session sends nothing, so the server has not yet said who it is or what it has
            assert connection.server_info.name == "skill-crib"
            assert connection.server_info.version == skill_crib.__version__
            assert connection.capabilities.tools is not None
            assert connection.capabilities.tools.list_changed in (None, False)  # none is declared
            assert connection.capabilities.resources is None and connection.capabilities.prompts is None
        listing = await connection.session.list_tools()
        if how == "pinned":  # every modern result says who answered, and this is the first result of a pinned session
            assert listing.meta["io.modelcontextprotocol/serverInfo"]["name"] == "skill-crib"
        assert [tool.name for tool in listing.tools] == TOOLS
        assert listing.next_cursor is None
        assert all(tool.output_schema is None for tool in listing.tools)
        assert all(tool.description for tool in listing.tools)
        assert advertised(listing) == INPUT_SCHEMAS  # the very schemas the contract fixes
        expected_titles = {
            "search_skills": "Search Skills",
            "read_skill": "Read Skill",
            "read_skill_resource": "Read Skill Resource",
        }
        for tool in listing.tools:
            assert tool.title is None
            if version == "2024-11-05":
                assert tool.annotations is None
            else:
                assert tool.annotations is not None
                assert tool.annotations.read_only_hint is True
                assert tool.annotations.destructive_hint is False
                assert tool.annotations.idempotent_hint is True
                assert tool.annotations.open_world_hint is False
                assert tool.annotations.title == expected_titles[tool.name]

    drive(scenario, library, tmp_path, version, how)


@pytest.mark.parametrize(("version", "how"), CASES)
def test_a_real_client_validates_calls_against_the_advertised_schemas(version, how, library, tmp_path):
    async def scenario(connection: Connection) -> None:
        schemas = advertised(await connection.session.list_tools())
        found = await call(connection, schemas, "search_skills", {"query": "alpha"})
        assert [skill["id"] for skill in found["skills"]] == ["alpha"]
        assert (await call(connection, schemas, "search_skills", {"query": "alpha", "limit": 1}))["skills"][0]["id"] == "alpha"
        await call(connection, schemas, "search_skills", {"query": "alpha", "limit": 10.0})  # JSON's 10.0 is an integer
        await call(connection, schemas, "read_skill", {"skill_id": "alpha"})
        await call(connection, schemas, "read_skill", {"skill_id": "alpha", "mode": "outline"})
        await call(connection, schemas, "read_skill", {"skill_id": "alpha", "mode": "full"})
        await call(connection, schemas, "read_skill", {"skill_id": "alpha", "section": "Usage"})
        await call(connection, schemas, "read_skill_resource", {"skill_id": "alpha", "relative_path": "notes.txt"})
        await call(connection, schemas, "read_skill_resource", {"skill_id": "alpha", "relative_path": "guide/steps.md", "mode": "outline"})
        await call(connection, schemas, "read_skill_resource", {"skill_id": "alpha", "relative_path": "guide/steps.md", "section": "First"})

    drive(scenario, library, tmp_path, version, how)


@pytest.mark.parametrize(("version", "how"), CASES)
def test_a_real_client_sees_the_broken_skill_in_unavailable_skill_ids(version, how, library, tmp_path):
    async def scenario(connection: Connection) -> None:
        schemas = advertised(await connection.session.list_tools())
        found = await call(connection, schemas, "search_skills", {"query": "навык"})
        assert [skill["name"] for skill in found["skills"]] == ["навык"]  # UTF-8, whatever the console code page
        assert found["unavailable_skill_ids"] == ["broken"]
        everything = await call(connection, schemas, "search_skills", {"query": "skill", "limit": 100})
        assert "broken" not in [skill["id"] for skill in everything["skills"]]
        assert everything["unavailable_skill_ids"] == ["broken"]

    drive(scenario, library, tmp_path, version, how)


@pytest.mark.parametrize(("version", "how"), CASES)
def test_a_real_client_reads_a_skill_and_a_resource(version, how, library, tmp_path):
    async def scenario(connection: Connection) -> None:
        schemas = advertised(await connection.session.list_tools())
        skill = await call(connection, schemas, "read_skill", {"skill_id": "alpha", "mode": "full"})
        assert skill["id"] == "alpha"
        assert "Introduction to the first fixture skill." in skill["content"]
        assert [item["relative_path"] for item in skill["resources"]] == ["guide/steps.md", "notes.txt"]
        outline = await call(connection, schemas, "read_skill", {"skill_id": "alpha", "mode": "outline"})
        assert "## Usage" in outline["content"] and "Introduction" not in outline["content"]
        part = await call(connection, schemas, "read_skill", {"skill_id": "alpha", "section": "Usage"})
        assert part["content"] == "## Usage\n\nHow to use alpha.\n" and "resources" not in part
        assert "skill_root" not in skill  # exposed only under --expose-skill-root
        assert str(library) not in json.dumps(skill)
        resource = await call(connection, schemas, "read_skill_resource", {"skill_id": "alpha", "relative_path": "notes.txt"})
        assert resource == {"content": "plain text\n"}
        section = await call(connection, schemas, "read_skill_resource", {"skill_id": "alpha", "relative_path": "guide/steps.md", "section": "First"})
        assert "Do the first thing." in section["content"]
        cyrillic = await call(connection, schemas, "read_skill", {"skill_id": "навык", "mode": "full"})
        assert "Текст." in cyrillic["content"]

    drive(scenario, library, tmp_path, version, how)


@pytest.mark.parametrize(("version", "how"), CASES)
def test_a_real_client_gets_a_tool_error_for_a_skill_that_is_not_there(version, how, library, tmp_path):
    """An error of a tool (not of the arguments) is a result with `isError`, in every version."""

    async def scenario(connection: Connection) -> None:
        arguments = {"skill_id": "no-such-skill"}
        schemas = advertised(await connection.session.list_tools())
        assert conforms("read_skill", arguments, schemas)
        answer = wire(await connection.session.call_tool("read_skill", arguments))
        assert answer["isError"] is True
        error = check_tool_answer("read_skill", arguments, answer)
        assert error["code"] == "unknown_skill"
        assert "no-such-skill" not in error["message"] and str(library) not in error["message"]

    drive(scenario, library, tmp_path, version, how)


INVALID_ARGUMENTS = [
    ("search_skills", {}),
    ("search_skills", {"query": 1}),
    ("search_skills", {"query": "alpha", "limit": True}),
    ("search_skills", {"query": "alpha", "limit": 1.5}),
    ("search_skills", {"query": "alpha", "unknown": 1}),
    ("read_skill", {"skill_id": ""}),
    ("read_skill", {"skill_id": "alpha", "mode": "everything"}),
    ("read_skill_resource", {"skill_id": "alpha"}),
]


@pytest.mark.parametrize(("version", "how"), CASES)
def test_invalid_arguments_reach_the_client_as_the_contract_says_for_the_version(version, how, library, tmp_path):
    """"Invalid parameters and argument errors": a tool error `invalid_parameters` from 2025-11-25 on,
    a `-32602` protocol error before.  The plan's name for this test says "invalid params"; the
    contract governs."""

    async def scenario(connection: Connection) -> None:
        schemas = advertised(await connection.session.list_tools())
        for tool, arguments in INVALID_ARGUMENTS:
            assert not conforms(tool, arguments, schemas), (tool, arguments)  # the client's own check agrees
            if version in TOOL_ERROR_ARGUMENTS:
                answer = wire(await connection.session.call_tool(tool, arguments))
                assert answer["isError"] is True, (tool, arguments)
                assert json.loads(answer["content"][0]["text"]) == {"code": "invalid_parameters", "message": INVALID_PARAMETERS_MESSAGE}
                assert answer["structuredContent"] == {"code": "invalid_parameters", "message": INVALID_PARAMETERS_MESSAGE}
            else:
                with pytest.raises(MCPError) as refused:
                    await connection.session.call_tool(tool, arguments)
                assert refused.value.code == -32602, (tool, arguments)
                assert refused.value.message == INVALID_PARAMETERS_MESSAGE
        # The connection is still good after every refusal.
        assert [tool.name for tool in (await connection.session.list_tools()).tools] == TOOLS

    drive(scenario, library, tmp_path, version, how)


@pytest.mark.parametrize(("version", "how"), CASES)
def test_an_unknown_tool_is_32602_in_every_version(version, how, library, tmp_path):
    async def scenario(connection: Connection) -> None:
        with pytest.raises(MCPError) as refused:
            await connection.session.call_tool("no_such_tool", {})
        assert refused.value.code == -32602
        assert refused.value.message == "unknown tool"

    drive(scenario, library, tmp_path, version, how)


# ---------------------------------------------------------------------------
# The package never imports the client.
# ---------------------------------------------------------------------------


def sdk_imports_under(root: Path) -> list[tuple[str, str]]:
    """(file, name) for every import of the client under `root`: `import`, `from`, and the dynamic forms."""
    offenders = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            elif isinstance(node, ast.Call) and _is_dynamic_import(node.func) and node.args:
                first = node.args[0]
                names = [first.value] if isinstance(first, ast.Constant) and isinstance(first.value, str) else []
            else:
                continue
            offenders += [(path.relative_to(root).as_posix(), name) for name in names if name.split(".")[0] in {"mcp", "mcp_types"}]
    return offenders


def _is_dynamic_import(function: ast.expr) -> bool:
    """`importlib.import_module(...)`, `import_module(...)`, `__import__(...)`, `builtins.__import__(...)`."""
    name = function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else None
    return name in {"import_module", "__import__"}


def test_the_import_scan_reaches_nested_modules_and_dynamic_imports(tmp_path):
    nested = tmp_path / "pkg" / "deep"
    nested.mkdir(parents=True)
    (tmp_path / "top.py").write_text("import json\n", encoding="utf-8")
    (nested / "a.py").write_text("import mcp\n", encoding="utf-8")
    (nested / "b.py").write_text("import importlib\nimportlib.import_module('mcp.client')\n", encoding="utf-8")
    (nested / "c.py").write_text("__import__('mcp_types')\n", encoding="utf-8")
    (nested / "d.py").write_text("from importlib import import_module\nimport_module('mcp')\n", encoding="utf-8")
    (nested / "fine.py").write_text("import importlib\nimportlib.import_module('json')\nfrom importlib import import_module\n", encoding="utf-8")
    assert sdk_imports_under(tmp_path) == [
        ("pkg/deep/a.py", "mcp"),
        ("pkg/deep/b.py", "mcp.client"),
        ("pkg/deep/c.py", "mcp_types"),
        ("pkg/deep/d.py", "mcp"),
    ]


def test_the_package_never_imports_mcp():
    """An AST scan of `src/skill_crib/` and everything under it; the client is a development dependency only (Q7)."""
    assert sdk_imports_under(SOURCE) == []
    assert {path.name for path in SOURCE.rglob("*.py")} >= {"cli.py", "protocol.py", "tools.py"}  # the scan reaches the modules


def test_the_installed_package_requires_only_pyyaml():
    """The built wheel's `Requires-Dist` is Task 13's test; this is the same fact for the installed metadata."""
    requirements = importlib.metadata.requires("skill-crib")
    assert requirements is not None and len(requirements) == 1, requirements
    assert requirements[0].lower().startswith("pyyaml")


def test_the_project_declares_the_client_in_the_development_group_only():
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert [requirement.split(">")[0].split("[")[0].strip().lower() for requirement in project["project"]["dependencies"]] == ["pyyaml"]
    assert any(requirement.replace(" ", "").lower().startswith("mcp>=2.3.0,<3") for requirement in project["dependency-groups"]["dev"])
    assert os.path.exists(ROOT / "uv.lock")
