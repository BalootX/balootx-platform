# OR-Tools research foundry

The foundry separates candidate construction, legal replay, proof, and publication.
A generated candidate or a completed solver call does not by itself qualify a
result. Requests freeze their configuration authority, scenario identity, and
resource budgets before execution.

## Rule authority and compiler coverage

Public bundle profiles under `configs/bundle_ortools_research_*.yaml` select the
rules, conventions, challenge policy, and product vocabulary. Rule source catalogs
bind each primitive to its retained source, runtime owner, CP-SAT owner, executable
examples, and counterexamples. The generated [engine guide](ENGINE_GUIDE_AR.md)
explains the active rule profile.

`BalootDomainCompilerV1` emits runtime, reference, CP-SAT, policy, documentation,
and behavioral-proof views of those primitives. A supported primitive needs real
coverage and source bindings. Missing coverage must remain unsupported; the
compiler must not substitute a reference result for native CP-SAT qualification.
`tests/test_rule_leaf_mutation_gate.py` exercises the active leaves and rejection
boundaries against ephemeral configuration mutations.

## Execution and evidence

The executor normalizes the exact state, constructs only legal decisions, and
tracks the remaining shared wall, CPU, node, depth, and hidden-world limits.
Budget exhaustion is incomplete evidence, rather than proof that a requested
outcome is impossible. Exact claims require complete declared coverage; bounded
claims retain their horizon and evaluator. [Scenario V4](RESEARCH_SCENARIO_V4.md)
documents the typed request and predicate boundaries.

Observer-facing results contain only the selected observer's authorized view.
Hidden worlds, other players' hands, future actions, and internal proof artifacts
must remain outside that view. Rendering and publishing apply their own frozen
truth and compatibility policies. Synthetic unit fixtures test these contracts
without establishing external certification, retained historical qualification,
or deployment authorization.

## Retired research diagnostics

The **profile yield benchmark** compared natural simulation and OR-Tools-guided
deal construction on matched seeds, using a configurable seed start and count
per profile. Its JSON report recorded per-seed outcomes and per-lane rates. The
historical `qualifiedPerCpuHour` field counted screening-qualified traces per
elapsed wall-clock hour across the whole lane, measured with
`time.perf_counter()`. `secondsPerQualified` used the same wall time.
Qualification used engine-realized project and kabout outcomes or a bounded
late-game check against the actual deal, depending on the profile. Evidence
from this benchmark was limited to screening. Promotion required a separate
observer-safe audit.

```sh
git show 4536821a3b64e4a4e9207bc9115f4d26a4bcb0d0:scripts/benchmark_research_profile_yield.py
```

The **retained lineup resimulation pilot** sampled cases by qualification
quality from a retained SQLite database and loaded their complete traces from
a content-addressed store. It held the constructed deal and pre-play prefix
fixed while resimulating play with different agent lineups. Its JSON report
recorded per-case action drift and qualification, wall-clock and process CPU
time in seconds for resimulation and qualification, and per-lineup summaries.
Its findings were limited to the selected retained cases. The source pin
recovers the code. The retained database and trace store stay in their
existing custody.

```sh
git show 4536821a3b64e4a4e9207bc9115f4d26a4bcb0d0:scripts/run_retained_lineup_resimulation_pilot.py
```

The **Native V3 candidate screen** read a JSON batch spec that selected a
frozen bundle revision, budgets, and candidate constraints. It used structural
witnesses to find candidates and independently reverified exact complete-state
evidence at the initial bid or final constructed purchase for its screening
survivors. In purchase mode, earlier bids remained unassessed. The screen
wrote JSON plans and, when executed, authority and per-candidate evidence
plus a summary with elapsed wall time and process CPU time in seconds. It
reported zero qualified rounds. Full qualification required Native V3
all-decision admission and the video interestingness check.

```sh
git show 4536821a3b64e4a4e9207bc9115f4d26a4bcb0d0:scripts/screen_targeted_research_candidates.py
```
