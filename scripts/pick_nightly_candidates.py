"""Fetch the public nightly pool or select two days of NEVER_POST candidates."""

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from errno import EEXIST, ENOTEMPTY
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
from stat import S_ISREG
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

from baloot_platform.research.calibration.score import engine_interest_rank_key_v1
from baloot_platform.research.lesson_tags import PublicPlayMechanism
from baloot_platform.research.slot_sequencer import (
    PlanError,
    SLOT_COUNT,
    file_stamp,
    load_gate,
    load_portable_gate,
    open_canonical,
    pinned_bytes,
    require,
    simulated_post,
    write_handoff,
)
from baloot_platform.video.media_validation import EncodedLoudnessError

from scripts import render_kickoff
from scripts.nightly_candidates import (
    CANDIDATE_ID,
    MINIMUM_POOL_SIZE,
    notice,
    verified_candidate_media,
)


ARTIFACT = "nightly-synthetic-candidates"
WORKFLOW = "nightly-candidates.yml"
PUBLIC_HOST = "github.com"
PUBLIC_REPO = "BalootX/balootx-platform"
SEAL = "SHA256SUMS.txt"
INDEX = "candidate-index.json"
MAX_SEALED_MEMBER_BYTES = 256 * 1024 * 1024
MAX_SEALED_MANIFEST_BYTES = 16 * 1024 * 1024
PUBLIC_SOURCE = "public-source.json"
PICKS = 2 * SLOT_COUNT
MAXIMUM_POOL_AGE = timedelta(hours=36)


def gh(*args, timeout=30):
    # An explicit PC-local credential avoids falling back to a user's CLI login.
    require(bool(os.environ.get("GH_TOKEN")), "ARTIFACT_READ_CREDENTIAL_REQUIRED")
    result = subprocess.run(
        ["gh", *args],
        capture_output=True,
        check=True,
        timeout=timeout,
    )
    return result.stdout


def download_pool(repo, output, now):
    runs = json.loads(
        gh(
            "run",
            "list",
            "--repo",
            repo,
            "--workflow",
            WORKFLOW,
            "--branch",
            "main",
            "--event",
            "schedule",
            "--status",
            "success",
            "--limit",
            "1",
            "--json",
            "databaseId,headSha,createdAt",
        )
    )
    require(len(runs) == 1, "SCHEDULED_POOL_UNAVAILABLE")
    run = runs[0]
    require(
        timedelta()
        <= now - datetime.fromisoformat(run["createdAt"])
        <= MAXIMUM_POOL_AGE,
        "SCHEDULED_POOL_STALE",
    )
    download_run_artifact(repo, output, run["databaseId"])
    return run


def download_run_artifact(repo, output, run_id):
    gh(
        "run",
        "download",
        str(run_id),
        "--repo",
        repo,
        "--name",
        ARTIFACT,
        "--dir",
        str(output),
        timeout=180,
    )


def require_approved_dispatch(run, *, run_id, actor_id):
    require(
        isinstance(run, dict) and type(run.get("id")) is int and run["id"] == run_id,
        "PUBLIC_POOL_DISPATCH_SOURCE_INVALID",
    )
    attempt = run.get("run_attempt")
    require(type(attempt) is int and attempt > 0, "PUBLIC_POOL_DISPATCH_ATTEMPT_INVALID")
    actor = run.get("triggering_actor")
    require(
        isinstance(actor, dict)
        and actor.get("type") == "Bot"
        and type(actor.get("id")) is int
        and actor["id"] == actor_id,
        "PUBLIC_POOL_DISPATCH_ACTOR_INVALID",
    )
    require(
        run.get("event") == "workflow_dispatch"
        and run.get("path") == f".github/workflows/{WORKFLOW}"
        and run.get("head_branch") == "main"
        and valid_source_sha(run.get("head_sha")),
        "PUBLIC_POOL_DISPATCH_SOURCE_INVALID",
    )
    require(
        run.get("status") == "completed" and run.get("conclusion") == "success",
        "PUBLIC_POOL_DISPATCH_UNSUCCESSFUL",
    )


def download_dispatch_pool(repo, output, run_id, policy, now):
    endpoint = f"repos/{PUBLIC_REPO}/actions/runs/{run_id}"
    run = json.loads(gh("api", "--hostname", PUBLIC_HOST, endpoint))
    actor_id = policy.get("nightlyDispatchActorId")
    require(type(actor_id) is int and actor_id > 0, "PUBLIC_POOL_DISPATCH_ACTOR_UNCONFIGURED")
    require_approved_dispatch(run, run_id=run_id, actor_id=actor_id)
    created = run["created_at"]
    require(
        timedelta() <= now - datetime.fromisoformat(created) <= MAXIMUM_POOL_AGE,
        "PUBLIC_POOL_DISPATCH_STALE",
    )
    download_run_artifact(repo, output, run_id)
    current = json.loads(gh("api", "--hostname", PUBLIC_HOST, endpoint))
    require_approved_dispatch(current, run_id=run_id, actor_id=actor_id)
    require(
        (current["run_attempt"], current["created_at"], current["head_sha"])
        == (run["run_attempt"], created, run["head_sha"]),
        "PUBLIC_POOL_DISPATCH_CHANGED",
    )
    return {"databaseId": run_id, "headSha": run["head_sha"], "createdAt": created}


def valid_source_sha(value):
    return isinstance(value, str) and render_kickoff.SOURCE_SHA.fullmatch(value) is not None


def verify_public_pool_history(checkout, source, main, policy):
    """Return the producer tree after checking every intervening main commit."""
    def hold(detail):
        return PlanError("PUBLIC_POOL_NOT_CURRENT_MAIN", public_source_history=detail)

    def git(*args):
        return render_kickoff.git(checkout, *args, timeout=policy["gitTimeoutSeconds"]["local"])

    try:
        if git("rev-parse", "--is-shallow-repository") != "false":
            raise hold("UNAVAILABLE")
        tree = git("rev-parse", "--verify", f"{source}^{{tree}}")
        if not valid_source_sha(tree):
            raise hold("UNAVAILABLE")
        history = git("rev-list", "--reverse", "--parents", f"{source}..{main}").splitlines()
        parent = source
        for row in history:
            commits = row.split()
            if len(commits) != 2 or commits[1] != parent or not valid_source_sha(commits[0]):
                raise hold("NONLINEAR_OR_NOT_ANCESTOR")
            parent = commits[0]
        if parent != main:
            raise hold("NONLINEAR_OR_NOT_ANCESTOR")

        exclusions = policy["nightlyExcludedPaths"]
        for row in history:
            child, parent = row.split()
            changes = git(
                "diff-tree", "-r", "--no-commit-id", "--name-status", "-z", "--no-renames",
                "--no-relative", "--ignore-submodules=none", parent, child, "--",
            )
            if not changes:
                continue
            fields = changes.removesuffix("\0").split("\0")
            if not changes.endswith("\0") or len(fields) % 2:
                raise hold("UNAVAILABLE")
            for change, name in zip(fields[::2], fields[1::2], strict=True):
                if not all(part not in {"", ".", ".."} for part in name.split("/")):
                    raise hold("UNAVAILABLE")
                if change not in ("M", "D") or not render_kickoff.source_path_is_excluded(name, exclusions):
                    raise hold("PRODUCING_PATH_CHANGED")
    except ValueError as error:
        raise hold("UNAVAILABLE") from error
    return tree


def fetch_public_pool(output, *, dispatch_run_id=None):
    output = output.resolve()
    checkout = render_kickoff.TRUSTED_ROOT
    require(not output.is_relative_to(checkout.resolve()), "PUBLIC_POOL_OUTPUT_OUTSIDE_CHECKOUT_REQUIRED")
    require(not output.exists(), "PUBLIC_POOL_OUTPUT_ALREADY_EXISTS")
    policy = render_kickoff.load_policy()
    remote = urlunsplit(("https", PUBLIC_HOST, f"/{PUBLIC_REPO}.git", "", ""))
    require(
        (policy["publicRemote"], policy["mainRef"]) == (remote, "refs/heads/main"),
        "PUBLIC_POOL_PICKUP_SOURCE_INVALID",
    )
    with TemporaryDirectory(prefix=".public-pool-", dir=output.parent) as temporary:
        bundle = Path(temporary) / "handoff"
        bundle.mkdir()
        pool = bundle / "pool"
        repo = f"{PUBLIC_HOST}/{PUBLIC_REPO}"
        now = datetime.now(UTC)
        if dispatch_run_id is None:
            run = download_pool(repo, pool, now)
        else:
            run = download_dispatch_pool(repo, pool, dispatch_run_id, policy, now)
        main = render_kickoff.public_main_head(policy)
        checked_at = datetime.now(UTC)
        source = run.get("headSha")
        require(valid_source_sha(source), "PUBLIC_POOL_NOT_CURRENT_MAIN")
        timeout = policy["gitTimeoutSeconds"]["local"]
        try:
            tree = render_kickoff.git(checkout, "rev-parse", "--verify", f"{main}^{{tree}}", timeout=timeout)
        except ValueError as exc:
            raise PlanError("PUBLIC_POOL_PICKUP_CHECKOUT_STALE") from exc
        try:
            render_kickoff.verify_public_authority(checkout, main, Path(__file__).resolve(), timeout=timeout)
        except ValueError as exc:
            raise PlanError("PUBLIC_POOL_PICKUP_AUTHORITY_STALE") from exc
        record = {
            "runId": run["databaseId"],
            "runCreatedAt": run["createdAt"],
            "mainHead": main,
            "mainTree": tree,
            "checkedAt": checked_at.isoformat(timespec="seconds"),
            "poolSealSha256": sha256((pool / SEAL).read_bytes()).hexdigest(),
        }
        if source != main:
            record.update(
                schemaVersion=2,
                sourceCommit=source,
                sourceTree=verify_public_pool_history(checkout, source, main, policy),
            )
        write_handoff(bundle / PUBLIC_SOURCE, record)
        bundle.rename(output)


def verify_public_source(path, index, seal, now):
    record = render_kickoff.read_object(path, "public pool source record")
    keys = {"runId", "runCreatedAt", "mainHead", "mainTree", "checkedAt", "poolSealSha256"}
    source_fields = ("mainHead", "mainTree")
    if record.keys() != keys:
        source_fields = ("sourceCommit", "sourceTree")
        require(
            record.keys() == keys.union(source_fields, {"schemaVersion"})
            and type(record["schemaVersion"]) is int
            and record["schemaVersion"] == 2
            and record["sourceCommit"] != record["mainHead"],
            "PUBLIC_POOL_SOURCE_RECORD_INVALID",
        )
    require(
        type(record["runId"]) is int
        and type(index["runId"]) is int
        and all(valid_source_sha(record[key]) for key in {"mainHead", "mainTree", *source_fields}),
        "PUBLIC_POOL_SOURCE_RECORD_INVALID",
    )
    require(
        (record["runId"], record[source_fields[0]], record[source_fields[1]], record["poolSealSha256"])
        == (index["runId"], index["sourceCommit"], index["sourceTree"], seal),
        "PUBLIC_POOL_SOURCE_MISMATCH",
    )
    checked_at = datetime.fromisoformat(record["checkedAt"])
    run_created_at = datetime.fromisoformat(record["runCreatedAt"])
    max_age = timedelta(seconds=render_kickoff.load_policy()["maxReceiptAgeSeconds"])
    require(
        run_created_at <= checked_at <= now
        and now - checked_at <= max_age and now - run_created_at <= MAXIMUM_POOL_AGE,
        "PUBLIC_POOL_SOURCE_STALE",
    )


@contextmanager
def open_sealed_member(path, reason, maximum_bytes):
    try:
        with open_canonical(path, require_nofollow=True, buffering=0) as source:
            info = os.fstat(source.fileno())
            require(S_ISREG(info.st_mode) and 0 <= info.st_size <= maximum_bytes, reason)
            yield source, info.st_size
            require(file_stamp(os.fstat(source.fileno())) == file_stamp(info)
                    == file_stamp(path.stat(follow_symlinks=False)), reason)
    except OSError as error:
        raise PlanError(reason) from error


def read_sealed_manifest(directory, name, reason, expected=None):
    with open_sealed_member(directory.resolve(strict=True) / name, reason, MAX_SEALED_MANIFEST_BYTES) as (source, size):
        raw = source.read(size + 1)
        require(len(raw) == size and (expected is None or sha256(raw).hexdigest() == expected), reason)
    return raw


def verified_seal(directory, seal):
    directory = directory.resolve(strict=True)
    require(len(seal) <= MAX_SEALED_MANIFEST_BYTES, "INVALID_POOL_SEAL")
    paths = {}
    for line in seal.decode("ascii").splitlines():
        digest, path = line.split("  ", 1)
        parts = PurePosixPath(path).parts
        require(
            re.fullmatch("[0-9a-f]{64}", digest)
            and path == "/".join(parts)
            and all(
                re.fullmatch(r"[a-zA-Z0-9_.-]+", part) and part not in {".", ".."}
                for part in parts
            )
            and path not in paths
            and path != SEAL,
            "INVALID_POOL_SEAL",
        )
        reason = "POOL_HASH_MISMATCH"
        hashed = sha256()
        with open_sealed_member(directory / path, reason, MAX_SEALED_MEMBER_BYTES) as (source, remaining):
            while remaining:
                block = source.read(min(remaining, 1024 * 1024))
                require(block, reason)
                hashed.update(block)
                remaining -= len(block)
            require(not source.read(1) and hashed.hexdigest() == digest, reason)
        paths[path] = digest
    require(
        paths.keys()
        == {
            p.relative_to(directory).as_posix()
            for p in directory.rglob("*")
            if p.is_file() and p != directory / SEAL
        },
        "POOL_SEAL_COVERAGE_MISMATCH",
    )
    return paths


def verified_pool(directory, run=None):
    seal = read_sealed_manifest(directory, SEAL, "INVALID_POOL_SEAL")
    paths = verified_seal(directory, seal)
    require(INDEX in paths, "POOL_SEAL_COVERAGE_MISMATCH")
    index = json.loads(read_sealed_manifest(directory, INDEX, "POOL_HASH_MISMATCH", paths[INDEX]))
    require(
        index["schemaVersion"] == 1
        and index["status"] == "NEVER_POST"
        and index["postingAuthorized"] is False
        and index["synthetic"] is True
        and (
            run is None
            or (index["runId"], index["sourceCommit"])
            == (run["databaseId"], run["headSha"])
        ),
        "POOL_RUN_BINDING_MISMATCH",
    )
    rows = index["candidates"]
    ids = [row["id"] for row in rows]
    require(
        len(ids) >= MINIMUM_POOL_SIZE
        and ids == index["qualified"]
        and len(ids) == len(set(ids))
        and all(
            CANDIDATE_ID.fullmatch(row["id"])
            and row["status"] == "passed"
            for row in rows
        ),
        "POOL_CANDIDATE_BINDING_MISMATCH",
    )
    for row in rows:
        try:
            verified_candidate_media(directory / row["id"], row)
        except EncodedLoudnessError as exc:
            raise PlanError(f"POOL_CANDIDATE_MEDIA_INVALID {row['id']} {exc.code}") from exc
        except (OSError, ValueError) as exc:
            raise PlanError(f"POOL_CANDIDATE_MEDIA_INVALID {row['id']}") from exc
    return index, sha256(seal).hexdigest()


def verify_handoff(
    path, pick, ledger_digest, caption_pool_digest, *,
    day_indices, expected=None, gate_binding=None,
):
    require(
        pick["schemaVersion"] == 1
        and pick["status"] == "NEVER_POST"
        and pick["postingAuthorized"] is False
        and pick["ledgerSha256"] == ledger_digest
        and pick["captionPoolSha256"] == caption_pool_digest
        and pick.get("gateBinding") == gate_binding,
        "SHADOW_PICK_BINDING_MISMATCH",
    )
    pool = path.parent / pick["pool"]
    index, seal = verified_pool(pool)
    require(
        (pick["poolSealSha256"], pick["runId"], pick["sourceCommit"])
        == (seal, index["runId"], index["sourceCommit"]),
        "SHADOW_POOL_BINDING_MISMATCH",
    )
    candidates = {row["id"]: row for row in index["candidates"]}
    for day_index in day_indices:
        primaries, reserves = pick["days"][day_index], pick["fallbacks"]
        choices = primaries + reserves
        require(
            len(primaries) == SLOT_COUNT
            and len(reserves) >= 2
            and len({row["id"] for row in choices}) == len(choices)
            and all(
                row["mechanism"] == candidates[row["id"]]["scoreInputs"]["mechanism"]
                for row in choices
            )
            and all(
                re.fullmatch(r"[0-9a-f]{64}", row["captionSha256"]) for row in primaries
            ),
            "INVALID_SHADOW_PICK",
        )
    if expected is not None:
        # The verified seal identifies the pool even if it came from a different path.
        require(
            all(pick[key] == value for key, value in expected.items() if key != "pool"),
            "PRIVATE_PICK_DIFFERS_FROM_CURRENT_SELECTION",
        )
    return pool, index, candidates


def caption_options(gate, pool, private, recent_captions):
    available = []
    for row in pool["captions"]:
        if row["sha256"] in recent_captions or gate.check_caption(
            row["text"], private, pool
        ):
            continue
        available.append(row["sha256"])
    require(len(set(available)) >= PICKS, "INSUFFICIENT_APPROVED_CAPTIONS")
    return available


def history(gate, ledger, now, inputs):
    records = ledger["records"]
    known = [row for row in records if row["status"] in gate.POST_STATUSES]
    accounts = {
        urlsplit(row["url"]).path.split("/")[1].removeprefix("@")
        for row in known
        if row["platform"] == "TikTok" and row["status"] == gate.CONFIRMED
    }
    require(len(accounts) == 1, "CANONICAL_HISTORY_ACCOUNT_AMBIGUOUS")
    binding = {
        "account": accounts.pop(),
        "knownMinimumIds": [row["id"] for row in known],
    }
    return gate.history(ledger, binding, now, inputs)


def candidate_binding(row, caption_sha):
    measures = row["scoreInputs"]
    return {
        **measures,
        "opener": {
            "mechanism": measures["mechanism"],
            "family": measures["scenarioFamily"],
            "sha256": measures["visibleOpenerSha256"],
        },
        "deal": row["id"],
        "mediaSha256": row["video"]["sha256"],
        "captionSha256": caption_sha,
    }


_DATETIME = datetime


def _projection_slots(chronology):
    stamps = [
        stamp
        for entry in chronology
        if isinstance(entry, tuple) and len(entry) >= 2
        for stamp in entry[:2]
        if isinstance(stamp, _DATETIME)
    ]
    anchor = max(stamps, default=_DATETIME(2026, 1, 1, tzinfo=UTC))
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=UTC)
    anchor = anchor.astimezone(UTC)
    first_day = (anchor + timedelta(days=1)).replace(
        hour=9, minute=0, second=0, microsecond=0
    )
    slots = []
    for index in range(PICKS):
        day, offset = divmod(index, SLOT_COUNT)
        stamp = first_day + timedelta(days=day, hours=3 * offset)
        slots.append((stamp, stamp.isoformat().replace("+00:00", "Z")))
    return slots


def _simulated_ids(known):
    known_ids = {row.get("id") for row in known if isinstance(row, dict)}
    ids = []
    next_id = 9 * 10**18
    while len(ids) < PICKS:
        post_id = str(next_id)
        if post_id not in known_ids:
            ids.append(post_id)
        next_id += 1
    return ids


def _projected_post(gate, row, caption, slot_utc, post_id):
    binding = {
        **candidate_binding(row, caption),
        "account": "shadow",
        "slotUtc": slot_utc,
    }
    route = SimpleNamespace(binding=binding, mechanism=binding["opener"]["mechanism"])
    return simulated_post(gate, route, post_id)


def _projected_state(gate, known, recent_captions, chronology, prior):
    simulated = [post for _, post in prior]
    actual = [*known, *simulated]
    projected = [*chronology, *((stamp, stamp, post) for stamp, post in prior)]
    latest, _ = gate.variety_windows(projected)
    used = set(recent_captions) | {post["captionSha256"] for post in simulated}
    return actual, used, latest, projected


def _evaluate_projected(gate, state, forbidden, row, caption):
    actual, used, latest, projected = state
    binding = candidate_binding(row, caption)
    reasons, variety = gate.check_history(
        actual, used, latest, forbidden, binding, projected
    )
    card = row["scorecard"]
    parts = {**card["parts"], "V": float(variety)}
    base = sum(value for key, value in parts.items() if key != "V")
    if reasons or gate.check_score(base, variety, parts["D"], parts["S"]):
        return None
    return engine_interest_rank_key_v1({**card, "parts": parts})


def _can_complete_mechanisms(rem_slots, mech_counts, last_mech, *, require_fallbacks):
    total = sum(mech_counts.values())
    extra = 2 if require_fallbacks else 0
    if total < rem_slots + extra:
        return False
    margin = 1 if require_fallbacks else 0
    for mech, count in mech_counts.items():
        needed_other = (rem_slots + 1) // 2 if mech == last_mech else rem_slots // 2
        if total - count < needed_other + margin:
            return False
    return True


def _day_viable_reserves(
    gate,
    known,
    recent_captions,
    forbidden,
    chronology,
    base_prior,
    day_prior,
    candidates,
    unused_indices,
):
    prefix_states = [
        _projected_state(
            gate, known, recent_captions, chronology, base_prior + day_prior[:k]
        )
        for k in range(SLOT_COUNT)
    ]
    day_mechs = [post["mechanism"] for _, post in day_prior]
    day_captions = [post["captionSha256"] for _, post in day_prior]
    viable = []
    for idx in unused_indices:
        row, mech = candidates[idx]
        for k in range(SLOT_COUNT):
            state = prefix_states[k]
            if any(
                day_mechs[i] != mech
                and _evaluate_projected(gate, state, forbidden, row, day_captions[i])
                is not None
                for i in range(k, SLOT_COUNT)
            ):
                viable.append(idx)
                break
    return frozenset(viable)


def select(gate, rows, captions, live):
    require(len(captions) >= PICKS, "INSUFFICIENT_APPROVED_CAPTIONS")
    known, recent_captions, _, forbidden, chronology, _ = live
    latest, _ = gate.variety_windows(chronology)
    eligible = []
    raw_mechanisms = Counter()
    score_rejected = Counter()
    eligible_mechanisms = Counter()
    history_rejected = 0
    observed_varieties = set()
    for row in rows:
        binding = candidate_binding(row, captions[0])
        opener = binding["opener"]
        mechanism = opener["mechanism"]
        # Artifact mechanism labels are inputs. Report only vocabulary owned by
        # the classifier, even when an artifact contains some other value.
        label = (
            mechanism if type(mechanism) is str and mechanism in PublicPlayMechanism else "OTHER"
        )
        raw_mechanisms[label] += 1
        reasons, variety = gate.check_history(
            known,
            recent_captions,
            latest,
            forbidden,
            binding,
            chronology,
        )
        observed_varieties.add(float(variety))
        # Other positions may follow a different mechanism. The first pick
        # must differ from the latest observed post.
        if set(reasons) - {"CONSECUTIVE_MECHANISM"}:
            history_rejected += 1
            continue
        card = row["scorecard"]
        parts = {**card["parts"], "V": float(variety)}
        base = sum(value for key, value in parts.items() if key != "V")
        if gate.check_score(base, variety, parts["D"], parts["S"]):
            score_rejected[label] += 1
            continue
        rank = engine_interest_rank_key_v1({**card, "parts": parts})
        eligible.append((rank, row, opener))
        eligible_mechanisms[label] += 1
    eligible.sort(key=lambda item: item[0])

    def hold(reason, stop_slot_index=None):
        return PlanError(reason, selection_counts={
            "rawMechanisms": raw_mechanisms,
            "historyRejected": history_rejected,
            "scoreRejectedMechanisms": score_rejected,
            "eligibleMechanisms": eligible_mechanisms,
            "stopSlotIndex": stop_slot_index,
        })

    slot_captions = tuple(captions[:PICKS])
    slot_schedule = _projection_slots(chronology)
    sim_ids = _simulated_ids(known)
    candidates = [(row, opener["mechanism"]) for _, row, opener in eligible]
    n = len(candidates)
    all_indices = tuple(range(n))
    initial_last_mech = latest[-1]["mechanism"] if latest else None

    # Identify any shared conflict keys and Policy C score tiers so search
    # deduplicates interchangeable candidates without skipping distinct tiers.
    conflict_fields = ("exactStateId", "dealHash", "visibleOpenerSha256", "scenarioFamily")
    field_counts = {
        field: Counter(row["scoreInputs"].get(field) for row, _ in candidates)
        for field in conflict_fields
    }
    media_counts = Counter(row["video"]["sha256"] for row, _ in candidates)
    id_counts = Counter(row["id"] for row, _ in candidates)
    variety_probes = tuple(sorted({0.0, 7.5, 15.0} | observed_varieties))

    shared_conflicts = []
    buckets = []
    post_profiles = []
    for row, mech in candidates:
        inputs = row["scoreInputs"]
        conflicts = (
            *(
                inputs.get(field) if field_counts[field][inputs.get(field)] > 1 else None
                for field in conflict_fields
            ),
            row["video"]["sha256"] if media_counts[row["video"]["sha256"]] > 1 else None,
            row["id"] if id_counts[row["id"]] > 1 else None,
        )
        parts = row["scorecard"]["parts"]
        base = sum(value for key, value in parts.items() if key != "V")
        score_profile = tuple(
            bool(gate.check_score(base, probe, parts["D"], parts["S"]))
            for probe in variety_probes
        )
        cell = (inputs.get("contract"), inputs.get("trickBand"))
        shared_conflicts.append(conflicts)
        buckets.append((mech, cell, conflicts, score_profile))
        post_profiles.append((mech, cell, conflicts))

    def slot_representatives(slot_index, prior, remaining, day1_viable=None):
        state = _projected_state(gate, known, recent_captions, chronology, prior)
        caption = slot_captions[slot_index]
        supply = Counter(candidates[idx][1] for idx in remaining)
        passing = []
        for idx in remaining:
            rank = _evaluate_projected(gate, state, forbidden, candidates[idx][0], caption)
            if rank is not None:
                passing.append(((-supply[candidates[idx][1]], rank), idx))
        passing.sort(key=lambda item: item[0])
        seen_buckets = set()
        reps = []
        for _, idx in passing:
            bucket = (
                (buckets[idx], idx in day1_viable)
                if day1_viable is not None and slot_index >= SLOT_COUNT
                else buckets[idx]
            )
            if bucket not in seen_buckets:
                seen_buckets.add(bucket)
                reps.append(idx)
        return reps

    def make_prior_entry(slot_index, idx):
        stamp, slot_utc = slot_schedule[slot_index]
        post = _projected_post(
            gate, candidates[idx][0], slot_captions[slot_index], slot_utc, sim_ids[slot_index]
        )
        return stamp, post

    dead_states = set()

    def search_schedule(slot_index, picked, prior, remaining, day1_viable):
        rem_slots = PICKS - slot_index
        last_mech = prior[-1][1]["mechanism"] if prior else initial_last_mech
        mech_counts = Counter(candidates[idx][1] for idx in remaining)
        if not _can_complete_mechanisms(
            rem_slots, mech_counts, last_mech, require_fallbacks=True
        ):
            return None

        if slot_index == SLOT_COUNT:
            day1_viable = _day_viable_reserves(
                gate,
                known,
                recent_captions,
                forbidden,
                chronology,
                (),
                prior,
                candidates,
                remaining,
            )

        if slot_index >= SLOT_COUNT:
            viable_remaining = [idx for idx in remaining if idx in day1_viable]
            if len({candidates[idx][1] for idx in viable_remaining}) < 2:
                return None

        if slot_index == PICKS:
            day2_viable = _day_viable_reserves(
                gate,
                known,
                recent_captions,
                forbidden,
                chronology,
                prior[:SLOT_COUNT],
                prior[SLOT_COUNT:],
                candidates,
                viable_remaining,
            )
            viable = [idx for idx in viable_remaining if idx in day2_viable]
            if len(viable) >= 2 and len({candidates[idx][1] for idx in viable}) >= 2:
                return picked, viable
            return None

        used_conflicts = frozenset(
            shared_conflicts[idx] for idx in picked if any(shared_conflicts[idx])
        )
        if slot_index < SLOT_COUNT:
            tail = tuple(post_profiles[idx] for idx in picked)
            rem_key = frozenset(Counter(buckets[idx] for idx in remaining).items())
        else:
            tail_start = max(0, SLOT_COUNT - 3)
            tail = tuple(post_profiles[idx] for idx in picked[tail_start:])
            rem_key = frozenset(
                Counter((buckets[idx], idx in day1_viable) for idx in remaining).items()
            )
        state_key = (slot_index, tail, used_conflicts, rem_key)
        if state_key in dead_states:
            return None

        for idx in slot_representatives(slot_index, prior, remaining, day1_viable):
            next_prior = (*prior, make_prior_entry(slot_index, idx))
            next_remaining = tuple(other for other in remaining if other != idx)
            result = search_schedule(
                slot_index + 1,
                (*picked, idx),
                next_prior,
                next_remaining,
                day1_viable,
            )
            if result is not None:
                return result

        dead_states.add(state_key)
        return None

    solution = search_schedule(0, (), (), all_indices, frozenset())
    if solution is not None:
        picked_indices, fallback_indices = solution
        picks = [
            {
                "id": candidates[idx][0]["id"],
                "mechanism": candidates[idx][1],
                "captionSha256": slot_captions[slot_index],
            }
            for slot_index, idx in enumerate(picked_indices)
        ]
        fallbacks = [
            {"id": candidates[idx][0]["id"], "mechanism": candidates[idx][1]}
            for idx in fallback_indices
        ]
        return [picks[:SLOT_COUNT], picks[SLOT_COUNT:]], fallbacks

    depth_memo = {}

    def max_fillable(slot_index, picked, prior, remaining):
        if slot_index == PICKS:
            return 0
        used_conflicts = frozenset(
            shared_conflicts[idx] for idx in picked if any(shared_conflicts[idx])
        )
        tail = tuple(post_profiles[idx] for idx in picked[-3:])
        rem_key = frozenset(Counter(buckets[idx] for idx in remaining).items())
        key = (slot_index, tail, used_conflicts, rem_key)
        if key in depth_memo:
            return depth_memo[key]
        best = 0
        for idx in slot_representatives(slot_index, prior, remaining):
            next_prior = (*prior, make_prior_entry(slot_index, idx))
            next_remaining = tuple(other for other in remaining if other != idx)
            depth = 1 + max_fillable(
                slot_index + 1, (*picked, idx), next_prior, next_remaining
            )
            if depth > best:
                best = depth
                if slot_index + best == PICKS:
                    break
        depth_memo[key] = best
        return best

    best_depth = max_fillable(0, (), (), all_indices)
    if best_depth == PICKS:
        raise hold("INSUFFICIENT_DISTINCT_FALLBACKS")
    raise hold("INSUFFICIENT_DIVERSE_CANDIDATES", best_depth + 1)


def load_nightly_gate(args, *, input_files=None):
    if args.locations is None:
        return load_gate(args.gate, args.policy), None
    pins = render_kickoff.load_policy().get("offlineGate")
    require(pins is not None, "OFFLINE_GATE_UNCONFIGURED")
    return load_portable_gate(args, pins, input_files=input_files)


def nightly_gate_inputs(gate, ledger, bound_inputs):
    if bound_inputs is not None:
        return bound_inputs
    require(
        ledger.resolve() == gate.LEDGER.resolve(), "CANONICAL_LEDGER_PATH_REQUIRED"
    )
    return gate.Inputs(), gate.PRIVATE, None


def prepare(args, gate, *, bound_inputs=None):
    output = args.output.resolve()
    require(
        output.is_dir()
        and not any((parent / ".git").exists() for parent in (output, *output.parents))
        and not output.is_relative_to(args.policy.parent.resolve()),
        "PRIVATE_OUTPUT_DIRECTORY_REQUIRED",
    )
    now = datetime.now(UTC)
    inputs, private_path, gate_binding = nightly_gate_inputs(gate, args.ledger, bound_inputs)
    ledger_raw = args.ledger.read_bytes()
    ledger_digest = sha256(ledger_raw).hexdigest()
    live = history(gate, gate.parse(ledger_raw), now, inputs)
    pool = gate.parse(inputs.read(args.caption_pool, gate.CAPTION_POOL_SHA))
    private = gate.parse(inputs.read(private_path, gate.PRIVATE_SHA))
    captions = caption_options(gate, pool, private, live[1])
    with TemporaryDirectory(prefix=".nightly-pick-", dir=output) as temporary:
        artifact = Path(temporary) / "pool"
        if args.artifact is None:
            run = download_pool(args.repo, artifact, now)
        else:
            run, artifact = None, args.artifact.resolve()
        index, seal = verified_pool(artifact, run)
        if args.public_source_record is not None:
            verify_public_source(args.public_source_record, index, seal, now)
        elif run is None:
            try:
                render_kickoff.verify_source_freshness(
                    render_kickoff.TRUSTED_ROOT, index.get("sourceCommit"),
                    index.get("sourceTree"), render_kickoff.load_policy(), {},
                )
            except render_kickoff.RenderSourceTreeMismatch as exc:
                raise PlanError(
                    "MANUAL_POOL_SOURCE_TREE_MISMATCH: generate and seal a pool from current main"
                ) from exc
            except render_kickoff.RenderContentMismatch as exc:
                raise PlanError(
                    "MANUAL_POOL_STALE: generate and seal a pool from current main"
                ) from exc
            except ValueError as exc:
                raise PlanError(
                    "MANUAL_POOL_FRESHNESS_UNVERIFIED: update the checkout and restore access to public main before retrying"
                ) from exc
        days, fallbacks = select(gate, index["candidates"], captions, live)
        expected = {
            "schemaVersion": 1,
            "status": "NEVER_POST",
            "postingAuthorized": False,
            "runId": index["runId"],
            "sourceCommit": index["sourceCommit"],
            "pool": "pool" if run is not None else str(artifact),
            "poolSealSha256": seal,
            "ledgerSha256": ledger_digest,
            "captionPoolSha256": gate.CAPTION_POOL_SHA,
            "days": days,
            "fallbacks": fallbacks,
        }
        if gate_binding is not None:
            expected["gateBinding"] = gate_binding
        result = output / f"pick-{index['runId']}"
        pick_path = result / "candidate-pick.json"
        if not result.exists():
            complete = Path(temporary) / "complete"
            complete.mkdir()
            if run is not None:
                artifact.rename(complete / "pool")
            write_handoff(complete / pick_path.name, expected)
            pinned_bytes(args.ledger, ledger_digest, "LEDGER_CHANGED_DURING_PICK")
            try:
                complete.rename(result)
            except OSError as error:
                if error.errno not in (EEXIST, ENOTEMPTY):
                    raise
            else:
                return
        require(pick_path.is_file(), "PRIVATE_PICK_ALREADY_EXISTS")
        verify_handoff(
            pick_path,
            json.loads(pick_path.read_bytes()),
            ledger_digest,
            gate.CAPTION_POOL_SHA,
            day_indices=range(len(days)),
            expected=expected,
            gate_binding=gate_binding,
        )
        pinned_bytes(args.ledger, ledger_digest, "LEDGER_CHANGED_DURING_PICK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = ("ledger", "caption-pool", "gate", "policy", "output")
    for name in (*inputs, "artifact", "public-source-record", "fetch-public-pool"):
        parser.add_argument(f"--{name}", type=Path)
    parser.add_argument("--locations", type=Path)
    parser.add_argument("--locations-sha")
    parser.add_argument("--repo", default=PUBLIC_REPO)
    parser.add_argument("--dispatch-run-id", type=int)
    args = parser.parse_args()
    if args.dispatch_run_id is not None and (args.fetch_public_pool is None or args.dispatch_run_id < 1):
        parser.error("--dispatch-run-id requires --fetch-public-pool and a positive run ID")
    if (args.locations is None) != (args.locations_sha is None):
        parser.error("--locations and --locations-sha must be used together")
    private_inputs = [getattr(args, name.replace("-", "_")) for name in inputs]
    if args.fetch_public_pool is not None:
        if args.repo != PUBLIC_REPO:
            parser.error(f"--fetch-public-pool requires {PUBLIC_REPO}")
        if (
            any(private_inputs)
            or args.artifact is not None
            or args.public_source_record is not None
            or args.locations is not None
        ):
            parser.error("--fetch-public-pool cannot be combined with picker inputs")
    elif not all(private_inputs) or (args.public_source_record is not None and args.artifact is None):
        parser.error("picking requires --ledger, --caption-pool, --gate, --policy and --output; "
                     "--public-source-record also requires --artifact")
    elif args.locations is not None and args.public_source_record is None:
        parser.error("--locations requires --artifact and --public-source-record for offline picking")
    marker = "PUBLIC_POOL" if args.fetch_public_pool is not None else "NIGHTLY_PICK"
    try:
        if args.fetch_public_pool is not None:
            fetch_public_pool(args.fetch_public_pool, dispatch_run_id=args.dispatch_run_id)
        else:
            gate, bound_inputs = load_nightly_gate(args)
            prepare(args, gate, bound_inputs=bound_inputs)
    except PlanError as error:
        if history := error.details.get("public_source_history"):
            print(f"PUBLIC_POOL_SOURCE_HISTORY {history}", file=sys.stderr)
        if counts := error.details.get("selection_counts"):
            receipt = json.dumps(counts, sort_keys=True, separators=(",", ":"))
            print(f"NIGHTLY_PICK_HOLD_COUNTS {receipt}")
        print(f"{marker}_HELD {error.reason}")
        return 1
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        IndexError,
        subprocess.SubprocessError,
    ):
        # The local gate and downloader may include private values in exceptions.
        print(f"{marker}_HELD")
        return 1
    print(f"{marker}_READY")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
