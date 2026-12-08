"""Build and verify a private research-only shadow day from a nightly pick."""

import argparse
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from time import monotonic_ns
from types import SimpleNamespace
from uuid import uuid4

from baloot_platform.research.slot_sequencer import (
    PlanError,
    PlanningFiles,
    SLOT_COUNT,
    pinned_bytes,
    require,
    simulated_post,
    write_handoff,
)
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
    verify_handoff,
    verified_seal,
)


COMBINATIONS = "SLOT-COMBINATION-CHECKS.json"
SHADOW_DAY = "shadow-day.json"
DAY_INPUTS = ("pick", "ledger", "reference", "reference_sha", "gate", "policy", "caption_pool")
SLOT_INPUTS = (*DAY_INPUTS, "shadow_day", "shadow_seal_sha", "locations", "locations_sha")
SHA256 = re.compile(r"[0-9a-f]{64}")
TIMER_SCHEDULE = Path(__file__).with_name("nightly-shadow-schedule.json")
UTC_TICK = timedelta(microseconds=1)
NANOSECONDS_PER_UTC_TICK = 1000
SLOT_EVIDENCE_DIGESTS = {
    "pickSha256", "poolSealSha256", "referenceSha256", "shadowSealSha256", "shadowDaySha256",
    "slotCombinationChecksSha256", "ledgerSha256", "captionPoolSha256", "gateSha256",
    "policySha256", "locationsSha256", "ledgerLocatorSha256",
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
    raw = pinned_bytes(reference, digest, "REFERENCE_SLOT_DIGEST_MISMATCH")
    return checked_slots(json.loads(raw))


def scheduled_windows(day):
    reason = "INVALID_SLOT_TIMER_SCHEDULE"
    try:
        raw = TIMER_SCHEDULE.read_bytes()
        schedule = json.loads(raw, object_pairs_hook=unique_fields)
        require(schedule.keys() == {"schemaVersion", "timeZone", "windows"}
                and type(schedule["schemaVersion"]) is int and schedule["schemaVersion"] == 1
                and schedule["timeZone"] == "UTC" and len(schedule["windows"]) == SLOT_COUNT, reason)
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
    return windows, sha256(raw).hexdigest()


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
    require(RenderBundleV1(bundle).verify(), "INVALID_SHADOW_BUNDLE")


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
    seal = pinned_bytes(directory / SEAL, seal_sha, "SHADOW_SEAL_DIGEST_MISMATCH")
    paths = verified_seal(directory, seal)
    day = json.loads(
        pinned_bytes(directory / SHADOW_DAY, paths[SHADOW_DAY], "SHADOW_DAY_CHANGED")
    )
    checks = json.loads(
        pinned_bytes(directory / COMBINATIONS, paths[COMBINATIONS], "SHADOW_COMBINATIONS_CHANGED")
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


def slot_decision(args, slot, deadline, gate, bound_inputs):
    slots = read_slots(args.reference, args.reference_sha)
    require(tuple(slots) == args.scheduled_slots, "REFERENCE_SLOT_SCHEDULE_MISMATCH")
    slot_index = slots.index(slot)
    stamp = datetime.fromisoformat(slot)
    day, checks, paths = verified_shadow(args.shadow_day, args.shadow_seal_sha)
    pick = json.loads(
        pinned_bytes(args.pick, day["pickSha256"], "SHADOW_PICK_DIGEST_MISMATCH")
    )
    inputs, private_path, gate_binding = bound_inputs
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

    observed = datetime.now(UTC)
    require(observed < deadline, "SLOT_PREPARATION_DEADLINE_EXCEEDED")
    ledger_bytes = inputs.read(inputs.ledger_path)
    ledger_sha = sha256(ledger_bytes).hexdigest()
    ledger = gate.parse(ledger_bytes)
    live = history(gate, ledger, observed, inputs)
    require(not live[-1], "LEDGER_HISTORY_UNRESOLVED")
    evidence = {
        "pickSha256": day["pickSha256"],
        "poolSealSha256": pick["poolSealSha256"],
        "referenceSha256": args.reference_sha,
        "shadowSealSha256": args.shadow_seal_sha,
        "shadowDaySha256": paths[SHADOW_DAY],
        "slotCombinationChecksSha256": paths[COMBINATIONS],
        "ledgerSha256": ledger_sha,
        "ledgerLocatorSha256": ledger_locator_sha(inputs),
        "captionPoolSha256": gate.CAPTION_POOL_SHA,
        **pick["gateBinding"],
    }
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
    clip = select_live_clip(
        gate, live, ledger["records"], candidates, captions, stamp, deadline,
        primary, reserves, eligible,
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
    stamp = datetime.fromisoformat(value)
    require(stamp.tzinfo == UTC, "INVALID_UTC_SLOT_DEADLINE")
    return stamp


def clock_sample():
    before = monotonic_ns()
    wall = datetime.now(UTC)
    return before, wall, monotonic_ns()


def check_slot_clock(anchor, deadline, earliest):
    before, wall, after = clock_sample()
    initial_before, initial_wall, initial_after = anchor
    budget = (deadline - initial_wall) // UTC_TICK * NANOSECONDS_PER_UTC_TICK
    require(wall < deadline and after - initial_before < budget,
            "SLOT_PREPARATION_DEADLINE_EXCEEDED")
    wall_elapsed = (wall - initial_wall) // UTC_TICK * NANOSECONDS_PER_UTC_TICK
    # The realtime sample lies between two monotonic reads and has microsecond precision.
    require(wall >= earliest and before - initial_after - (NANOSECONDS_PER_UTC_TICK - 1)
            <= wall_elapsed <= after - initial_before + (NANOSECONDS_PER_UTC_TICK - 1),
            "SLOT_CLOCK_ORDER_INVALID")
    return wall


def boot_clock_identity():
    return sha256(Path("/proc/sys/kernel/random/boot_id").read_bytes()).hexdigest()


def commit_clock(anchor):
    before, wall, after = anchor
    return {"boot": boot_clock_identity(), "utc": utc_text(wall), "beforeNs": before, "afterNs": after}


def verified_clock_anchor(clock):
    require(
        isinstance(clock, dict) and clock.keys() == {"boot", "utc", "beforeNs", "afterNs"}
        and matches(SHA256, clock["boot"])
        and type(clock["beforeNs"]) is type(clock["afterNs"]) is int
        and 0 <= clock["beforeNs"] <= clock["afterNs"],
        "SLOT_COMMIT_UNVERIFIED",
    )
    return clock["beforeNs"], utc_stamp(clock["utc"]), clock["afterNs"]


def unique_fields(pairs):
    value = dict(pairs)
    require(len(value) == len(pairs), "INVALID_EXISTING_SLOT_RECORD")
    return value


def existing_slot_record(destination, common):
    reason = "INVALID_EXISTING_SLOT_RECORD"
    require(destination.is_file() and not destination.is_symlink(), reason)
    try:
        raw = destination.read_bytes()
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


def committed_slot_record(destination, journal_source, common, deadline):
    record, receipt_digest = existing_slot_record(destination, common)
    reason = "SLOT_COMMIT_UNVERIFIED"
    try:
        header, completion = journal_source.read().splitlines(keepends=True)
        require(header.endswith(b"\n") and completion.endswith(b"\n"), reason)
        pending = json.loads(header, object_pairs_hook=unique_fields)
        final = json.loads(completion, object_pairs_hook=unique_fields)
        clock = pending["clock"]
        verified_clock_anchor(clock)
        binding = commit_binding(record, receipt_digest, record["evidence"]["ledgerSha256"], clock)
        require(
            record["outcome"] in ("PREPARED", "SKIP") and isinstance(pending, dict)
            and pending.keys() == binding.keys()
            and all(type(pending.get(key)) is type(value) and pending[key] == value
                    for key, value in binding.items())
            and isinstance(final, dict) and final.keys() == {"bindingSha256", "committedAtUtc"}
            and final["bindingSha256"] == sha256(header).hexdigest(),
            reason,
        )
        committed_at = utc_stamp(final["committedAtUtc"])
        require(utc_stamp(record["recordedAtUtc"]) <= committed_at <= deadline, reason)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, PlanError) as error:
        raise PlanError(reason) from error
    return record, committed_at, clock


def append_commit_completion(journal, binding_digest, confirm):
    with journal.open("a+b", buffering=0) as target:
        target.seek(0)
        require(sha256(target.read()).hexdigest() == binding_digest, "SLOT_COMMIT_UNVERIFIED")
        committed_at = confirm()
        completion = {"bindingSha256": binding_digest, "committedAtUtc": utc_text(committed_at)}
        payload = json.dumps(completion, sort_keys=True).encode() + b"\n"
        require(target.write(payload) == len(payload), "SLOT_COMMIT_WRITE_INCOMPLETE")
        os.fsync(target.fileno())
    return committed_at


def bind_slot_ledger(args):
    files = PlanningFiles()
    for key in ("gate", "policy", "locations", "caption_pool"):
        setattr(args, key, files.resolve(getattr(args, key)))
    gate, bound_inputs = load_nightly_gate(args, input_files=files)
    return files, gate, bound_inputs


def ledger_locator_sha(inputs):
    return sha256(os.fsencode(inputs.ledger_path)).hexdigest()


def read_reuse_ledger(args, trusted_locations, trusted_locator, expected_ledger):
    require(args.locations_sha == trusted_locations, "SLOT_LOCATIONS_BINDING_MISMATCH")
    files, gate, bound_inputs = bind_slot_ledger(args)
    inputs, _, binding = bound_inputs
    require(binding["locationsSha256"] == trusted_locations and ledger_locator_sha(inputs) == trusted_locator,
            "SLOT_LOCATIONS_BINDING_MISMATCH")
    raw = inputs.read(inputs.ledger_path)
    digest = sha256(raw).hexdigest()
    if digest != expected_ledger:
        return digest
    with files.verify(args, gate, bound_inputs, {"canonicalLedgerSha256": digest}) as verify_snapshot:
        return verify_snapshot(rehash_ledger=True)


def verify_prepared(record, committed_at, clock, *, locations_identity, read_ledger):
    slot = record["slotUtc"]
    start = utc_stamp(slot)
    windows, digest = scheduled_windows(start)
    deadline = utc_stamp(record["deadlineUtc"])
    require(digest == record["scheduleSha256"] and windows.get(slot) == deadline,
            "SLOT_SCHEDULE_CHANGED_DURING_PREPARATION")
    recorded = utc_stamp(record["recordedAtUtc"])
    require(start <= recorded <= committed_at <= deadline, "SLOT_CLOCK_ORDER_INVALID")
    require(clock["boot"] == boot_clock_identity(), "SLOT_CLOCK_BOOT_CHANGED")
    anchor = verified_clock_anchor(clock)
    check_slot_clock(anchor, deadline, committed_at)
    evidence = record["evidence"]
    trusted_locations = evidence["locationsSha256"]
    require(locations_identity == trusted_locations, "SLOT_LOCATIONS_BINDING_MISMATCH")
    ledger_digest = evidence["ledgerSha256"]
    require(read_ledger(trusted_locations, evidence["ledgerLocatorSha256"], ledger_digest) == ledger_digest,
            "CANONICAL_LEDGER_CHANGED_SINCE_PREPARATION")
    return check_slot_clock(anchor, deadline, committed_at)


def write_slot_record(args, destination, directory, slot, deadline, schedule_digest, run_id):
    anchor = clock_sample()
    now = anchor[1]
    start = utc_stamp(slot)
    if args.reconcile_slot is not None:
        require(now >= deadline, "SLOT_RECONCILIATION_NOT_DUE")
    record = {
        "schemaVersion": 2,
        "status": "NEVER_POST",
        "postingAuthorized": False,
        "submissionAttempts": 0,
        "gateStatus": "STANDING_ADMISSION_AT_HANDOFF",
        "scheduleTimeZone": "UTC",
        "deduplicationKey": slot,
        "slotUtc": slot,
        "deadlineUtc": utc_text(deadline),
        "scheduleSha256": schedule_digest,
    }
    journal = destination.with_suffix(".commit")
    recovery = destination.with_suffix(".unknown.json")
    if recovery.exists() or recovery.is_symlink():
        prior, _ = existing_slot_record(recovery, record)
        require(prior["outcome"] == "UNKNOWN", "INVALID_EXISTING_SLOT_RECORD")
        # A file fsynced before its link may have survived an interruption before directory sync.
        os.fsync(directory)
        return prior, True

    def unknown(reason):
        handoff = {**record, "runId": run_id, "outcome": "UNKNOWN", "reason": reason,
                   "recordedAtUtc": utc_text(datetime.now(UTC))}
        write_handoff(recovery, handoff, directory_fd=directory)
        return handoff, False

    if any(path.exists() or path.is_symlink() for path in (destination, journal)):
        try:
            require(journal.is_file() and not journal.is_symlink(), "SLOT_COMMIT_UNVERIFIED")
            with journal.open("rb") as source:
                prior, committed_at, clock = committed_slot_record(destination, source, record, deadline)

                def verify_reuse():
                    return verify_prepared(
                        prior, committed_at, clock, locations_identity=args.locations_sha,
                        read_ledger=lambda *pins: read_reuse_ledger(args, *pins),
                    )

                # Sync a surviving frame only after its checks pass, then verify again before reuse.
                verify_reuse()
                os.fsync(source.fileno())
                os.fsync(directory)
                verify_reuse()
        except PlanError as error:
            if args.reconcile_slot is not None and error.reason in (
                "SLOT_PREPARATION_DEADLINE_EXCEEDED", "SLOT_CLOCK_BOOT_CHANGED", "SLOT_CLOCK_ORDER_INVALID",
            ):
                raise
            return unknown(error.reason)
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError):
            return unknown("SLOT_REUSE_HISTORY_UNVERIFIED")
        return prior, True

    require(now >= start, "SLOT_NOT_DUE")
    if args.reconcile_slot is not None:
        return unknown("SLOT_PREPARATION_MISSED")

    try:
        require(datetime.now(UTC) < deadline, "SLOT_PREPARATION_DEADLINE_EXCEEDED")
        require(
            not args.extra_arguments and all(getattr(args, key) for key in SLOT_INPUTS)
            and all(matches(SHA256, value) for value in (
                args.reference_sha, args.shadow_seal_sha, args.locations_sha,
            )),
            "MISSING_OR_INVALID_SLOT_EVIDENCE_ARGUMENTS",
        )
        args.day_index = checked_day_index(args.day_index)
        files, gate, bound_inputs = bind_slot_ledger(args)
        decision = slot_decision(args, slot, deadline, gate, bound_inputs)
        ledger_pin = {"canonicalLedgerSha256": decision["evidence"]["ledgerSha256"]}
        clock = commit_clock(anchor)
        inputs, _, gate_binding = bound_inputs

        with files.verify(args, gate, bound_inputs, ledger_pin, check_on_exit=False) as verify_snapshot:
            observed = utc_stamp(decision["historyObservedAtUtc"])
            require(start <= observed, "SLOT_CLOCK_ORDER_INVALID")
            recorded = check_slot_clock(anchor, deadline, observed)
            require(recorded < deadline, "SLOT_PREPARATION_DEADLINE_EXCEEDED")
            handoff = {**record, **decision, "runId": run_id, "recordedAtUtc": utc_text(recorded)}
            receipt_digest = write_handoff(destination, handoff, directory_fd=directory)
            commit = commit_binding(record, receipt_digest, ledger_pin["canonicalLedgerSha256"], clock)

            def read_bound_ledger(_locations, locator, _digest):
                require(ledger_locator_sha(inputs) == locator, "SLOT_LOCATIONS_BINDING_MISMATCH")
                require(sha256(destination.read_bytes()).hexdigest() == receipt_digest,
                        "HANDOFF_READBACK_MISMATCH")
                return verify_snapshot(rehash_ledger=True)

            def check_commit_boundary(committed_at=recorded):
                return verify_prepared(
                    handoff, committed_at, clock, locations_identity=gate_binding["locationsSha256"],
                    read_ledger=read_bound_ledger,
                )

            @contextmanager
            def before_commit():
                yield
                check_commit_boundary()

            binding_digest = write_handoff(journal, commit, validation=before_commit, directory_fd=directory)
            committed_at = append_commit_completion(journal, binding_digest, check_commit_boundary)
            with journal.open("rb") as source:
                durable, frame_time, frame_clock = committed_slot_record(destination, source, record, deadline)
            require((durable, frame_time, frame_clock) == (handoff, committed_at, clock), "SLOT_COMMIT_UNVERIFIED")
            check_commit_boundary(frame_time)
    except PlanError as error:
        return unknown(error.reason.split()[0])
    except (Rejected, ValueError, OSError, KeyError, IndexError, TypeError, AttributeError, RuntimeError):
        return unknown("INPUT_OR_HISTORY_UNVERIFIED")
    return handoff, False


def run_slot(args):
    import fcntl

    run_id = uuid4().hex
    event = {
        "event": "nightly_slot_preparation",
        "runId": run_id,
        "status": "NEVER_POST",
        "submissionAttempts": 0,
    }
    try:
        scheduled = args.reconcile_slot or args.prepare_slot
        require(scheduled and args.output, "INVALID_UTC_SLOT_DESTINATION")
        stamp = utc_stamp(scheduled)
        slot = event["slotUtc"] = utc_text(stamp)
        require(not args.override_deadline, "CALLER_SLOT_DEADLINE_UNSUPPORTED")
        windows, schedule_digest = scheduled_windows(stamp)
        require(slot in windows, "SLOT_NOT_IN_TIMER_SCHEDULE")
        args.scheduled_slots = tuple(windows)
        deadline = windows[slot]
        output = args.output.resolve(strict=True)
        require(
            output.is_dir() and not any((parent / ".git").exists() for parent in (output, *output.parents)),
            "PRIVATE_SLOT_RECORD_DIRECTORY_REQUIRED",
        )
        destination = output / f"{slot.replace(':', '')}.json"
        directory = os.open(output, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            record, reused = write_slot_record(args, destination, directory, slot, deadline, schedule_digest, run_id)
        finally:
            os.close(directory)
        event.update(outcome=record["outcome"], reason=record.get("reason"), reused=reused)
    except PlanError as error:
        event.update(outcome="UNKNOWN", reason=error.reason)
    except BlockingIOError:
        event.update(outcome="UNKNOWN", reason="SLOT_PREPARATION_IN_PROGRESS")
    except (ValueError, OSError):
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
    parser.add_argument("--day-index", default=0, nargs="?")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--prepare-slot", metavar="SLOT_UTC")
    action.add_argument("--reconcile-slot", metavar="SLOT_UTC")
    args, args_extras = parser.parse_known_args()
    for key in SLOT_INPUTS:
        if getattr(args, key) and not key.endswith("_sha"):
            setattr(args, key, Path(getattr(args, key)))
    if any(value is not None for value in (
        args.prepare_slot, args.reconcile_slot, args.shadow_day, args.shadow_seal_sha,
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
