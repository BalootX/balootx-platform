"""Verifier cases selected explicitly by the address-sanitizer job."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _asan_artifact(filename: str, skip_reason: str) -> Path:
    configured = os.environ.get("BALOOT_ASAN_BUILD_DIR")
    build = Path(configured) if configured else ROOT / "build" / "native-asan"
    artifact = build / filename
    if artifact.is_file():
        return artifact
    if configured:
        pytest.fail(f"configured ASan build is missing {filename}")
    pytest.skip(skip_reason)


def test_generated_asan_ctest_invokes_sanitized_binary_without_preload() -> None:
    ctest_file = _asan_artifact(
        "CTestTestfile.cmake", "release verifier configures build/native-asan before the complete test lane"
    )

    generated = ctest_file.read_text(encoding="utf-8", errors="replace")
    assert "cmake" in generated
    assert "-E" in generated and "env" in generated
    assert "ASAN_OPTIONS=" in generated
    assert "LD_PRELOAD=" not in generated
    assert "baloot_native_tests" in generated

    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    env.pop("ASAN_OPTIONS", None)
    probe = subprocess.run(
        ["ctest", "--test-dir", str(ctest_file.parent), "-N", "-V"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert "baloot_native_tests" in probe.stdout
    assert "LD_PRELOAD=" not in probe.stdout


def test_configured_sanitized_binary_passes_without_preload() -> None:
    executable = _asan_artifact(
        "baloot_native_tests", "release verifier configures build/native-asan before this test"
    )

    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    env["ASAN_OPTIONS"] = (
        "detect_leaks=1:halt_on_error=1:abort_on_error=1:disable_coredump=1"
    )
    probe = subprocess.run(
        [str(executable)],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert "native v1/v2 transitions, v3 exact and DD search passed" in probe.stdout.splitlines()
    assert "AddressSanitizer:DEADLYSIGNAL" not in probe.stderr
