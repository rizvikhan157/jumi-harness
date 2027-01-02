"""Evidence-backed Android/Gradle build + test intelligence for Codes.

Everything here is derived from the repository itself:

* project shape - Gradle wrapper, settings, include()d modules, build files,
  Android application/library plugin, build types, product flavors and
  ``findProperty(...)`` variant properties actually present;
* CI mirror - allowlisted commands parsed from ``.github/workflows/*.yml``
  (``./gradlew``, ``kotlinc`` + ``java -jar`` pairs, ``cargo test``,
  ``node --test``, ``python -m pytest``), annotated with their CI job;
* task plan - bounded argv lists (never shell strings, never user text) with
  an explicit per-command timeout cap;
* execution - bounded host subprocess (new session, process-group kill on
  timeout, bounded log tail with explicit truncation flags);
* result - command, exit code, duration, timeout flag, failure class and
  parsed diagnostics localised to exact workspace file/line.

Honest outcomes only: a repository without a Gradle project reports
``no_build_system`` (never a fake build), a task whose toolchain is not
installed reports ``not_run`` / ``toolchain_missing`` with the exact missing
tool names (never ``passed``), and a timed-out command reports ``timed_out``.

Execution boundary: build commands run in a bounded host subprocess and are
NOT routed through ``IsolatedWorkspaceRunner`` (its argv/toolchain allowlist
refuses Gradle by design).  The service gate requires explicit per-call user
confirmation before anything runs.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from .diagnostics import extract_diagnostics
from .secretfree import scrub_obj, scrub_text

MAX_TASKS = 64
MAX_LOG_BYTES = 64 * 1024
MAX_ANALYZE_BYTES = 256 * 1024
MAX_DIAGNOSTICS = 25
DEFAULT_TIMEOUT_SECONDS = 300
BUILD_TIMEOUT_SECONDS = 900
TEST_TIMEOUT_SECONDS = 600
MAX_TIMEOUT_SECONDS = 1800
MAX_GRADLE_ROOTS = 4
MAX_SCAN_DEPTH = 4
MAX_FILE_READ = 256 * 1024
MAX_MODULES = 16
MAX_VARIANTS = 12
_TASK_NAME = re.compile(r"^[a-z0-9_]{1,80}$")
_MODULE_PATH = re.compile(r"^:?[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)*$")
_PROPERTY_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")
_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".tmp",
        ".gradle",
        "build",
        "target",
        "dist",
        ".idea",
        ".pytest_cache",
    }
)

_KOTLIN_E = re.compile(
    r"(?m)^(?:e:\s|w:\s*file://)|Unresolved reference|Compilation error|"
    r"Compilation failed|Task :[^\s]*compile[^\s]* FAILED|"
    r"error: (?:cannot find symbol|unresolved)|\.kt:\d+:\d+: error"
)
_FAILED_LINE = re.compile(
    r"^(?:FAILED|FAIL)\s+(?P<target>[^\s:]+\.(?:py|kt|java|js|mjs|cjs|ts))\b(?:::(?P<test>\S+))?"
)
_GRADLE_FAILED_TASK = re.compile(r"Execution failed for task '([^']+)'")
_TEST_SUMMARY = re.compile(
    r"(?:(\d+) failed|There were failing tests|FAILED TESTS|AssertionError|"
    r"AssertionFailedError|tests failed|BUILD FAILED)",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #


def _read_text(path: Path, limit: int = MAX_FILE_READ) -> str:
    try:
        if not path.is_file() or path.is_symlink():
            return ""
        with path.open("rb") as fh:
            return fh.read(limit).decode("utf-8", errors="ignore")
    except OSError:
        return ""


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")
    return slug[:60] or "task"


def _cap_word(word: str) -> str:
    return word[:1].upper() + word[1:] if word else ""


def _norm_rel(value: str) -> str:
    rel = str(value or "").replace("\\", "/").strip()
    while rel.startswith("./"):
        rel = rel[2:]
    return rel.strip("/") or "."


def _walk(workspace: Path, max_depth: int = MAX_SCAN_DEPTH):
    """Yield (directory, dirnames, filenames) bounded by depth and skip list."""
    workspace = workspace.resolve()
    for dirpath, dirnames, filenames in os.walk(workspace, followlinks=False):
        current = Path(dirpath)
        rel_parts = current.relative_to(workspace).parts
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _SKIP_DIRS and not (current / d).is_symlink()
        )
        if len(rel_parts) >= max_depth:
            dirnames[:] = []
        yield current, dirnames, sorted(filenames)


def _block_body(text: str, start: int) -> str:
    """Return the brace-delimited body starting at the first '{' after start."""
    open_at = text.find("{", start)
    if open_at < 0:
        return ""
    depth = 0
    for idx in range(open_at, len(text)):
        char = text[idx]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[open_at + 1 : idx]
    return text[open_at + 1 :]


def _top_level_entries(body: str) -> list[str]:
    """Names of first-level `name {` blocks inside a Gradle block body."""
    names: list[str] = []
    depth = 0
    for line in body.splitlines():
        stripped = line.split("//", 1)[0].strip()
        if depth == 0:
            match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\{", stripped)
            if match:
                names.append(match.group(1))
        depth += stripped.count("{") - stripped.count("}")
    return names


# --------------------------------------------------------------------------- #
# Gradle project shape detection
# --------------------------------------------------------------------------- #


def _parse_settings(settings_file: Path) -> list[str]:
    text = _read_text(settings_file)
    modules: list[str] = []
    for line in text.splitlines():
        stripped = line.split("//", 1)[0].strip()
        match = re.match(r"^include\s*\(?(.*?)\)?\s*$", stripped)
        if not match:
            continue
        for quoted in re.findall(r"['\"]([^'\"]+)['\"]", match.group(1)):
            name = quoted.strip()
            if not name:
                continue
            if not name.startswith(":"):
                name = ":" + name
            if _MODULE_PATH.fullmatch(name) and name not in modules:
                modules.append(name)
    return modules[:MAX_MODULES]


def _parse_module(root: Path, module: dict[str, Any], workspace: Path) -> dict[str, Any]:
    mod_dir = root / module["path"].lstrip(":").replace(":", "/")
    rel = _norm_rel(_relative(mod_dir, workspace))
    build_file = ""
    for name in ("build.gradle.kts", "build.gradle"):
        if (mod_dir / name).is_file():
            build_file = name
            break
    entry = {
        "path": module["path"],
        "dir": rel,
        "build_file": f"{rel}/{build_file}" if build_file and rel != "." else build_file,
        "exists": mod_dir.is_dir(),
        "broken": not mod_dir.is_dir() or not build_file,
        "android": False,
        "application": False,
        "library": False,
        "kotlin": False,
        "namespace": "",
        "build_types": [],
        "flavors": [],
        "flavor_dimensions": [],
        "properties": [],
    }
    if entry["broken"]:
        return entry
    text = _read_text(mod_dir / build_file)
    entry["android"] = "com.android.application" in text or "com.android.library" in text or (
        "id(\"com.android" in text or "android {" in text and "compileSdk" in text
    )
    entry["application"] = "com.android.application" in text
    entry["library"] = "com.android.library" in text
    entry["kotlin"] = "org.jetbrains.kotlin.android" in text or "kotlin(\"android\")" in text or (
        "org.jetbrains.kotlin.jvm" in text or "kotlin(\"jvm\")" in text
    )
    ns = re.search(r'namespace\s*=\s*"([^"]+)"', text)
    if ns:
        entry["namespace"] = ns.group(1)
    build_types_match = re.search(r"buildTypes\s*\{", text)
    if build_types_match:
        entry["build_types"] = _top_level_entries(_block_body(text, build_types_match.start()))
    flavors_match = re.search(r"productFlavors\s*\{", text)
    if flavors_match:
        entry["flavors"] = _top_level_entries(_block_body(text, flavors_match.start()))
    dims: list[str] = []
    for match in re.finditer(r"flavorDimensions[^\n]*", text):
        dims.extend(re.findall(r'"([A-Za-z0-9_]+)"', match.group(0)))
    entry["flavor_dimensions"] = list(dict.fromkeys(dims))
    props = re.findall(r'findProperty\(\s*"([A-Za-z_][A-Za-z0-9_]*)"\s*\)', text)
    props += re.findall(r'hasProperty\(\s*"([A-Za-z_][A-Za-z0-9_]*)"\s*\)', text)
    entry["properties"] = [p for p in dict.fromkeys(props) if _PROPERTY_NAME.fullmatch(p)]
    if entry["android"]:
        # The Android Gradle plugin always defines `debug` and `release`; the
        # build file only lists the ones it customises.
        explicit = list(entry["build_types"])
        ordered = ["debug", "release", *explicit]
        entry["build_types"] = list(dict.fromkeys(ordered))
    return entry


def _relative(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix() or "."
    except ValueError:
        return path.name


def _gradle_root_info(root: Path, workspace: Path) -> dict[str, Any]:
    rel = _norm_rel(_relative(root, workspace))
    settings_file = ""
    for name in ("settings.gradle.kts", "settings.gradle"):
        if (root / name).is_file():
            settings_file = name
            break
    build_file = ""
    for name in ("build.gradle.kts", "build.gradle"):
        if (root / name).is_file():
            build_file = name
            break
    wrapper_dir = root / "gradle" / "wrapper"
    properties = wrapper_dir / "gradle-wrapper.properties"
    version = ""
    if properties.is_file():
        match = re.search(r"gradle-([0-9][0-9A-Za-z.-]*)-(?:bin|all)\.zip", _read_text(properties, 8192))
        if match:
            version = match.group(1)
    script = (root / "gradlew").is_file() and not (root / "gradlew").is_symlink()
    module_paths = _parse_settings(root / settings_file) if settings_file else []
    modules = [
        _parse_module(root, {"path": path}, workspace) for path in module_paths
    ]
    return {
        "root": rel,
        "settings_file": settings_file,
        "build_file": build_file,
        "wrapper": {
            "script": "gradlew" if script else "",
            "jar": (wrapper_dir / "gradle-wrapper.jar").is_file(),
            "properties": properties.is_file(),
            "version": version,
        },
        "modules": modules,
        "structurally_broken": bool(settings_file and not module_paths) or any(
            m["broken"] for m in modules
        ),
    }


def _detect_gradle_roots(workspace: Path) -> list[dict[str, Any]]:
    workspace = workspace.resolve()
    roots: list[Path] = []
    fallback: list[Path] = []
    for directory, _dirs, files in _walk(workspace, max_depth=MAX_SCAN_DEPTH):
        rel = _relative(directory, workspace)
        depth = 0 if rel == "." else rel.count("/") + 1
        if any(f in files for f in ("settings.gradle.kts", "settings.gradle")):
            roots.append(directory)
        elif depth <= 2 and any(f in files for f in ("build.gradle.kts", "build.gradle")):
            fallback.append(directory)
        if len(roots) >= MAX_GRADLE_ROOTS:
            break
    root_rels = [_norm_rel(_relative(root, workspace)) for root in roots]
    for candidate in fallback:
        candidate_rel = _norm_rel(_relative(candidate, workspace))
        inside_root = any(
            r == "." or candidate_rel == r or candidate_rel.startswith(r + "/") for r in root_rels
        )
        if inside_root:
            continue
        if candidate not in roots and len(roots) < MAX_GRADLE_ROOTS:
            roots.append(candidate)
            root_rels.append(candidate_rel)
    return [_gradle_root_info(root, workspace) for root in roots[:MAX_GRADLE_ROOTS]]


# --------------------------------------------------------------------------- #
# Repo-level test ecosystems (python / node / rust)
# --------------------------------------------------------------------------- #


def _python_ecosystem(workspace: Path) -> list[dict[str, Any]]:
    test_dirs: set[str] = set()
    uses_pytest = False
    for directory, _dirs, files in _walk(workspace, max_depth=8):
        names = [
            name
            for name in files
            if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))
        ]
        if not names:
            continue
        test_dirs.add(_relative(directory, workspace))
        if not uses_pytest:
            for name in names:
                text = _read_text(directory / name, 65536)
                if "import pytest" in text or "from pytest" in text:
                    uses_pytest = True
                    break
    if not test_dirs:
        return []
    collapsed: list[str] = []
    for rel in sorted(test_dirs):
        if not any(rel == top or rel.startswith(top + "/") for top in collapsed):
            collapsed.append(rel)
    configured = any(
        (workspace / name).is_file()
        for name in ("pytest.ini", "conftest.py", "pyproject.toml", "tox.ini", "setup.cfg")
    )
    if uses_pytest or configured:
        command = [sys.executable or "python3", "-m", "pytest", "-q", "-p", "no:cacheprovider", *collapsed]
        toolchain = "python_pytest"
    else:
        start = collapsed[0] if len(collapsed) == 1 else "."
        command = [
            sys.executable or "python3",
            "-m",
            "unittest",
            "discover",
            "-s",
            start,
            "-p",
            "test_*.py",
        ]
        collapsed = [start]
        toolchain = "python_unittest"
    return [
        {
            "task": "python_tests",
            "toolchain": toolchain,
            "command": command,
            "cwd": ".",
            "requires": [],
            "detail": "python tests",
        }
    ]


def _node_ecosystems(workspace: Path) -> list[dict[str, Any]]:
    from .testrunner import _node_plan  # local import: avoid cycle at module load

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for directory, _dirs, files in _walk(workspace, max_depth=8):
        rel = _norm_rel(_relative(directory, workspace))
        if rel in seen:
            continue
        has_test_files = any(
            re.search(r"\.(?:test|spec)\.(?:js|mjs|cjs)$", name) for name in files
        )
        if not has_test_files and "package.json" not in files:
            continue
        plan = _node_plan(directory)
        if not plan.ready:
            continue
        if not has_test_files and not any("://" not in str(t) for t in plan.targets):
            continue
        seen.add(rel)
        slug = "node_tests" if rel == "." else f"node_tests_{_slug(rel.replace('/', '_'))}"
        out.append(
            {
                "task": slug,
                "toolchain": plan.toolchain,
                "command": list(plan.command),
                "cwd": rel,
                "requires": ["node"],
                "detail": plan.reason,
            }
        )
        if len(out) >= 6:
            break
    return out


def _rust_ecosystems(workspace: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for directory, _dirs, files in _walk(workspace, max_depth=8):
        if "Cargo.toml" not in files:
            continue
        rel = _norm_rel(_relative(directory, workspace))
        crate = ""
        match = re.search(r'^\s*name\s*=\s*"([^"]+)"', _read_text(directory / "Cargo.toml"), re.MULTILINE)
        if match:
            crate = match.group(1)
        slug = _slug(crate or rel.replace("/", "_"))
        out.append(
            {
                "task": f"rust_tests_{slug}"[:80],
                "toolchain": "cargo",
                "command": ["cargo", "test", "--release", "--locked"],
                "cwd": rel,
                "requires": ["cargo"],
                "detail": "cargo test",
            }
        )
        if len(out) >= 4:
            break
    return out


# --------------------------------------------------------------------------- #
# CI workflow mirror (.github/workflows/*.yml -> allowlisted commands)
# --------------------------------------------------------------------------- #


def _line_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _logical_lines(block: list[str]) -> list[str]:
    out: list[str] = []
    buffer = ""
    for raw in block:
        stripped = raw.strip()
        if not buffer and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buffer += stripped[:-1] + " "
            continue
        line = (buffer + stripped).strip()
        buffer = ""
        if line and not line.startswith("#"):
            out.append(line)
    if buffer.strip():
        out.append(buffer.strip())
    return out


def _strip_redirections(command: str) -> str:
    cut = len(command)
    for marker in (" 2>&1", " |", " > "):
        at = command.find(marker)
        if 0 <= at < cut:
            cut = at
    return command[:cut].strip()


def _recognize_command(command: str) -> dict[str, Any] | None:
    cleaned = _strip_redirections(command)
    if not cleaned:
        return None
    try:
        argv = shlex.split(cleaned)
    except ValueError:
        return None
    if not argv or any("$" in token or "`" in token for token in argv):
        return None
    head = argv[0]
    if head == "kotlinc":
        return {"tool": "kotlinc", "argv": argv}
    if head in ("java",) and argv[1:2] == ["-jar"] and len(argv) == 3:
        return {"tool": "java_jar", "argv": argv}
    if head in ("./gradlew", "gradle") or head.endswith("/gradlew"):
        if len(argv) < 2:
            return None
        first = argv[1]
        if first.startswith(":") and _MODULE_PATH.fullmatch(first.split(":")[0] + ":" + first.split(":")[-1]):
            return {"tool": "gradle", "argv": argv}
        if first.split(":")[-1].startswith(("assemble", "test", "compile", "bundle")) or first in (
            "build",
            "check",
            "test",
            "assemble",
        ):
            return {"tool": "gradle", "argv": argv}
        return None
    if head == "cargo" and argv[1:2] in (["test"], ["build"], ["check"]):
        return {"tool": "cargo", "argv": argv}
    if head == "node" and argv[1:2] == ["--test"]:
        return {"tool": "node", "argv": argv}
    if head in ("python", "python3") and argv[1:2] == ["-m"] and argv[2:3] in (["pytest"], ["unittest"]):
        return {"tool": "python", "argv": argv}
    if head == "pytest":
        return {"tool": "python", "argv": ["python", "-m", "pytest", *argv[1:]]}
    return None


def _parse_run_block(
    block: list[str], *, job_id: str, job_name: str, step_name: str, cwd: str
) -> tuple[list[dict[str, Any]], set[str]]:
    commands: list[dict[str, Any]] = []
    mentions: set[str] = set()
    text = "\n".join(block)
    for needle, tool in (
        ("pytest", "python"),
        ("node --test", "node"),
        ("cargo test", "cargo"),
        ("kotlinc", "kotlinc"),
        ("gradlew", "gradle"),
    ):
        if needle in text:
            mentions.add(tool)
    pending: dict[str, Any] | None = None

    def emit(record: dict[str, Any]) -> None:
        commands.append(
            {
                **record,
                "job_id": job_id,
                "job_name": job_name,
                "step_name": step_name,
                "working_directory": cwd,
            }
        )

    for logical in _logical_lines(block):
        recognized = _recognize_command(logical)
        if recognized is None:
            continue
        if recognized["tool"] == "kotlinc":
            if pending is not None:
                emit({**pending, "follow_up": None})
            pending = recognized
            continue
        if recognized["tool"] == "java_jar" and pending is not None:
            jar = recognized["argv"][2]
            argv = pending["argv"]
            if "-d" in argv and argv[argv.index("-d") + 1] == jar:
                emit({**pending, "follow_up": recognized["argv"]})
                pending = None
                continue
        if pending is not None:
            emit({**pending, "follow_up": None})
            pending = None
        emit({**recognized, "follow_up": None})
    if pending is not None:
        emit({**pending, "follow_up": None})
    return commands, mentions


def parse_ci_workflow(workspace: Path) -> dict[str, Any] | None:
    workflows = workspace / ".github" / "workflows"
    if not workflows.is_dir():
        return None
    files = sorted(
        p for p in workflows.iterdir() if p.is_file() and p.suffix in (".yml", ".yaml")
    )
    if not files:
        return None
    all_jobs: list[dict[str, Any]] = []
    all_commands: list[dict[str, Any]] = []
    default_cwd = ""
    parsed_files: list[str] = []
    for path in files[:3]:
        text = _read_text(path, 512 * 1024)
        if not text:
            continue
        parsed_files.append(_relative(path, workspace))
        file_default = ""
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            if line.strip() == "defaults:" and _line_indent(line) == 0:
                j = idx + 1
                while j < len(lines) and (_line_indent(lines[j]) > 0 or not lines[j].strip()):
                    if lines[j].strip().startswith("working-directory:"):
                        file_default = lines[j].split(":", 1)[1].strip().strip("'\"")
                    j += 1
                break
        if file_default and not default_cwd:
            default_cwd = file_default
        start = next(
            (
                idx
                for idx, line in enumerate(lines)
                if line.rstrip() == "jobs:" and _line_indent(line) == 0
            ),
            None,
        )
        if start is None:
            continue
        current_job: dict[str, Any] | None = None
        step_name = ""
        step_cwd = ""
        idx = start + 1
        while idx < len(lines):
            line = lines[idx]
            if not line.strip() or line.lstrip().startswith("#"):
                idx += 1
                continue
            indent = _line_indent(line)
            if indent == 0:
                break
            stripped = line.strip()
            if indent == 2 and stripped.endswith(":") and not stripped.startswith("-"):
                job_id = stripped[:-1].strip()
                current_job = {
                    "job_id": job_id,
                    "job_name": "",
                    "mentions": set(),
                    "steps": [],
                }
                all_jobs.append(current_job)
                step_name = ""
                step_cwd = ""
            elif current_job is not None and indent == 4 and stripped.startswith("name:"):
                current_job["job_name"] = stripped.split(":", 1)[1].strip().strip("'\"")
            elif current_job is not None and indent == 6 and stripped.startswith("- "):
                step_name = ""
                step_cwd = ""
                rest = stripped[2:].strip()
                if rest.startswith("name:"):
                    step_name = rest.split(":", 1)[1].strip().strip("'\"")
                    current_job["steps"].append(step_name)
                if rest.startswith("run:"):
                    idx = _consume_run(
                        lines, idx, indent + 2, rest, current_job, step_name, step_cwd, all_commands
                    )
                    continue
            elif current_job is not None and indent == 6 and stripped.startswith("name:"):
                step_name = stripped.split(":", 1)[1].strip().strip("'\"")
                current_job["steps"].append(step_name)
            elif current_job is not None and indent in (6, 8) and stripped.startswith("working-directory:"):
                step_cwd = stripped.split(":", 1)[1].strip().strip("'\"")
            elif current_job is not None and indent in (6, 8) and stripped.startswith("run:"):
                idx = _consume_run(
                    lines, idx, indent, stripped, current_job, step_name, step_cwd, all_commands
                )
                continue
            idx += 1
        for job in all_jobs:
            job["mentions"] = sorted(job.get("mentions") or [])
    return {
        "workflow_files": parsed_files,
        "default_working_directory": _norm_rel(default_cwd) if default_cwd else ".",
        "jobs": all_jobs,
        "commands": all_commands,
    }


def _consume_run(
    lines: list[str],
    idx: int,
    run_indent: int,
    run_line: str,
    job: dict[str, Any],
    step_name: str,
    step_cwd: str,
    commands_out: list[dict[str, Any]],
) -> int:
    value = run_line.split("run:", 1)[1].strip()
    block: list[str] = []
    if value in ("", "|", ">", "|-", ">-", "|+"):
        j = idx + 1
        base = None
        while j < len(lines):
            nxt = lines[j]
            if not nxt.strip():
                block.append("")
                j += 1
                continue
            indent = _line_indent(nxt)
            if base is None:
                if indent <= run_indent:
                    break
                base = indent
            if indent < base:
                break
            block.append(nxt[base:])
            j += 1
        idx = j
    else:
        block = [value.strip().strip("'\"")]
        idx += 1
    job_id = str(job.get("job_id") or "")
    job_name = str(job.get("job_name") or "")
    job["mentions"] = set(job.get("mentions") or set())
    commands, mentions = _parse_run_block(
        block,
        job_id=job_id,
        job_name=job_name,
        step_name=step_name,
        cwd=_norm_rel(step_cwd) if step_cwd else "",
    )
    job["mentions"] |= mentions
    commands_out.extend(commands)
    return idx


# --------------------------------------------------------------------------- #
# Detection + planning
# --------------------------------------------------------------------------- #


def detect_shape(workspace: Path) -> dict[str, Any]:
    workspace = Path(workspace).resolve()
    gradle = _detect_gradle_roots(workspace) if workspace.is_dir() else []
    ecosystems = (
        _python_ecosystem(workspace) + _node_ecosystems(workspace) + _rust_ecosystems(workspace)
        if workspace.is_dir()
        else []
    )
    ci = parse_ci_workflow(workspace) if workspace.is_dir() else None
    has_any = bool(gradle or ecosystems or (ci and ci.get("commands")))
    return {
        "status": "found" if has_any else "no_build_system",
        "reason": "" if has_any else "no_build_system_found",
        "build_system": "gradle" if gradle else "none",
        "gradle": gradle,
        "test_ecosystems": ecosystems,
        "ci_workflow": ci,
    }


def _gradle_args(root: dict[str, Any], args: list[str]) -> list[str]:
    executable = "./gradlew" if root["wrapper"]["script"] else "gradle"
    return [executable, *args]


def _native_gradle_tasks(root: dict[str, Any]) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for module in root["modules"]:
        if module.get("broken"):
            continue
        mod_path = module["path"]
        mod_slug = _slug(mod_path.lstrip(":").replace(":", "_") or "root")
        if module["android"]:
            build_types = module["build_types"][:MAX_VARIANTS] or ["debug"]
            flavors = module["flavors"][:MAX_VARIANTS]
            combos: list[tuple[str, str]] = []
            if flavors:
                for flavor in flavors:
                    for bt in build_types:
                        combos.append((flavor, bt))
            else:
                for bt in build_types:
                    combos.append(("", bt))
            for flavor, bt in combos[:MAX_VARIANTS]:
                variant = f"{_cap_word(flavor)}{_cap_word(bt)}"
                variant_slug = _slug(f"{flavor}_{bt}" if flavor else bt)
                assemble = f"{mod_path}:assemble{variant}"
                tasks.append(
                    {
                        "task": f"gradle_{mod_slug}_assemble_{variant_slug}"[:80],
                        "kind": "build",
                        "toolchain": "gradle",
                        "command": _gradle_args(root, [assemble, "--no-daemon", "--stacktrace"]),
                        "cwd": root["root"],
                        "timeout_seconds": BUILD_TIMEOUT_SECONDS,
                        "requires": ["java", "gradle", "android_sdk"],
                        "source": "detected",
                        "ci_job": "",
                        "step_name": "",
                        "mirrors_ci_command": "",
                        "gradle_args": [assemble, "--no-daemon", "--stacktrace"],
                        "variant": {
                            "module": mod_path,
                            "flavor": flavor,
                            "build_type": bt,
                            "properties": [],
                        },
                    }
                )
                tasks.append(
                    {
                        "task": f"gradle_{mod_slug}_test_{variant_slug}_unit"[:80],
                        "kind": "test",
                        "toolchain": "gradle",
                        "command": _gradle_args(
                            root, [f"{mod_path}:test{variant}UnitTest", "--no-daemon", "--stacktrace"]
                        ),
                        "cwd": root["root"],
                        "timeout_seconds": TEST_TIMEOUT_SECONDS,
                        "requires": ["java", "gradle", "android_sdk"],
                        "source": "detected",
                        "ci_job": "",
                        "step_name": "",
                        "mirrors_ci_command": "",
                        "gradle_args": [f"{mod_path}:test{variant}UnitTest", "--no-daemon", "--stacktrace"],
                        "variant": {
                            "module": mod_path,
                            "flavor": flavor,
                            "build_type": bt,
                            "properties": [],
                        },
                    }
                )
            prop_bt = "debug" if "debug" in build_types else build_types[0]
            for prop in module["properties"]:
                assemble = f"{mod_path}:assemble{_cap_word(prop_bt)}"
                args = [assemble, f"-P{prop}=true", "--no-daemon", "--stacktrace"]
                tasks.append(
                    {
                        "task": f"gradle_{mod_slug}_assemble_{_slug(prop_bt)}_{_slug(prop)}"[:80],
                        "kind": "build",
                        "toolchain": "gradle",
                        "command": _gradle_args(root, args),
                        "cwd": root["root"],
                        "timeout_seconds": BUILD_TIMEOUT_SECONDS,
                        "requires": ["java", "gradle", "android_sdk"],
                        "source": "detected",
                        "ci_job": "",
                        "step_name": "",
                        "mirrors_ci_command": "",
                        "gradle_args": args,
                        "variant": {
                            "module": mod_path,
                            "flavor": "",
                            "build_type": prop_bt,
                            "properties": [prop],
                        },
                    }
                )
        else:
            for kind, gradle_task in (("test", "test"), ("build", "build")):
                args = [f"{mod_path}:{gradle_task}", "--no-daemon", "--stacktrace"]
                tasks.append(
                    {
                        "task": f"gradle_{mod_slug}_{gradle_task}"[:80],
                        "kind": kind,
                        "toolchain": "gradle",
                        "command": _gradle_args(root, args),
                        "cwd": root["root"],
                        "timeout_seconds": BUILD_TIMEOUT_SECONDS if kind == "build" else TEST_TIMEOUT_SECONDS,
                        "requires": ["java", "gradle"],
                        "source": "detected",
                        "ci_job": "",
                        "step_name": "",
                        "mirrors_ci_command": "",
                        "gradle_args": args,
                        "variant": {"module": mod_path, "flavor": "", "build_type": "", "properties": []},
                    }
                )
    return tasks


def _ci_cwd(command: dict[str, Any], ci: dict[str, Any]) -> str:
    raw = str(command.get("working_directory") or "").strip()
    if raw:
        return _norm_rel(raw)
    return _norm_rel(str(ci.get("default_working_directory") or "."))


def plan_tasks(shape: dict[str, Any], workspace: Path) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for root in shape.get("gradle") or []:
        tasks.extend(_native_gradle_tasks(root))
    for eco in shape.get("test_ecosystems") or []:
        tasks.append(
            {
                "task": eco["task"],
                "kind": "test",
                "toolchain": eco["toolchain"],
                "command": list(eco["command"]),
                "cwd": eco["cwd"],
                "timeout_seconds": TEST_TIMEOUT_SECONDS,
                "requires": list(eco["requires"]),
                "source": "detected",
                "ci_job": "",
                "step_name": "",
                "mirrors_ci_command": "",
                "gradle_args": [],
                "variant": {},
            }
        )
    ci = shape.get("ci_workflow") or {}
    jobs = ci.get("jobs") or []
    for command in ci.get("commands") or []:
        tool = command["tool"]
        cwd = _ci_cwd(command, ci)
        argv = list(command["argv"])
        if tool == "kotlinc":
            if len(tasks) >= MAX_TASKS:
                break
            name = "kotlin_" + _slug(command.get("step_name") or "unit_test")
            name = _unique_task_name(tasks, name)
            steps = [argv]
            if command.get("follow_up"):
                steps.append(list(command["follow_up"]))
            tasks.append(
                {
                    "task": name,
                    "kind": "test",
                    "toolchain": "kotlinc",
                    "command": argv,
                    "steps": steps,
                    "cwd": cwd,
                    "timeout_seconds": TEST_TIMEOUT_SECONDS,
                    "requires": ["kotlinc", "java"],
                    "source": "ci_workflow",
                    "ci_job": command.get("job_name") or "",
                    "step_name": command.get("step_name") or "",
                    "mirrors_ci_command": _command_text(steps),
                    "gradle_args": [],
                    "variant": {},
                }
            )
            continue
        if tool == "gradle":
            root = _gradle_root_for_cwd(shape, cwd)
            normalized = _normalize_gradle_ci_args(argv, root)
            matched = next(
                (
                    t
                    for t in tasks
                    if t["toolchain"] == "gradle"
                    and _norm_rel(t["cwd"]) == cwd
                    and t.get("gradle_args") == normalized
                ),
                None,
            )
            if matched is not None:
                matched.update(
                    {
                        "source": "ci_workflow",
                        "ci_job": command.get("job_name") or "",
                        "step_name": command.get("step_name") or "",
                        "mirrors_ci_command": " ".join(argv),
                    }
                )
                continue
            if len(tasks) >= MAX_TASKS:
                break
            is_android = bool(root and any(m.get("android") for m in root["modules"] if not m["broken"]))
            requires = ["java", "gradle"] + (["android_sdk"] if is_android else [])
            args = normalized or [str(a) for a in argv[1:]]
            if not args:
                continue
            if root is not None:
                full_argv = _gradle_args(root, args)
            else:
                full_argv = argv
            name = _unique_task_name(
                tasks, "gradle_" + _slug(" ".join(args[:1]) + " " + (command.get("job_name") or ""))
            )
            tasks.append(
                {
                    "task": name,
                    "kind": "test" if any("test" in a.lower() for a in args[:1]) else "build",
                    "toolchain": "gradle",
                    "command": full_argv,
                    "cwd": cwd,
                    "timeout_seconds": BUILD_TIMEOUT_SECONDS
                    if not any("test" in a.lower() for a in args[:1])
                    else TEST_TIMEOUT_SECONDS,
                    "requires": requires,
                    "source": "ci_workflow",
                    "ci_job": command.get("job_name") or "",
                    "step_name": command.get("step_name") or "",
                    "mirrors_ci_command": " ".join(argv),
                    "gradle_args": args,
                    "variant": {},
                }
            )
            continue
        if tool in ("cargo", "node", "python"):
            families = {
                "node": ("node_test",),
                "cargo": ("cargo",),
                "python": ("python_pytest", "python_unittest"),
            }[tool]
            native = next(
                (
                    t
                    for t in tasks
                    if t["toolchain"] in families
                    and _norm_rel(t["cwd"]) == cwd
                    and _argv_tail(t["command"]) == _argv_tail(argv)
                ),
                None,
            )
            if native is None:
                native = next(
                    (
                        t
                        for t in tasks
                        if not t.get("ci_job")
                        and _norm_rel(t["cwd"]) == cwd
                        and t["toolchain"] in families
                    ),
                    None,
                )
            if native is not None:
                native.update(
                    {
                        "source": "ci_workflow",
                        "ci_job": command.get("job_name") or "",
                        "step_name": command.get("step_name") or "",
                        "mirrors_ci_command": " ".join(argv),
                    }
                )
                continue
            if tool == "cargo":
                if len(tasks) >= MAX_TASKS:
                    break
                name = _unique_task_name(tasks, "cargo_" + _slug(" ".join(argv[1:3])))
                tasks.append(
                    {
                        "task": name,
                        "kind": "test" if argv[1:2] == ["test"] else "build",
                        "toolchain": "cargo",
                        "command": argv,
                        "cwd": cwd,
                        "timeout_seconds": TEST_TIMEOUT_SECONDS,
                        "requires": ["cargo"],
                        "source": "ci_workflow",
                        "ci_job": command.get("job_name") or "",
                        "step_name": command.get("step_name") or "",
                        "mirrors_ci_command": " ".join(argv),
                        "gradle_args": [],
                        "variant": {},
                    }
                )
            continue
    # Annotate ecosystem tasks with the CI job that mentions their tool when
    # the exact command could not be mirrored (e.g. dynamic pytest file list).
    for task in tasks:
        if task.get("ci_job"):
            continue
        tool = task["toolchain"]
        for job in jobs:
            mentions = job.get("mentions") or []
            if (
                (tool.startswith("python") and "python" in mentions)
                or (tool == "node_test" and "node" in mentions)
                or (tool == "cargo" and "cargo" in mentions)
            ):
                task["ci_job"] = str(job.get("job_name") or "")
                break
    # de-duplicate names defensively and clamp
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for task in tasks:
        name = task["task"]
        if name in seen:
            name = _unique_task_name(unique, name)
            task["task"] = name
        if not _TASK_NAME.fullmatch(name):
            continue
        seen.add(name)
        unique.append(task)
        if len(unique) >= MAX_TASKS:
            break
    return unique


def _argv_tail(argv: list[str]) -> list[str]:
    return [str(a) for a in list(argv)[1:]]


def _command_text(steps: list[list[str]]) -> str:
    return " && ".join(" ".join(str(token) for token in step) for step in steps)


def _unique_task_name(tasks: list[dict[str, Any]], base: str) -> str:
    candidate = base[:76]
    existing = {t.get("task") for t in tasks}
    if candidate not in existing:
        return candidate
    index = 2
    while f"{candidate}_{index}" in existing:
        index += 1
    return f"{candidate}_{index}"[:80]


def _gradle_root_for_cwd(shape: dict[str, Any], cwd: str) -> dict[str, Any] | None:
    target = _norm_rel(cwd)
    for root in shape.get("gradle") or []:
        if _norm_rel(root["root"]) == target:
            return root
    for root in shape.get("gradle") or []:
        if target == "." or target.startswith(_norm_rel(root["root"]) + "/"):
            return root
    return None


def _normalize_gradle_ci_args(argv: list[str], root: dict[str, Any] | None) -> list[str]:
    """CI gradle arguments with the executable dropped (kept verbatim)."""
    del root
    return [str(a) for a in argv[1:]]


# --------------------------------------------------------------------------- #
# Toolchain check
# --------------------------------------------------------------------------- #


def check_toolchain(
    task: dict[str, Any],
    workspace: Path,
    *,
    env: dict[str, str] | None = None,
    which: Callable[..., str | None] = shutil.which,
) -> dict[str, Any]:
    environment = dict(os.environ if env is None else env)
    workspace = Path(workspace).resolve()
    cwd = (workspace / str(task.get("cwd") or ".")).resolve()
    path_env = environment.get("PATH", "")
    missing: list[str] = []
    for tool in task.get("requires") or []:
        if tool == "java":
            java_home = environment.get("JAVA_HOME", "")
            java_bin = Path(java_home) / "bin" / ("java.exe" if os.name == "nt" else "java")
            if which("java", path=path_env) is None and not (java_home and java_bin.is_file()):
                missing.append("java")
        elif tool == "gradle":
            wrapper = cwd / "gradlew"
            if not (wrapper.is_file() and not wrapper.is_symlink()):
                if which("gradle", path=path_env) is None:
                    missing.append("gradle")
        elif tool == "android_sdk":
            if not (environment.get("ANDROID_HOME") or environment.get("ANDROID_SDK_ROOT")):
                missing.append("android_sdk")
        else:
            if which(tool, path=path_env) is None:
                missing.append(tool)
    return {"available": not missing, "missing_tools": missing}


# --------------------------------------------------------------------------- #
# Diagnostics
# --------------------------------------------------------------------------- #


def _localize_path(
    raw_path: str, workspace: Path, index_paths: set[str] | None
) -> tuple[str, bool, bool]:
    path = str(raw_path or "").replace("\\", "/")
    root = workspace.resolve().as_posix().rstrip("/") + "/"
    relative = ""
    if path.startswith("/") and path.startswith(root):
        relative = path[len(root) :]
    elif path.startswith("./"):
        relative = path[2:]
    elif path.startswith("/") or "://" in path:
        if "file://" in path:
            stripped = path.split("file://", 1)[1]
            if stripped.startswith(root):
                relative = stripped[len(root) :]
    else:
        relative = path
    in_index = bool(index_paths) and relative in (index_paths or set())
    if not in_index and index_paths:
        for candidate in index_paths:
            if path.endswith("/" + candidate) or path == candidate:
                relative = candidate
                in_index = True
                break
    in_workspace = bool(relative) and not path.startswith("/")
    if path.startswith("/"):
        in_workspace = path.startswith(root)
    return (relative or path), in_workspace, in_index


def analyze_diagnostics(
    text: str,
    workspace: Path,
    *,
    index_paths: set[str] | None = None,
    limit: int = MAX_DIAGNOSTICS,
) -> list[dict[str, Any]]:
    """Compiler + test failure rows mapped to workspace file/line where possible."""
    source = str(text or "")
    if len(source) > MAX_ANALYZE_BYTES * 2:
        source = source[:MAX_ANALYZE_BYTES] + "\n" + source[-MAX_ANALYZE_BYTES:]
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str, str]] = set()
    for raw in extract_diagnostics(source, limit=limit):
        localized, in_ws, in_idx = _localize_path(str(raw.get("path") or ""), workspace, index_paths)
        message = str(raw.get("message") or "")
        source_kind = "test" if re.search(r"AssertionError|assert|pytest|unittest", message, re.I) else "compiler"
        key = (localized, int(raw.get("line") or 0), message, source_kind)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "path": localized,
                "path_original": str(raw.get("path") or ""),
                "line": int(raw.get("line") or 0),
                "column": int(raw.get("column") or 0),
                "message": scrub_text(message, max_chars=240),
                "in_workspace": in_ws,
                "in_index": in_idx,
                "source": source_kind,
            }
        )
        if len(rows) >= limit:
            return rows
    known: dict[str, int] = {}
    for row in rows:
        if row["line"] > 0:
            known.setdefault(row["path"], row["line"])
    for line in source.splitlines():
        stripped = line.strip()
        match = _FAILED_LINE.match(stripped)
        if not match:
            continue
        target = match.group("target").replace("\\", "/")
        test_name = match.group("test") or ""
        localized, in_ws, in_idx = _localize_path(target, workspace, index_paths)
        number = known.get(localized, 0)
        message = ("FAILED " + (test_name + " " if test_name else "")).strip()
        key = (localized, number, message, "test")
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "path": localized,
                "path_original": target,
                "line": number,
                "column": 0,
                "message": scrub_text(message, max_chars=240),
                "in_workspace": in_ws,
                "in_index": in_idx,
                "source": "test",
                "test": test_name,
            }
        )
        if len(rows) >= limit:
            break
    return rows


# --------------------------------------------------------------------------- #
# Bounded execution + classification
# --------------------------------------------------------------------------- #


def _kill_process_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            proc.kill()
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _default_executor(
    argv: list[str], cwd: Path, timeout_seconds: int, env: dict[str, str] | None
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            [str(a) for a in argv],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=(os.name != "nt"),
            env=env,
        )
    except OSError as exc:
        return {
            "exit_code": None,
            "timed_out": False,
            "duration_seconds": round(time.monotonic() - started, 3),
            "output": b"",
            "spawn_error": f"{type(exc).__name__}:{exc}"[:200],
        }
    timed_out = False
    try:
        output, _ = proc.communicate(timeout=max(1, int(timeout_seconds)))
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_tree(proc)
        try:
            output, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            output = b""
    return {
        "exit_code": None if timed_out else proc.returncode,
        "timed_out": timed_out,
        "duration_seconds": round(time.monotonic() - started, 3),
        "output": output or b"",
        "spawn_error": "",
    }


def _bounded_tail(text: str, limit: int = MAX_LOG_BYTES) -> tuple[str, bool, int]:
    raw = text.encode("utf-8", errors="replace")
    total = len(raw)
    if total <= limit:
        return text, False, total
    tail = raw[-limit:].decode("utf-8", errors="ignore")
    return tail, True, total


def _looks_like_compilation_failure(text: str) -> bool:
    return bool(_KOTLIN_E.search(text))


def classify_outcome(
    task: dict[str, Any], text: str, *, timed_out: bool, exit_code: int | None
) -> tuple[str, str]:
    """Return (status, failure_class) from real evidence only."""
    if timed_out:
        return "timed_out", "timeout"
    if exit_code == 0:
        return "passed", ""
    if _looks_like_compilation_failure(text):
        return "failed", "build_failure"
    if task.get("kind") == "test":
        return "failed", "test_failure"
    return "failed", "build_failure"


def _cap_timeout(value: Any, default: int) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        seconds = default
    return max(1, min(MAX_TIMEOUT_SECONDS, seconds))


def run_task(
    workspace: Path,
    task: dict[str, Any],
    *,
    timeout_seconds: int | None = None,
    executor: Callable[..., dict[str, Any]] | None = None,
    env: dict[str, str] | None = None,
    index_paths: set[str] | None = None,
) -> dict[str, Any]:
    workspace = Path(workspace).resolve()
    cwd = (workspace / str(task.get("cwd") or ".")).resolve()
    steps = [list(step) for step in (task.get("steps") or [task.get("command") or []])]
    command = [str(a) for a in (steps[0] if steps else [])]
    cap = _cap_timeout(
        timeout_seconds if timeout_seconds is not None else task.get("timeout_seconds"),
        BUILD_TIMEOUT_SECONDS,
    )
    base: dict[str, Any] = {
        "task": str(task.get("task") or ""),
        "kind": str(task.get("kind") or ""),
        "toolchain": str(task.get("toolchain") or ""),
        "command": command,
        "steps_planned": steps,
        "cwd": str(task.get("cwd") or "."),
        "source": str(task.get("source") or "detected"),
        "ci_job": str(task.get("ci_job") or ""),
        "mirrors_ci_command": str(task.get("mirrors_ci_command") or ""),
        "timeout_seconds": cap,
        "exit_code": None,
        "duration_seconds": 0.0,
        "timed_out": False,
        "status": "not_run",
        "failure_class": "",
        "reason": "",
        "missing_tools": [],
        "diagnostics": [],
        "diagnostic_count": 0,
        "log_tail": "",
        "log_bytes": 0,
        "log_truncated": False,
        "steps": [],
        "retryable": False,
    }
    if not cwd.is_dir() or not cwd.is_relative_to(workspace):
        return {**base, "status": "not_run", "failure_class": "invalid_cwd", "reason": "invalid_cwd"}
    for argv in steps:
        if not argv:
            return {**base, "status": "not_run", "failure_class": "invalid_task", "reason": "empty_command"}
    toolchain = check_toolchain(task, workspace, env=env)
    if not toolchain["available"]:
        missing = list(toolchain["missing_tools"])
        return {
            **base,
            "status": "not_run",
            "failure_class": "toolchain_missing",
            "missing_tools": missing,
            "reason": "toolchain_missing:" + ",".join(missing),
        }
    run = executor or _default_executor
    step_records: list[dict[str, Any]] = []
    chunks: list[bytes] = []
    timed_out = False
    exit_code: int | None = 0
    duration = 0.0
    step_cap = cap
    for argv in steps:
        outcome = run([str(a) for a in argv], cwd, step_cap, env)
        step_duration = float(outcome.get("duration_seconds") or 0.0)
        duration += step_duration
        step_records.append(
            {
                "argv": [str(a) for a in argv],
                "exit_code": outcome.get("exit_code"),
                "timed_out": bool(outcome.get("timed_out")),
                "duration_seconds": round(step_duration, 3),
                "spawn_error": str(outcome.get("spawn_error") or ""),
            }
        )
        chunks.append(outcome.get("output") or b"")
        step_cap = max(1, cap - int(duration))
        if outcome.get("timed_out"):
            timed_out = True
            exit_code = None
            break
        if outcome.get("spawn_error"):
            exit_code = None
            break
        exit_code = int(outcome.get("exit_code") or 0)
        if exit_code != 0:
            break
    text = b"".join(chunks).decode("utf-8", errors="replace")
    tail, truncated, total_bytes = _bounded_tail(scrub_text(text, max_chars=max(MAX_LOG_BYTES * 8, len(text))))
    diagnostics = analyze_diagnostics(text, workspace, index_paths=index_paths)
    if exit_code == 0 and step_records and all(r["exit_code"] == 0 for r in step_records):
        status, failure_class = "passed", ""
    elif timed_out:
        status, failure_class = "timed_out", "timeout"
    elif exit_code is None and any(r.get("spawn_error") for r in step_records):
        status, failure_class = "not_run", "toolchain_missing"
    else:
        status, failure_class = classify_outcome(
            task, text, timed_out=timed_out, exit_code=exit_code
        )
    failed_task = ""
    match = _GRADLE_FAILED_TASK.search(text)
    if match:
        failed_task = match.group(1)
    spawn_errors = [r["spawn_error"] for r in step_records if r.get("spawn_error")]
    missing_tools: list[str] = []
    if spawn_errors:
        missing_tools = [step_records[-1]["argv"][0] if step_records and step_records[-1]["argv"] else command[0]]
    reason = ""
    if status != "passed":
        reason = spawn_errors[0] if spawn_errors else (failed_task or failure_class)
    return {
        **base,
        "exit_code": exit_code,
        "duration_seconds": round(duration, 3),
        "timed_out": timed_out,
        "status": status,
        "failure_class": failure_class,
        "reason": reason,
        "failed_gradle_task": failed_task,
        "missing_tools": missing_tools,
        "diagnostics": diagnostics,
        "diagnostic_count": len(diagnostics),
        "log_tail": tail,
        "log_bytes": total_bytes,
        "log_truncated": truncated,
        "steps": step_records,
        "retryable": status in ("failed", "timed_out"),
    }


# --------------------------------------------------------------------------- #
# Public describe + targeted rerun
# --------------------------------------------------------------------------- #


def describe_project(
    workspace: Path, *, env: dict[str, str] | None = None, which: Callable[..., str | None] = shutil.which
) -> dict[str, Any]:
    workspace = Path(workspace).resolve()
    shape = detect_shape(workspace)
    tasks = plan_tasks(shape, workspace)
    for task in tasks:
        task["toolchain_status"] = check_toolchain(task, workspace, env=env, which=which)
    ready = [t["task"] for t in tasks if t["toolchain_status"]["available"]]
    blocked = {
        t["task"]: t["toolchain_status"]["missing_tools"]
        for t in tasks
        if not t["toolchain_status"]["available"]
    }
    clean_shape = scrub_obj(shape)
    return {
        "status": shape["status"],
        "reason": shape["reason"],
        "build_system": shape["build_system"],
        "shape": clean_shape,
        "tasks": scrub_obj(tasks),
        "task_count": len(tasks),
        "run_ready": ready,
        "blocked": blocked,
    }


def run_tasks(
    workspace: Path,
    tasks: list[dict[str, Any]],
    *,
    timeout_seconds: int | None = None,
    executor: Callable[..., dict[str, Any]] | None = None,
    env: dict[str, str] | None = None,
    index_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for task in tasks:
        results.append(
            run_task(
                workspace,
                task,
                timeout_seconds=timeout_seconds,
                executor=executor,
                env=env,
                index_paths=index_paths,
            )
        )
    return results
