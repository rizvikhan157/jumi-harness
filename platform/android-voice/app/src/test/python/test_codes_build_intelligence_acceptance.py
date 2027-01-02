"""Acceptance tests for #3 Build Intelligence (Android/Gradle + CI mirror).

Covers: project detection (valid / no-Gradle / broken-layout), build+test
command construction, mock-log diagnostic parsing to exact file/line, timeout
and toolchain-missing honest failures, targeted rerun of only the failed task,
and a real run of this repository's existing build/test path where the
environment allows it.
"""

import os
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[6]
sys.path.insert(0, str(REPO_ROOT / "platform/android-voice/app/src/main/python"))

from jumi_runtime.pocket_runtime import build_intel  # noqa: E402
from jumi_runtime.pocket_runtime.service import PocketRuntimeService  # noqa: E402


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _gradle_fixture(root: Path, *, broken_lib: bool = False) -> Path:
    files = {
        "settings.gradle.kts": 'rootProject.name = "Demo"\ninclude(":app", ":core")\n',
        "build.gradle.kts": "plugins {}\n",
        "gradle/wrapper/gradle-wrapper.properties": (
            "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.7-bin.zip\n"
        ),
        "app/build.gradle.kts": (
            "plugins {\n"
            '    id("com.android.application")\n'
            '    id("org.jetbrains.kotlin.android")\n'
            "}\n"
            "android {\n"
            '    namespace = "dev.demo.app"\n'
            "    buildTypes {\n"
            "        release { isMinifyEnabled = false }\n"
            "    }\n"
            "    productFlavors {\n"
            "        free { dimension = \"tier\" }\n"
            "        pro { dimension = \"tier\" }\n"
            "    }\n"
            "    flavorDimensions += \"tier\"\n"
            "    defaultConfig {\n"
            '        val tiny = (project.findProperty("tinyMode") as String?)?.toBoolean() ?: false\n'
            "    }\n"
            "}\n"
        ),
        "core/build.gradle.kts": 'plugins {\n    id("org.jetbrains.kotlin.jvm")\n}\n',
    }
    if not broken_lib:
        files["library/build.gradle.kts"] = 'plugins {\n    id("com.android.library")\n}\n'
        files["settings.gradle.kts"] += 'include(":library")\n'
    else:
        files["settings.gradle.kts"] += 'include(":library")\n'
    return _write(root, files)


# --------------------------------------------------------------------------- #
# 1. Project detection from the repo itself
# --------------------------------------------------------------------------- #


def test_detect_valid_gradle_project_shape(tmp_path):
    ws = _gradle_fixture(tmp_path / "repo")
    shape = build_intel.detect_shape(ws)
    assert shape["status"] == "found"
    assert shape["build_system"] == "gradle"
    roots = shape["gradle"]
    assert len(roots) == 1
    root = roots[0]
    assert root["root"] == "."
    assert root["settings_file"] == "settings.gradle.kts"
    assert root["wrapper"]["properties"] is True
    assert root["wrapper"]["script"] == ""  # no gradlew script checked in
    assert root["wrapper"]["version"] == "8.7"
    modules = {m["path"]: m for m in root["modules"]}
    assert set(modules) == {":app", ":core", ":library"}
    app = modules[":app"]
    assert app["android"] and app["application"] and app["kotlin"]
    assert app["namespace"] == "dev.demo.app"
    # AGP implicitly provides debug + release; the customised release is listed.
    assert app["build_types"][:2] == ["debug", "release"]
    assert app["flavors"] == ["free", "pro"]
    assert app["flavor_dimensions"] == ["tier"]
    assert app["properties"] == ["tinyMode"]
    assert modules[":library"]["library"] is True
    assert modules[":core"]["android"] is False and modules[":core"]["kotlin"] is True
    assert root["structurally_broken"] is False


def test_detect_no_gradle_project_is_honest_no_build_system(tmp_path):
    ws = _write(tmp_path / "plain", {"README.md": "# notes\n", "docs/guide.md": "hi\n"})
    shape = build_intel.detect_shape(ws)
    assert shape["status"] == "no_build_system"
    assert shape["reason"] == "no_build_system_found"
    assert shape["build_system"] == "none"
    assert shape["gradle"] == []
    described = build_intel.describe_project(ws)
    assert described["status"] == "no_build_system"
    assert described["tasks"] == []
    assert described["task_count"] == 0
    assert described["run_ready"] == []


def test_detect_broken_gradle_layout_is_reported_not_hidden(tmp_path):
    ws = _gradle_fixture(tmp_path / "broken", broken_lib=True)
    shape = build_intel.detect_shape(ws)
    root = shape["gradle"][0]
    modules = {m["path"]: m for m in root["modules"]}
    assert modules[":library"]["broken"] is True
    assert modules[":library"]["exists"] is False
    assert modules[":app"]["broken"] is False
    assert root["structurally_broken"] is True
    tasks = build_intel.plan_tasks(shape, ws)
    assert any(t["task"].startswith("gradle_app_") for t in tasks)
    assert not any(t["task"].startswith("gradle_library_") for t in tasks)


# --------------------------------------------------------------------------- #
# 2. Build + test command construction (variants, flavors, properties)
# --------------------------------------------------------------------------- #


def test_command_construction_for_variants_flavors_and_property(tmp_path):
    ws = _gradle_fixture(tmp_path / "repo")
    shape = build_intel.detect_shape(ws)
    tasks = {t["task"]: t for t in build_intel.plan_tasks(shape, ws)}
    # flavors x build types for the Android application module
    assert "gradle_app_assemble_free_debug" in tasks
    assert "gradle_app_assemble_pro_debug" in tasks
    assert "gradle_app_assemble_free_release" in tasks
    assert "gradle_app_test_free_debug_unit" in tasks
    free_debug = tasks["gradle_app_assemble_free_debug"]
    assert free_debug["kind"] == "build"
    assert free_debug["command"] == [
        "gradle", ":app:assembleFreeDebug", "--no-daemon", "--stacktrace"]
    assert free_debug["requires"] == ["java", "gradle", "android_sdk"]
    unit = tasks["gradle_app_test_free_debug_unit"]
    assert unit["kind"] == "test"
    assert unit["command"][1:] == [":app:testFreeDebugUnitTest", "--no-daemon", "--stacktrace"]
    assert unit["timeout_seconds"] == build_intel.TEST_TIMEOUT_SECONDS
    # findProperty("tinyMode") becomes an explicit -P variant task
    prop_task = tasks["gradle_app_assemble_debug_tinymode"]
    assert prop_task["variant"]["properties"] == ["tinyMode"]
    assert prop_task["command"][1:] == [
        ":app:assembleDebug", "-PtinyMode=true", "--no-daemon", "--stacktrace"]
    # Android library module gets its own default variants; plain JVM module gets test+build
    assert "gradle_library_assemble_debug" in tasks
    assert tasks["gradle_library_assemble_debug"]["requires"] == ["java", "gradle", "android_sdk"]
    assert tasks["gradle_core_test"]["command"][1:] == [":core:test", "--no-daemon", "--stacktrace"]
    assert tasks["gradle_core_build"]["kind"] == "build"
    assert tasks["gradle_core_test"]["requires"] == ["java", "gradle"]
    # every planned command is an argv list of plain strings (no shell string)
    for task in tasks.values():
        assert isinstance(task["command"], list)
        assert all(isinstance(a, str) and a for a in task["command"])
        assert not any(token in " ".join(task["command"]) for token in (";", "&&", "|", "`", "$("))


# --------------------------------------------------------------------------- #
# 3. CI workflow mirror (.github/workflows/*.yml)
# --------------------------------------------------------------------------- #


def _ci_fixture(root: Path) -> Path:
    workflow = """name: demo ci
defaults:
  run:
    working-directory: android

jobs:
  unit:
    name: Kotlin unit tests
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Compile and run demo tests
        run: |
          set -euo pipefail
          kotlinc \\
            src/main/Demo.kt \\
            src/test/DemoTest.kt \\
            -include-runtime -d /tmp/demo.jar 2>&1 | tee /tmp/demo.log
          java -jar /tmp/demo.jar 2>&1 | tee -a /tmp/demo.log

  python-test:
    name: Python runtime tests
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run Python runtime tests
        run: |
          set -euo pipefail
          python -m pytest -q -p no:cacheprovider "${TEST_FILES[@]}"

  relay:
    name: Relay worker tests
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run relay worker tests
        working-directory: relay
        run: node --test worker.test.mjs 2>&1 | tee /tmp/relay.log

  native:
    name: Tiny native tests
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Host cargo test
        working-directory: rust/demo
        run: cargo test --release --locked

  apk:
    name: Assemble debug APK
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Build debug APK
        run: ./gradlew :app:assembleDebug --no-daemon --stacktrace
"""
    files = {
        ".github/workflows/demo.yml": workflow,
        "android/settings.gradle.kts": 'include(":app")\n',
        "android/app/build.gradle.kts": (
            'plugins {\n    id("com.android.application")\n}\n'
            "android {\n    buildTypes {\n    }\n}\n"
        ),
        "android/src/test/DemoTest.kt": "import pytest\n",
        "tests/test_root.py": "import pytest\n",
        "relay/package.json": '{"scripts": {"test": "node --test worker.test.mjs"}}\n',
        "relay/worker.test.mjs": "import test from 'node:test';\n",
        "rust/demo/Cargo.toml": '[package]\nname = "demo-native"\nversion = "0.1.0"\n',
    }
    return _write(root, files)


def test_ci_mirror_commands_and_job_annotation(tmp_path):
    ws = _ci_fixture(tmp_path / "repo")
    shape = build_intel.detect_shape(ws)
    ci = shape["ci_workflow"]
    assert ci["workflow_files"] == [".github/workflows/demo.yml"]
    assert ci["default_working_directory"] == "android"
    tools = [c["tool"] for c in ci["commands"]]
    assert "kotlinc" in tools and "gradle" in tools and "node" in tools and "cargo" in tools
    # the dynamic pytest line carries a shell expansion and is not mirrored verbatim
    assert all("$" not in token for c in ci["commands"] for token in c["argv"])

    tasks = {t["task"]: t for t in build_intel.plan_tasks(shape, ws)}
    # gradlew assembleDebug matched the detected Gradle variant task
    apk = tasks["gradle_app_assemble_debug"]
    assert apk["source"] == "ci_workflow"
    assert apk["ci_job"] == "Assemble debug APK"
    assert apk["command"] == ["gradle", ":app:assembleDebug", "--no-daemon", "--stacktrace"]
    # kotlinc + java -jar became one two-step test task
    kotlin = [t for t in tasks.values() if t["toolchain"] == "kotlinc"]
    assert len(kotlin) == 1
    k = kotlin[0]
    assert k["kind"] == "test"
    assert k["ci_job"] == "Kotlin unit tests"
    assert k["steps"][0][0] == "kotlinc"
    assert "-d" in k["steps"][0] and k["steps"][0][k["steps"][0].index("-d") + 1] == "/tmp/demo.jar"
    assert k["steps"][1] == ["java", "-jar", "/tmp/demo.jar"]
    assert k["requires"] == ["kotlinc", "java"]
    assert k["cwd"] == "android"
    # node + cargo mirrored with their working-directory
    node = tasks["node_tests_relay"]
    assert node["command"] == ["node", "--test", "worker.test.mjs"]
    assert node["cwd"] == "relay" and node["ci_job"] == "Relay worker tests"
    rust = tasks["rust_tests_demo_native"]
    assert rust["command"] == ["cargo", "test", "--release", "--locked"]
    assert rust["cwd"] == "rust/demo" and rust["ci_job"] == "Tiny native tests"
    # pytest command was dynamic in CI -> native detection annotated with the job
    py = tasks["python_tests"]
    assert py["cwd"] == "." and py["ci_job"] == "Python runtime tests"
    assert "pytest" in " ".join(py["command"])


# --------------------------------------------------------------------------- #
# 4. Diagnostics parsed from mock logs to exact file/line
# --------------------------------------------------------------------------- #


def test_diagnostics_map_compiler_and_test_failures_to_file_and_line(tmp_path):
    ws = tmp_path / "repo"
    _write(
        ws,
        {
            "app/src/main/java/dev/demo/Broken.kt": "class Broken\n",
            "tests/test_calc.py": "def test_value():\n    assert 1 == 2\n",
        },
    )
    index_paths = {"app/src/main/java/dev/demo/Broken.kt", "tests/test_calc.py"}
    root = ws.resolve().as_posix()
    log = "\n".join(
        [
            "> Task :app:compileDebugKotlin FAILED",
            f"e: file://{root}/app/src/main/java/dev/demo/Broken.kt:12:5 Unresolved reference: missing",
            "Execution failed for task ':app:compileDebugKotlin'.",
            "tests/test_calc.py:2: AssertionError: assert 1 == 2",
            "FAILED tests/test_calc.py::test_value - AssertionError",
            "/elsewhere/vendor/Lib.kt:9:1 error: external",
        ]
    )
    rows = build_intel.analyze_diagnostics(log, ws, index_paths=index_paths)
    kotlin = next(r for r in rows if r["path"].endswith("Broken.kt"))
    assert kotlin["path"] == "app/src/main/java/dev/demo/Broken.kt"
    assert kotlin["line"] == 12 and kotlin["column"] == 5
    assert kotlin["in_index"] is True and kotlin["in_workspace"] is True
    assert kotlin["source"] == "compiler"
    assert "Unresolved reference: missing" in kotlin["message"]
    py = next(r for r in rows if r["path"] == "tests/test_calc.py" and r["line"] == 2)
    assert py["in_index"] is True
    failed = next(r for r in rows if r.get("test") == "test_value")
    assert failed["path"] == "tests/test_calc.py" and failed["line"] == 2
    external = next(r for r in rows if "vendor/Lib.kt" in r["path"])
    assert external["in_workspace"] is False and external["in_index"] is False
    # failure classification: gradle task name surfaced, compile vs test split
    status, failure_class = build_intel.classify_outcome(
        {"kind": "build"}, log, timed_out=False, exit_code=1
    )
    assert (status, failure_class) == ("failed", "build_failure")
    status2, class2 = build_intel.classify_outcome(
        {"kind": "test"}, "E   AssertionError\nFAILED tests/test_calc.py::test_value", timed_out=False, exit_code=1
    )
    assert (status2, class2) == ("failed", "test_failure")
    status3, class3 = build_intel.classify_outcome(
        {"kind": "test"},
        f"e: file://{root}/app/src/main/java/dev/demo/Broken.kt:3:1 Unresolved reference: x\n"
        "Execution failed for task ':app:compileDebugKotlin' FAILED",
        timed_out=False,
        exit_code=1,
    )
    assert (status3, class3) == ("failed", "build_failure")


# --------------------------------------------------------------------------- #
# 5. Honest bounded failures: timeout + toolchain missing
# --------------------------------------------------------------------------- #


def test_timeout_is_enforced_and_reported_honestly(tmp_path):
    ws = tmp_path / "repo"
    ws.mkdir()
    task = {
        "task": "slow_task",
        "kind": "test",
        "toolchain": "python_pytest",
        "command": [sys.executable, "-c", "import time; time.sleep(30)"],
        "steps": [[sys.executable, "-c", "import time; time.sleep(30)"]],
        "cwd": ".",
        "requires": [],
        "timeout_seconds": 1,
    }
    started = time.monotonic()
    record = build_intel.run_task(ws, task, timeout_seconds=1)
    elapsed = time.monotonic() - started
    assert elapsed < 10  # bounded: no infinite hang
    assert record["status"] == "timed_out"
    assert record["failure_class"] == "timeout"
    assert record["timed_out"] is True
    assert record["exit_code"] is None
    assert record["retryable"] is True
    assert record["timeout_seconds"] == 1


def test_timeout_cap_is_clamped(tmp_path):
    ws = tmp_path / "repo"
    ws.mkdir()
    task = {
        "task": "capped",
        "kind": "build",
        "toolchain": "python_pytest",
        "command": [sys.executable, "-c", "print('ok')"],
        "cwd": ".",
        "requires": [],
    }
    record = build_intel.run_task(ws, task, timeout_seconds=999999)
    assert record["timeout_seconds"] == build_intel.MAX_TIMEOUT_SECONDS
    assert record["status"] == "passed"


def test_toolchain_missing_names_exact_missing_tools(tmp_path):
    ws = _gradle_fixture(tmp_path / "repo")
    tasks = {t["task"]: t for t in build_intel.plan_tasks(build_intel.detect_shape(ws), ws)}
    apk = tasks["gradle_app_assemble_free_debug"]
    check = build_intel.check_toolchain(apk, ws, env={}, which=lambda *a, **k: None)
    assert check["available"] is False
    assert check["missing_tools"] == ["java", "gradle", "android_sdk"]
    record = build_intel.run_task(ws, apk, env={}, executor=lambda *a, **k: pytest.fail("must not execute"))
    assert record["status"] == "not_run"
    assert record["failure_class"] == "toolchain_missing"
    assert record["missing_tools"] == ["java", "gradle", "android_sdk"]
    assert record["reason"] == "toolchain_missing:java,gradle,android_sdk"
    assert record["exit_code"] is None
    assert record["retryable"] is False
    # when the toolchain IS present for the check, execution proceeds
    ok_check = build_intel.check_toolchain(apk, ws, env={"ANDROID_HOME": "/sdk"}, which=lambda name, **k: f"/bin/{name}")
    assert ok_check == {"available": True, "missing_tools": []}


def test_real_run_of_this_repository_build_intelligence_path():
    described = build_intel.describe_project(REPO_ROOT)
    tasks = {t["task"]: t for t in described["tasks"]}
    assert described["status"] == "found"
    assert described["build_system"] == "gradle"
    # CI-mirrored tasks that exist in .github/workflows/android-build.yml
    assert tasks["gradle_app_assemble_debug"]["ci_job"] == "Assemble debug APK"
    lite = tasks["gradle_app_assemble_debug_jumilite"]
    assert lite["ci_job"] == "Assemble lite APK (arm64, no English ASR)"
    assert "-PjumiLite=true" in lite["command"]
    assert tasks["python_tests"]["ci_job"] == "Python runtime tests"
    relay = next(t for n, t in tasks.items() if n.startswith("node_tests_"))
    assert relay["ci_job"] == "Cloudflare relay worker tests"
    assert relay["command"] == ["node", "--test", "worker.test.mjs"]
    tinyasr = next(t for n, t in tasks.items() if n.startswith("rust_tests_"))
    assert tinyasr["ci_job"].startswith("TinyASR")
    kotlin = [t for t in tasks.values() if t["toolchain"] == "kotlinc"]
    assert len(kotlin) >= 10 and all(t["ci_job"] == "Kotlin unit tests" for t in kotlin)
    # real run: relay tests execute on this host (node exists)
    relay_result = build_intel.run_task(REPO_ROOT, relay, timeout_seconds=120)
    assert relay_result["status"] == "passed", relay_result["log_tail"][-400:]
    assert relay_result["exit_code"] == 0
    assert relay_result["duration_seconds"] > 0
    assert relay_result["failure_class"] == ""
    assert "tests" in relay_result["log_tail"]
    # Toolchain-missing path on the real repo (deterministic empty PATH so a
    # host gradle/java can never execute inside the checkout from a unit test).
    apk_result = build_intel.run_task(REPO_ROOT, tasks["gradle_app_assemble_debug"], env={"PATH": ""})
    assert apk_result["status"] == "not_run"
    assert apk_result["failure_class"] == "toolchain_missing"
    assert apk_result["missing_tools"] == ["java", "gradle", "android_sdk"]
    assert apk_result["log_tail"] == ""
    # kotlinc CI task cannot run without its toolchain -> honest not_run naming kotlinc
    kotlin_result = build_intel.run_task(REPO_ROOT, kotlin[0], env={"PATH": ""})
    assert kotlin_result["status"] == "not_run"
    assert kotlin_result["failure_class"] == "toolchain_missing"
    assert kotlin_result["missing_tools"] == ["kotlinc", "java"]


def test_repo_python_task_plans_existing_python_test_suite():
    described = build_intel.describe_project(REPO_ROOT)
    py = next(t for t in described["tasks"] if t["task"] == "python_tests")
    assert py["toolchain"] == "python_pytest"
    assert "pytest" in py["command"]
    assert "platform/android-voice/app/src/test/python" in py["command"]
    assert py["toolchain_status"]["available"] is True


# --------------------------------------------------------------------------- #
# 6. Service gate, record persistence, targeted rerun
# --------------------------------------------------------------------------- #


def _python_fixture(root: Path, *, passing: bool = True) -> Path:
    return _write(
        root,
        {
            "app.py": "def value():\n    return 2\n",
            "tests/test_app.py": (
                "import pytest\n\n"
                "def value():\n"
                "    return 2\n\n"
                "def test_value():\n"
                f"    assert value() == {2 if passing else 3}\n"
            ),
        },
    )


def test_service_gate_and_record_for_build_task(tmp_path):
    svc = PocketRuntimeService(tmp_path / "state")
    wid = svc.submit_local_snapshot(_gradle_fixture(tmp_path / "repo")).workspace_id
    task_name = "gradle_app_assemble_free_debug"
    with pytest.raises(PermissionError):
        svc.run_build_task(wid, task_name)
    with pytest.raises(KeyError):
        svc.run_build_task(wid, "does_not_exist", user_confirmed=True)
    record = svc.run_build_task(wid, task_name, user_confirmed=True, env={})
    assert record["ok"] is False
    result = record["results"][0]
    assert result["status"] == "not_run"
    assert result["failure_class"] == "toolchain_missing"
    assert "java" in result["missing_tools"]
    stored = svc.get_build_run(wid, record["run_id"])
    assert stored["run_id"] == record["run_id"]
    assert stored["results"][0]["task"] == task_name
    # tool gateway enforces the same confirmation flag
    executor = svc.tool_executor()
    denied = executor.execute(
        {"tool": "pocket_run_build", "arguments": {
            "workspace_id": wid, "task": task_name, "user_confirmed": False}}
    )
    assert not denied.ok
    detected = executor.execute({"tool": "pocket_detect_build", "arguments": {"workspace_id": wid}})
    assert detected.ok and detected.result["status"] == "found"


def test_targeted_rerun_runs_only_failed_tasks(tmp_path):
    svc = PocketRuntimeService(tmp_path / "state")
    wid = svc.submit_local_snapshot(_python_fixture(tmp_path / "repo", passing=False)).workspace_id
    calls: list[list[str]] = []

    def failing_executor(argv, cwd, timeout, env):
        calls.append(list(argv))
        return {"exit_code": 1, "timed_out": False, "duration_seconds": 0.01,
                "output": b"tests/test_app.py:5: AssertionError\nFAILED tests/test_app.py::test_value\n"}

    first = svc.run_build_task(
        wid, "python_tests", user_confirmed=True, executor=failing_executor
    )
    assert first["status"] == "failed"
    assert first["failed_tasks"] == ["python_tests"]
    result = first["results"][0]
    assert result["failure_class"] == "test_failure"
    assert result["exit_code"] == 1
    assert result["diagnostics"][0]["path"] == "tests/test_app.py"
    assert result["diagnostics"][0]["line"] == 5
    assert result["log_truncated"] is False
    assert result["log_bytes"] > 0

    retry_calls: list[list[str]] = []

    def passing_executor(argv, cwd, timeout, env):
        retry_calls.append(list(argv))
        return {"exit_code": 0, "timed_out": False, "duration_seconds": 0.01, "output": b"1 passed\n"}

    retried = svc.retry_failed_build(wid, first["run_id"], user_confirmed=True, executor=passing_executor)
    assert retried["retry_of"] == first["run_id"]
    assert retried["tasks"] == ["python_tests"]
    assert retried["status"] == "passed"
    assert retried["failed_tasks"] == []
    assert len(retry_calls) == 1  # only the failed task was rerun
    # retrying an already-green run fails closed
    with pytest.raises(RuntimeError, match="no_failed_tasks_to_retry"):
        svc.retry_failed_build(wid, retried["run_id"], user_confirmed=True)
    with pytest.raises(PermissionError):
        svc.retry_failed_build(wid, first["run_id"])


def test_real_service_run_on_python_fixture_repo_records_exit_code(tmp_path):
    svc = PocketRuntimeService(tmp_path / "state")
    wid = svc.submit_local_snapshot(_python_fixture(tmp_path / "repo", passing=True)).workspace_id
    record = svc.run_build_task(wid, "python_tests", user_confirmed=True, timeout_seconds=120)
    result = record["results"][0]
    assert record["status"] == "passed"
    assert result["status"] == "passed"
    assert result["exit_code"] == 0
    assert result["failure_class"] == ""
    assert result["timed_out"] is False
    assert "passed" in result["log_tail"]
