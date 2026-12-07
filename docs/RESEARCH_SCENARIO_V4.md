# Research scenario V4

Research requests combine an exact input or generated search with typed constraints,
a decision point, an outcome predicate, and a frozen proof budget. The public
contracts live in `src/baloot_platform/research/scenario_contracts.py`.

## Predicate capabilities

`ScenarioPredicateRegistryV1.catalog()` defines each predicate's arguments,
stage, allowed hardness, construction capability, verifier, and information
boundary. A postcondition must be verified after construction; it must not be
presented as a direct construction capability. Report-only observations must not
be accepted as hard constraints. Inactive or unsupported predicates fail closed.
The executable inventory is in `tests/test_research_scenario_predicate_inventory_v1.py`.

## Rules and proofs

Rules and bundle hashes bind a request to its configuration authority. The
[generated engine guide](ENGINE_GUIDE_AR.md) explains that public rule profile.
A replay-valid trace, a bounded proof, and an exact proof are distinct results.
Requested horizons and declared resource limits must accompany any quality claim.
An incomplete or exhausted search does not prove infeasibility or optimality.

## Observer and publication boundaries

Each perspective receives its own public observation and authorized private hand.
Other hands, future plays, hidden solver state, and unrevealed terminal scores must
not enter observer-facing explanations or media. Referee-only evidence follows the
[adjudication boundary](ADJUDICATION_RESEARCH_BOUNDARY.md).

Rendering and publication retain their own truth and compatibility checks. A unit
fixture or local benchmark does not establish external certification, production
qualification, or deployment authorization.

### ENGINE-INTEREST v1

Posting requires complete viewer-world coverage and a verified viewer-seat exact
proof. The scorer requires a lowercase SHA-256 digest of that proof receipt and
records it as `exactActorProofSha256` in the scorecard.

Pass the full confirmed history for the target platform, newest first. Use a
stable lowercase SHA-256 `dealHash` across every decision point and render of a
deal. A repeated
`exactStateId`, deal hash, visible opener, or caption blocks admission anywhere in
that history. The family and mechanism gates compare against the latest confirmed
post. A family match anywhere in the last 14 posts gives zero variety points.
The score floor and ranking use the full-precision sum of the score parts. The
one-decimal score is for display.

### Nightly synthetic pool

After a shard qualifies its first clip, it tries positions that could add a
less supplied mechanism first within each new deal. Among mechanisms with
equal supply, it favors those with fewer qualified clips whose base score can
pass at zero variety. Legal moves guide the search order. Only the proved move
of a fully qualified clip counts toward supply. Each deal contributes at most
one clip.

While fewer than half the shard target, rounded down, are qualified non-LEAD
clips that meet the base score floor, the producer prefers those clips before
building a bundle or rendering. It checks the exact proof and ordinary score
gates first. Provisional clips remain eligible for fill. The producer reuses
their fixture, proof, replay result and scorecard when it resumes them. The
fill queue is bounded by that supply goal in deals, and the final third of
the remaining search window is set aside for normal fill below the raw target.
At the cutoff, a priority candidate yields before starting bundle building,
the hook check, or the full render. Backfill reuses any completed bundle and
validated hook evidence. A stage already running can finish under its normal
limits, and a completed render goes through the usual media checks. The fill
window is best effort because an active stage can use part of it. The original
shard deadline still applies to all work.
After reaching the raw target, a shard that is still short can use the
remaining round and time budgets to retain up to one additional qualifying
non-LEAD clip that meets the base floor. The hosted target of five therefore
permits at most six retained clips per shard.

The shard index records fixed encoded meter rejection codes.
`encoded_meter_decode_short` identifies an AAC decode shorter than its packet
duration. `encoded_meter_integrated_block_count_invalid` identifies a decode
that covers the packet duration but has an invalid integrated EBU R128 block
count. Raw FFmpeg output stays out of the shard index. [Encoded meter](../src/baloot_platform/video/media_validation.py)

When the nightly finisher rejects an encoded AAC snapshot, the rejected
`candidate-index.json` row may include `encodedAudioRejection`. Its versioned
receipt names the rejection and finisher stage (`initial_encode`, `correction`,
or `final_validation`), with the one-based correction attempt and kind where
applicable. It binds the rejected snapshot's SHA-256 and byte count to the
render bundle SHA-256 when a verified snapshot is available. `evidenceSha256`
hashes the canonical receipt with that field omitted. The enclosing shard
index supplies the run, source commit and tree.

The receipt records FFmpeg and FFprobe version tokens, first-stream identity,
packet counts and up to three packets from each edge. Packet PTS and durations
use the reported stream time base. The scan records skip-sample and discard
padding side data and compares the start, duration and first packet with the
MP4 edit list disabled when FFprobe supports that comparison. It records the
meter's 192 kHz count, its 48 kHz quotient and remainder, and the sample delta
from packet duration. An independent native 48 kHz PCM decode counts samples
per channel and compares them with the intended frame timeline. Deltas are
observed minus reference. `null` means the value was unavailable or did not
apply. A complete packet scan requires agreement among declared, counted and
observed packet totals. An incomplete scan keeps the observed head and declared
duration, with the tail and any unverified sample duration left unavailable. If
the search deadline interrupts collection, the shard retains the original
refusal and any meter counts already observed. Collection runs
before scratch cleanup and uses a shared three-second subprocess budget.
The shard retains the receipt on a rejection, without the MP4, PCM, logs or
paths. The seal still admits only qualified clips.
[Receipt collector](../src/baloot_platform/video/encoded_audio_diagnostics.py)

The seal considers qualified shard candidates by descending full-precision
ENGINE-INTEREST score, with ties resolved by ascending candidate ID. It excludes
any candidate that shares an `exactStateId`, `dealHash`, `scenarioFamily` or
`visibleOpenerSha256` with an admitted candidate. The seal reports the first
matching key in that order.

The `NEVER_POST` pool requires at least 14 admitted candidates across at least
three mechanisms, with at least six candidates outside the most common
mechanism after deduplication. The seal logs the counts and repeat exclusions
even if a minimum fails. On success, `candidate-index.json` lists only admitted candidates
under `candidates` and `qualified`. Its `exclusions` entries record the excluded
`id`, a `repeat_<key>` reason and the admitted `repeatsId`. Only admitted media is
copied into the sealed pool.

When the private picker cannot alternate mechanisms or keep distinct reserves,
`NIGHTLY_PICK_HOLD_COUNTS` reports aggregate input, history, score and eligible
counts. Its one-based stop slot is null when all picks completed and the
reserve check failed. Only recognized public mechanism labels appear by name.
