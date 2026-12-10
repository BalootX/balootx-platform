from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path

# Establish a fresh, process-local runtime before any test module imports the
# FastAPI application or durable stores. This keeps the suite hermetic and
# prevents previous runs from growing or locking the default .runtime database.
_TEST_RUNTIME = Path(tempfile.mkdtemp(prefix="baloot-pytest-"))
os.environ.setdefault("BALOOT_ENV", "test")
os.environ.setdefault("BALOOT_API_KEY", "synthetic-pytest-service")
os.environ.setdefault("BALOOT_DATA_DIR", str(_TEST_RUNTIME))
os.environ.setdefault("BALOOT_RUNTIME", str(_TEST_RUNTIME))
os.environ.setdefault("BALOOT_ROOT", str(Path(__file__).resolve().parents[1]))

import pytest
import yaml

from baloot_platform.core.rules import RuleBook
from scripts.pytest_history import history_hold

pytest_plugins = ("ci.pytest_quarantine",) if os.environ.get("BALOOT_CI_FLAKY_QUARANTINE") == "1" else ()

# The minimal CI preflight does not install the dev extra or run property tests.
try:
    from hypothesis import settings
except ModuleNotFoundError as exc:
    if exc.name != "hypothesis":
        raise
else:
    settings.register_profile(
        "balootx", max_examples=20, derandomize=True, deadline=None
    )
    settings.register_profile(
        "nightly", parent=settings.get_profile("balootx"), max_examples=500
    )
    settings.load_profile("balootx")

_WORK_FILE_STARTED = pytest.StashKey[float]()


def pytest_configure(config):
    config.addinivalue_line("markers", "controlled_clock: test supplies scripted clock readings")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    if config.option.collectonly:
        return
    held = {}
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    for item in items:
        marker = item.get_closest_marker("requires_private_inputs")
        if marker is None:
            continue
        if marker.kwargs or len(marker.args) != 1:
            raise pytest.UsageError(f"{item.nodeid}: historical comparison requires a named input")
        if reason := history_hold(marker.args[0], host_inputs=True):
            held[item] = reason
    for item, reason in held.items():
        if reporter:
            reporter.write_line(f"HOLD {item.nodeid}: {reason}")
    if held:
        config.hook.pytest_deselected(items=list(held))
        items[:] = [item for item in items if item not in held]


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector):
    from deterministic_work import deterministic_work_clock_v1, solver_test_module

    if isinstance(collector, pytest.Module):
        collector.stash[_WORK_FILE_STARTED] = time.monotonic()
        if solver_test_module(collector.path):
            collector.add_marker(pytest.mark.usefixtures("deterministic_work"))
            with deterministic_work_clock_v1():
                return (yield)
    return (yield)


@pytest.fixture(scope="session")
def root() -> Path:
    return Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def rules(root: Path) -> RuleBook:
    return RuleBook.load(root / "configs/rules/saudi_common_v1.yaml")


@pytest.fixture(scope="session")
def convention(root: Path):
    return yaml.safe_load((root / "configs/conventions/conservative_v1.yaml").read_text())


@pytest.fixture(scope="module")
def _work_file_started(request):
    if os.environ.get("BALOOT_PYTEST_FILE_BUDGET") == "1":
        return request.node.stash[_WORK_FILE_STARTED]
    return None


@pytest.fixture
def deterministic_work(request, _work_file_started):
    """Solver modules default to deterministic work; real_clock opts out."""
    from deterministic_work import deterministic_work_clock_v1, file_work_safety_seconds

    if request.node.get_closest_marker("real_clock") is not None:
        yield None
        return
    with deterministic_work_clock_v1(file_work_safety_seconds(_work_file_started)) as clock:
        yield clock


@pytest.fixture(scope="module")
def fresh_professional_bundles(tmp_path_factory):
    import json

    from baloot_platform.video.render_bundle import RenderBundleV1
    from scripts.generate_professional_video_prototypes import generate

    paths = generate(tmp_path_factory.mktemp("professional-bundles"))
    return {
        preset: RenderBundleV1(json.loads(path.read_text(encoding="utf-8")))
        for preset, path in zip(("hooked_flagship", "decision_clip"), paths, strict=True)
    }


@pytest.fixture
def encoded_aac_receipt():
    from baloot_platform.video.media_validation import ENCODED_LOUDNESS_METHOD, RELEASE_TARGET_LUFS

    def make(video_sha256, **measurements):
        return {
            "method": ENCODED_LOUDNESS_METHOD,
            "videoSha256": video_sha256,
            "audioStream": {
                "index": 1, "codec": "aac", "channels": 2,
                "sampleRate": 48_000, "channelLayout": "stereo",
            },
            "decodedSamplesPerChannel": 48_128,
            "audioPackets": 48,
            "targetLufs": RELEASE_TARGET_LUFS,
            "integratedLufs": RELEASE_TARGET_LUFS,
            "truePeakDbtp": -2.0,
            **measurements,
        }

    return make


@pytest.fixture
def encoded_meter_log():
    def make(samples, *, blocks, integrated="-19.4", peak="-2.0"):
        readings = f"[Parsed_ametadata_2 @ 0x0] lavfi.r128.I={integrated}\n" * blocks
        return readings + (
            f"[Parsed_astats_4 @ 0x0] Peak level dB: {peak}\n"
            f"[Parsed_astats_4 @ 0x0] Number of samples: {samples * 4}\n"
            "[Parsed_astats_4 @ 0x0] Number of NaNs: 0.000000\n"
            "[Parsed_astats_4 @ 0x0] Number of Infs: 0.000000\n"
        )

    return make


@pytest.fixture
def audio_finishing_receipt(encoded_aac_receipt):
    from baloot_platform.audit.models import content_hash

    def make(video_sha256, *, video_size, bundle_sha256="synthetic", receipt_changes=None, **measurements):
        receipt = {
            "status": "passed",
            "bundleSha256": bundle_sha256,
            "videoStreamPreserved": True,
            "sourceVideoStreamSha256": "a" * 64,
            "outputVideoStreamSha256": "a" * 64,
            "output": {"sha256": video_sha256, "bytes": video_size},
            "loudness": encoded_aac_receipt(video_sha256, **measurements),
            **(receipt_changes or {}),
        }
        return {**receipt, "evidenceSha256": content_hash(receipt)}

    return make


@pytest.fixture
def first_audio_probe_standin(monkeypatch, encoded_aac_receipt):
    """Stub independent measurements for tests whose MP4s are byte stand-ins."""
    from baloot_platform.video import media_validation

    measurements = {}
    audio = encoded_aac_receipt("")["audioStream"]
    monkeypatch.setattr(media_validation, "media_tool", lambda _root, name, **_kwargs: Path(name))
    monkeypatch.setattr(media_validation, "probe_first_audio_stream", lambda *_args, **_kwargs: dict(audio))
    monkeypatch.setattr(
        media_validation, "measure_encoded_loudness",
        lambda snapshot, **_kwargs: encoded_aac_receipt(snapshot.sha256, **measurements),
    )
    return measurements


def pytest_sessionfinish(session, exitstatus):  # type: ignore[no-untyped-def]
    # The FastAPI module owns a process-local rendering executor.  Shut it down
    # explicitly so per-file and clean-room test lanes terminate deterministically.
    import sys
    api_module = sys.modules.get("baloot_platform.service.api")
    container = getattr(api_module, "CONTAINER", None) if api_module else None
    shutdown = getattr(container, "shutdown", None)
    if callable(shutdown):
        shutdown()
    shutil.rmtree(_TEST_RUNTIME, ignore_errors=True)
