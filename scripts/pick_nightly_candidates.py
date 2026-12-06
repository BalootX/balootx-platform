"""Fetch the public nightly pool or select two days of NEVER_POST candidates."""

import argparse
from collections import Counter
from datetime import UTC, datetime, timedelta
from errno import EEXIST, ENOTEMPTY
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit, urlunsplit

from baloot_platform.research.calibration.score import engine_interest_rank_key_v1
from baloot_platform.research.lesson_tags import PublicPlayMechanism
from baloot_platform.research.slot_sequencer import (
    PlanError,
    SLOT_COUNT,
    load_gate,
    load_portable_gate,
    pinned_bytes,
    require,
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


def require_approved_dispatch(run, *, run_id, actor_id, main):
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
        and run.get("head_branch") == "main",
        "PUBLIC_POOL_DISPATCH_SOURCE_INVALID",
    )
    require(run.get("head_sha") == main, "PUBLIC_POOL_NOT_CURRENT_MAIN")
    require(
        run.get("status") == "completed" and run.get("conclusion") == "success",
        "PUBLIC_POOL_DISPATCH_UNSUCCESSFUL",
    )


def download_dispatch_pool(repo, output, run_id, policy, now):
    endpoint = f"repos/{PUBLIC_REPO}/actions/runs/{run_id}"
    run = json.loads(gh("api", "--hostname", PUBLIC_HOST, endpoint))
    main = render_kickoff.public_main_head(policy)
    actor_id = policy.get("nightlyDispatchActorId")
    require(type(actor_id) is int and actor_id > 0, "PUBLIC_POOL_DISPATCH_ACTOR_UNCONFIGURED")
    require_approved_dispatch(run, run_id=run_id, actor_id=actor_id, main=main)
    created = run["created_at"]
    require(
        timedelta() <= now - datetime.fromisoformat(created) <= MAXIMUM_POOL_AGE,
        "PUBLIC_POOL_DISPATCH_STALE",
    )
    download_run_artifact(repo, output, run_id)
    current = json.loads(gh("api", "--hostname", PUBLIC_HOST, endpoint))
    require_approved_dispatch(current, run_id=run_id, actor_id=actor_id, main=main)
    require(
        (current["run_attempt"], current["created_at"]) == (run["run_attempt"], created),
        "PUBLIC_POOL_DISPATCH_CHANGED",
    )
    return {"databaseId": run_id, "headSha": run["head_sha"], "createdAt": created}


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
        require(run["headSha"] == main, "PUBLIC_POOL_NOT_CURRENT_MAIN")
        timeout = policy["gitTimeoutSeconds"]["local"]
        try:
            tree = render_kickoff.git(checkout, "rev-parse", "--verify", f"{main}^{{tree}}", timeout=timeout)
        except ValueError as exc:
            raise PlanError("PUBLIC_POOL_PICKUP_CHECKOUT_STALE") from exc
        try:
            render_kickoff.verify_public_authority(checkout, main, Path(__file__).resolve(), timeout=timeout)
        except ValueError as exc:
            raise PlanError("PUBLIC_POOL_PICKUP_AUTHORITY_STALE") from exc
        write_handoff(bundle / PUBLIC_SOURCE, {
            "runId": run["databaseId"],
            "runCreatedAt": run["createdAt"],
            "mainHead": main,
            "mainTree": tree,
            "checkedAt": checked_at.isoformat(timespec="seconds"),
            "poolSealSha256": sha256((pool / SEAL).read_bytes()).hexdigest(),
        })
        bundle.rename(output)


def verify_public_source(path, index, seal, now):
    record = render_kickoff.read_object(path, "public pool source record")
    require(
        record.keys() == {"runId", "runCreatedAt", "mainHead", "mainTree", "checkedAt", "poolSealSha256"}
        and type(record["runId"]) is int
        and type(index["runId"]) is int
        and all(
            isinstance(record[key], str) and render_kickoff.SOURCE_SHA.fullmatch(record[key])
            for key in ("mainHead", "mainTree")
        ),
        "PUBLIC_POOL_SOURCE_RECORD_INVALID",
    )
    require(
        (record["runId"], record["mainHead"], record["mainTree"], record["poolSealSha256"])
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


def verified_pool(directory, run=None):
    seal = (directory / SEAL).read_bytes()
    paths = set()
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
        member = directory / path
        require(
            member.resolve().is_relative_to(directory.resolve()), "INVALID_POOL_PATH"
        )
        require(
            not member.is_symlink() and notice._sha256(member) == digest,
            "POOL_HASH_MISMATCH",
        )
        paths.add(path)
    require(
        paths
        == {
            p.relative_to(directory).as_posix()
            for p in directory.rglob("*")
            if p.is_file() and p != directory / SEAL
        }
        and INDEX in paths,
        "POOL_SEAL_COVERAGE_MISMATCH",
    )
    index = json.loads((directory / INDEX).read_bytes())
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


def select(gate, rows, captions, live):
    known, recent_captions, _, forbidden, chronology, _ = live
    latest, _ = gate.variety_windows(chronology)
    eligible = []
    raw_mechanisms = Counter()
    score_rejected = Counter()
    eligible_mechanisms = Counter()
    history_rejected = 0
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

    previous = latest[-1]["mechanism"]
    picks = []
    for slot_index, caption in enumerate(captions[:PICKS], start=1):
        candidates = [item for item in eligible if item[2]["mechanism"] != previous]
        if not candidates:
            raise hold("INSUFFICIENT_DIVERSE_CANDIDATES", slot_index)
        # Prefer the most supplied eligible mechanism to leave alternatives
        # for the remaining picks. Score breaks ties within equal supply.
        _, row, opener = choice = min(
            candidates,
            key=lambda item: (
                -sum(
                    other[2]["mechanism"] == item[2]["mechanism"] for other in eligible
                ),
                item[0],
            ),
        )
        eligible.remove(choice)
        picks.append(
            {
                "id": row["id"],
                "mechanism": opener["mechanism"],
                "captionSha256": caption,
            }
        )
        previous = opener["mechanism"]

    fallbacks = [
        {"id": row["id"], "mechanism": opener["mechanism"]}
        for _, row, opener in eligible
    ]
    if len(fallbacks) < 2 or len({item["mechanism"] for item in fallbacks}) < 2:
        raise hold("INSUFFICIENT_DISTINCT_FALLBACKS")
    return [picks[:SLOT_COUNT], picks[SLOT_COUNT:]], fallbacks


def load_nightly_gate(args):
    if args.locations is None:
        return load_gate(args.gate, args.policy), None
    pins = render_kickoff.load_policy().get("offlineGate")
    require(pins is not None, "OFFLINE_GATE_UNCONFIGURED")
    return load_portable_gate(args, pins)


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
