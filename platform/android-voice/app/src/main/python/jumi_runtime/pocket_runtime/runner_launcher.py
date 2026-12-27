"""Entry point executed inside the isolated runner subprocess (CPython).

Invoked as ``python -I -B runner_launcher.py <config.json>`` with the working
directory set to the disposable project copy.  It reads the trusted runner
config, installs the audit-hook confinement, then runs the allowlisted test
module.  The launcher itself never executes untrusted code before the hook is
in place.
"""

from __future__ import annotations

import json
import os
import sys


def _fail(message: str, code: int = 2) -> int:
    sys.stderr.write(f"runner_launcher: {message}\n")
    return code


def main() -> int:
    if len(sys.argv) != 2:
        return _fail("expected exactly one config path argument")
    config_path = sys.argv[1]
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            config = json.load(fh)
    except (OSError, ValueError) as exc:
        return _fail(f"config unreadable: {type(exc).__name__}")
    if not isinstance(config, dict):
        return _fail("config must be an object")

    module = str(config.get("module") or "")
    script = str(config.get("script") or "")
    args = [str(a) for a in (config.get("args") or [])]
    jail = os.path.realpath(str(config.get("jail") or ""))
    denial_log = str(config.get("denial_log") or "")
    if not jail or not os.path.isdir(jail):
        return _fail("jail missing")
    if module:
        if module not in ("unittest", "pytest"):
            return _fail("module not allowlisted")
    elif script:
        if (
            not script.endswith(".py")
            or script.startswith("/")
            or ".." in script.split("/")
            or not os.path.isfile(os.path.join(jail, script))
        ):
            return _fail("script not allowlisted")
    else:
        return _fail("no allowlisted module or script")

    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    try:
        import runner_confinement
    finally:
        sys.path.pop(0)

    denial_fd = None
    if denial_log:
        denial_fd = os.open(denial_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

    try:
        os.chdir(jail)
    except OSError:
        return _fail("cannot enter jail")

    read_roots = runner_confinement.default_read_roots(jail)
    runner_confinement.install(jail=jail, read_roots=read_roots, denial_fd=denial_fd)

    sys.path.insert(0, jail)
    import runpy

    try:
        if module:
            sys.argv = [module, *args]
            runpy.run_module(module, run_name="__main__", alter_sys=True)
        else:
            sys.argv = [script, *args]
            runpy.run_path(os.path.join(jail, script), run_name="__main__")
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        sys.stderr.write(str(code) + "\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
