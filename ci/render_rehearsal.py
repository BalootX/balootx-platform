"""Render and independently seal two pinned synthetic fixtures."""

import argparse
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

# The same public fixture bytes are required in every renderer revision.
FIXTURES = {
    "research-scenario-v4-single-winner-r8-261202099-23.json":
        "d29e4812ce2cc7954f666e3a2d722753026e096b759a368b395fbe244ed5f5f7",
    "research-scenario-v4-single-winner-r8-261218178-25.json":
        "77777c29c3455c998d0c980578f70cc1d3a2a391e017c6c637e3a69e3b286907",
}
CASE_FILES = {
    "fixture": "fixture.json",
    "viewerProof": "viewer-proof.json",
    "bundle": "bundle.json",
    "video": "candidate.mp4",
    "mediaPreflight": "media.json",
}
LAYOUT_FILES = (
    "candidate-layout-table.json",
    "candidate-layout.json",
    "candidate-layout-hook.png",
    "candidate-layout-question.png",
    "candidate-layout-reveal.png",
)


def render_case(fixture, digest, directory, *, source, rules, profile, renderer, ffmpeg):
    from scripts import nightly_candidates as nightly
    from scripts import render_research_notice as notice
    from scripts import viewer_seat_proof as viewer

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


def render(source, output, run_id, attempt):
    from scripts import nightly_candidates as nightly
    from scripts import render_research_notice as notice
    from scripts import viewer_seat_proof as viewer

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
            fixtures / name, digest, output / Path(name).stem,
            source=source["sourceCommit"], rules=rules, profile=profile,
            renderer=renderer, ffmpeg=ffmpeg,
        ) | {"directory": Path(name).stem}
        for name, digest in FIXTURES.items()
    ]
    nightly.write_json(output / "rehearsal-index.json", {
        "schemaVersion": 1,
        "status": "NEVER_POST",
        "synthetic": True,
        "postingAuthorized": False,
        "runId": run_id,
        "runAttempt": attempt,
        "renderer": source,
        "candidates": candidates,
    })


def digest_file(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def verify_case(directory, case, fixture_hash, table_hash):
    if case.keys() != {"id", "directory", "fullLayout", *CASE_FILES}:
        raise ValueError(f"Unexpected rehearsal receipts: {directory.name}")
    expected = set(CASE_FILES.values()) | set(LAYOUT_FILES)
    files = {path.name: path for path in directory.iterdir()}
    if files.keys() != expected or any(path.is_symlink() or not path.is_file() for path in files.values()):
        raise ValueError(f"Unexpected rehearsal case files: {directory.name}")

    checksums = {name: digest_file(path) for name, path in files.items()}
    receipts = {name: {"file": name, "sha256": digest} for name, digest in checksums.items()}
    if any(case.get(field) != receipts[name] for field, name in CASE_FILES.items()):
        raise ValueError(f"Rehearsal receipt differs from the case files: {directory.name}")
    layout = case.get("fullLayout")
    if not isinstance(layout, list) or len(layout) != len(LAYOUT_FILES) or any(
        layout.count(receipts[name]) != 1 for name in LAYOUT_FILES
    ):
        raise ValueError(f"Rehearsal layout receipts differ from the case files: {directory.name}")

    if checksums["fixture.json"] != fixture_hash or checksums["candidate-layout-table.json"] != table_hash:
        raise ValueError(f"Rehearsal fixture or layout pin differs: {directory.name}")
    if case.get("id") != json.loads(files["fixture.json"].read_bytes())["scenarioId"]:
        raise ValueError(f"Rehearsal fixture identity differs: {directory.name}")
    return checksums


def seal(source, output, run_id, attempt):
    pinned = {Path(name).stem: digest for name, digest in FIXTURES.items()}
    index_path = output / "rehearsal-index.json"
    if {path.name for path in output.iterdir()} != {*pinned, index_path.name}:
        raise ValueError("Rehearsal output must contain the index and exactly the pinned case directories")
    directories = {name: output / name for name in pinned}
    if index_path.is_symlink() or not index_path.is_file() or any(
        path.is_symlink() or not path.is_dir() for path in directories.values()
    ):
        raise ValueError("Rehearsal output must contain regular files and directories")

    index_bytes = index_path.read_bytes()
    index = json.loads(index_bytes)
    if (
        index.get("schemaVersion") != 1 or index.get("status") != "NEVER_POST"
        or index.get("postingAuthorized") is not False or index.get("synthetic") is not True
        or index.get("renderer") != source or index.get("runId") != run_id or index.get("runAttempt") != attempt
    ):
        raise ValueError("Rehearsal index does not bind the renderer, run and NEVER_POST disposition")
    rows = index.get("candidates")
    if not isinstance(rows, list) or len(rows) != len(pinned) or any(
        not isinstance(row, dict) or not isinstance(row.get("directory"), str) for row in rows
    ):
        raise ValueError("Rehearsal index must name both pinned fixtures")
    cases = {row["directory"]: row for row in rows}
    if cases.keys() != pinned.keys():
        raise ValueError("Rehearsal index case directories differ from the pinned fixtures")

    members = {index_path.name: sha256(index_bytes).hexdigest()}
    for name, digest in pinned.items():
        checksums = verify_case(directories[name], cases[name], digest, source["layoutTableSha256"])
        members.update({f"{name}/{file}": checksum for file, checksum in checksums.items()})
    with (output / "SHA256SUMS.txt").open("x", encoding="ascii", newline="\n") as stream:
        stream.writelines(f"{checksum}  {name}\n" for name, checksum in sorted(members.items()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("render", "seal"))
    parser.add_argument("renderer_source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    action = render if args.command == "render" else seal
    action(json.loads(args.renderer_source.read_bytes()), args.output,
           int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"]))


if __name__ == "__main__":
    main()
