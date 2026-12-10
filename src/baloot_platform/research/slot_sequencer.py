"""Plan four TikTok slots from trusted released inventory."""

import argparse
import json
import os
import re
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from errno import EINVAL
from fractions import Fraction
from hashlib import file_digest, sha256
from importlib.resources import files
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile, TemporaryDirectory
from types import ModuleType

from .calibration.score import engine_interest_rank_key_v1

GATE_SHA = "5af4fa770edea3f1fb18e8bc1f9f319cfbf7d1725a226ad34989449c6e300e22"
POLICY_SHA = "d060b4615d9d45cb44670ba94e03bf30292ca0549cea2d76c332c9a44cb108bb"
SLOT_COUNT = 4
TIKTOK_ORIGIN = "https://www.tiktok.com"
PRIVATE_HANDOFF_MODE = 0o600


class PlanError(Exception):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.reason = reason
        self.details = details


def require(condition, reason):
    if not condition:
        raise PlanError(reason)


def pinned_bytes(path, expected, reason):
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == expected, reason)
    return raw


def _load_gate_module(script, policy, gate_sha, policy_sha):
    script = script.resolve(strict=True)
    source = pinned_bytes(script, gate_sha, "GATE_SCRIPT_DIGEST_MISMATCH")
    pinned_bytes(policy, policy_sha, "GATE_POLICY_DIGEST_MISMATCH")
    # Use the checked bytes and avoid creating Python cache files in the gate installation.
    gate = ModuleType("approved_release_gate")
    gate.__file__ = str(script)
    exec(compile(source, "<approved release gate>", "exec"), gate.__dict__)
    return gate


def load_gate(script, policy):
    gate = _load_gate_module(script, policy, GATE_SHA, POLICY_SHA)
    require(gate.POLICY.resolve() == policy.resolve(), "GATE_POLICY_PATH_MISMATCH")
    return gate


def portable_gate_pins():
    from jsonschema import Draft202012Validator

    resources = files("baloot_platform").joinpath("resources", "scripts")
    policy = json.loads(resources.joinpath("render-kickoff.json").read_bytes())
    schema = json.loads(resources.joinpath("render-kickoff.schema.json").read_bytes())
    pins = policy.get("offlineGate")
    require(pins is not None, "OFFLINE_GATE_UNCONFIGURED")
    require(
        Draft202012Validator(schema["properties"]["offlineGate"]).is_valid(pins),
        "INVALID_OFFLINE_GATE_PINS",
    )
    return pins


def load_portable_gate(args, pins, *, input_files=None):
    gate = _load_gate_module(
        args.gate, args.policy, pins["gateSha256"], pins["policySha256"]
    )
    inputs = gate.Inputs() if input_files is None else input_files.gate_inputs(gate)
    if input_files is not None:
        input_files.pin(args.gate, pins["gateSha256"])
        input_files.pin(args.policy, pins["policySha256"])
    try:
        locations = gate.load_locations(args, inputs)
        ledger_path = gate.ledger_location(args, locations)
        if input_files is not None:
            manifest = gate.parse(inputs.read(args.locations, args.locations_sha))
            root_locator = args.locations.parent / gate.relative_path(
                manifest["archiveRoot"]
            )
            input_files.bind(root_locator, Path(locations["archiveRoot"]))
            input_files.resolve(root_locator)
            input_files.bind_ledger(args, inputs, ledger_path)
        policy = inputs.path(locations["policy"])
        captions = inputs.path(locations["captionPool"])
        private = inputs.path(locations["privateCaptionRules"])
    except gate.Reject as error:
        raise PlanError("INVALID_OFFLINE_GATE_LOCATIONS") from error
    require(policy == args.policy.resolve(strict=True), "GATE_POLICY_PATH_MISMATCH")
    require(
        captions == args.caption_pool.resolve(strict=True),
        "GATE_CAPTION_POOL_PATH_MISMATCH",
    )
    pinned_bytes(policy, pins["policySha256"], "GATE_POLICY_DIGEST_MISMATCH")
    binding = {
        "gateSha256": pins["gateSha256"],
        "policySha256": pins["policySha256"],
        "locationsSha256": args.locations_sha,
    }
    return gate, (inputs, private, binding)


class PlanningFiles:
    """Preserve the first checked locator and digest binding for each input."""

    def __init__(self):
        self.paths = {}
        self.digests = {}

    def bind(self, locator, resolved):
        require(
            self.paths.setdefault(locator, resolved) == resolved,
            "PLANNING_INPUT_PATH_CHANGED",
        )
        return resolved

    def resolve(self, locator):
        return self.bind(locator, locator.resolve(strict=True))

    def pin(self, path, digest):
        require(
            self.digests.setdefault(path, digest) == digest, "CONFLICTING_INPUT_PINS"
        )

    def bind_ledger(self, args, inputs, path):
        self.bind(args.ledger, path)
        self.resolve(args.ledger)
        require(
            inputs.path(inputs.locations["canonicalLedger"]) == path,
            "PLANNING_INPUT_PATH_CHANGED",
        )
        inputs.ledger_path = path

    def gate_inputs(self, gate):
        files = self

        class Inputs(gate.Inputs):
            def path(self, relative):
                target = super().path(relative)
                return files.bind(
                    Path(self.locations["archiveRoot"]) / relative, target
                )

            def local_path(self, path):
                return files.bind(Path(path), super().local_path(path))

            def read(self, path, expected=None, size=None):
                target = files.resolve(Path(path))
                if expected is not None:
                    files.pin(target, gate.sha(expected))
                # Keep each native read's observation separate from all earlier pins.
                reader = gate.Inputs()
                raw = reader.read(target, expected, size)
                key = target.as_posix()
                require(reader.hashes.keys() == {key}, "PLANNING_INPUT_PATH_CHANGED")
                files.pin(target, reader.hashes[key])
                files.resolve(target)
                return raw

        return Inputs()

    @contextmanager
    def verify(self, args, gate, bound_inputs, handoff, *, check_on_exit=True):
        inputs, _, binding = bound_inputs
        ledger = inputs.ledger_path
        try:
            locations = gate.load_locations(args, gate.Inputs())
        except gate.Reject as error:
            raise PlanError("GATE_LOCATIONS_CHANGED_DURING_PLANNING") from error
        require(locations == inputs.locations, "PLANNING_INPUT_PATH_CHANGED")
        require(
            self.resolve(args.ledger) == gate.ledger_location(args, locations) == ledger,
            "PLANNING_INPUT_PATH_CHANGED",
        )
        require(
            self.digests.get(args.locations) == binding["locationsSha256"],
            "GATE_LOCATIONS_CHANGED_DURING_PLANNING",
        )
        require(
            self.digests.get(ledger) == handoff["canonicalLedgerSha256"],
            "CANONICAL_LEDGER_CHANGED_DURING_PLANNING",
        )
        reasons = {
            args.gate: "GATE_SCRIPT_DIGEST_MISMATCH",
            args.policy: "GATE_POLICY_DIGEST_MISMATCH",
            args.locations: "GATE_LOCATIONS_CHANGED_DURING_PLANNING",
            args.caption_pool: "GATE_CAPTION_POOL_DIGEST_MISMATCH",
            ledger: "CANONICAL_LEDGER_CHANGED_DURING_PLANNING",
        }
        with ExitStack() as stack:
            checked = {}
            for path, digest in self.digests.items():
                reason = reasons.get(path, "PLANNING_INPUT_CHANGED")
                require(self.resolve(path) == path, "PLANNING_INPUT_PATH_CHANGED")
                source = stack.enter_context(open_canonical(path))
                metadata = os.fstat(source.fileno())
                require(S_ISREG(metadata.st_mode), "INVALID_PLANNING_INPUT_FILE")
                before = file_stamp(metadata)
                require(
                    file_digest(source, "sha256").hexdigest() == digest,
                    reason,
                )
                require(file_stamp(os.fstat(source.fileno())) == before, reason)
                checked[path] = source, before, reason

            def verify_paths():
                for locator in self.paths:
                    self.resolve(locator)
                require(
                    gate.ledger_location(args, locations) == ledger,
                    "PLANNING_INPUT_PATH_CHANGED",
                )
                for path, (_, stamp, reason) in checked.items():
                    require(file_stamp(path.stat(follow_symlinks=False)) == stamp, reason)

            def verify_snapshot(*, rehash_ledger=False):
                ledger_digest = None
                if rehash_ledger:
                    ledger_source, _, reason = checked[ledger]
                    ledger_source.seek(0)
                    ledger_digest = file_digest(ledger_source, "sha256").hexdigest()
                    require(ledger_digest == self.digests[ledger], reason)
                for path, (source, stamp, reason) in checked.items():
                    require(file_stamp(os.fstat(source.fileno())) == stamp, reason)
                verify_paths()
                return ledger_digest

            verify_snapshot()
            yield verify_snapshot
            if check_on_exit:
                verify_snapshot()
        if check_on_exit:
            verify_paths()


def open_canonical(path, *, require_nofollow=False, buffering=-1):
    """Open a resolved file without following canonical-path symlinks where supported."""
    if (
        os.open not in os.supports_dir_fd
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
    ):
        require(not require_nofollow, "SAFE_FILE_OPEN_UNAVAILABLE")
        return path.open("rb", buffering=buffering)

    def open_relative(filename, flags):
        parts = Path(filename).parts
        directories = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(parts[0], directories)
        try:
            for component in parts[1:-1]:
                child = os.open(component, directories, dir_fd=directory)
                os.close(directory)
                directory = child
            if require_nofollow:
                require(hasattr(os, "O_PATH"), "SAFE_FILE_OPEN_UNAVAILABLE")
                candidate = os.open(parts[-1], os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
                try:
                    # Inspect the pinned inode before any device driver can be opened.
                    if not S_ISREG(os.fstat(candidate).st_mode):
                        raise OSError(EINVAL, "expected a regular file")
                    return os.open(f"/proc/self/fd/{candidate}", flags | os.O_NONBLOCK)
                finally:
                    os.close(candidate)
            return os.open(
                parts[-1], flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
        finally:
            os.close(directory)

    return open(path, "rb", buffering=buffering, opener=open_relative)


def file_stamp(metadata):
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def check_standing_catalog(gate, inputs, evidence):
    # R2 keeps the catalog shape checks inside its standing admission routine.
    gate.keys(evidence, "schemaVersion scope packets files publicMain", "a2Hosted")
    require(
        type(evidence["schemaVersion"]) is int
        and evidence["schemaVersion"] == 2
        and evidence["scope"] == "STANDING_TIKTOK",
        "INVALID_GATE_EVIDENCE_SCOPE",
    )
    pins = gate.keys(
        evidence["files"],
        "releaseRequests candidateIndex a2Index a2InputIndex renderInputIndex "
        "renderReview syntheticNames saudiProfile sourceReceipt towerQa",
    )
    main = evidence["publicMain"]
    require(
        type(main) is dict
        and main.get("remote") == inputs.locations["publicRepository"]
        and main.get("ref") == "refs/remotes/origin/main"
        and main.get("status") == "VERIFIED_ANCESTOR_AND_TREE"
        and all(
            isinstance(main.get(key), str) and re.fullmatch(r"[0-9a-f]{40}", main[key])
            for key in ("tip", "head", "tree")
        ),
        "INVALID_PUBLIC_MAIN_EVIDENCE",
    )
    require(type(evidence["packets"]) is dict, "INVALID_PACKET_CATALOG")
    for name, pin in pins.items():
        if name not in {"releaseRequests", "candidateIndex", "a2Index"}:
            inputs.pinned(pin, decode=False)


def check_released_media(gate, inputs, packet, binding, clip, slot):
    receipt = clip["opusMediaQa"]["receipt"]
    qa = inputs.pinned(receipt, retained=True)
    gate.check_qa(qa, clip, slot, reviewer=gate.MEDIA_QA_REVIEWER)

    media_ref = inputs.retained_relative(binding["mediaPath"])
    media_path = inputs.path(media_ref)
    manifest = gate.bound_asset(inputs, packet, binding, "manifestPath")
    video = manifest["files"]["video"]
    media_pin = {
        "path": media_ref,
        "bytes": binding["mediaBytes"],
        "sha256": binding["mediaSha256"],
    }
    require(
        media_path.is_relative_to(packet)
        and Path(media_ref).suffix == ".mp4"
        and type(media_pin["bytes"]) is int
        and type(video.get("bytes")) is int
        and binding["inputPins"][binding["mediaPath"]] == media_pin["sha256"]
        and video
        == {
            "name": Path(media_ref).name,
            "bytes": media_pin["bytes"],
            "sha256": media_pin["sha256"],
        },
        "RELEASED_MEDIA_BINDING_MISMATCH",
    )
    inputs.pinned(media_pin, path=media_path, decode=False)


@dataclass(frozen=True)
class Route:
    packet: Path
    slot: datetime
    binding: dict
    clip: dict
    released_day: str
    base: Fraction
    decision: Fraction
    surprise: int
    difficulty: float
    caption_allowed: bool

    @property
    def mechanism(self):
        return self.binding["opener"]["mechanism"]


def released_routes(gate, inputs, buffer, evidence, pool, private, account):
    require(
        buffer["schemaVersion"] == 1 and type(buffer["routes"]) is list,
        "INVALID_BUFFER",
    )
    clips = inputs.pinned(evidence["files"]["releaseRequests"])["clips"]
    ranks = inputs.pinned(evidence["files"]["candidateIndex"])["ranking"]
    summaries = inputs.pinned(evidence["files"]["a2Index"])["receipts"]
    locations = getattr(inputs, "locations", None)
    routes, seen, days = [], set(), {}
    for item in buffer["routes"]:
        if item["status"] != "RELEASED":
            continue
        day = date.fromisoformat(item["releasedDay"]).isoformat()
        packet_locator = Path(item["packet"])
        packet = (
            packet_locator.resolve(strict=True)
            if locations is None
            else inputs.local_path(packet_locator)
        )
        b = inputs.pinned(
            evidence["packets"][packet.name], path=packet / "binding.json"
        )
        slot = gate.utc(b["slotUtc"])
        if locations is None:
            ledger_matches = b["canonicalLedgerReadOnly"] == gate.LEDGER.as_posix()
        else:
            ledger_matches = (
                inputs.retained_relative(b["canonicalLedgerReadOnly"])
                == locations["canonicalLedger"]
                and b["rendererKind"] == "native-manifest-v1"
                and re.fullmatch(r"\d{9}-\d{2}", b["dealNumber"])
            )
        require(
            b["packetId"]
            == packet.name
            == slot.strftime("%H%M") + "-" + b["dealNumber"]
            and day <= slot.date().isoformat()
            and packet not in seen
            and b["account"] == account
            and ledger_matches
            and b["platforms"] == b["authorizedPlatforms"] == ["TikTok"]
            and b["opener"]["mechanism"] in gate.MECHANISMS,
            "INVALID_RELEASED_ROUTE",
        )
        clip = gate.unique(clips, "clipId", b["dealNumber"])
        require(
            any(
                (entry["packetId"], entry["slotUtc"]) == (packet.name, b["slotUtc"])
                for entry in clip["slots"]
            )
            and (
                clip["exactStateId"],
                clip["deal"],
                clip["dealHash"],
                clip["mechanism"],
                clip["family"],
                clip["visibleOpenerSha256"],
                clip["mp4Sha256"],
                clip["captionSha256"],
            )
            == (
                b["exactStateId"],
                b["deal"],
                b["dealHash"],
                b["opener"]["mechanism"],
                b["opener"]["family"],
                gate.opener_hash(b["opener"]),
                b["mediaSha256"],
                b["captionSha256"],
            )
            and b["opener"]["sha256"] == clip["visibleOpenerSha256"]
            and days.setdefault(b["exactStateId"], day) == day,
            "RELEASED_CLIP_BINDING_MISMATCH",
        )
        if locations is not None:
            check_released_media(gate, inputs, packet, b, clip, slot)
        seen.add(packet)
        caption = gate.bound_asset(inputs, packet, b, "captionPath")["caption"]
        require(
            gate.sha_text(caption) == b["captionSha256"], "CAPTION_IDENTITY_MISMATCH"
        )
        caption_reasons = gate.check_caption(caption, private, pool)
        rank = gate.unique(ranks, "shortId", b["dealNumber"])
        receipt = clip["R"]["receipt"]
        proof = (
            inputs.pinned(receipt)
            if locations is None
            else inputs.pinned(receipt, retained=True)
        )
        summary = gate.unique(summaries, "id", b["dealNumber"])
        require(
            summary["receiptSha256"] == clip["R"]["receipt"]["sha256"],
            "VIEWER_PROOF_BINDING_MISMATCH",
        )
        values = gate.check_viewer(
            proof,
            summary,
            rank["fixtureSha256"],
            clip,
            rank,
            b["familyEvidence"]["selectedAction"],
        )
        d, s, base = gate.score_components(rank, values)
        require(
            base == Fraction(clip["unroundedScore"]["baseExact"]),
            "SCORE_EVIDENCE_CONFLICT",
        )
        if locations is not None:
            require(
                inputs.local_path(packet_locator) == packet,
                "PLANNING_INPUT_PATH_CHANGED",
            )
        routes.append(
            Route(
                packet,
                slot,
                b,
                clip,
                day,
                base,
                d,
                s,
                rank["B"]["difficultyPrior"],
                not caption_reasons,
            )
        )
    return routes


def simulated_post(gate, route, post_id, *, origin=TIKTOK_ORIGIN):
    b = route.binding
    opener = b["opener"]
    return {
        "platform": "TikTok",
        "status": gate.CONFIRMED,
        "id": post_id,
        "url": f"{origin}/@{b['account']}/video/{post_id}",
        "postedAtUtc": b["slotUtc"],
        "deal": b["deal"],
        "dealHash": b["dealHash"],
        "exactStateId": b["exactStateId"],
        "artifactSha256": b["mediaSha256"],
        "captionSha256": b["captionSha256"],
        "visibleOpener": opener,
        "visibleOpenerSha256": opener["sha256"],
        "visibleFingerprintSha256": opener["sha256"],
        "scenarioFamily": opener["family"],
        "mechanism": route.mechanism,
        "contract": b["contract"],
        "trickBand": b["trickBand"],
    }


def eligible_rank(gate, inputs, ledger, route, slot):
    if not route.caption_allowed:
        return None
    b = route.binding
    known, captions, recent, forbidden, chronology, unresolved = gate.history(
        ledger, b, slot, inputs
    )
    require(not unresolved, "LEDGER_HISTORY_UNRESOLVED")
    previous = recent[-1]
    cases = [
        case
        for case in b["familyCases"]
        if case["deal"] == previous["deal"]
        and case["visibleFingerprintSha256"] == previous["visibleOpenerSha256"]
    ]
    if (
        len(cases) != 1
        or cases[0]["mechanism"] != previous["mechanism"]
        or cases[0]["family"] != previous["scenarioFamily"]
        or gate.opener_hash(cases[0]["visibleOpener"])
        != previous["visibleOpenerSha256"]
    ):
        return None
    if getattr(inputs, "locations", None) is None:
        inputs.pinned(cases[0]["fixture"], decode=False)
    else:
        inputs.pinned(cases[0]["fixture"], decode=False, retained=True)
    reasons, variety = gate.check_history(
        known, captions, recent, forbidden, b, chronology
    )
    if reasons or gate.check_score(route.base, variety, route.decision, route.surprise):
        return None
    # Use the exact total for the first ranking key, including for very close rational scores.
    total = route.base + variety
    ranking = engine_interest_rank_key_v1(
        {
            "parts": {"S": route.surprise, "D": route.decision},
            "difficultyPrior": route.difficulty,
            "mechanismFrequency": sum(
                row["mechanism"] == route.mechanism
                for _, _, row in sorted(chronology, key=lambda item: item[1])[-10:]
            ),
            "exactStateId": b["exactStateId"],
        }
    )
    return -total, *ranking[1:], route.packet.name


def choose_slots(routes, slots, rank):
    if len({route.mechanism for route in routes}) < 2:
        raise PlanError("INSUFFICIENT_DISTINCT_MECHANISMS")
    by_slot = defaultdict(list)
    for route in routes:
        by_slot[route.slot].append(route)

    def eligible(slot, prior):
        ranked = [(rank(route, prior), route) for route in by_slot[slot]]
        return [
            route
            for key, route in sorted(
                (item for item in ranked if item[0] is not None),
                key=lambda item: item[0],
            )
        ]

    furthest = 0

    def search(plan, primaries):
        nonlocal furthest
        i = len(plan)
        if i == len(slots):
            return plan
        furthest = max(furthest, i)
        slot = slots[i]
        primary = eligible(slot, primaries)
        # A later fallback is considered after the preceding window ended with zero submits.
        fallback = eligible(slot, primaries[:-1]) if primaries else primary
        for first in primary:
            other = next(
                (route for route in fallback if route.mechanism != first.mechanism),
                None,
            )
            if other is not None:
                result = search([*plan, (first, other)], (*primaries, first))
                if result is not None:
                    return result
        return None

    result = search([], ())
    if result is None:
        raise PlanError(
            "SLOT_NO_DIFFERENT_MECHANISM_FALLBACK",
            slotUtc=slots[furthest].isoformat().replace("+00:00", "Z"),
        )
    return result


def coverage_by_day(routes, plan):
    coverage = []
    for day in sorted({route.released_day for route in routes}):
        inventory = [route for route in routes if route.released_day == day]
        coverage.append(
            {
                "releasedDay": day,
                "releasedClips": len(
                    {route.binding["exactStateId"] for route in inventory}
                ),
                "distinctMechanisms": len({route.mechanism for route in inventory}),
                "candidateSlots": len({route.slot for route in inventory}),
                "primarySlots": sum(primary.released_day == day for primary, _ in plan),
                "fallbackSlots": sum(
                    fallback.released_day == day for _, fallback in plan
                ),
            }
        )
    return coverage


def gate_args(args, route, *, ledger_path=None, inputs=None):
    result = {
        "packet": str(route.packet),
        "ledger": str(args.ledger if ledger_path is None else ledger_path),
        "evidence": str(args.evidence),
        "evidence-sha": args.evidence_sha,
        "qa": route.clip["opusMediaQa"]["receipt"]["path"],
        "proof": route.clip["R"]["receipt"]["path"],
        "slot": route.binding["slotUtc"],
        "studio-account": args.account,
    }
    if inputs is not None:
        result.update(
            {
                "qa": str(inputs.retained_path(result["qa"])),
                "proof": str(inputs.retained_path(result["proof"])),
                "locations": str(args.locations),
                "locations-sha": args.locations_sha,
            }
        )
    return result


def build_plan(args, gate, *, bound_inputs=None):
    if bound_inputs is None:
        require(
            args.ledger.resolve() == gate.LEDGER.resolve(),
            "CANONICAL_LEDGER_PATH_REQUIRED",
        )
        inputs, private_path = gate.Inputs(), gate.PRIVATE
        ledger_path = args.ledger
        gate_sha, policy_sha = GATE_SHA, POLICY_SHA
    else:
        inputs, private_path, binding = bound_inputs
        ledger_path = inputs.ledger_path
        require(
            inputs.local_path(args.ledger) == ledger_path
            and inputs.path(inputs.locations["canonicalLedger"]) == ledger_path,
            "PLANNING_INPUT_PATH_CHANGED",
        )
        gate_sha, policy_sha = binding["gateSha256"], binding["policySha256"]
    output = args.output.resolve()
    require(
        not output.is_relative_to(args.policy.resolve().parent)
        and not any((parent / ".git").exists() for parent in output.parents),
        "INVALID_OUTPUT_PATH",
    )
    ledger_bytes = (
        ledger_path.read_bytes() if bound_inputs is None else inputs.read(ledger_path)
    )
    ledger_sha = sha256(ledger_bytes).hexdigest()
    ledger = gate.parse(ledger_bytes)
    pool = gate.parse(inputs.read(args.caption_pool, gate.CAPTION_POOL_SHA))
    private = gate.parse(inputs.read(private_path, gate.PRIVATE_SHA))
    evidence = gate.parse(inputs.read(args.evidence, args.evidence_sha))
    if bound_inputs is None:
        require(evidence["scope"] == "STANDING_TIKTOK", "INVALID_GATE_EVIDENCE_SCOPE")
    else:
        check_standing_catalog(gate, inputs, evidence)
    buffer = gate.parse(inputs.read(args.buffer, args.buffer_sha))
    routes = released_routes(
        gate, inputs, buffer, evidence, pool, private, args.account
    )
    slots = [gate.utc(slot) for slot in args.slots]
    require(
        slots == sorted(set(slots)) and len({slot.date() for slot in slots}) == 1,
        "INVALID_DAILY_SLOTS",
    )
    daily = [route for route in routes if route.slot in slots]

    ids = {row.get("id") for row in ledger["records"]}
    simulated_ids = [
        f"{index:019d}"
        for index in range(1, len(ids) + SLOT_COUNT + 1)
        if f"{index:019d}" not in ids
    ][:SLOT_COUNT]
    origin = TIKTOK_ORIGIN if bound_inputs is None else inputs.locations["tiktokOrigin"]

    def rank(route, prior):
        projected = {
            **ledger,
            "records": [
                *ledger["records"],
                *(
                    simulated_post(gate, posted, post_id, origin=origin)
                    for posted, post_id in zip(prior, simulated_ids)
                ),
            ],
        }
        return eligible_rank(gate, inputs, projected, route, route.slot)

    try:
        plan = choose_slots(daily, slots, rank)
    except PlanError as exc:
        exc.details["coverageByReleasedDay"] = coverage_by_day(routes, [])
        raise
    if bound_inputs is None:
        pinned_bytes(args.policy, policy_sha, "GATE_POLICY_DIGEST_MISMATCH")
        pinned_bytes(
            ledger_path, ledger_sha, "CANONICAL_LEDGER_CHANGED_DURING_PLANNING"
        )
    report = {
        "status": "PLAN_READY",
        "platform": "TikTok",
        "dayUtc": slots[0].date().isoformat(),
        "gateScriptSha256": gate_sha,
        "gatePolicySha256": policy_sha,
        "evidenceScope": "STANDING_TIKTOK",
        "plannedSlots": SLOT_COUNT,
        "coverageByReleasedDay": coverage_by_day(routes, plan),
    }
    portable_inputs = inputs if bound_inputs is not None else None
    if bound_inputs is not None:
        report.update(
            locationsSha256=binding["locationsSha256"], postingAuthorized=False
        )
    handoff = {
        **report,
        "schemaVersion": 1 if bound_inputs is None else 2,
        "canonicalLedgerSha256": ledger_sha,
        "bufferSha256": args.buffer_sha,
        "gateScript": str(args.gate.resolve() if bound_inputs is None else args.gate),
        "slots": [
            {
                "slotUtc": primary.binding["slotUtc"],
                "primary": gate_args(
                    args, primary, ledger_path=ledger_path, inputs=portable_inputs
                ),
                "fallback": gate_args(
                    args, fallback, ledger_path=ledger_path, inputs=portable_inputs
                ),
            }
            for primary, fallback in plan
        ],
    }
    return report, handoff


def write_handoff(path, handoff, *, validation=None, directory_fd=None):
    payload = json.dumps(handoff, sort_keys=True, allow_nan=False).encode() + b"\n"
    with TemporaryDirectory(dir=path.parent) as staging:
        with NamedTemporaryFile(dir=staging, suffix=".json", delete=False) as temporary:
            scratch = Path(temporary.name)
            temporary.write(payload)
            if directory_fd is not None:
                os.fchmod(temporary.fileno(), PRIVATE_HANDOFF_MODE)
            temporary.flush()
            os.fsync(temporary.fileno())
            if validation is not None:
                with validation():
                    temporary.seek(0)
                    require(temporary.read() == payload, "HANDOFF_READBACK_MISMATCH")
            if directory_fd is not None:
                # Link the synced inode even if its staging name changed. The
                # destination is exclusive and relative to the held directory.
                os.link(f"/proc/self/fd/{temporary.fileno()}", path.name,
                        dst_dir_fd=directory_fd, follow_symlinks=True)
                os.fsync(directory_fd)
        if directory_fd is None:
            os.link(scratch, path)
    return sha256(payload).hexdigest()


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise PlanError("INVALID_ARGUMENTS")


def main(argv=None):
    parser = Parser(description=__doc__)
    for name in (
        "buffer",
        "ledger",
        "caption-pool",
        "gate",
        "policy",
        "evidence",
        "output",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("account", "evidence-sha", "buffer-sha"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--locations", type=Path)
    parser.add_argument("--locations-sha")
    parser.add_argument("--slots", nargs=SLOT_COUNT, required=True)
    try:
        args = parser.parse_args(argv)
        require(
            (args.locations is None) == (args.locations_sha is None),
            "INVALID_ARGUMENTS",
        )
        if args.locations is None:
            gate, bound_inputs = load_gate(args.gate, args.policy), None
        else:
            require(
                args.locations.is_absolute()
                and not any(char in str(args.locations) for char in "\x00\r\n"),
                "INVALID_OFFLINE_GATE_LOCATIONS",
            )
            input_files = PlanningFiles()
            for name in (
                "gate",
                "locations",
                "policy",
                "caption_pool",
                "buffer",
                "evidence",
            ):
                setattr(args, name, input_files.resolve(getattr(args, name)))
            args.output = input_files.resolve(args.output.parent) / args.output.name
            gate, bound_inputs = load_portable_gate(
                args, portable_gate_pins(), input_files=input_files
            )
        try:
            report, handoff = build_plan(args, gate, bound_inputs=bound_inputs)
            if bound_inputs is None:
                write_handoff(args.output, handoff)
            else:
                write_handoff(
                    args.output,
                    handoff,
                    validation=lambda: input_files.verify(
                        args, gate, bound_inputs, handoff
                    ),
                )
        except gate.Reject as exc:
            raise PlanError(str(exc)) from exc
    except PlanError as exc:
        print(
            json.dumps(
                {"status": "PLAN_REJECTED", "reason": exc.reason, **exc.details},
                sort_keys=True,
            )
        )
        return 1
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        RecursionError,
        ArithmeticError,
    ):
        print(
            json.dumps(
                {
                    "status": "PLAN_REJECTED",
                    "reason": "MISSING_OR_INVALID_PLANNING_INPUT",
                }
            )
        )
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
