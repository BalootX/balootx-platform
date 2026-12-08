"""Hosted wheelhouse regression for the shadow-day bundle and layout checks."""

from hashlib import sha256
import json
import os
import shutil
import subprocess

import pytest

from baloot_platform.video import media_validation
from scripts import nightly_candidates as nightly, pick_nightly_candidates as picker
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
def sealed_nightly_pool(
    tmp_path, rules, pool_binding, audio_finishing_receipt, first_audio_probe_standin,
):
    profile = nightly.notice.notice_profile()
    profile["identity"] = nightly.synthetic_identity()
    bundle = nightly.notice.build_notice_bundle(rules, profile).to_dict()
    bundle_sha = bundle["bundleSha256"]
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
            "rulesSha256": bundle["source"]["rulesHash"],
        })
        row["bundle"] = nightly.write_json(directory / "bundle.json", bundle)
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
    pool = pick.parent / json.loads(pick.read_bytes())["pool"]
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
    command = """
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace

root, inputs = map(Path, sys.argv[1:3])
sys.argv = ["build_nightly_shadow_day", *sys.argv[3:]]
sys.path.insert(0, str(Path.cwd()))
from baloot_platform.video import media_validation as media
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

assert {
    path.relative_to(package).as_posix(): sha256(path.read_bytes()).hexdigest()
    for path in media.renderer_source_files()
} == json.loads((inputs / "renderer-files.json").read_bytes())
"""
    cli_args = [str(arg) for key, value in args.items() for arg in (f"--{key}", value)]
    result = subprocess.run(
        [os.environ["BALOOT_WHEEL_PYTHON"], "-I", "-B", "-c", command, str(root), str(tmp_path), *cli_args],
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
