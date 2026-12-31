"""Guarded child-process wrapper executed by the subprocess sandbox backend.

The wrapper is copied into a throwaway sandbox directory and run as a
standalone script by :mod:`sanitizer.sandbox_smoke`.  Isolation is enforced
at CPython's C level with ``sys.addaudithook`` (which tool code cannot remove)
in addition to the early monkey-patched guards:

* file opens/removals/renames/creations outside the sandbox raise
  ``PermissionError`` and record a violation, regardless of whether the tool
  calls ``builtins.open``, ``io.open``, ``pathlib`` or ``os.open``;
* process spawning (``subprocess``, ``os.system``, ``os.exec*``) and native
  code loading (``ctypes``) are blocked;
* socket connect/sendto/getaddrinfo are default-deny with an explicit host
  whitelist.

Violations are appended both to the in-memory list and to a sidecar file so
catching the raised exception inside tool code cannot hide the security hit.
"""

import builtins
import json
import os
import socket
import sys

SANDBOX_ROOT = os.path.abspath(sys.argv[1])
CODE_PATH = os.path.abspath(sys.argv[2])
CASES_PATH = os.path.abspath(sys.argv[3])
WHITELIST = json.loads(sys.argv[4]) if len(sys.argv) > 4 else []
READONLY_ROOTS = [os.path.abspath(p) for p in (json.loads(sys.argv[5]) if len(sys.argv) > 5 else [])]
VIOLATIONS_PATH = CASES_PATH + ".viol"

violations = []

_real_open = builtins.open


def _record_violation(message):
    if message in violations:
        return
    violations.append(message)
    try:
        with _real_open(VIOLATIONS_PATH, "a", encoding="utf-8") as fh:
            fh.write(message + "\n")
    except OSError:
        pass


def _within(path, root):
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return False
    return rel == "." or (rel != ".." and not rel.startswith(".." + os.sep))


def _check_read(path):
    p = os.path.abspath(str(path))
    if _within(p, SANDBOX_ROOT) or any(_within(p, r) for r in READONLY_ROOTS):
        return
    _record_violation("read outside sandbox: " + p)
    raise PermissionError("sandbox: read outside sandbox blocked: " + p)


def _check_write(path):
    p = os.path.abspath(str(path))
    if _within(p, SANDBOX_ROOT):
        return
    _record_violation("write outside sandbox: " + p)
    raise PermissionError("sandbox: write outside sandbox blocked: " + p)


def _host_allowed(host):
    return bool(WHITELIST) and any(
        str(host) == w or str(host).endswith("." + w) for w in WHITELIST
    )


# ---------------------------------------------------------------------------
# Early monkey-patched guards (clean messages; audited again by the C hook)
# ---------------------------------------------------------------------------

def _guarded_open(file, mode="r", *a, **k):
    if isinstance(file, int):
        return _real_open(file, mode, *a, **k)
    if any(c in mode for c in "wax+"):
        _check_write(file)
    else:
        _check_read(file)
    return _real_open(file, mode, *a, **k)


builtins.open = _guarded_open

_real_remove = os.remove


def _guarded_remove(p):
    _check_write(p)
    return _real_remove(p)


os.remove = _guarded_remove

_real_makedirs = os.makedirs


def _guarded_makedirs(p, *a, **k):
    _check_write(p)
    return _real_makedirs(p, *a, **k)


os.makedirs = _guarded_makedirs

_real_connect = socket.socket.connect


def _guarded_connect(self, address):
    host = address[0] if isinstance(address, tuple) and address else ""
    if not _host_allowed(host):
        _record_violation("network connect blocked: " + str(host))
        raise PermissionError("sandbox: network blocked (not in whitelist): " + str(host))
    return _real_connect(self, address)


socket.socket.connect = _guarded_connect

_real_create_connection = socket.create_connection


def _guarded_create_connection(address, *a, **k):
    host = address[0] if isinstance(address, tuple) and address else ""
    if not _host_allowed(host):
        _record_violation("network connect blocked: " + str(host))
        raise PermissionError("sandbox: network blocked (not in whitelist): " + str(host))
    return _real_create_connection(address, *a, **k)


socket.create_connection = _guarded_create_connection


# ---------------------------------------------------------------------------
# C-level audit hook (cannot be removed by tool code)
# ---------------------------------------------------------------------------

_WRITE_EVENTS = {
    "os.remove",
    "os.unlink",
    "os.rmdir",
    "os.mkdir",
    "os.chmod",
    "os.chown",
    "os.truncate",
    "os.utime",
    "os.rename",
    "os.addxattr",
    "os.removexattr",
    "os.setxattr",
}
_READ_EVENTS = {"os.listdir", "os.scandir", "os.chdir"}
_PROCESS_EVENTS = {
    "subprocess.Popen",
    "os.system",
    "os.exec",
    "os.spawn",
    "os.posix_spawn",
    "os.startfile",
}


def _path_text(value):
    if isinstance(value, int):
        return None
    try:
        path = os.fspath(value)
    except TypeError:
        return None
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    return path if isinstance(path, str) else None


def _open_is_write(mode, flags):
    if isinstance(mode, str):
        return any(c in mode for c in "wax+")
    if isinstance(flags, int):
        write_bits = (
            getattr(os, "O_WRONLY", 1)
            | getattr(os, "O_RDWR", 2)
            | getattr(os, "O_CREAT", 64)
            | getattr(os, "O_TRUNC", 512)
            | getattr(os, "O_APPEND", 1024)
        )
        return bool(flags & write_bits)
    return False


def _block_network(event, args):
    address = args[1] if len(args) > 1 else args[0] if args else ""
    if event == "socket.getaddrinfo":
        host = args[0] if args else ""
        port = args[1] if len(args) > 1 else ""
        target = host
    else:
        target = address[0] if isinstance(address, tuple) and address else address
        port = address[1] if isinstance(address, tuple) and len(address) > 1 else ""
    if _host_allowed(target):
        return
    message = "network blocked (not in whitelist): %s:%s" % (target, port)
    _record_violation(message)
    raise PermissionError("sandbox: " + message)


def _audit(event, args):
    if event == "open":
        path = _path_text(args[0]) if args else None
        if path is None:
            return
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else None
        if _open_is_write(mode, flags):
            _check_write(path)
        else:
            _check_read(path)
        return
    if event in _WRITE_EVENTS:
        if event == "os.rename":
            for value in args[:2]:
                path = _path_text(value)
                if path is not None:
                    _check_write(path)
        else:
            path = _path_text(args[0]) if args else None
            if path is not None:
                _check_write(path)
        return
    if event in ("os.symlink", "os.link"):
        _record_violation("link creation blocked: " + event)
        raise PermissionError("sandbox: link creation blocked")
    if event in _READ_EVENTS:
        path = _path_text(args[0]) if args else None
        if path is not None:
            _check_read(path)
        return
    if event in _PROCESS_EVENTS:
        _record_violation("process spawn blocked: " + event)
        raise PermissionError("sandbox: process spawn blocked: " + event)
    if event.startswith("ctypes."):
        _record_violation("native code blocked: " + event)
        raise PermissionError("sandbox: native code loading blocked")
    if event == "sqlite3.connect":
        database = _path_text(args[0]) if args else None
        if database is not None and database != ":memory:":
            _check_write(database)
        return
    if event in (
        "socket.connect",
        "socket.connect_ex",
        "socket.sendto",
        "socket.sendmsg",
        "socket.getaddrinfo",
        "socket.bind",
    ):
        _block_network(event, args)
        return
    if event == "import":
        module = args[0] if args else ""
        if module in ("ctypes", "_ctypes", "multiprocessing", "pty"):
            _record_violation("restricted module import blocked: " + str(module))
            raise PermissionError("sandbox: module import blocked: " + str(module))
        return


def _emit(payload, code):
    payload = dict(payload)
    payload["violations"] = list(violations)
    _real_open(CASES_PATH + ".out", "w", encoding="utf-8").write(json.dumps(payload, default=str))
    sys.exit(code)


with _real_open(CASES_PATH, "r", encoding="utf-8") as fh:
    spec = json.load(fh)

try:
    with _real_open(CODE_PATH, "r", encoding="utf-8") as fh:
        code_text = fh.read()
except Exception as exc:
    _emit({"error": "%s: %s" % (type(exc).__name__, exc), "results": []}, 1)

# The hook goes live after the wrapper has read its own inputs and right
# before any tool code executes.
sys.addaudithook(_audit)

try:
    namespace = {"__name__": "__smoke__", "__file__": CODE_PATH}
    exec(compile(code_text, CODE_PATH, "exec"), namespace)
except Exception as exc:
    _emit({"error": "%s: %s" % (type(exc).__name__, exc), "results": []}, 1)

func = namespace.get(spec.get("function"))
if func is None:
    _emit({"error": "function %r not found in module" % spec.get("function"), "results": []}, 2)

results = []
for case in spec.get("cases", []):
    entry = {"input": case}
    try:
        entry["output"] = func(**case)
        entry["ok"] = True
    except Exception as exc:
        entry["ok"] = False
        entry["error"] = "%s: %s" % (type(exc).__name__, exc)
    results.append(entry)

_emit({"results": results}, 0 if all(r.get("ok") for r in results) and not violations else 1)
