from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VERIFY = ROOT / "scripts" / "verify_release_v20.py"
CMAKE = ROOT / "native" / "CMakeLists.txt"


def _load_verifier():
    spec = importlib.util.spec_from_file_location("verify_release_v20_portability", VERIFY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_asan_runtime_is_linked_once_without_ld_preload() -> None:
    verifier = VERIFY.read_text(encoding="utf-8")
    cmake = CMAKE.read_text(encoding="utf-8")

    assert "-DBALOOT_ASAN_RUNTIME=" not in verifier
    assert "gcc','-print-file-name=libasan.so" not in verifier
    assert "env={'LD_PRELOAD':None,'ASAN_OPTIONS':None}" in verifier
    assert "'orchestratorLdPreload':False" in verifier
    assert "'childLdPreload':False" in verifier
    assert "'asanRuntimeLinkedByCompiler':True" in verifier
    assert "'actualSanitizedBinaryProcess':True" in verifier
    assert "run_bounded(" in verifier
    assert "f'LD_PRELOAD=" not in verifier

    assert '"${CMAKE_COMMAND}" -E env' in cmake
    assert "BALOOT_ASAN_RUNTIME" not in cmake
    assert "LD_PRELOAD=" not in cmake
    assert '"$<TARGET_FILE:baloot_native_tests>"' in cmake
    assert "set_tests_properties(native PROPERTIES TIMEOUT 120" in cmake


def test_bounded_sanitizer_runner_caps_repeated_output() -> None:
    verifier = _load_verifier()
    result = verifier.run_bounded(
        "asan-output-bound-regression",
        [sys.executable, "-c", "import sys; sys.stdout.write('X' * 131072)"],
        cwd=ROOT,
        timeout=15,
        limit_bytes=4096,
    )
    assert result["status"] == "passed"
    assert result["stdoutTruncated"] is True
    assert result["stdoutBytesProduced"] == 131072
    assert len(result["stdout"].encode("utf-8")) <= 4096
    assert result["processGroupTerminationOnTimeout"] is True


def test_preflight_lane_timeout_is_bounded_and_configurable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BALOOT_VERIFY_PREFLIGHT_TIMEOUT_SECONDS", "211")

    verifier = _load_verifier()

    assert verifier.PREFLIGHT_TIMEOUT_SECONDS == 211
