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

Shards 1, 2 and 3 begin with a bounded complementary pass over the first quarter
of their round and time budgets for `VOID_OFF_SUIT_DISCARD`, `TRUMP_RUFF` and
`FOLLOW_SUIT_UNDERPLAY`, respectively, caching any mismatched or provisional
candidates for fill. Once a shard has qualified or buffered a candidate, it
orders positions within each new deal to try non-LEAD plays first while
score-qualified non-LEAD supply is short, then less supplied mechanisms, then
mechanisms with fewer qualified clips whose base score can pass at zero variety.
Legal moves guide the search order. Only the proved move of a fully qualified
clip counts toward supply. Each deal contributes at most one clip.

While fewer than half the shard target, rounded up for targets of three or more
(three clips at the hosted target of five), are qualified non-LEAD clips that
meet the base score floor, the producer prefers those clips before building a
bundle or rendering. It checks the exact proof and ordinary score gates first.
Provisional clips remain buffered rather than rendering early, and once a shard
has buffered enough deals to meet its raw target including a base-score-passing
LEAD anchor, it skips LEAD-only positions while non-LEAD score supply is short.
The producer reuses buffered fixtures, proofs, replay results and scorecards
when it resumes them. Seventy-two percent of the shard search budget is reserved
proportionally across the remaining slots below the raw target for normal fill.
When backfill runs, it ranks buffered candidates dynamically by tier: score-qualified
non-LEAD first, unseen non-LEAD mechanisms next, a single base-score-passing LEAD
anchor if LEAD has not yet qualified, remaining non-LEAD plays by scarcity, and
remaining LEAD plays last, breaking ties by higher full-precision base score.
At the cutoff, a priority candidate yields before starting bundle building,
the hook check, or the full render so buffered backfill runs first. Backfill
reuses any completed bundle and validated hook evidence. A stage already running
can finish under its normal limits, and a completed render goes through the
usual media checks. The fill window is best effort because an active stage can
use part of it. The original shard deadline still applies to all work.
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

#### Public pool pickup

For a successful scheduled run or an approved dispatch, the pool's producing
commit must equal the observed protected `main` head or be its ancestor. For
different commits, pickup uses GitHub Compare on the two pinned SHAs. Every
changed path, including both sides of a rename, is checked against
`nightlyPoolPaths`. Each entry matches an exact file or the contents of a
directory. The checkout-attributes entry matches `.gitattributes` at any depth
because Git can change the bytes of pinned inputs during checkout. Hosted
preflight checks that the policy covers the nightly workflow's repository
inputs, including the native configure tree, the active bundle's analysis and
belief profiles, and Remotion's complete public asset directory, which the
bundler copies recursively. The check treats tracked paths found in reachable
source as possible inputs. This includes literals in containers, aliases and
paths that match an interpolated expression. Paths with ambiguous use remain
covered, so changes to referenced test and documentation files can make an
older pool ineligible.
[Pickup policy](../scripts/render-kickoff.json)

Pickup holds with `PUBLIC_POOL_NOT_CURRENT_MAIN` for a producing-path change,
`PUBLIC_POOL_NOT_MAIN_ANCESTOR` for a non-ancestor, `PUBLIC_POOL_COMPARE_TRUNCATED`
for incomplete or capped commit or file results, and
`PUBLIC_POOL_COMPARE_UNAVAILABLE` for a failed or invalid comparison.

`public-source.json` records the run, observed main commit and tree, and pool
seal digest. When main has advanced, version 2 also records the producing commit
and tree from GitHub Compare. The offline picker checks the sealed pool against
the producing commit and tree and accepts existing records for pools produced
at the observed main head. The 36-hour pool limit applies to both record forms.
