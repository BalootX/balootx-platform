"""Build and verify a private research-only shadow day from a nightly pick."""

import argparse
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
from stat import S_IMODE, S_ISREG
import sys
from tempfile import TemporaryDirectory
import time as clock
from types import SimpleNamespace
from uuid import uuid4

from baloot_platform.research.slot_sequencer import (
    PlanError,
    PlanningFiles,
    PRIVATE_HANDOFF_MODE,
    SLOT_COUNT,
    require,
    simulated_post,
    write_handoff,
)
from baloot_platform.video.media_validation import HistoricalRendererSource
from baloot_platform.video.render_bundle import (
    APPROVED_V4_NOTICE_SENTENCE_SHA256,
    RenderBundleV1,
)

from scripts.nightly_candidates import (
    CANDIDATE_ID,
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
    read_sealed_manifest,
    verify_handoff,
    verified_seal,
)


COMBINATIONS = "SLOT-COMBINATION-CHECKS.json"
SHADOW_DAY = "shadow-day.json"
DAY_INPUTS = ("pick", "ledger", "reference", "reference_sha", "gate", "policy", "caption_pool")
SLOT_INPUTS = (*DAY_INPUTS, "shadow_day", "shadow_seal_sha", "locations", "locations_sha")
SLOT_LEDGER_INPUTS = ("ledger", "caption_pool", "gate", "policy", "locations", "locations_sha")
SHA256 = re.compile(r"[0-9a-f]{64}")
TIMER_SCHEDULE = Path(__file__).with_name("nightly-shadow-schedule.json")
UTC_TICK = timedelta(microseconds=1)
NANOSECONDS_PER_UTC_TICK = 1000
SLOT_EVIDENCE_DIGESTS = {
    "pickSha256", "poolSealSha256", "referenceSha256", "shadowSealSha256", "shadowDaySha256",
    "slotCombinationChecksSha256", "ledgerSha256", "captionPoolSha256", "gateSha256",
    "policySha256", "locationsSha256", "ledgerLocatorSha256",
}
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
            "video/remotion/package-lock.json": "2f2d206b2190d83ecb00b93f251301f2e3dd2968bf1ad7116eb3304cfe14e96e",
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
            "video/render_bundle.py": "ae6a672da4d31c9de9a6b5baaa0ebf6731cdeb7f0be4dbabae88fac563228495",
        },
    ),
}


def utc_text(stamp):
    return stamp.isoformat().replace("+00:00", "Z")


def checked_slots(reference):
    times = [datetime.fromisoformat(row["slotUtc"]) for row in reference["slots"]]
    require(
        len(times) == SLOT_COUNT
        and all(t.tzinfo == UTC for t in times)
        and times == sorted(set(times))
        and len({t.date() for t in times}) == 1,
        "INVALID_REFERENCE_SLOTS",
    )
    return [utc_text(value) for value in times]


def read_slots(reference, digest):
    raw = read_sealed_manifest(reference.parent, reference.name, "REFERENCE_SLOT_DIGEST_MISMATCH", digest)
    return checked_slots(json.loads(raw))


def scheduled_windows(day, raw):
    reason = "INVALID_SLOT_TIMER_SCHEDULE"
    try:
        schedule = json.loads(raw, object_pairs_hook=unique_fields)
        require(schedule.keys() == {"schemaVersion", "timeZone", "windows", "maxClockSampleNs"}
                and type(schedule["schemaVersion"]) is int and schedule["schemaVersion"] == 1
                and schedule["timeZone"] == "UTC" and len(schedule["windows"]) == SLOT_COUNT
                and type(schedule["maxClockSampleNs"]) is int and schedule["maxClockSampleNs"] > 0, reason)
        windows = {}
        previous = None
        for row in schedule["windows"]:
            require(row.keys() == {"start", "deadline"}, reason)
            require(all(matches(r"[0-9]{2}:[0-9]{2}", row[key]) for key in row), reason)
            start, deadline = (time.fromisoformat(row[key]) for key in ("start", "deadline"))
            require(start < deadline and (previous is None or previous <= start), reason)
            window = tuple(day.replace(hour=value.hour, minute=value.minute, second=0, microsecond=0)
                           for value in (start, deadline))
            windows[utc_text(window[0])] = window[1]
            previous = deadline
    except (OSError, ValueError, TypeError, KeyError, AttributeError, PlanError) as error:
        raise PlanError(reason) from error
    return windows, sha256(raw).hexdigest(), schedule["maxClockSampleNs"]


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


def candidates_in_ledger(records, candidates, choices):
    history_keys = {
        "exactStateId": "exactStateId",
        "dealHash": "dealHash",
        "deal": "deal",
        "artifactSha256": "mediaSha256",
        "visibleOpenerSha256": "visibleOpenerSha256",
    }
    found = set()
    for choice in choices:
        clip_id = choice["id"]
        binding = candidate_binding(candidates[clip_id], "")
        if any(
            row.get(key) == binding[value]
            for row in records
            for key, value in history_keys.items()
        ):
            found.add(clip_id)
    return found


def screen_slot(gate, live, candidates, captions, primary, reserves, prior=()):
    known, last_eight, _, forbidden, chronology, _ = live
    simulated = [post for _, post in prior]
    actual = [*known, *simulated]
    projected = [*chronology, *((time, time, post) for time, post in prior)]
    latest, _ = gate.variety_windows(projected)
    used = last_eight | {post["captionSha256"] for post in simulated}
    caption = primary["captionSha256"]
    outcomes = {}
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
        outcomes[key] = {
            "status": "HOLD" if policy_reasons or caption_reasons else "PASS",
            "reasons": policy_reasons + caption_reasons,
            "captionSha256": caption,
            "captionCheck": "HOLD" if caption_reasons else "PASS",
            "policyCCheck": "HOLD" if policy_reasons else "PASS",
            "policyCVariety": float(variety),
        }
    return outcomes


def combination_checks(
    gate, live, records, candidates, captions, slots, primaries, reserves
):
    known, _, _, _, _, unresolved = live
    checks = []
    complete_paths = 0
    choices = primaries + reserves
    require(
        not candidates_in_ledger(records, candidates, choices),
        "SHADOW_CLIP_IN_CANONICAL_LEDGER",
    )
    clip_expected = {
        choice["id"]: {"canonicalLedgerNeverPosted": "PASS"} for choice in choices
    }

    def scenarios(index, prior):
        nonlocal complete_paths
        if index == len(slots):
            complete_paths += 1
            return
        slot = slots[index]
        primary = primaries[index]
        stamp = datetime.fromisoformat(slot)
        simulated = [post for _, post in prior]
        outcomes = screen_slot(gate, live, candidates, captions, primary, reserves, prior)
        eligible = []
        for choice in (primary, *reserves):
            key = choice["id"]
            if outcomes[key]["status"] == "PASS":
                binding = candidate_binding(candidates[key], primary["captionSha256"])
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


def verified_shadow(directory, seal_sha):
    seal = read_sealed_manifest(directory, SEAL, "SHADOW_SEAL_DIGEST_MISMATCH", seal_sha)
    paths = verified_seal(directory, seal)
    day = json.loads(
        read_sealed_manifest(directory, SHADOW_DAY, "SHADOW_DAY_CHANGED", paths[SHADOW_DAY])
    )
    checks = json.loads(
        read_sealed_manifest(directory, COMBINATIONS, "SHADOW_COMBINATIONS_CHANGED", paths[COMBINATIONS])
    )
    require(
        day["schemaVersion"] == 1
        and day["status"] == checks["status"] == "NEVER_POST"
        and day["postingAuthorized"] is checks["postingAuthorized"] is False
        and day["qaStatus"] == "PASS"
        and day["qaBlockingReasons"] == []
        and day["slotCombinationChecks"] == {"file": COMBINATIONS, "sha256": paths[COMBINATIONS]}
        and not day_qa_blockers(checks, day["qa"]),
        "SHADOW_QA_UNVERIFIED",
    )
    return day, checks, paths


@dataclass(frozen=True)
class StaticSlotEvidence:
    primary: dict
    reserves: list
    candidates: dict
    captions: set
    eligible: set
    digests: dict


def verify_static_slot(args, slot, gate, bound_inputs):
    slots = read_slots(args.reference, args.reference_sha)
    require(tuple(slots) == args.scheduled_slots, "REFERENCE_SLOT_SCHEDULE_MISMATCH")
    slot_index = slots.index(slot)
    day, checks, paths = verified_shadow(args.shadow_day, args.shadow_seal_sha)
    pick = json.loads(
        read_sealed_manifest(args.pick.parent, args.pick.name, "SHADOW_PICK_DIGEST_MISMATCH", day["pickSha256"])
    )
    _, _, gate_binding = bound_inputs
    _, index, candidates = verify_handoff(
        args.pick, pick, day["ledgerSha256"], gate.CAPTION_POOL_SHA,
        day_indices=(args.day_index,), gate_binding=gate_binding,
    )
    primaries, reserves = pick["days"][args.day_index], pick["fallbacks"]
    require(
        day["slots"] == planned_slots(slots, primaries)
        and day["reserves"] == reserves
        and day["referenceSlotManifestSha256"] == args.reference_sha
        and (day["runId"], day["sourceCommit"]) == (index["runId"], index["sourceCommit"])
        and checks["primaryPlan"] == [choice["id"] for choice in primaries]
        and all(day[key] == checks[key] == pick[key] for key in (
            "poolSealSha256", "ledgerSha256", "captionPoolSha256",
        ))
        and all(
            day["qa"][key]["videoSha256"] == candidates[key]["video"]["sha256"] == paths[f"{key}.mp4"]
            for key in (choice["id"] for choice in primaries + reserves)
        ),
        "SHADOW_SLOT_BINDING_MISMATCH",
    )

    digests = {
        "pickSha256": day["pickSha256"],
        "poolSealSha256": pick["poolSealSha256"],
        "referenceSha256": args.reference_sha,
        "shadowSealSha256": args.shadow_seal_sha,
        "shadowDaySha256": paths[SHADOW_DAY],
        "slotCombinationChecksSha256": paths[COMBINATIONS],
        "captionPoolSha256": gate.CAPTION_POOL_SHA,
        **pick["gateBinding"],
    }
    inputs, private_path, _ = bound_inputs
    captions = approved_captions(gate, inputs, args.caption_pool, private_path)
    primary = primaries[slot_index]
    slot_checks = [
        row["candidates"] for row in checks["allCandidateChecksByReachablePriorPostingCombination"]
        if row["slotUtc"] == slot
    ]
    require(slot_checks, "SHADOW_SLOT_COMBINATIONS_MISSING")
    eligible = {
        key for outcomes in slot_checks for key, outcome in outcomes.items()
        if outcome["status"] == "PASS" and outcome["captionSha256"] == primary["captionSha256"]
    }
    return StaticSlotEvidence(primary, reserves, candidates, captions, eligible, digests)


def slot_decision(_args, slot, deadline, gate, bound_inputs, observe_history, static):
    inputs, _, _ = bound_inputs
    observed = observe_history()
    ledger_bytes = inputs.read(inputs.ledger_path)
    ledger = gate.parse(ledger_bytes)
    live = history(gate, ledger, observed, inputs)
    require(not live[-1], "LEDGER_HISTORY_UNRESOLVED")
    evidence = {
        **static.digests,
        "ledgerSha256": sha256(ledger_bytes).hexdigest(),
        "ledgerLocatorSha256": ledger_locator_sha(inputs),
    }
    clip = select_live_clip(
        gate, live, ledger["records"], static.candidates, static.captions, datetime.fromisoformat(slot), deadline,
        static.primary, static.reserves, static.eligible,
    )
    return {**clip, "evidence": evidence, "historyObservedAtUtc": utc_text(observed)}


def slot_occupied(chronology, slot, deadline):
    ambiguous = False
    for earliest, latest, row in chronology:
        if row["platform"] != "TikTok":
            continue
        if row.get("slotUtc") is not None:
            assigned_slot = datetime.fromisoformat(row["slotUtc"])
            require(assigned_slot.tzinfo == UTC, "SLOT_HISTORY_ATTRIBUTION_AMBIGUOUS")
            if assigned_slot == slot:
                return True
        else:
            if slot <= earliest and latest < deadline:
                return True
            ambiguous |= earliest < deadline and slot <= latest
    require(not ambiguous, "SLOT_HISTORY_ATTRIBUTION_AMBIGUOUS")
    return False


def select_live_clip(gate, live, records, candidates, captions, slot, deadline, primary, reserves, eligible):
    if slot_occupied(live[4], slot, deadline):
        return {"outcome": "SKIP", "branch": "NO_POST", "reason": "SLOT_ALREADY_POSTED"}
    seen = candidates_in_ledger(records, candidates, (primary, *reserves))
    outcomes = screen_slot(gate, live, candidates, captions, primary, reserves)
    for choice in (primary, *reserves):
        key = choice["id"]
        if key in eligible and key not in seen and outcomes[key]["status"] == "PASS":
            return {
                "outcome": "PREPARED",
                "branch": "PRIMARY" if choice is primary else "RESERVE",
                "clipId": key,
                "clipSha256": candidates[key]["video"]["sha256"],
                "captionSha256": primary["captionSha256"],
            }
    return {"outcome": "SKIP", "branch": "NO_POST", "reason": "NO_POLICY_C_ELIGIBLE_CLIP"}


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def utc_stamp(value):
    require(isinstance(value, str), "INVALID_UTC_SLOT_TIME")
    stamp = datetime.fromisoformat(value)
    require(stamp.tzinfo == UTC, "INVALID_UTC_SLOT_DEADLINE")
    return stamp


@dataclass(frozen=True)
class ClockSample:
    before_ns: int
    utc: datetime
    after_ns: int

    def encoded(self):
        return {"utc": utc_text(self.utc), "beforeNs": self.before_ns, "afterNs": self.after_ns}


def require_clock_sample(sample, bound_ns):
    require(0 <= sample.before_ns <= sample.after_ns and sample.after_ns - sample.before_ns <= bound_ns,
            "SLOT_CLOCK_SAMPLE_TOO_WIDE")
    return sample


def clock_sample(bound_ns):
    before = boottime_ns()
    wall = datetime.now(UTC)
    return require_clock_sample(ClockSample(before, wall, boottime_ns()), bound_ns)


def boottime_ns():
    require(hasattr(clock, "CLOCK_BOOTTIME"), "SLOT_BOOT_CLOCK_UNAVAILABLE")
    return clock.clock_gettime_ns(clock.CLOCK_BOOTTIME)


def slot_elapsed_ns(delta):
    return delta // UTC_TICK * NANOSECONDS_PER_UTC_TICK


def boot_clock_identity():
    return sha256(Path("/proc/sys/kernel/random/boot_id").read_bytes()).hexdigest()


@dataclass(frozen=True)
class SlotAdmission:
    slot: datetime
    deadline: datetime
    schedule_digest: str
    bound_ns: int
    boot: str
    anchor: ClockSample

    @property
    def start_ns(self):
        return self.anchor.after_ns + slot_elapsed_ns(self.slot - self.anchor.utc)

    @property
    def deadline_ns(self):
        return self.anchor.before_ns + slot_elapsed_ns(self.deadline - self.anchor.utc)

    def binding(self):
        window = {
            "slotUtc": utc_text(self.slot), "deadlineUtc": utc_text(self.deadline),
            "scheduleSha256": self.schedule_digest,
        }
        return {
            "schemaVersion": 1, "status": "NEVER_POST", "submissionAttempts": 0,
            **window, "deadlineSha256": sha256(json.dumps(window, sort_keys=True).encode()).hexdigest(),
            "boot": self.boot,
            "admissionSample": self.anchor.encoded(), "monotonicDeadlineNs": self.deadline_ns,
        }

    def expiry(self):
        return {"boot": self.boot, "bootDeadlineNs": self.deadline_ns,
                "deadlineUtc": utc_text(self.deadline), "maxClockSampleNs": self.bound_ns}

    def verify_sample(self, sample, earliest, *previous):
        require(sample.utc < self.deadline and sample.after_ns < self.deadline_ns,
                "SLOT_PREPARATION_DEADLINE_EXCEEDED")
        require(sample.utc >= earliest and sample.before_ns >= self.start_ns, "SLOT_CLOCK_ORDER_INVALID")
        for prior in (self.anchor, *previous):
            delta_utc = slot_elapsed_ns(sample.utc - prior.utc)
            min_boot_elapsed = sample.before_ns - prior.after_ns
            max_boot_elapsed = sample.after_ns - prior.before_ns
            # Every possible read within the brackets must meet the drift limit.
            require(sample.before_ns >= prior.after_ns and delta_utc >= 0
                    and max_boot_elapsed - self.bound_ns <= delta_utc <= min_boot_elapsed + self.bound_ns,
                    "SLOT_CLOCK_ORDER_INVALID")
        return sample

    def sample(self, earliest, *previous):
        require(self.boot == boot_clock_identity(), "SLOT_CLOCK_BOOT_CHANGED")
        sample = self.verify_sample(clock_sample(self.bound_ns), earliest, *previous)
        check_sample_expiry(sample, self.deadline_ns, self.deadline)
        return sample


def decoded_clock_sample(value, bound_ns):
    require(isinstance(value, dict) and value.keys() == {"utc", "beforeNs", "afterNs"}
            and type(value["beforeNs"]) is type(value["afterNs"]) is int,
            "SLOT_COMMIT_UNVERIFIED")
    return require_clock_sample(ClockSample(value["beforeNs"], utc_stamp(value["utc"]), value["afterNs"]), bound_ns)


def check_sample_expiry(sample, boot_deadline, utc_deadline):
    now = boottime_ns()
    require(sample.after_ns <= now < boot_deadline
            and now - sample.before_ns < slot_elapsed_ns(utc_deadline - sample.utc),
            "SLOT_PREPARATION_DEADLINE_EXCEEDED")


def load_slot_admission(path, directory, stamp, *, create=True):
    reason = "SLOT_ADMISSION_UNVERIFIED"
    windows, digest, bound_ns = scheduled_windows(stamp, TIMER_SCHEDULE.read_bytes())
    slot = utc_text(stamp)
    require(slot in windows, "SLOT_NOT_IN_TIMER_SCHEDULE")
    if slot_entry_exists(path, directory):
        stored = read_slot_object(path, directory, reason)
        require(matches(SHA256, stored.get("boot")), reason)
        anchor = decoded_clock_sample(stored.get("admissionSample"), bound_ns)
        admission = SlotAdmission(stamp, windows[slot], digest, bound_ns, stored["boot"], anchor)
        expected = admission.binding()
        require(stored.keys() == expected.keys()
                and all(type(stored[key]) is type(value) and stored[key] == value
                        for key, value in expected.items()), reason)
        os.fsync(directory)
    else:
        require(create, reason)
        admission = SlotAdmission(stamp, windows[slot], digest, bound_ns, boot_clock_identity(), clock_sample(bound_ns))
        write_handoff(path, admission.binding(), directory_fd=directory)
    return admission, tuple(windows)


def unique_fields(pairs):
    value = dict(pairs)
    require(len(value) == len(pairs), "INVALID_EXISTING_SLOT_RECORD")
    return value


def slot_entry_exists(path, directory):
    # Presence governs recovery. Validation always happens on the opened descriptor.
    try:
        os.stat(path.name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


@contextmanager
def open_slot_file(path, directory, reason, *, append=False):
    access = os.O_RDWR | os.O_APPEND if append else os.O_RDONLY
    # Nonblocking open lets fstat reject a FIFO before any read or append.
    flags = access | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        descriptor = os.open(path.name, flags, dir_fd=directory)
    except OSError as error:
        raise PlanError(reason) from error
    try:
        info = os.fstat(descriptor)
        require(S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and S_IMODE(info.st_mode) == PRIVATE_HANDOFF_MODE, reason)
        with os.fdopen(descriptor, "a+b" if append else "rb", buffering=0, closefd=False) as stream:
            yield stream
    finally:
        os.close(descriptor)


def read_slot_object(path, directory, reason):
    try:
        with open_slot_file(path, directory, reason) as source:
            raw = source.read()
            require(raw.endswith(b"\n"), reason)
            value = json.loads(raw, object_pairs_hook=unique_fields)
            require(isinstance(value, dict), reason)
            os.fsync(source.fileno())
    except (OSError, ValueError, TypeError, RecursionError, PlanError) as error:
        raise PlanError(reason) from error
    return value


def existing_slot_record(destination, directory, common):
    reason = "INVALID_EXISTING_SLOT_RECORD"
    try:
        with open_slot_file(destination, directory, reason) as source:
            raw = source.read()
        record = json.loads(raw, object_pairs_hook=unique_fields)
        require(
            isinstance(record, dict)
            and all(type(record.get(key)) is type(value) and record[key] == value
                    for key, value in common.items())
            and matches(r"[0-9a-f]{32}", record.get("runId"))
            and utc_stamp(record.get("recordedAtUtc")),
            reason,
        )
        outcome = record.get("outcome")
        fields = common.keys() | {"outcome", "runId", "recordedAtUtc"}
        if outcome == "UNKNOWN":
            require(record.keys() == fields | {"reason"}
                    and matches(r"[A-Z][A-Z0-9_]*", record.get("reason")), reason)
            return record, sha256(raw).hexdigest()
        evidence = record.get("evidence")
        require(
            isinstance(evidence, dict) and evidence.keys() == SLOT_EVIDENCE_DIGESTS
            and all(matches(SHA256, digest) for digest in evidence.values())
            and utc_stamp(record.get("slotUtc")) <= utc_stamp(record.get("historyObservedAtUtc"))
            <= utc_stamp(record.get("recordedAtUtc")) < utc_stamp(record.get("deadlineUtc")),
            reason,
        )
        fields |= {"branch", "evidence", "historyObservedAtUtc"}
        if outcome == "PREPARED":
            require(
                record.keys() == fields | {"clipId", "clipSha256", "captionSha256"}
                and record.get("branch") in ("PRIMARY", "RESERVE")
                and matches(CANDIDATE_ID, record.get("clipId"))
                and matches(SHA256, record.get("clipSha256"))
                and matches(SHA256, record.get("captionSha256")),
                reason,
            )
        else:
            require(
                outcome == "SKIP" and record.keys() == fields | {"reason"}
                and record.get("branch") == "NO_POST"
                and matches(r"[A-Z][A-Z0-9_]*", record.get("reason")),
                reason,
            )
    except (ValueError, TypeError, OSError, RecursionError, PlanError) as error:
        raise PlanError(reason) from error
    return record, sha256(raw).hexdigest()


def commit_binding(record, receipt_digest, ledger_digest, clock):
    return {
        "schemaVersion": 1,
        "status": "NEVER_POST",
        "submissionAttempts": 0,
        "slotUtc": record["slotUtc"],
        "scheduleSha256": record["scheduleSha256"],
        "receiptSha256": receipt_digest,
        "ledgerSha256": ledger_digest,
        "clock": clock,
    }


@dataclass(frozen=True)
class SlotCommit:
    record: dict
    sample: ClockSample
    receipt_digest: str
    frame_digest: str


def committed_slot_record(destination, directory, journal_source, common, admission):
    record, receipt_digest = existing_slot_record(destination, directory, common)
    reason = "SLOT_COMMIT_UNVERIFIED"
    try:
        header, completion = journal_source.read().splitlines(keepends=True)
        require(header.endswith(b"\n") and completion.endswith(b"\n"), reason)
        pending = json.loads(header, object_pairs_hook=unique_fields)
        final = json.loads(completion, object_pairs_hook=unique_fields)
        clock = admission.binding()
        binding = commit_binding(record, receipt_digest, record["evidence"]["ledgerSha256"], clock)
        require(
            record["outcome"] in ("PREPARED", "SKIP") and isinstance(pending, dict)
            and pending.keys() == binding.keys()
            and all(type(pending.get(key)) is type(value) and pending[key] == value
                    for key, value in binding.items())
            and isinstance(final, dict) and final.keys() == {"bindingSha256", "commitSample"}
            and final["bindingSha256"] == sha256(header).hexdigest(),
            reason,
        )
        sample = decoded_clock_sample(final["commitSample"], admission.bound_ns)
        admission.verify_sample(sample, utc_stamp(record["recordedAtUtc"]))
    except (OSError, ValueError, TypeError, KeyError, RecursionError, PlanError) as error:
        raise PlanError(reason) from error
    return SlotCommit(record, sample, receipt_digest, sha256(header + completion).hexdigest())


def verification_result(commit, admission, sample):
    admission.verify_sample(sample, commit.sample.utc, commit.sample)
    return {
        "schemaVersion": 1, "status": "NEVER_POST", "submissionAttempts": 0,
        "slotUtc": commit.record["slotUtc"], "scheduleSha256": admission.schedule_digest,
        "outcome": commit.record["outcome"], "receiptSha256": commit.receipt_digest,
        "frameSha256": commit.frame_digest, "verifiedSample": sample.encoded(),
    }


def verified_slot_sample(path, directory, commit, admission):
    reason = "SLOT_VERIFICATION_EVIDENCE_UNVERIFIED"
    try:
        evidence = read_slot_object(path, directory, reason)
        sample = decoded_clock_sample(evidence["verifiedSample"], admission.bound_ns)
        expected = verification_result(commit, admission, sample)
        require(evidence.keys() == expected.keys()
                and all(type(evidence[key]) is type(value) and evidence[key] == value
                        for key, value in expected.items()), reason)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError, PlanError) as error:
        raise PlanError(reason) from error
    return sample


def append_commit_completion(journal, directory, binding_digest, confirm):
    with open_slot_file(journal, directory, "SLOT_COMMIT_UNVERIFIED", append=True) as target:
        target.seek(0)
        require(sha256(target.read()).hexdigest() == binding_digest, "SLOT_COMMIT_UNVERIFIED")
        sample = confirm()
        completion = {"bindingSha256": binding_digest, "commitSample": sample.encoded()}
        payload = json.dumps(completion, sort_keys=True).encode() + b"\n"
        require(target.write(payload) == len(payload), "SLOT_COMMIT_WRITE_INCOMPLETE")
        os.fsync(target.fileno())
    return sample


def bind_slot_ledger(args):
    files = PlanningFiles()
    for key in ("gate", "policy", "locations", "caption_pool"):
        setattr(args, key, files.resolve(getattr(args, key)))
    gate, bound_inputs = load_nightly_gate(args, input_files=files)
    return files, gate, bound_inputs


def ledger_locator_sha(inputs):
    return sha256(os.fsencode(inputs.ledger_path)).hexdigest()


@contextmanager
def open_slot_history(args, record):
    evidence = record["evidence"]
    require(not args.extra_arguments and all(getattr(args, key) for key in SLOT_LEDGER_INPUTS),
            "MISSING_OR_INVALID_SLOT_EVIDENCE_ARGUMENTS")
    require(args.locations_sha == evidence["locationsSha256"], "SLOT_LOCATIONS_BINDING_MISMATCH")
    try:
        files, gate, bound_inputs = bind_slot_ledger(args)
        inputs, _, binding = bound_inputs
        require(binding["locationsSha256"] == evidence["locationsSha256"]
                and ledger_locator_sha(inputs) == evidence["ledgerLocatorSha256"],
                "SLOT_LOCATIONS_BINDING_MISMATCH")
        require(binding["gateSha256"] == evidence["gateSha256"], "SLOT_GATE_BINDING_MISMATCH")
        require(binding["policySha256"] == evidence["policySha256"], "SLOT_POLICY_BINDING_MISMATCH")
        files.pin(args.caption_pool, evidence["captionPoolSha256"])
        digest = sha256(inputs.read(inputs.ledger_path)).hexdigest()
        check_slot_inputs(record, binding["locationsSha256"], digest)
        with files.verify(args, gate, bound_inputs, {"canonicalLedgerSha256": digest}) as verify_snapshot:
            yield verify_snapshot
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError) as error:
        raise PlanError("SLOT_REUSE_HISTORY_UNVERIFIED") from error


def check_slot_inputs(record, locations_identity, ledger_digest):
    evidence = record["evidence"]
    require(locations_identity == evidence["locationsSha256"], "SLOT_LOCATIONS_BINDING_MISMATCH")
    require(ledger_digest == evidence["ledgerSha256"],
            "CANONICAL_LEDGER_CHANGED_SINCE_PREPARATION")


def verify_prepared(record, admission, *, locations_identity, read_ledger, previous_samples=()):
    recorded = utc_stamp(record["recordedAtUtc"])
    before = admission.sample(recorded, *previous_samples)
    evidence = record["evidence"]
    actual_ledger = read_ledger(evidence["locationsSha256"], evidence["ledgerLocatorSha256"], evidence["ledgerSha256"])
    check_slot_inputs(record, locations_identity, actual_ledger)
    return admission.sample(recorded, before)


def recheck_slot_history(args, commit, admission, verified, verify_snapshot):
    return verify_prepared(
        commit.record, admission, locations_identity=args.locations_sha,
        read_ledger=lambda *_pins: verify_snapshot(rehash_ledger=True),
        previous_samples=(commit.sample, verified),
    )


def slot_record_fields(admission):
    slot = utc_text(admission.slot)
    return {
        "schemaVersion": 2,
        "status": "NEVER_POST",
        "postingAuthorized": False,
        "submissionAttempts": 0,
        "gateStatus": "STANDING_ADMISSION_AT_HANDOFF",
        "scheduleTimeZone": "UTC",
        "deduplicationKey": slot,
        "slotUtc": slot,
        "deadlineUtc": utc_text(admission.deadline),
        "scheduleSha256": admission.schedule_digest,
    }


def slot_record_present(destination, directory, custody_path, custody):
    return (slot_entry_exists(destination, directory)
            or slot_entry_exists(destination.with_suffix(".commit"), directory)
            or slot_entry_exists(destination.with_suffix(".unknown.json"), directory)
            or slot_entry_exists(custody_path / destination.with_suffix(".verified.json").name, custody))


def prepare_static_slot(args, admission):
    previous = admission.sample(admission.slot)
    require(
        not args.extra_arguments and all(getattr(args, key) for key in SLOT_INPUTS)
        and all(matches(SHA256, value) for value in (
            args.reference_sha, args.shadow_seal_sha, args.locations_sha,
        )),
        "MISSING_OR_INVALID_SLOT_EVIDENCE_ARGUMENTS",
    )
    args.day_index = checked_day_index(args.day_index)
    files, gate, bound_inputs = bind_slot_ledger(args)
    static = verify_static_slot(args, utc_text(admission.slot), gate, bound_inputs)
    return previous, files, gate, bound_inputs, static


def write_slot_record(args, destination, directory, custody_path, custody, admission, run_id, history, preflight):
    slot, deadline = utc_text(admission.slot), admission.deadline
    require(boot_clock_identity() == admission.boot, "SLOT_CLOCK_BOOT_CHANGED")
    require(boottime_ns() >= admission.start_ns, "SLOT_NOT_DUE")
    record = slot_record_fields(admission)
    journal = destination.with_suffix(".commit")
    verification = custody_path / destination.with_suffix(".verified.json").name
    recovery = destination.with_suffix(".unknown.json")

    def recover():
        prior, _ = existing_slot_record(recovery, directory, record)
        require(prior["outcome"] == "UNKNOWN", "INVALID_EXISTING_SLOT_RECORD")
        os.fsync(directory)
        return prior, True, None, None

    if slot_entry_exists(recovery, directory):
        return recover()

    def unknown(reason):
        if slot_entry_exists(recovery, directory):
            return recover()
        handoff = {**record, "runId": run_id, "outcome": "UNKNOWN", "reason": reason,
                   "recordedAtUtc": utc_text(datetime.now(UTC))}
        write_handoff(recovery, handoff, directory_fd=directory)
        return handoff, False, None, None

    if slot_record_present(destination, directory, custody_path, custody):
        try:
            with ExitStack() as snapshot:
                with open_slot_file(journal, directory, "SLOT_COMMIT_UNVERIFIED") as source:
                    commit = committed_slot_record(destination, directory, source, record, admission)
                    verified = verified_slot_sample(verification, custody, commit, admission)
                    os.fsync(custody)
                    verify_snapshot = snapshot.enter_context(open_slot_history(args, commit.record))
                    # Sync a surviving frame only after its checks pass, then verify again before reuse.
                    verified = recheck_slot_history(args, commit, admission, verified, verify_snapshot)
                    os.fsync(source.fileno())
                    os.fsync(directory)
                    verified = recheck_slot_history(args, commit, admission, verified, verify_snapshot)
                history.enter_context(snapshot.pop_all())
        except PlanError as error:
            if error.reason == "SLOT_PREPARATION_DEADLINE_EXCEEDED":
                raise
            return unknown(error.reason)
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError):
            return unknown("SLOT_REUSE_HISTORY_UNVERIFIED")
        return commit.record, True, verified, verify_snapshot

    try:
        require(preflight is not None, "SLOT_STATIC_EVIDENCE_UNVERIFIED")
        if isinstance(preflight, Exception):
            raise preflight
        previous, files, gate, bound_inputs, static = preflight

        def observe_history():
            nonlocal previous
            previous = admission.sample(admission.slot, previous)
            return previous.utc

        decision = slot_decision(args, slot, deadline, gate, bound_inputs, observe_history, static)
        ledger_pin = {"canonicalLedgerSha256": decision["evidence"]["ledgerSha256"]}
        inputs, _, gate_binding = bound_inputs

        with ExitStack() as snapshot:
            verify_snapshot = snapshot.enter_context(files.verify(args, gate, bound_inputs, ledger_pin))
            observed = utc_stamp(decision["historyObservedAtUtc"])
            recorded = previous = admission.sample(observed, previous)
            handoff = {**record, **decision, "runId": run_id, "recordedAtUtc": utc_text(recorded.utc)}
            receipt_digest = write_handoff(destination, handoff, directory_fd=directory)
            commit = commit_binding(record, receipt_digest, ledger_pin["canonicalLedgerSha256"], admission.binding())

            def read_bound_ledger(_locations, locator, _digest):
                require(ledger_locator_sha(inputs) == locator, "SLOT_LOCATIONS_BINDING_MISMATCH")
                with open_slot_file(destination, directory, "HANDOFF_READBACK_MISMATCH") as source:
                    require(sha256(source.read()).hexdigest() == receipt_digest, "HANDOFF_READBACK_MISMATCH")
                return verify_snapshot(rehash_ledger=True)

            def check_commit_boundary():
                nonlocal previous
                previous = verify_prepared(
                    handoff, admission, locations_identity=gate_binding["locationsSha256"],
                    read_ledger=read_bound_ledger, previous_samples=(previous,),
                )
                return previous

            @contextmanager
            def before_commit():
                yield
                check_commit_boundary()

            binding_digest = write_handoff(journal, commit, validation=before_commit, directory_fd=directory)
            sampled_commit = append_commit_completion(journal, directory, binding_digest, check_commit_boundary)
            with open_slot_file(journal, directory, "SLOT_COMMIT_UNVERIFIED") as source:
                durable = committed_slot_record(destination, directory, source, record, admission)
            require((durable.record, durable.sample) == (handoff, sampled_commit),
                    "SLOT_COMMIT_UNVERIFIED")
            verified = check_commit_boundary()
            proof = verification_result(durable, admission, verified)
            write_handoff(verification, proof, directory_fd=custody)
            readback = verified_slot_sample(verification, custody, durable, admission)
            require(readback == verified, "SLOT_VERIFICATION_EVIDENCE_UNVERIFIED")
            verified = check_commit_boundary()
            history.enter_context(snapshot.pop_all())
    except PlanError as error:
        if error.reason == "SLOT_NOT_DUE":
            raise
        return unknown(error.reason.split()[0])
    except (Rejected, ValueError, OSError, KeyError, IndexError, TypeError, AttributeError, RuntimeError):
        return unknown("INPUT_OR_HISTORY_UNVERIFIED")
    return handoff, False, verified, verify_snapshot


@contextmanager
def open_private_slot_directory(path, reason):
    """Pin the custody directory and its ancestry without resolving symlinks."""
    require(path is not None, reason)
    directory_flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as opened:
        descriptor = None
        lineage = []
        try:
            components = path.absolute().parts
            require(".." not in components, reason)
            for index, component in enumerate(components, start=1):
                access = os.O_RDONLY if index == len(components) else os.O_PATH
                descriptor = os.open(component, directory_flags | access, dir_fd=descriptor)
                opened.callback(os.close, descriptor)
                try:
                    os.stat(".git", dir_fd=descriptor, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise PlanError(reason)
                status = os.fstat(descriptor)
                lineage.append((status.st_dev, status.st_ino))
        except OSError as error:
            raise PlanError(reason) from error
        require(status.st_uid == os.geteuid() and S_IMODE(status.st_mode) == 0o700, reason)
        yield descriptor, Path(f"/proc/self/fd/{descriptor}"), lineage


def prepared_slot_response(record, admission):
    return {"event": "nightly_slot_preparation", **record, "expiry": admission.expiry()}


def received_preparation():
    value = json.load(sys.stdin, object_pairs_hook=unique_fields)
    require(isinstance(value, dict) and value.get("event") == "nightly_slot_preparation"
            and value.get("outcome") == "PREPARED" and value.get("status") == "NEVER_POST"
            and type(value.get("submissionAttempts")) is int and value["submissionAttempts"] == 0,
            "INVALID_PREPARED_RESPONSE")
    return value


def accept_slot_response(received, destination, directory, custody_path, custody, admission):
    expiry = received.get("expiry")
    expected = admission.expiry()
    require(isinstance(expiry, dict) and expiry.keys() == expected.keys()
            and all(type(expiry[key]) is type(value) and expiry[key] == value for key, value in expected.items()),
            "INVALID_PREPARED_EXPIRY")
    recovery = destination.with_suffix(".unknown.json")
    require(not slot_entry_exists(recovery, directory), "SLOT_PREPARATION_HELD")
    journal = destination.with_suffix(".commit")
    with open_slot_file(journal, directory, "SLOT_COMMIT_UNVERIFIED") as source:
        commit = committed_slot_record(destination, directory, source, slot_record_fields(admission), admission)
    verification = custody_path / destination.with_suffix(".verified.json").name
    sample = verified_slot_sample(verification, custody, commit, admission)
    require(commit.record["outcome"] == "PREPARED", "INVALID_PREPARED_RESPONSE")
    # JSON equality keeps types distinct, including booleans and integer fields.
    expected_response = prepared_slot_response(commit.record, admission)
    require(json.dumps(received, sort_keys=True) == json.dumps(expected_response, sort_keys=True),
            "INVALID_PREPARED_RESPONSE")
    return commit, sample


@contextmanager
def locked_slot_custody(directory, custody):
    import fcntl

    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        fcntl.flock(custody, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(custody, fcntl.LOCK_UN)
    finally:
        fcntl.flock(directory, fcntl.LOCK_UN)


def run_slot(args):
    run_id = uuid4().hex
    event = {
        "event": "nightly_slot_preparation",
        "runId": run_id,
        "status": "NEVER_POST",
        "submissionAttempts": 0,
    }
    try:
        received = received_preparation() if args.accept_prepared else None
        scheduled = received.get("slotUtc") if received is not None else args.prepare_slot
        require(scheduled and args.output, "INVALID_UTC_SLOT_DESTINATION")
        stamp = utc_stamp(scheduled)
        slot = event["slotUtc"] = utc_text(stamp)
        require(not args.override_deadline, "CALLER_SLOT_DEADLINE_UNSUPPORTED")
        record_directory_reason = "PRIVATE_SLOT_RECORD_DIRECTORY_REQUIRED"
        authority_reason = "PRIVATE_SLOT_AUTHORITY_DIRECTORY_REQUIRED"
        with ExitStack() as history:
            with (
                open_private_slot_directory(args.output, record_directory_reason) as (directory, record_path, records),
                open_private_slot_directory(args.slot_authority, authority_reason) as (custody, custody_path, authority),
                ExitStack() as locks,
            ):
                require(records[-1] not in authority and authority[-1] not in records, authority_reason)
                locks.enter_context(locked_slot_custody(directory, custody))
                destination = record_path / f"{slot.replace(':', '')}.json"
                admission_path = custody_path / destination.with_suffix(".admission.json").name
                admission, args.scheduled_slots = load_slot_admission(
                    admission_path, custody, stamp, create=received is None,
                )
                if received is None:
                    preflight = None
                    if not slot_record_present(destination, directory, custody_path, custody):
                        require(boottime_ns() >= admission.start_ns, "SLOT_NOT_DUE")
                        # Other slots can proceed while this slot verifies its sealed inputs.
                        locks.close()
                        try:
                            preflight = prepare_static_slot(args, admission)
                        except (PlanError, ValueError, OSError, KeyError, IndexError, TypeError,
                                AttributeError, RuntimeError) as error:
                            preflight = error
                        locks.enter_context(locked_slot_custody(directory, custody))
                        current, args.scheduled_slots = load_slot_admission(admission_path, custody, stamp, create=False)
                        require(current == admission, "SLOT_ADMISSION_UNVERIFIED")
                    record, reused, verified, verify_snapshot = write_slot_record(
                        args, destination, directory, custody_path, custody, admission, run_id, history, preflight,
                    )
                else:
                    commit, verified = accept_slot_response(
                        received, destination, directory, custody_path, custody, admission,
                    )
                    record, reused = commit.record, True
                    verify_snapshot = history.enter_context(open_slot_history(args, record))
            if verified is not None:
                # Rehash with the original ledger descriptor after custody teardown.
                verified = verify_prepared(
                    record, admission, locations_identity=args.locations_sha,
                    read_ledger=lambda *_pins: verify_snapshot(rehash_ledger=True),
                    previous_samples=(commit.sample, verified) if received is not None else (verified,),
                )
        if verified is not None:
            admission.sample(verified.utc, verified)
        if record["outcome"] == "PREPARED":
            event = prepared_slot_response(record, admission)
        else:
            event.update(outcome=record["outcome"], reason=record.get("reason"), reused=reused)
    except PlanError as error:
        event.update(outcome="UNKNOWN", reason=error.reason)
    except BlockingIOError:
        event.update(outcome="UNKNOWN", reason="SLOT_PREPARATION_IN_PROGRESS")
    except (ValueError, OSError, RecursionError):
        event.update(outcome="UNKNOWN", reason="SLOT_RECORD_UNAVAILABLE")
    print(json.dumps(event, sort_keys=True))
    return int(event["outcome"] == "UNKNOWN")


def approved_captions(gate, inputs, caption_pool, private_path):
    captions = gate.parse(inputs.read(caption_pool, gate.CAPTION_POOL_SHA))
    private = gate.parse(inputs.read(private_path, gate.PRIVATE_SHA))
    return {
        row["sha256"]
        for row in captions["captions"]
        if not gate.check_caption(row["text"], private, captions)
    }


def planned_slots(slots, primaries):
    return [
        {"slotUtc": slot, **{key: row[key] for key in ("id", "mechanism", "captionSha256")}}
        for slot, row in zip(slots, primaries, strict=True)
    ]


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
    slots = read_slots(reference, reference_sha)
    inputs, private_path, gate_binding = nightly_gate_inputs(gate, ledger, bound_inputs)
    ledger_raw = ledger.read_bytes()
    ledger_digest = sha256(ledger_raw).hexdigest()
    ledger_value = gate.parse(ledger_raw)
    live = history(gate, ledger_value, datetime.now(UTC), inputs)
    approved = approved_captions(gate, inputs, caption_pool, private_path)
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
            day / COMBINATIONS, combinations
        )
        write_json(
            day / SHADOW_DAY,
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
                "slots": planned_slots(slots, primaries),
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


def checked_day_index(value):
    try:
        index = int(value)
    except (TypeError, ValueError) as error:
        raise PlanError("INVALID_SHADOW_DAY_INDEX") from error
    require(index in (0, 1), "INVALID_SHADOW_DAY_INDEX")
    return index


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for key in SLOT_INPUTS:
        parser.add_argument("--" + key.replace("_", "-"), nargs="?", const="")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--slot-authority", type=Path)
    parser.add_argument("--day-index", default=0, nargs="?")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--prepare-slot", metavar="SLOT_UTC")
    action.add_argument("--accept-prepared", action="store_true")
    args, args_extras = parser.parse_known_args()
    for key in SLOT_INPUTS:
        if getattr(args, key) and not key.endswith("_sha"):
            setattr(args, key, Path(getattr(args, key)))
    if args.accept_prepared or any(value is not None for value in (
        args.prepare_slot, args.shadow_day, args.shadow_seal_sha,
    )):
        args.override_deadline = any(arg.partition("=")[0] == "--deadline-utc" for arg in args_extras)
        args.extra_arguments = bool(args_extras)
        return run_slot(args)
    if args_extras or not args.output or not all(getattr(args, key) for key in DAY_INPUTS):
        parser.error("shadow-day build requires its evidence inputs and --output")
    if "" in (args.locations, args.locations_sha) or (args.locations is None) != (args.locations_sha is None):
        parser.error("--locations and --locations-sha must be used together")
    try:
        args.day_index = checked_day_index(args.day_index)
    except PlanError:
        parser.error("--day-index must be 0 or 1")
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
