"""CPython audit-hook confinement for the isolated runner child process.

This is defence-in-depth inside the runner boundary, not the boundary itself.
The boundary is a separate OS process (host/CI: disposable copy + rlimits +
sanitized environment + network namespace when available; Android: an
``isolatedProcess`` service with a unique UID and no permissions).  This hook
then makes the untrusted payload obey the runner contract inside that process:

* reads only from the disposable project copy and interpreter/system libraries
* writes only inside the disposable project copy (symlinks resolved first)
* no socket creation/connect/DNS, no subprocess/fork, no ctypes escape
* every denial is counted and reported to the runner's denial log fd

CPython audit hooks cannot be removed once installed, so untrusted code cannot
switch the policy off.  The module is imported before untrusted code runs and
the importing path is removed from ``sys.path``.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from typing import Any, Iterable

_WRITE_FLAGS = 0
if os.name == "posix":
    for _name in ("O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND"):
        _WRITE_FLAGS |= int(getattr(os, _name, 0))

_SAFE_SYSTEM_FILES = ("/dev/null", "/dev/urandom", "/etc/ld.so.cache", "/etc/localtime")

_NETWORK_EVENTS = frozenset(
    {
        "socket.__new__",
        "socket.connect",
        "socket.bind",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "socket.sendto",
        "socket.sendmsg",
        "urllib.Request",
        "http.client.connect",
        "ftplib.connect",
        "smtplib.connect",
        "poplib.connect",
        "imaplib.open",
        "webbrowser.open",
    }
)

_PROCESS_EVENTS = frozenset(
    {
        "subprocess.Popen",
        "os.system",
        "os.exec",
        "os.spawn",
        "os.posix_spawn",
        "os.fork",
        "os.forkpty",
        "os.kill",
        "os.killpg",
        "pty.spawn",
    }
)

_CTYPES_EVENTS = frozenset(
    {
        "ctypes.dlopen",
        "ctypes.dlsym",
        "ctypes.call_function",
        "ctypes.cdata",
        "ctypes.cdata/buffer",
        "ctypes.pointer",
        "ctypes.string_at",
        "ctypes.wstring_at",
    }
)

_PRIVILEGE_EVENTS = frozenset(
    {
        "os.chroot",
        "os.setuid",
        "os.setgid",
        "os.setreuid",
        "os.setregid",
        "os.setresuid",
        "os.setresgid",
        "os.setgroups",
    }
)

# event name -> path argument indices that must stay inside the disposable copy
_WRITE_EVENTS: dict[str, tuple[int, ...]] = {
    "os.remove": (0,),
    "os.rename": (0, 1),
    "os.mkdir": (0,),
    "os.rmdir": (0,),
    "os.symlink": (1,),
    "os.link": (1,),
    "os.chmod": (0,),
    "os.chown": (0,),
    "os.truncate": (0,),
    "os.utime": (0,),
    "shutil.rmtree": (0,),
    "shutil.chown": (0,),
}


class ConfinementDenied(PermissionError):
    """Raised inside the untrusted payload when the runner policy denies it."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = reason


def default_read_roots(jail: str) -> list[str]:
    """Interpreter/system library roots the untrusted payload may read."""
    roots: set[str] = set()
    jail_real = os.path.realpath(jail)
    roots.add(jail_real)
    for candidate in (sys.prefix, sys.base_prefix, getattr(sys, "exec_prefix", ""), getattr(sys, "base_exec_prefix", "")):
        if candidate:
            roots.add(os.path.realpath(candidate))
    try:
        import sysconfig

        for key in ("stdlib", "platstdlib", "purelib", "platlib"):
            value = sysconfig.get_path(key)
            if value:
                roots.add(os.path.realpath(value))
    except Exception:  # noqa: BLE001 - optional stdlib helper
        pass
    for entry in list(sys.path):
        if entry and os.path.isdir(entry):
            roots.add(os.path.realpath(entry))
    for sys_root in ("/usr/lib", "/lib", "/usr/local/lib", "/usr/share/zoneinfo"):
        if os.path.isdir(sys_root):
            roots.add(os.path.realpath(sys_root))
    return sorted(r for r in roots if r and r != os.path.sep)


def _within(path: str, root: str) -> bool:
    if path == root:
        return True
    prefix = root if root.endswith(os.sep) else root + os.sep
    return path.startswith(prefix)


def install(jail: str, *, read_roots: Iterable[str], denial_fd: int | None = None) -> dict[str, Any]:
    """Install the audit hook. Returns a tiny status dict for the caller."""
    jail_real = os.path.realpath(jail)
    roots = tuple(sorted({os.path.realpath(r) for r in read_roots if r} | {jail_real}))
    safe_files = tuple(_SAFE_SYSTEM_FILES)
    state = threading.local()
    counts: dict[str, int] = {}

    def record(kind: str, detail: str) -> None:
        counts[kind] = counts.get(kind, 0) + 1
        if denial_fd is not None:
            line = json.dumps({"kind": kind, "detail": str(detail)[:200]}) + "\n"
            try:
                os.write(denial_fd, line.encode("utf-8", errors="replace"))
            except OSError:
                pass

    def deny(kind: str, detail: str) -> None:
        record(kind, detail)
        raise ConfinementDenied(kind)

    def resolve(value: Any) -> str | None:
        if isinstance(value, int):
            return None
        if isinstance(value, bytes):
            try:
                value = os.fsdecode(value)
            except Exception:  # noqa: BLE001
                return None
        if not isinstance(value, str) or not value:
            return None
        if not os.path.isabs(value):
            try:
                value = os.path.join(os.getcwd(), value)
            except OSError:
                value = os.path.abspath(value)
        try:
            return os.path.realpath(value)
        except Exception:  # noqa: BLE001
            return os.path.abspath(value)

    def read_allowed(value: Any) -> bool:
        if isinstance(value, int):
            return True
        resolved = resolve(value)
        if resolved is None:
            return True
        if resolved in safe_files:
            return True
        return any(_within(resolved, root) for root in roots)

    def write_allowed(value: Any) -> bool:
        if isinstance(value, int):
            return True
        resolved = resolve(value)
        if resolved is None:
            return True
        return _within(resolved, jail_real)

    def check_read(value: Any, kind: str = "path_read_denied") -> None:
        if not read_allowed(value):
            deny(kind, str(value))

    def check_write(value: Any, kind: str = "path_write_denied") -> None:
        if not write_allowed(value):
            deny(kind, str(value))

    def audit(event: str, args: tuple[Any, ...]) -> None:
        if getattr(state, "busy", False):
            return
        state.busy = True
        try:
            if event in _NETWORK_EVENTS:
                deny("network_denied", event)
            if event in _PROCESS_EVENTS:
                deny("process_spawn_denied", event)
            if event in _CTYPES_EVENTS:
                deny("ctypes_denied", event)
            if event in _PRIVILEGE_EVENTS:
                deny("privilege_change_denied", event)
            if event == "open":
                path = args[0] if len(args) > 0 else None
                mode = args[1] if len(args) > 1 else None
                flags = args[2] if len(args) > 2 else 0
                is_write = False
                if isinstance(mode, str) and any(ch in mode for ch in "wax+"):
                    is_write = True
                if isinstance(flags, int) and flags & _WRITE_FLAGS:
                    is_write = True
                if is_write:
                    check_write(path, "path_write_outside_workspace_denied")
                else:
                    check_read(path)
                return
            if event in ("os.listdir", "os.scandir"):
                if args:
                    check_read(args[0])
                return
            if event == "os.chdir":
                if args:
                    resolved = resolve(args[0])
                    if resolved is not None and not _within(resolved, jail_real):
                        deny("chdir_outside_workspace_denied", str(args[0]))
                return
            if event in _WRITE_EVENTS:
                for index in _WRITE_EVENTS[event]:
                    if index < len(args):
                        check_write(args[index], "path_write_outside_workspace_denied")
                return
            if event == "shutil.copyfile":
                if len(args) > 0:
                    check_read(args[0])
                if len(args) > 1:
                    check_write(args[1], "path_write_outside_workspace_denied")
                return
        finally:
            state.busy = False

    sys.addaudithook(audit)
    return {"installed": True, "jail": jail_real, "read_root_count": len(roots), "counts": counts}
