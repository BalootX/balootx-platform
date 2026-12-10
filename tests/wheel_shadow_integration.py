"""Hosted wheelhouse regression for the shadow-day bundle and layout checks."""

from base64 import b64decode
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from baloot_platform.video import media_validation
from scripts import nightly_candidates as nightly, pick_nightly_candidates as picker
from scripts.build_nightly_shadow_day import HISTORICAL_RENDERER_PINS
from test_nightly_candidates import nightly_pick, pool_binding, write_pool_shard  # noqa: F401


def write_layout(directory, bundle_sha, video_sha, table):
    table_file = directory / "candidate-layout-table.json"
    table_file.write_bytes(table)
    table_sha = sha256(table).hexdigest()
    phases = dict.fromkeys(("hook", "question", "reveal"), "passed")
    evidence = directory / "candidate-layout.json"
    receipt = nightly.write_json(evidence, {
        "status": "passed",
        "videoSha256": video_sha,
        "binding": {"mode": "qualification", "bundleSha256": bundle_sha, "tableSha256": table_sha},
        "items": [{"phase": phase, "roles": {"researchNotice": {"matchedCount": 1}}} for phase in phases],
    })
    frames = []
    for phase in phases:
        frame = directory / f"candidate-layout-{phase}.png"
        frame.write_bytes(phase.encode("ascii"))
        frames.append(nightly.file_receipt(frame))
    return {
        "status": "passed", "mode": "qualification", "phases": phases,
        "bundleSha256": bundle_sha, "tableSha256": table_sha,
        "videoSha256": video_sha, "rendererVideoSha256": video_sha,
        "evidenceSha256": receipt["sha256"],
    }, [nightly.file_receipt(table_file), receipt, *frames]


@pytest.fixture
def notice_bundle(root, rules, request):
    if request.param == "7e88d8ee":
        archived = root / "tests/fixtures/shadow-render-bundle-7e88d8ee.json.gz.b64"
        bundle = json.loads(gzip.decompress(b64decode(archived.read_bytes())))
        assert bundle["renderer"]["version"] == "21.10.7"
        return bundle
    profile = nightly.notice.notice_profile()
    profile["identity"] = nightly.synthetic_identity()
    return nightly.notice.build_notice_bundle(rules, profile).to_dict()


@pytest.mark.parametrize("notice_bundle", ("7e88d8ee",), indirect=True)
def test_historical_bundle_uses_retained_remotion_lockfile(root, notice_bundle, monkeypatch):
    current_lockfile = root / "src/baloot_platform/video/remotion/package-lock.json"
    read_bytes = Path.read_bytes

    def read_with_changed_lockfile(path):
        contents = read_bytes(path)
        return contents + b"\n" if path == current_lockfile else contents

    monkeypatch.setattr(Path, "read_bytes", read_with_changed_lockfile)
    media_validation.validate_renderer_identity(
        notice_bundle["renderer"], root=root, historical_pins=HISTORICAL_RENDERER_PINS,
    )


@pytest.fixture
def sealed_nightly_pool(
    tmp_path, notice_bundle, pool_binding, audio_finishing_receipt, first_audio_probe_standin,
):
    bundle_sha = notice_bundle["bundleSha256"]
    table = (nightly.REMOTION / media_validation.APPROVED_LAYOUT_TABLE).read_bytes()
    shards = tmp_path / "shards"
    shard = shards / "nightly-candidate-shard-0"
    index = write_pool_shard(shard, range(nightly.MINIMUM_POOL_SIZE), audio_finishing_receipt, **pool_binding)
    for row in index["candidates"]:
        directory = shard / row["id"]
        video = directory / "candidate.mp4"
        video_sha = row["video"]["sha256"]
        row["fixture"] = nightly.write_json(directory / "fixture.json", {"synthetic": True})
        row["viewerProof"] = nightly.write_json(directory / "viewer-proof.json", {
            "status": "exact_complete", "coverageComplete": True, "R": 1.0,
            "scenarioSha256": row["fixture"]["sha256"], "sourceCommit": pool_binding["source"],
            "rulesSha256": notice_bundle["source"]["rulesHash"],
        })
        row["bundle"] = nightly.write_json(directory / "bundle.json", notice_bundle)
        geometry, row["fullLayout"] = write_layout(directory, bundle_sha, video_sha, table)
        finishing = audio_finishing_receipt(video_sha, video_size=video.stat().st_size, bundle_sha256=bundle_sha)
        row["mediaPreflight"] = nightly.write_json(directory / "media.json", {
            "status": "passed", "fullDecode": "passed", "videoSha256": video_sha, "bundleSha256": bundle_sha,
            "mediaProbe": {"audio": finishing["loudness"]["audioStream"]},
            "loudness": finishing["loudness"], "audioFinishing": finishing, "layoutGeometry": geometry,
        })
    nightly.write_json(shard / picker.INDEX, index)
    pool = tmp_path / "pool"
    nightly.seal_pool(shards, pool, **pool_binding)
    return pool, {"databaseId": pool_binding["run_id"], "headSha": pool_binding["source"]}, index["qualified"][0]


@pytest.mark.usefixtures("deterministic_work")
@pytest.mark.parametrize("notice_bundle", ("7e88d8ee", "current"), indirect=True)
def test_installed_wheel_builds_never_post_shadow_day(root, tmp_path, nightly_pick):
    assert nightly_pick.pick() == (0, "NIGHTLY_PICK_READY")
    runtime = tmp_path / "runtime"
    # The runtime image supplies entry scripts and the synthetic identity input.
    # The installed distribution is the only source of the renderer files.
    shutil.copytree(root / "scripts", runtime / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    identity = nightly.SYNTHETIC_IDENTITY.relative_to(root)
    (runtime / identity.parent).mkdir()
    shutil.copyfile(root / identity, runtime / identity)
    package = root / "src/baloot_platform"
    nightly.write_json(tmp_path / "renderer-files.json", {
        path.relative_to(package).as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in media_validation.renderer_source_files(root)
    })
    pick = nightly_pick.handoff
    handoff = json.loads(pick.read_bytes())
    pool = pick.parent / handoff["pool"]
    selected_bundle = pool / handoff["days"][0][0]["id"] / "bundle.json"
    version = json.loads(selected_bundle.read_bytes())["renderer"]["version"]
    if version in HISTORICAL_RENDERER_PINS:
        pin = HISTORICAL_RENDERER_PINS[version]
        for name in pin.shared_files.keys() | pin.retained_files.keys():
            blob = subprocess.check_output(
                ["git", "show", f"{pin.source_commit}:{(package / name).relative_to(root).as_posix()}"],
                cwd=root, timeout=10,
            )
            target = tmp_path / "historical-git-files" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)
    media = [json.loads(path.read_bytes()) for path in pool.glob("*/media.json")]
    nightly.write_json(tmp_path / "measurements.json", {
        row["videoSha256"]: row["loudness"] for row in media
    })
    args = {
        "pick": pick,
        "ledger": nightly_pick.ledger,
        "caption-pool": tmp_path / "captions.json",
        "gate": tmp_path / "gate.py",
        "policy": tmp_path / "policy.json",
        "reference": tmp_path / "slots.json",
        "reference-sha": sha256((tmp_path / "slots.json").read_bytes()).hexdigest(),
        "output": tmp_path / "shadow",
    }
    command = r"""
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch
import pytest

root, inputs, selected_bundle = map(Path, sys.argv[1:4])
sys.argv = ["build_nightly_shadow_day", *sys.argv[4:]]
sys.path.insert(0, str(Path.cwd()))
from baloot_platform.audit.models import content_hash
from baloot_platform.video import media_validation as media
from baloot_platform.video.render_bundle import RenderBundleV1
from scripts import build_nightly_shadow_day as shadow

assert all(not Path(path).resolve().is_relative_to(root) for path in sys.path)
package = Path(media.__file__).resolve().parents[1]
assert package.is_relative_to(Path(sys.prefix).resolve())

# Supply a synthetic publication gate and independent AAC meter readings.
# The actual pool seal, bundle identity, viewer and layout checks all run.
def read(path, digest):
    raw = path.read_bytes()
    assert sha256(raw).hexdigest() == digest
    return raw

captions = inputs / "captions.json"
private = inputs / "caption-rules.json"
gate = SimpleNamespace(
    LEDGER=inputs / "history.json", PRIVATE=private, CONFIRMED="CONFIRMED",
    CAPTION_POOL_SHA=sha256(captions.read_bytes()).hexdigest(),
    PRIVATE_SHA=sha256(private.read_bytes()).hexdigest(),
    POST_STATUSES={"CONFIRMED"}, Inputs=lambda: SimpleNamespace(read=read), parse=json.loads,
    history=lambda value, *args: (value["records"], set(), [], [], [], []),
    check_caption=lambda *args: [], check_history=lambda *args: ([], 15),
    check_score=lambda *args: [], variety_windows=lambda *args: ([], []),
)
shadow.load_nightly_gate = lambda _args: (gate, None)
shadow.datetime = SimpleNamespace(now=lambda _: datetime(2026, 1, 1, tzinfo=UTC), fromisoformat=datetime.fromisoformat)
measurements = json.loads((inputs / "measurements.json").read_bytes())
media.media_tool = lambda _root, name, **_kwargs: Path(name)
media.measure_encoded_loudness = lambda snapshot, **_kwargs: measurements[snapshot.sha256]
status = shadow.main()
if status:
    raise SystemExit(status)

value = json.loads(selected_bundle.read_bytes())
version = value["renderer"]["version"]
is_current = version == media.REMOTION_RENDERER_VERSION
assert RenderBundleV1(value).verify() is is_current

def assert_shadow_held(bundle):
    with pytest.raises(shadow.PlanError, match="^INVALID_SHADOW_BUNDLE$"):
        shadow.check_presentation(bundle)

shared_source = package / "video/remotion/scripts/ffmpeg-runtime.json"
read_bytes = Path.read_bytes

def changed_source(path):
    raw = read_bytes(path)
    return raw + b"\n" if path == shared_source else raw

with patch.object(Path, "read_bytes", changed_source):
    assert_shadow_held(value)

if not is_current:
    pin = shadow.HISTORICAL_RENDERER_PINS[version]
    installed = media.read_historical_renderer_sources(version, pin)
    git_files = inputs / "historical-git-files"
    assert installed == {
        path.relative_to(git_files).as_posix(): path.read_bytes()
        for path in git_files.rglob("*") if path.is_file()
    }
    archived = media._RENDERER_FINGERPRINTS / f"{version}.json"
    retained = json.loads(archived.read_bytes())

    # This synthetic variant preserves the v1 stream when the second entry is omitted.
    first = min(retained)
    names = sorted(installed)
    second = names[names.index(first) + 1]
    shifted = installed.copy()
    separator = b"\0" + f"src/baloot_platform/{second}".encode() + b"\0"
    shifted[first] += separator + shifted.pop(second)
    assert media._renderer_source_sha256(shifted) == pin.source_sha256

    probes = inputs / "historical-archive-probes"
    probes.mkdir()
    candidate = probes / archived.name
    without_first = {name: payload for name, payload in retained.items() if name != first}
    with patch.object(media, "_RENDERER_FINGERPRINTS", probes):
        with patch.object(media, "_renderer_source_sha256", side_effect=AssertionError("unverified source bytes")):
            for altered in (
                {**retained, first: retained[first] + "\n"},
                {**retained, first: shifted[first].decode("utf-8")},
                {**retained, "extra.py": "synthetic"},
                without_first,
                {**without_first, f"renamed/{first}": retained[first]},
            ):
                candidate.write_text(json.dumps(altered), encoding="utf-8")
                assert_shadow_held(value)
            duplicate = json.dumps(retained)[:-1] + f", {json.dumps(first)}: {json.dumps(retained[first])}" + "}"
            candidate.write_text(duplicate, encoding="utf-8")
            assert_shadow_held(value)

        candidate.write_bytes(archived.read_bytes())
        shadow.check_presentation(value)
        unsupported = json.loads(selected_bundle.read_bytes())
        unknown_version = "99.0.0"
        unsupported["renderer"]["version"] = unknown_version
        del unsupported["bundleSha256"]
        unsupported["bundleSha256"] = content_hash(unsupported)
        assert_shadow_held(unsupported)

        (probes / f"{unknown_version}.json").write_text(json.dumps({
            "schemaVersion": 1,
            "rendererVersion": unknown_version,
            "sourceSha256": pin.source_sha256,
            "files": {name: retained.get(name) for name in installed},
        }), encoding="utf-8")
        assert_shadow_held(unsupported)
        assert_shadow_held(value)

value["renderer"]["sourceSha256"] = "0" * 64
del value["bundleSha256"]
value["bundleSha256"] = content_hash(value)
assert_shadow_held(value)

assert {
    path.relative_to(package).as_posix(): sha256(path.read_bytes()).hexdigest()
    for path in media.renderer_source_files()
} == json.loads((inputs / "renderer-files.json").read_bytes())
"""
    cli_args = [str(arg) for key, value in args.items() for arg in (f"--{key}", value)]
    result = subprocess.run(
        [os.environ["BALOOT_WHEEL_PYTHON"], "-I", "-B", "-c", command,
         str(root), str(tmp_path), str(selected_bundle), *cli_args],
        cwd=runtime,
        env={**os.environ, "BALOOT_ROOT": str(runtime)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0 and result.stdout.strip() == "SHADOW_READY", result.stdout + result.stderr
    output = args["output"]
    manifest = json.loads((output / "shadow-day.json").read_bytes())
    assert (manifest["qaStatus"], manifest["status"], manifest["postingAuthorized"]) == ("PASS", "NEVER_POST", False)
    assert (output / picker.SEAL).read_text(encoding="ascii").splitlines() == [
        f"{sha256(path.read_bytes()).hexdigest()}  {path.name}"
        for path in sorted(output.iterdir()) if path.name != picker.SEAL
    ]
    print(result.stdout.strip())
