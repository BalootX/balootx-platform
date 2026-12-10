"""Build and verify a private research-only shadow day from a nightly pick."""

import argparse
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from baloot_platform.research.slot_sequencer import (
    PlanError,
    SLOT_COUNT,
    require,
    simulated_post,
)
from baloot_platform.video.media_validation import HistoricalRendererSource
from baloot_platform.video.render_bundle import (
    APPROVED_V4_NOTICE_SENTENCE_SHA256,
    RenderBundleV1,
)

from scripts.nightly_candidates import (
    Rejected,
    check_names,
    file_receipt,
    notice,
    verified_candidate_media,
    write_json,
)
from scripts.pick_nightly_candidates import (
    SEAL,
    candidate_binding,
    history,
    load_nightly_gate,
    nightly_gate_inputs,
    verify_handoff,
)


# Pins derived from the original renderer inventory at the recorded Git revision.
HISTORICAL_RENDERER_PINS = {
    "21.10.7": HistoricalRendererSource(
        source_commit="7e88d8ee7b6add1063a470e6cde9ebc44baf7ac2",
        source_sha256="01b2b36a7272fb418822a7f47fe2ce9d9ee18b5418821c50cff9020a50ecf869",
        shared_files={
            "filesystem.py": "880701fceef3f2da88888d386f3372e8e1674ee4a1bf7adfdbe4c12a0b39f03c",
            "video/audio_postprocess.py": "3ef9c2985d5a4f1d2a9855327838265223681ae6a0f51f650579035916cb2c97",
            "video/encoded_audio_diagnostics.py": "e0775a4f8a39d92ddc549c409a5259ff735cf3b934953f9d5e4157688558213e",
            "video/media_probe.py": "aa0ef4cdee014814e2b826bbabea436ece74b983d7fbb379cb922c5bde3dbaaf",
            "video/remotion/package.json": "96658b474ff46460f142b234a73b9049ad5b66d6103ba98729dc3f402dcad7d4",
            "video/remotion/scripts/approved-layout-adjacencies.json": "7c1aeee912e4b032d8fb35b50cacde5f464ebf279cbb34464e4054e322ae6a1c",
            "video/remotion/scripts/approved-layout-pin.json": "0ed7ae977bd03ab84c17e73a64c8c3b571beeb529b6ff84cbed36326286f16ee",
            "video/remotion/scripts/ffmpeg-profile.mjs": "b522dd7eeafb50a07a7dc903f75d3d9fe8a910567151a41c489d81caca7447d8",
            "video/remotion/scripts/ffmpeg-runtime.json": "d7d0e7dcb2af93c0e6eae7df7c0e360e749d660a2508079d1c7796473a7e704a",
            "video/remotion/scripts/layout-gate.mjs": "5227fb3922b84a4b47deb770d4cd8ccdd65478fe7dfeb48c294a7faf86392e38",
            "video/remotion/scripts/render-decision-clip.mjs": "c24cf156518be235e45f9c53c9b095de34e40e576046692c05027ba1bbb20cca",
            "video/remotion/scripts/render-flagship.mjs": "075f1302304324f217d4927c9f209e81cc6ed06d9af7971c9370b8dd192e39ff",
            "video/remotion/scripts/render-multi-angle.mjs": "d52dcc606fedac92118d808001afd5825ef828bfcbcad4392fce0f1654676f1b",
            "video/remotion/scripts/render-options.mjs": "075a9e7a8cde7ae07e63d09ac581d40cc7eb1f74fde25d8a66bca51541a6f5c4",
            "video/remotion/scripts/render-options.test.mjs": "dcc9db3655ea681db552cf34aa40cf7d90218718f004f0206860bc58d2607803",
            "video/remotion/scripts/render-output.mjs": "eaad7cf9fc038273b7dc70de1649de574c76d0863ab606ff4743bb32dfd5825a",
            "video/remotion/scripts/render-prototypes.mjs": "ad10515a7ca20ccf065a52e48bb4d080a3ff9d79f317e8932f25e36569345e77",
            "video/remotion/scripts/test-playback-visibility.mjs": "ddec187b1a7266b8ce0658a7c44a571a96a0bbfc144f145c5c6638f0140ef3f1",
            "video/remotion/scripts/verify-qr.mjs": "ee1e8a22e06da5cedfa53e6b5ed5767d52100c5a5fcf04c7b7d810ff215674d2",
            "video/remotion/src/index.ts": "5e382998d8fc6da95f244c56667177044c5dd34eb48547f7f753a86406470a6d",
            "video/remotion/src/layout-geometry.tsx": "5d114f690c155ebb15a2d4fc5c17aa30c900ec9aaec1dbc60f00bfbd78d32a27",
            "video/remotion/src/multi-angle-composition.tsx": "1ab314f986abdc26f465bf2e8cef6bb7e87a7ab84ba05aaedfdee45b6571d778",
            "video/remotion/src/playback-state.ts": "daf5c7ae64a19c42a272199d589fd2296ea49f411a28ef0c2e87e7e444a27085",
            "video/remotion/src/playback-timing.mjs": "4db17fe0979be404ca8b11bcb1d2074bb9b36d17c04a92e9018dac5a2bb18436",
            "video/remotion/src/professional-decision-clip.tsx": "8f8c237851577d02cdad43b278feedb427a0445c05f0ef8752632cfa3ba80c33",
            "video/remotion/src/professional-prototype.tsx": "7430e0fa01a08bcdbc14940d8abea1d6e24a1a7cae8bdd6e6d0609c4c61f1278",
            "video/remotion/src/root.tsx": "89fb517cfce76310f4b2e16543e02addebefbafe842c1c0d72846ef337ec9a25",
            "video/remotion/src/style.css": "26b8d9bb8a88f0e84573787961c24722d9f991b4e3cbd28f3991aea1e38f6bd8",
            "video/remotion/src/types.ts": "3bc8f0c3e6fce438787a00644bad9a323035d8590459b7bed0cae4697e82471a",
            "video/remotion/tsconfig.json": "f4bda688e5a2e60e9770fe493aa8fcaf73f2301425e036895b8915581800007e",
            "video/remotion_renderer.py": "85c4aa033318218a6d89fd59b6a272241cf8cd37c776dde6d76c043554bda746",
        },
        retained_files={
            "video/media_validation.py": "5a63a1cf51b29fcd957f664847f26eb08b591bc1020c70ff3a473927545c938d",
            "video/remotion/package-lock.json": "2f2d206b2190d83ecb00b93f251301f2e3dd2968bf1ad7116eb3304cfe14e96e",
            "video/render_bundle.py": "ae6a672da4d31c9de9a6b5baaa0ebf6731cdeb7f0be4dbabae88fac563228495",
        },
    ),
}


def checked_slots(reference):
    times = [datetime.fromisoformat(row["slotUtc"]) for row in reference["slots"]]
    require(
        len(times) == SLOT_COUNT
        and all(t.tzinfo == UTC for t in times)
        and times == sorted(set(times))
        and len({t.date() for t in times}) == 1,
        "INVALID_REFERENCE_SLOTS",
    )
    return [value.isoformat().replace("+00:00", "Z") for value in times]


def check_presentation(bundle):
    check_names(bundle["identity"])
    sentence = bundle["localizations"]["video.notice.sentence"]
    majlis = bundle["presentation"]["majlis"]
    presentation = bundle["presentation"]["presentation"]
    require(
        majlis["research_notice"] is True
        and majlis["theme"] == "red"
        and sha256(sentence.encode()).hexdigest() == APPROVED_V4_NOTICE_SENTENCE_SHA256,
        "INVALID_SHADOW_NOTICE",
    )
    require(
        presentation["show_justification"] is False
        and presentation["show_justification_text"] is False
        and all(
            cue.get("assetId") != "voice-explanation" for cue in bundle["audioCues"]
        ),
        "SHADOW_JUSTIFICATION_ENABLED",
    )
    require(
        RenderBundleV1(bundle).verify(historical_renderer_pins=HISTORICAL_RENDERER_PINS),
        "INVALID_SHADOW_BUNDLE",
    )


def check_viewer(proof, *, fixture_sha, source, rules_sha):
    require(
        proof["status"] == "exact_complete"
        and proof["coverageComplete"] is True
        and (proof["scenarioSha256"], proof["sourceCommit"], proof["rulesSha256"])
        == (fixture_sha, source, rules_sha)
        and type(proof["R"]) in (int, float)
        and 0.90 <= proof["R"] <= 1,
        "SHADOW_VIEWER_PROOF_MISMATCH",
    )


def verify_clip(directory, candidate, source):
    video = directory / "candidate.mp4"
    bundle_path = directory / "bundle.json"
    require(
        candidate["bundle"] == file_receipt(bundle_path),
        "SHADOW_EVIDENCE_HASH_MISMATCH",
    )
    bundle = json.loads(bundle_path.read_bytes())
    media = verified_candidate_media(directory, candidate)
    check_presentation(bundle)
    viewer_path = directory / "viewer-proof.json"
    require(
        candidate["viewerProof"] == file_receipt(viewer_path)
        and candidate["fixture"] == file_receipt(directory / "fixture.json"),
        "SHADOW_VIEWER_EVIDENCE_HASH_MISMATCH",
    )
    viewer = json.loads(viewer_path.read_bytes())
    check_viewer(
        viewer,
        fixture_sha=candidate["fixture"]["sha256"],
        source=source,
        rules_sha=bundle["source"]["rulesHash"],
    )
    require(
        media["bundleSha256"] == bundle["bundleSha256"],
        "SHADOW_MEDIA_BINDING_MISMATCH",
    )
    files = {
        row["file"]: {"name": row["file"], "sha256": row["sha256"]}
        for row in candidate["fullLayout"]
    }
    layout, _ = notice._release_layout(
        {
            "layoutGeometry": media["layoutGeometry"],
            "files": {
                "layoutTable": files["candidate-layout-table.json"],
                "layoutGeometry": files["candidate-layout.json"],
                **{
                    f"layout:{phase}": files[f"candidate-layout-{phase}.png"]
                    for phase in media["layoutGeometry"]["phases"]
                },
            },
        },
        video,
        bundle["bundleSha256"],
    )
    frames = json.loads((directory / "candidate-layout.json").read_bytes())["items"]
    require(
        len(frames) == len(layout["phases"])
        and {row["phase"] for row in frames} == set(layout["phases"])
        and all(row["roles"]["researchNotice"]["matchedCount"] == 1 for row in frames),
        "SHADOW_NOTICE_LAYOUT_MISSING",
    )
    return {
        "names": "PASS",
        "researchNotice": "PASS",
        "noJustification": "PASS",
        "viewerSeatAtLeast90Percent": "PASS",
        "viewerSeatRatio": viewer["R"],
        "viewerProofSha256": candidate["viewerProof"]["sha256"],
        "sound": "PASS",
        "loudness": media["loudness"],
        "videoSha256": media["videoSha256"],
        "bundleSha256": media["bundleSha256"],
        "layoutSha256": layout["evidenceSha256"],
    }


def combination_checks(
    gate, live, records, candidates, captions, slots, primaries, reserves
):
    known, last_eight, _, forbidden, chronology, unresolved = live
    checks = []
    complete_paths = 0
    history_keys = {
        "exactStateId": "exactStateId",
        "dealHash": "dealHash",
        "deal": "deal",
        "artifactSha256": "mediaSha256",
        "visibleOpenerSha256": "visibleOpenerSha256",
    }
    clip_expected = {}
    for choice in primaries + reserves:
        clip_id = choice["id"]
        binding = candidate_binding(candidates[clip_id], "")
        evidence = [
            row
            for row in records
            if any(
                row.get(key) == binding[value] for key, value in history_keys.items()
            )
        ]
        require(not evidence, "SHADOW_CLIP_IN_CANONICAL_LEDGER")
        clip_expected[clip_id] = {"canonicalLedgerNeverPosted": "PASS"}

    def scenarios(index, prior):
        nonlocal complete_paths
        if index == len(slots):
            complete_paths += 1
            return
        slot = slots[index]
        primary = primaries[index]
        stamp = datetime.fromisoformat(slot)
        simulated = [post for _, post in prior]
        actual = [*known, *simulated]
        projected = [*chronology, *((time, time, post) for time, post in prior)]
        latest, _ = gate.variety_windows(projected)
        used = last_eight | {post["captionSha256"] for post in simulated}
        outcomes = {}
        eligible = []
        caption = primary["captionSha256"]
        for choice in (primary, *reserves):
            key = choice["id"]
            binding = candidate_binding(candidates[key], caption)
            reasons, variety = gate.check_history(
                actual, used, latest, forbidden, binding, projected
            )
            parts = candidates[key]["scorecard"]["parts"]
            reasons += gate.check_score(
                sum(value for tag, value in parts.items() if tag != "V"),
                variety,
                parts["D"],
                parts["S"],
            )
            if key != primary["id"] and choice["mechanism"] == primary["mechanism"]:
                reasons.append("FALLBACK_MATCHES_PRIMARY_MECHANISM")
            caption_reasons = [
                reason for reason in reasons if reason == "RECENT_CAPTION_REPEAT"
            ]
            if caption not in captions:
                caption_reasons.append("CAPTION_POOL_OR_RETIRED_PHRASE")
            policy_reasons = [
                reason for reason in reasons if reason != "RECENT_CAPTION_REPEAT"
            ]
            reasons = policy_reasons + caption_reasons
            outcomes[key] = {
                "status": "HOLD" if reasons else "PASS",
                "reasons": reasons,
                "captionSha256": caption,
                "captionCheck": "HOLD" if caption_reasons else "PASS",
                "policyCCheck": "HOLD" if policy_reasons else "PASS",
                "policyCVariety": float(variety),
            }
            if not reasons:
                b = {**binding, "account": "shadow", "slotUtc": slot}
                route = SimpleNamespace(binding=b, mechanism=choice["mechanism"])
                eligible.append(simulated_post(gate, route, str(9 * 10**18 + index)))
        checks.append(
            {
                "slotUtc": slot,
                "priorSlotPostings": [
                    {"slotUtc": post["postedAtUtc"], "clipId": post["deal"]}
                    for post in simulated
                ],
                "candidates": outcomes,
            }
        )
        if [post["deal"] for post in simulated] == [
            pick["id"] for pick in primaries[:index]
        ]:
            require(
                outcomes[primary["id"]]["status"] == "PASS",
                "SHADOW_PLANNED_PRIMARY_FAILED_POLICY_C",
            )
        for post in eligible:
            scenarios(index + 1, (*prior, (stamp, post)))
        scenarios(index + 1, prior)

    scenarios(0, ())
    for clip_id, item in clip_expected.items():
        outcomes = [
            row["candidates"][clip_id] for row in checks if clip_id in row["candidates"]
        ]
        item["captionPoolLastEightRetiredPhrases"] = (
            "PASS"
            if any(outcome["captionCheck"] == "PASS" for outcome in outcomes)
            else "HOLD"
        )
        item["policyC"] = (
            "PASS"
            if any(outcome["policyCCheck"] == "PASS" for outcome in outcomes)
            else "HOLD"
        )
        item["eligibleInSlotCombination"] = (
            "PASS"
            if any(outcome["status"] == "PASS" for outcome in outcomes)
            else "HOLD"
        )
    return {
        "status": "NEVER_POST",
        "postingAuthorized": False,
        "checkedCanonicalPosts": len(known),
        "reachableCompletePaths": complete_paths,
        "unresolvedCanonicalRows": len(unresolved),
        "allCandidateChecksByReachablePriorPostingCombination": checks,
    }, clip_expected


def day_qa_blockers(combinations, policy):
    reasons = []
    if combinations["unresolvedCanonicalRows"]:
        reasons.append("LEDGER_HISTORY_UNRESOLVED")
    if any(item["eligibleInSlotCombination"] != "PASS" for item in policy.values()):
        reasons.append("CLIP_HAS_NO_ELIGIBLE_SLOT_COMBINATION")
    return reasons


def build_day(
    pick_path,
    ledger,
    reference,
    reference_sha,
    day_index,
    output,
    *,
    gate,
    caption_pool,
    bound_inputs=None,
):
    require(
        not output.exists()
        and not any((parent / ".git").exists() for parent in (output, *output.parents)),
        "FRESH_PRIVATE_SHADOW_DIRECTORY_REQUIRED",
    )
    reference_raw = reference.read_bytes()
    require(
        sha256(reference_raw).hexdigest() == reference_sha,
        "REFERENCE_SLOT_DIGEST_MISMATCH",
    )
    reference_plan = json.loads(reference_raw)
    slots = checked_slots(reference_plan)
    inputs, private_path, gate_binding = nightly_gate_inputs(gate, ledger, bound_inputs)
    ledger_raw = ledger.read_bytes()
    ledger_digest = sha256(ledger_raw).hexdigest()
    ledger_value = gate.parse(ledger_raw)
    live = history(gate, ledger_value, datetime.now(UTC), inputs)
    captions_raw = inputs.read(caption_pool, gate.CAPTION_POOL_SHA)
    captions = gate.parse(captions_raw)
    private = gate.parse(inputs.read(private_path, gate.PRIVATE_SHA))
    approved = {
        row["sha256"]
        for row in captions["captions"]
        if not gate.check_caption(row["text"], private, captions)
    }
    pick_raw = pick_path.read_bytes()
    pick = json.loads(pick_raw)
    pool, index, candidates = verify_handoff(
        pick_path,
        pick,
        ledger_digest,
        gate.CAPTION_POOL_SHA,
        day_indices=(day_index,),
        gate_binding=gate_binding,
    )
    seal = pick["poolSealSha256"]
    primaries, reserves = pick["days"][day_index], pick["fallbacks"]
    choices = primaries + reserves

    combinations, policy = combination_checks(
        gate,
        live,
        ledger_value["records"],
        candidates,
        approved,
        slots,
        primaries,
        reserves,
    )
    combinations["ledgerSha256"] = ledger_digest
    combinations["captionPoolSha256"] = gate.CAPTION_POOL_SHA
    combinations["poolSealSha256"] = seal
    combinations["primaryPlan"] = [row["id"] for row in primaries]
    blockers = day_qa_blockers(combinations, policy)

    with TemporaryDirectory(prefix=".shadow-day-", dir=output.parent) as scratch:
        day = Path(scratch) / "day"
        day.mkdir()
        proof = {}
        for choice in choices:
            key = choice["id"]
            directory = pool / key
            proof[key] = {
                **verify_clip(directory, candidates[key], index["sourceCommit"]),
                **policy[key],
                "byteMatchToPoolSeal": "PASS",
            }
            video = day / f"{key}.mp4"
            shutil.copyfile(directory / "candidate.mp4", video)
            require(
                notice._sha256(video) == proof[key]["videoSha256"],
                "SHADOW_COPY_HASH_MISMATCH",
            )
        require(
            notice._sha256(ledger) == pick["ledgerSha256"]
            and notice._sha256(reference) == reference_sha,
            "SHADOW_INPUT_CHANGED",
        )
        combinations_receipt = write_json(
            day / "SLOT-COMBINATION-CHECKS.json", combinations
        )
        write_json(
            day / "shadow-day.json",
            {
                "schemaVersion": 1,
                "status": "NEVER_POST",
                "postingAuthorized": False,
                "platform": "TikTok",
                "runId": index["runId"],
                "sourceCommit": index["sourceCommit"],
                "builderSha256": notice._sha256(Path(__file__)),
                "poolSealSha256": seal,
                "ledgerSha256": ledger_digest,
                "captionPoolSha256": gate.CAPTION_POOL_SHA,
                "slotCombinationChecks": combinations_receipt,
                "qaStatus": "HOLD" if blockers else "PASS",
                "qaBlockingReasons": blockers,
                "pickSha256": sha256(pick_raw).hexdigest(),
                "referenceSlotManifestSha256": reference_sha,
                "slots": [
                    {
                        "slotUtc": slot,
                        "id": row["id"],
                        "mechanism": row["mechanism"],
                        "captionSha256": row["captionSha256"],
                    }
                    for slot, row in zip(slots, primaries, strict=True)
                ],
                "reserves": [
                    {"id": row["id"], "mechanism": row["mechanism"]} for row in reserves
                ],
                "qa": proof,
            },
        )
        (day / SEAL).write_text(
            "".join(
                f"{notice._sha256(path)}  {path.name}\n"
                for path in sorted(day.iterdir())
            ),
            encoding="ascii",
            newline="\n",
        )
        day.rename(output)
    return blockers


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in (
        "pick",
        "ledger",
        "reference",
        "output",
        "gate",
        "policy",
        "caption-pool",
    ):
        parser.add_argument(f"--{key}", type=Path, required=True)
    parser.add_argument("--reference-sha", required=True)
    parser.add_argument("--locations", type=Path)
    parser.add_argument("--locations-sha")
    parser.add_argument("--day-index", type=int, choices=(0, 1), default=0)
    args = parser.parse_args()
    if (args.locations is None) != (args.locations_sha is None):
        parser.error("--locations and --locations-sha must be used together")
    try:
        gate, bound_inputs = load_nightly_gate(args)
        blockers = build_day(
            args.pick,
            args.ledger,
            args.reference,
            args.reference_sha,
            args.day_index,
            args.output.resolve(),
            gate=gate,
            caption_pool=args.caption_pool,
            bound_inputs=bound_inputs,
        )
    except PlanError as error:
        print(f"SHADOW_HELD {error.reason}")
        return 1
    except (Rejected, ValueError, OSError, KeyError, IndexError, TypeError):
        print("SHADOW_HELD invalid media evidence or local input")
        return 1
    if blockers:
        print("SHADOW_QA_HOLD " + ", ".join(blockers))
        return 1
    print("SHADOW_READY")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
