"""Render fixed synthetic cases using the selected checkout and installed worker."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from scripts import nightly_candidates as nightly
from scripts import render_research_notice as notice
from scripts import viewer_seat_proof as viewer


# The same public fixture bytes are required in every renderer revision.
FIXTURES = {
    "research-scenario-v4-single-winner-r8-261202099-23.json":
        "d29e4812ce2cc7954f666e3a2d722753026e096b759a368b395fbe244ed5f5f7",
    "research-scenario-v4-single-winner-r8-261218178-25.json":
        "77777c29c3455c998d0c980578f70cc1d3a2a391e017c6c637e3a69e3b286907",
}


def render_case(fixture, digest, directory, *, source, rules, profile, renderer, ffmpeg):
    raw = fixture.read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError(f"Rehearsal fixture changed: {fixture.name}")
    case = json.loads(raw)["scenarioId"]
    proof = viewer.prove_fixture(
        raw, fixture_sha=digest, source_sha=source, maximum_allocations=4096,
        maximum_nodes=2_000_000, cp_work=1, backend="native",
        native_library=Path(os.environ["BALOOT_NATIVE_LIBRARY"]),
    )
    nightly.exact_viewer_inputs(proof, rules_sha=rules.sha256)
    bundle = notice.build_notice_bundle(rules, profile, fixture=fixture, golden=case)
    notice.validate_notice_bundle(bundle, notice.engine_round_result(rules, fixture), fixture=fixture)
    nightly.check_names(bundle.value["identity"])

    directory.mkdir()
    fixture_path = directory / "fixture.json"
    fixture_path.write_bytes(raw)
    row = {
        "id": case,
        "fixture": nightly.file_receipt(fixture_path),
        "viewerProof": nightly.write_json(directory / "viewer-proof.json", proof),
        "bundle": nightly.write_json(directory / "bundle.json", bundle.to_dict()),
    }
    with TemporaryDirectory() as scratch:
        video, evidence, media = nightly.render_candidate(bundle, renderer, Path(scratch), ffmpeg)
        row["video"] = nightly.file_receipt(shutil.move(video, directory / video.name))
        row["fullLayout"] = [
            nightly.file_receipt(shutil.copyfile(path, directory / path.name)) for path in evidence
        ]
        row["mediaPreflight"] = nightly.write_json(directory / "media.json", media)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("renderer_source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    source = json.loads(args.renderer_source.read_bytes())
    if nightly.approved_layout_table_sha256() != source["layoutTableSha256"]:
        raise ValueError("Installed renderer layout pin differs from the attested source record")

    rules = notice.RuleBook.load(viewer.RULES_PATH)
    profile = notice.notice_profile()
    profile["identity"] = nightly.synthetic_identity()
    renderer = notice.RemotionProfessionalRenderer(
        profile, repository_root=notice.ROOT, timeout_seconds=notice.render_timeout_seconds(),
        use_worker_renderer=True,
    )
    ffmpeg = nightly.media_tool(notice.ROOT, "ffmpeg")
    fixtures = notice.ROOT / "examples/research-r8"
    candidates = [
        render_case(
            fixtures / name, digest, args.output / Path(name).stem,
            source=source["sourceCommit"], rules=rules, profile=profile,
            renderer=renderer, ffmpeg=ffmpeg,
        ) | {"directory": Path(name).stem}
        for name, digest in FIXTURES.items()
    ]
    nightly.write_json(args.output / "rehearsal-index.json", {
        "schemaVersion": 1,
        "status": "NEVER_POST",
        "synthetic": True,
        "postingAuthorized": False,
        "runId": int(os.environ["GITHUB_RUN_ID"]),
        "runAttempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
        "renderer": source,
        "candidates": candidates,
    })


if __name__ == "__main__":
    main()
