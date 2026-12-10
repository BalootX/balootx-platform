Follows engineering standard r53.

# BalootX delivery

## CI

[The CI workflow](.github/workflows/ci.yml) runs on GitHub-hosted runners.

### Three-tier migration

The current checks and merge queue stay in force during the transition. Verify all three replacement tiers, including PR privacy coverage, before a reviewed repository settings change removes the queue and superseded PR rules. Read back the resulting settings and confirm protected squash merges require the new PR gate.

| Tier | Target checks and timing |
| --- | --- |
| 1. Pull request | One required fail-closed `ci-gate` with `if: always()`. A change selector chooses affected format, lint, type and unit checks. The gate requires privacy screening and any applicable independent verdict. Measure p95 over the latest 150 first-attempt PR runs and record it in `.github/ci-timings.json`. Target p95 is 1 to 2 minutes. |
| 2. Main fast guard | Every push to `main` runs build, type checks and fast integration. A shared concurrency group cancels superseded Tier 2 runs. Target is 2 to 4 minutes. |
| 3. Main full suite | Run the full suite on `main` every six hours. Move browser, end-to-end, compatibility matrix and full CodeQL checks here, preserving their coverage. Only the exact SHA with a fully green suite and no blocking CodeQL findings qualifies as last known good (LKGR) for DEV, release candidates or staging. Production requires an RC from an LKGR SHA and owner approval. |

#### DEV promotion and revert-first

For a Tier 2 or Tier 3 failure, identify the breaking commit, revert it through a Tier 1 PR within about 15 minutes, file a Bug naming the failing check and verify the tier passes after the revert. Keep the independent commit screen on every push. The nightly candidate pool keeps its separate schedule and must still match protected `main` at pickup.

### Current checks

| Event or lane | Checks |
| --- | --- |
| Pull request | Preflight, dependency review and [affected checks](scripts/ci_scope.py). Python version smoke runs when the plan selects Python tests or the full profile. Scoped inputs include standalone documentation, isolated test files, Foundry UI source and SDK source and build configuration. An unrecognized path, shared toolchain or workflow change, or unresolved diff selects the full profile. |
| Main push and merge group | Full profile with the Python wheelhouse, native build and sanitizers, Windows-only pytest nodes, fast, backend and heavy Python shards with exact coverage verification, SDK and Foundry checks, Remotion and video-worker parity, media rendering and release smoke. The merge group verifies its event head before running the profile. |
| [Scheduled Tier 3](#nightly-full-suite) | Full profile on protected main under `Nightly full suite result`, followed by the managed CodeQL and runtime provenance checks for LKGR. |
| Manual dispatch | Full diagnostics under `CI diagnostic result`, the [viewer-seat proof cohort](.github/workflows/viewer-seat-proof.yml), or one [hosted QA journey](ci/TIMINGS.md#hosted-qa-journeys) with its listed coverage and retained evidence. |
| [Nightly at 00:17 UTC or manual trigger](.github/workflows/nightly-candidates.yml) | Generates and proves synthetic deals on GitHub-hosted runners. The [pool seal](docs/RESEARCH_SCENARIO_V4.md#nightly-synthetic-pool) excludes repeated candidates, requires at least 14 admitted clips across at least three mechanisms, and retains a successful pool for three days. The [viewer-seat proof cohort](.github/workflows/viewer-seat-proof.yml) also runs and retains one receipt per pinned fixture for 30 days. The [daily private variety and caption checks](#media-release) await scheduled-run qualification. |
| Media verification | The full profile builds the governed inputs, renders shards, checks repeatability and playback parity, decodes the sample media, and generates media and supply-chain evidence. The trick-collection sample spans the frame before the first collection through the first frame of the next play in the replay. |

Reserve separate job-level concurrency keys for `plan` and for `preflight` and `ci-gate`. Keep both queues disjoint from heavy producer slots across every CI event and supported PR slot count. Hosted preflight verifies this rule. Main pushes and merge groups each have their own four producer keys and their own gating queues. PRs use the standard producer keys and the additional keys set by the PR slot count. Nightly and diagnostic jobs use the four standard producer keys. Commit screening has its own keys for topic pushes, PRs, main pushes and merge groups. These queues use the shared GitHub-hosted runner pool. GitHub-managed CodeQL runs outside the repository queues. See [runner capacity and pickup timings](ci/TIMINGS.md#ci-gating-queues).

The required **ci-gate** check compares the producer results to the plan and fails on missing, failed, cancelled or unexpectedly skipped work. See [the current limits in the workflow](.github/workflows/ci.yml) and the [historical timing samples](ci/TIMINGS.md).

The `python-fast-run (3.13, 2)` job adds `coverage.xml` to its existing shard artifact. It reports line and branch coverage from the timed fast files eligible under the [timing profile](.github/python-test-durations.json). Timing-sensitive and higher-cost files run without tracing. The job lists the measured files and applies no percentage threshold. Test-file execution receipts still qualify the full Python inventory across all required shards.

On a PR, `ci-gate` loads the verdict script and policy from the first parent of the checked-out merge commit and requires its second parent to match the event's PR head. In the merge queue, it loads both from the merge group's base SHA.

The [FFmpeg runtime profile](src/baloot_platform/video/remotion/scripts/ffmpeg-runtime.json) caps codec and filter threads for Remotion rendering and Python media verification on every host. The renderer fingerprint includes the profile.

The `docker-constraints` job dry-runs pip with the Python base image, exact constraints and extras shared by the Docker test and verifier stages. It runs when its Docker, dependency or CI inputs change on a PR, when CI cannot resolve the diff, and on main and merge groups.

The full profile includes `postgres-configuration`. It applies the configuration schedule migration to populated synthetic data in a disposable PostgreSQL service and verifies the store's UTC and local-time round trip and immutability. It then runs the previous revision's PostgreSQL migrator and reads the new rows with both previous stores. The job starts after `identity-postgres`, and the backend shards start after both PostgreSQL checks to stay within shared runner capacity.

The same job migrates two disposable databases and runs concurrent Research shard claims using identical keys. The receipt binds the isolated lease and result proof to the tested commit.

The job tests the governed rollback endpoint on SQLite and PostgreSQL. Rolling back to a time-windowed bundle publishes a new revision with the target's content and no effective bounds or local schedule. The target retains its original schedule in revision history.

The full profile includes `identity-postgres`, which applies and replays the migrations using the [PostgreSQL proof's pinned image](scripts/verify_live_postgres_research.py) and the driver versions in [the Docker constraints](requirements-docker.txt). It verifies paging and query plans with an ICU collation. The [identity migration notes](docs/IDENTITY_PAGINATION.md#migration-notes) cover deployment and reversal.

An active identity profile must declare its pagination policy. Before activating a custom bundle, validate its identity revision against the [identity profile schema](schemas/profiles/identity.schema.json). The [identity pagination release note](docs/IDENTITY_PAGINATION.md#release-note) defines the v1 compatibility contract and the v2 read scope.

The address-sanitizer job explicitly selects both [verifier pytest nodes](tests/asan_verifier_integration.py) and requires them to pass against its own build. The Windows job uses a [CPU fixture](ci/windows-ci-local-cpu.json) for its four-vCPU checkout and runs the inherited-limit test through the capped launcher. Both jobs require passing phase receipts for every selected node.

In attach mode, the [Windows CPU launcher](scripts/run_local_capped.ps1) caps the root before enumerating descendants so new direct children inherit the job. It checks parent and child creation times, verifies membership and affinity through each opened process handle, and checks once for descendants created during attachment. It omits process instances that Windows confirms have gone away. Failure to open a live descendant reports the Win32 code and available process identity.

Foundry restores Chromium and its Ubuntu packages from an exact Actions cache keyed by its format revision, the Playwright version in the dashboard lockfile, and the hosted runner image and architecture. On a cache miss, the locked Playwright installer fetches Chromium and its dependencies and seals the captured archive filenames and SHA-256 digests, including an explicit empty inventory. Only main pushes save the cache. A hit requires an exact inventory match before installing packages in one offline APT transaction. Missing dependencies and required removals fail the job. Both routes check that Chromium launches.

The Foundry job discovers the Vitest suite under `tests/frontend` using the same configuration as the release verifier. On verified OpenAPI client drift, the locked build fails and retains `foundry-openapi-repair-<checkout-sha>-<attempt>` for seven days.

Before applying a repair, verify the Actions artifact digest and match `source.json` to the failed run, job, attempt, checkout commit and tree. Verify the recorded SHA-256 digests of `api/openapi.json` and the Foundry `package-lock.json` at both the recorded checkout and the local repair target. For a pull request, read the current base and head SHAs from GitHub. They must match the first and second parents of the recorded checkout merge commit, respectively. Apply the repair from a clean checkout of that verified PR head. For other runs, apply from a clean checkout of the recorded commit and tree. If the target or either input has changed, obtain a fresh artifact for the current target before proceeding.

Replace the entire Foundry `src/api/generated` directory with the artifact's `generated/` directory, deleting stale files absent from the replacement. Review the resulting diff and push it for CI to check again.

The job compares the fresh locked build with the committed assets and the installed package byte for byte. The committed directory feeds both Python packaging and the Docker runtime wheel. On pull request drift, use the same run's `foundry-bundle-candidate` artifact to replace the generated directory in the branch, including deleted assets. Playwright opens the synthetic operator server's normal `/foundry` route after parity passes. The `foundry-test-receipts` artifact contains per-case JUnit results for both runners, the browser latency samples, and the audit screenshots. The `pagePerformance` section of `foundry-live-result-latency.json` records Chromium timings for fresh visits to the overview and one click per visit to open the research workspace. Playwright saves and attaches the receipt before asserting that each nearest-rank p75 is strictly below its [Foundry page budget](DESIGN.md#foundry-dashboard). When the Playwright step fails without cancellation, CI retains available attachments, traces and screenshots in `foundry-playwright-failure-diagnostics` for seven days.

After the locked Foundry npm install, CI runs [the localization usage generator](scripts/generate_localization_usage_manifest.py) in check mode. When active manifests are stale and the generator can stage a repair, the Foundry job fails and retains `localization-usage-candidate-<checkout-sha>-<run-attempt>` for seven days. Check `source.txt` against the run and attempt, then apply both manifests and any included immutable history receipts at their repository-relative paths. Verify the repaired commit in hosted CI.

After rendering and uploading the governed media, the decision shard checks a synthetic play bundle from the research-notice release builder. It samples the first, steady and last frames of the hook, question and reveal and checks the rendered timer and layout on both sides of every countdown change. A test-only moving prompt must trigger the prompt and notice overlap check at the first countdown change. The `media-stage-logs-decision` artifact retains the bundle and pinned layout table copies, frame results, measured boxes and PNGs under `transition-layout/`, including when a frame check fails.

For visual review, download these two artifacts from the same successful `main` CI run.

- `foundry-test-receipts` also includes the synthetic Arabic RTL screenshots captured by the desktop and 390 × 844 mobile Playwright journeys. Look for `library-1440.png` and `library-390.png` in the library results, and `delayed-payoff-controls.png` in a `mobile-touch-chrome` result directory.
- `media-render-decision` includes `media-shard.tar` and the validated synthetic notice-on PNGs under `notice-on-hook-frames/`. Download it within its one-day retention window.

The main ruleset's CodeQL rule evaluates each PR at admission and blocks new high or critical alerts on lines the PR changes. The main-push scan surfaces alerts that arise only in the combined commit.

The concurrency key uses the PR number to keep same-named branches from different forks in separate groups. A new run supersedes only the same PR's older run. Every other CI run has its own group.

Fix failed checks at the source and link the reproduction, log, trace or measurement that identifies the cause in the issue or PR. Do not rerun failures, widen deadlines or skip tests to get CI green. Keep real defects out of quarantine lists and known-failure entries. Keep authorization, privacy, migration and concurrency tests. Removing a test that only detects change requires two weeks of evidence. Follow the [test data and service rules](AGENTS.md#data-safety). Pin actions by full commit SHA, keep workflow defaults read-only, and grant writes only to jobs that need them. Keep secrets off fork runs and untrusted code off privileged triggers. A new `tests/test_*.py` file needs both `seconds` and `shardSeconds` entries in [.github/python-test-durations.json](.github/python-test-durations.json).

### Main fast guard

[The main fast guard](.github/workflows/main-fast.yml) runs on every push to protected `main`. One job builds and installs the Python wheel, verifies its packaged configuration and requires the selected integration nodes to pass. The other type-checks and builds Foundry from its lockfile. A newer push cancels the superseded fast guard. The guard, legacy full CI and commit screening have separate concurrency keys and use the same shared GitHub-hosted runners. Legacy full CI writes the existing dependency caches until scheduled Tier 3 takes over the full profile.

### Nightly full suite

The [CI workflow](.github/workflows/ci.yml) schedules the full profile every six hours on GitHub-hosted runners. The cron starts after the top of each scheduled hour to reduce exposure to peak scheduling load. The plan requires protected `main` and binds the checkout to the scheduled event SHA. It uses both Python versions, the existing platform-specific owners and the same expected skip manifest as main push CI. The `Nightly full suite result` check is outside the merge gate.

BalootX QA records the start time from Actions and verifies the attempt, commit and tree using the digest-verified `nightly-full-result-<attempt>` artifact. The artifact retains the rollup result and producer conclusions for seven days, including when required work failed or was incomplete. Use the same run's Python shard receipts and coverage result to reconcile node and phase totals, and the producer logs and artifacts to identify failures. Record absent runs and absent rollup artifacts as missing evidence. Mark incomplete producer evidence as partial and keep unverified totals `UNKNOWN`.

Tier 3 requires a complete green rollup, provider job records for every required producer and matrix leg in the current scheduled attempt, and the Foundry artifact from that attempt's successful Foundry job.

G4.1 qualifies the GitHub default CodeQL setup using two independent provider records for the same protected main SHA. The latest-created managed Actions run must succeed, with five successful Analyze jobs from that run's current attempt. Every current attempt for the same SHA with a provider timestamp at or after the selected attempt must have completed successfully. Each configured category needs its latest exact-SHA CodeQL analysis with the expected build mode, an empty error, positive rules coverage and a distinct completed SARIF upload. UTC timestamps order records within their respective streams. The receipt carries managed run, attempt and job IDs alongside separate analysis and SARIF IDs. [Actions jobs API](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt) · [Code Scanning API](https://docs.github.com/en/rest/code-scanning/code-scanning#list-code-scanning-analyses-for-a-repository)

Before and after signing, CI verifies that protected main still points to the scheduled SHA and that the latest records in both CodeQL streams agree across the read of open high and critical alerts. The runtime must verify its attestation against the scheduled source, workflow and run attempt. The verified signing certificate must identify a GitHub-hosted runner. Drift, incomplete or ambiguous provider evidence, or an open high or critical alert holds promotion. The `tier3-lkgr-runtime` artifact records the final alert observation alongside the rollup, provider job and artifact evidence, and archive and attestation digests. Qualify receipt by DEV when the environment resumes.

BalootX QA files a Kind Bug issue titled `Nightly full suite red: <date>` the same day for red, missing or partial results, with the run link when available. Treat flaky failures as High-priority bugs and fix or revert them. The retired producer and pickup receipts are historical. Record the first actual scheduled result and cadence evidence on [#109](https://github.com/BalootX/balootx-platform/issues/109). [Retired pickup record](https://github.com/BalootX/balootx-platform/issues/140#issuecomment-7282722080)

### Test coverage

BalootX QA owns tests at every layer, the end-to-end journey catalogue, coverage, red and flaky tests, nightly results, and the pre-release sweep. QA routes pipeline faults to BalootX Delivery.

The Python shards share a deadline derived from each job's timeout. The full matrix requires heavy OR-Tools coverage for every Python version it selects. The Linux file runner rejects skipped collection and unexpected skip or xfail phases. [Expected skip phases](ci/expected-pytest-skips.txt) identify the exact nodes and prerequisites for checks that run outside those file lanes.

The [current archive verifier](scripts/verify_archive.py) requires a fresh pytest phase receipt for every selected file. It compares the collected nodes with the packaged test inventory and requires exactly the two Git-dependent node deselections in its source-only boundary. It accepts only the declared skip phases and reasons, including the [Windows archive policy](ci/expected-archive-windows-pytest-skips.txt). The final audit handoff verifies these receipts against the archive, source manifest, pytest configuration and clean workspace, and the report records the Python and pytest versions. Run the current verifier to produce this evidence for the final handoff. The versioned archive verifiers retain their historical replay formats.

The clean archive verifier runs the synthetic AAC checks. Provision full FFmpeg and FFprobe on the isolated verifier host's `PATH` before starting standalone verification, including when launching via the Windows archive launcher. The verifier records both versions before running the suites. The [verifier container](Dockerfile) installs FFmpeg and FFprobe from the base image's pinned Debian snapshot. Hosted CI and the nightly pool use the [pinned Noble package set](.github/ffmpeg/noble-amd64.sha256).

The final audit handoff accepts the Windows archive launcher's CPU-ceiling diagnostic as optional text. Both version 1 receipt shapes must pass the same archive and execution checks.

- Add property and edge-case tests for code that handles untrusted or varied input, including parsers, limits, time zones and daylight saving transitions, schedules, slot sequencing and caption windows. Put long runs in the nightly profile.
- Every bug that reached `main` adds its failing case as a regression test or a golden-case row. Retain the failing reproduction before the fix and the passing result after it. Re-run the same reproduction on landed `main` and record the result on the issue.

### CI-only PC rule

- Keep PC work to Git edits and commits plus the required pre-push deny check and privacy screen. Close shells when their step ends.
- The installed guard is the only reader of the deny inputs. Workers run it and read only its class counts. No agent opens, prints or copies the input file.
- Required PR preflight checks the opener's account identity from the event against the commit identity policy, since GitHub uses the opener as the squash author. See [the hosted workflow](.github/workflows/ci.yml).
- Run tests, lint, scrubs, builds and renders through the [hosted CI profiles](#ci), including focused checks. Use the [hosted QA journeys](ci/TIMINGS.md#hosted-qa-journeys) for supported targeted checks.
- Use free GitHub-hosted runners for public repository checks. Qualify private CI on GitHub-hosted runners. Hold private execution until the exact job and its storage have verified included allowance or documented zero-cost coverage.
- If a check has no CI job, add one in the same PR.
- Preflight compares the committed package resource mirrors with their source files before CI regenerates resources in the test shards.

### Contributor commands

Use the [CI-only PC rule](#ci-only-pc-rule) and [hosted profiles](#ci) for checks and builds. Run Python commands from the repository root and npm commands from the [Foundry](src/baloot_platform/service/foundry_dashboard) or [Remotion](src/baloot_platform/video/remotion) package.

| Task | Command |
| --- | --- |
| Python setup (3.12 or 3.13) | `python -m pip install -e ".[dev,grpc,security]"` |
| Foundry and Remotion setup | `npm ci --ignore-scripts --no-audit --no-fund` |
| Python lint | `python -m ruff check --select E9,F63,F7,F82 src scripts sdk/python tests ci/critical_review.py ci/commit_screen.py ci/tier3.py` |
| Format edited Python files | `python -m ruff format <edited-python-files>` |
| Typecheck | Foundry `npm run check`. Remotion `npm run typecheck`. |
| Fast test | `python -m pytest -q tests/test_ci_hosted_contract.py tests/test_repository_structure.py tests/test_media_render_artifact.py` |
| Full test | Use the [hosted full profile](#ci). |
| Build | Python `python -m pip wheel --no-deps .`. Foundry `npm run build`. |
| Run on a development host | After building the dashboard, set `BALOOT_HOST=127.0.0.1`, run `baloot-api` and open `/foundry`. For browser checks, use the [Foundry verification guide](docs/UI_VERIFICATION.md). |

### Commit identity policy

[Commit identities](ci/commit-identities.json) lists approved pull request opener account IDs and exact name and address pairs for public project, bot and AI-tool attribution. A row's `use` applies to all checked fields or only the `Signed-off-by` trailer. The no-reply rule and the approved Dependabot deviation are recorded below. Preflight validates the policy against the [commit identity schema](schemas/contracts/commit-identities-v1.schema.json). Policy changes follow the [critical path review procedure](#merge).

The [hosted screening workflow](.github/workflows/commit-screen.yml) checks commit messages, authors, committers and identity-bearing trailers on every branch push, pull request and merge group. It reads the reviewed evaluator, policy and schema from the default branch for topic pushes, the pre-push tip for default-branch pushes, the merge parent for pull requests and the event base for merge groups. On pull requests it also requires a bot opener from the base policy, using the trusted event payload. Screening fails if required base files are missing. The merge-group range includes the candidate commit. `ci-gate` requires screening on main pushes, PRs and merge groups. Topic pushes run screening on its own.

Run the installed [privacy guard](AGENTS.md#privacy-and-public-pushes) from the candidate's worktree and publish through its guarded push command. Commit author and committer timestamps must use UTC (`+0000`). The guard screens the exact candidate before the App push.

Report exposures through [SECURITY.md](SECURITY.md). Include public issue, PR and comment edit histories in the privacy sweep. If a revision exposed private content, remove the affected revision through the approved cleanup path and verify that every remaining revision passes screening.

## Dev build

After a green protected main push, the [CI workflow](.github/workflows/ci.yml) packages the tested Foundry build in the existing API runtime image. It downloads the exact Foundry artifact ID reported by `ci-gate`, including a successful Foundry upload carried forward from the same workflow run. It waits for the container health check, then verifies health, readiness and a served Foundry asset through the published port with disposable synthetic data. It attests and retains the exact image archive and verification bundle once the smoke checks pass. PR, merge-group and diagnostic runs publish no dev runtime. Verify the archive attestation and its exact successful source run before receiving it.

## Work scheduling

A Due is the latest finish. Start Ready work at once and ship as soon as its checks pass. Every hold names its blocker and what clears it.

## Service logging

Use `baloot-api` for HTTP API traffic and `baloot-mcp` with `BALOOT_MCP_TRANSPORT=streamable-http` for MCP HTTP traffic. Their request logs carry a server-generated request ID and response status. Uvicorn applies the same logging policy in the parent and in spawned workers. The packaged service and worker commands write structured diagnostics to stderr. MCP stdio keeps stdout for JSON-RPC. Python library diagnostics keep severity, source, a trace ID and the exception type when available. Unexpected startup failures exit with status 1 and log a trace ID and exception type.

The gRPC launcher disables native diagnostic output and reports startup failures through the structured service log. Command parsers report malformed arguments with status 2 and a `--help` hint while keeping argument values private.

## Service credentials

[The service authorization policy](src/baloot_platform/service/authorization.py) defines an explicit rule for each HTTP route and gRPC method. HTTP requests without a policy entry require operator authorization. gRPC requires a policy entry before dispatch. Protected requests use a Baloot session, a scoped Baloot access token, or the configured service API key. Give the Foundry operator UI a same-origin authenticated gateway for its API, event, and media requests. Keep the service credential on the gateway.

Legacy gRPC game and attempt writes require the configured service key. SDK logout is idempotent, clears the session cookie, and revokes a valid supplied session. Other session writes follow the active CSRF policy.

Durable job reads are restricted to operators in the job's tenant. Signed token claims select the tenant. Installation-wide render outputs and video records are available to default-tenant operators. The trusted-context setting or key adds a separate requirement for operations that use complete hands.

Canonical history requires trusted context for full-state reads and operator authorization for lineage writes.

Shared-run owners can read the archived game and replay after the run completes. Render records within those responses require operator access.

For deployment setup and migration, see [Operating OIDC sign-in](docs/OIDC_OPERATIONS.md).

The PostgreSQL migration runner keeps the OIDC policy transition and its filename and SHA-256 receipts in one transaction. Identity pagination indexes build concurrently before that transaction. The migration inventory reports results in filename order. Keep the original OIDC filenames and SQL so older receipts remain valid. The runner rejects changed digests and incomplete receipt histories that cannot arise from applying the ordered files.

## Merge

- The `main` merge queue is the only path to trunk and uses squash merges only. Workers push their own short-lived branches without rewriting history and open PRs under the project's App identity. Merge, split or close an open PR within two days of its first push. The ruleset requires zero human approvals.
- Branch from protected `main` and target `main` in every PR. For dependent changes, keep the follow-up unpublished until its prerequisite merges, then apply the follow-up to a fresh branch from protected `main`. Stacked PRs are unsupported because GitHub can omit commits already on another branch from the push payload, while the commit screen requires coverage of all commits outside trusted base history.
- Changes in the [critical classes](AGENTS.md#critical-paths) require one independent full-diff review in parallel with CI. The reviewer reports all findings together and posts `VERDICT: GO <full SHA>` or `VERDICT: NO_GO <full SHA>` through the configured reviewer route. Fix every finding and its affected cases before pushing again. The same reviewer checks only the delta after a NO_GO or a change to reviewed critical files. Verify repairs with affected tests. When posting a comment verdict, use the scoped App with `pull_requests=write`, retain the publication result and check the live comments before repeating an uncertain write. A reviewer who posts new verdict input re-runs a failed `ci-gate` on that head with `gh run rerun <run-id> --failed`.
- Include this instruction in the review-delegate brief. “Return the exact-head source verdict as soon as the independent full-diff review is complete. CI runs in parallel. The reviewer or Delivery lead posts the configured NO_GO on a blocking finding, or the configured GO as soon as every other required check passes at that head, then reruns the failed `ci-gate`.”
- For changes covered by the live verdict gate, enable auto-merge and let the gate control admission. The engineering standard's `VERDICT.md` rule gives only the automated check authority to carry a GO forward. It uses the base-owned verdict logic and [critical path configuration](ci/critical-paths.json) on PRs and merge groups, requires the latest eligible verdict to be a GO, and compares the presence and blob IDs of every changed critical path between the reviewed SHA and the current head.
- The same verdict evaluator checks test coverage for PRs, merge groups and the reviewer status poster. It checks the provider's file list against the watched changes in the exact PR comparison trees. Test removals, renames and ambiguous changes to tests, fixtures, collection, support or the test toolchain require review. New or appended plain pytest assertions can pass when existing module bytes and declarations are preserved. npm manifest description and keyword edits can pass when all other fields stay the same. Missing or inconsistent comparison evidence blocks admission.
- For manual admission, including workflow edits until the App-bound cutover, require a configured reviewer's GO naming the current head before enabling auto-merge. Before pushing again, disable auto-merge and remove any queue entry. Require a GO naming the new head before re-enabling auto-merge. Any test deletion, skip or weakening requires independent review, including changes to safety-rule tests and the test-file guard allowlist. Use manual admission when the live gate misses the change.
- The reviewer-only status cutover requires a complete comment snapshot verified across the GitHub APIs. Keep the existing `ci-gate` verdict step until the designated App's `review-verdict` status is required and verified on PRs and merge groups.
- For the cutover, the authorized reviewer route records `review-verdict-input` on the exact independently reviewed PR head using the designated reviewer App. The poster checks that input alongside the base-owned review policy and emits `review-verdict` on the PR head and its merge-group commit. The writing App and PR jobs have no access to the review input route.
- For non-critical changes, the thread that made the change opens its own PR and enables auto-merge at once. The PR merges through the queue once the required CI checks are green, with no review.
- Main requires `ci-gate` and the CodeQL ruleset check. At verified reviewer cutover, add `review-verdict` as a required status bound to the designated reviewer App after verifying trusted statuses on PR heads and merge-group commits.
- Delivery owns the queue, admission gates, pipeline faults, CI health and speed, releases, deploys, rollback and alerts. Workers handle each PR.
- Act on CI and review results as they arrive. Keep host watches within the project budget and use them for queued pull requests, approved priority jumps awaiting checks, or critical pull requests with a posted verdict and pending required checks. Read other PR states through the App. Queue a green PR at its checked head when the ruleset allows it. Update its branch only for a merge conflict or an explicit up-to-date requirement.

### Pull request format

Use an imperative, specific title of at most 70 characters. Start the body with `Closes #n` when merging meets the issue's full Done-when, `Refs #n` for partial work, or `No issue: <public-safe reason>` for a small change without a public issue.

Then add `What:` for the change, `Why:` for the reason, `Test:` for the test or other verification, and `Changelog:` for one user-facing release note or `none`.

## GitHub Releases

- `public-switch-lock-tag` blocks creating, moving or deleting tags outside `v*`. `release-tags-create` lets only the project's App create `v*` tags. `release-tags-immutable` blocks everyone from moving or deleting them.
- The App creates an annotated `vX.Y.Z` tag at the milestone's approved `main` commit, then publishes the GitHub Release on that tag with `gh release create --verify-tag`. Link the milestone in the release notes. Use the PR changelog lines and verify older entries against the landed changes. After cutting the release, limit its scope to safety, privacy or data-loss fixes. Create a release branch only for an urgent fix to an already released version and delete it after shipping the fix.

## Development and staging

The project sets `staging: none`. Development and production currently have no active deployment. [Hosted CI](#ci) runs the build and verification jobs.

Use synthetic data in development and staging. Promote the same attested artifact wherever both are configured. Use forward migrations for schema corrections and keep applied revisions immutable. Record the cause and expected fix time for a held deployment within an hour.

## Media release

The [viewer-seat workflow](.github/workflows/viewer-seat-proof.yml) can run the pinned public R8 fixture by direct dispatch on protected `main`. The manual CI and nightly callers keep their three-fixture cohort. Verify the exact run, attempt, source commit and tree, job result, artifact digest and proof fields before using a receipt.

- The flagship and decision Remotion commands claim a new output directory for each invocation. An existing directory fails immediately. The Python drivers stage each render separately and move its completed files to the expected artifact paths.
- Current loudness receipts pin the [encoded meter](src/baloot_platform/video/media_validation.py), the MP4 SHA-256 and the first audio stream's absolute index and stereo AAC layout. Integrated loudness comes from the finite EBU R128 decode. The 192 kHz true-peak measurement includes the final partial block. Loudnorm diagnostics remain part of pre-encode normalization. For current admission, regenerate evidence with the current renderer and probe when a receipt predates the encoded method. Use versioned verifiers for historical replay.
- Replay prior v21 receipts with the verifier from the original revision and tree recorded in the frozen source manifest. Use its archived media, receipts, and recorded analyzer build. For current admission, re-render from the governed bundle and generate a new encoded receipt. Keep the frozen evidence with its original hashes.
- The finisher publishes its sealed sidecar before swapping in the MP4. If interrupted before the swap, the original MP4 can be finished again. If interrupted after the swap, a retry validates the exact completed output and returns its receipt. Release reports and nightly candidate evidence retain the full finisher receipt alongside the encoded measurements. The receiving checks use full FFmpeg and FFprobe to independently measure the first AAC stream in an owned snapshot of the exact MP4. They match the measurements, packet count, decoded duration and stream against the sealed receipt. Provision the same pinned media tools on the receiving host as on the producer. Release readiness requires the final MP4 inventory to match the digests and sizes in the independently verified probe. Each digest identifies the open file hashed during inventory. Readiness checks that identity against the observations before probe verification and after inventory collection.
- Standalone research-notice renders use the approved public v4 producer and require [manual render kickoff](#manual-render-kickoff). The producer writes `balootx-approved-v4-public` media and evidence. Its default output directory is `outputs/approved-v4-public` on a writable checkout. See the [rendered clip design](DESIGN.md#rendered-clips) for the presentation requirements.
- Live clip publication requires individual release approval until the clip release gate is approved. Once approved, the gate can admit clips for publication. A production deploy requires the project owner's explicit approval.
- The `nightly-synthetic-candidates` artifact contains synthetic render evidence. Check `SHA256SUMS.txt` for the complete pool and use `candidate-index.json` to bind the exact source tree, admitted media and exclusion records. Each render uses the checkout's locked renderer and the [shared synthetic name pool](examples/synthetic-clip-identity.json). The hosted pool is marked `NEVER_POST` and carries no posting ledger or caption pool.
- Schedule the public pickup daily at 09:20 UTC. On the posting PC, run `python -B -m scripts.pick_nightly_candidates --fetch-public-pool <new-directory>` from the trusted, read-only checkout and use an output directory outside it. Give the pickup a repository-scoped Actions-read App token in `GH_TOKEN`. It pins both lookups to this repository on GitHub.com, downloads the newest successful scheduled pool from `main` and records the observed `main` head and tree. The job holds if the checkout lacks the observed commit or its pickup code or kickoff authority differs from public `main`. Transfer only the `pool/` and `public-source.json` through the approved read-only handoff.
- For an approved manual qualification, pass `--dispatch-run-id <run-id>` with `--fetch-public-pool`. Pickup checks GitHub's run metadata for the configured App bot as the triggering actor, the nightly candidate workflow on `main`, a successful conclusion, and the exact live protected main SHA. It rechecks the run after download and uses the same public-only handoff. Scheduled pickup keeps its existing selection.
- Schedule one daily preparation run on the private server at 09:30 UTC with networking disabled. Run the picker with `--artifact` pointing to `pool/`, `--public-source-record` pointing to its companion record, and `--ledger`, `--caption-pool`, `--gate`, `--policy`, and `--output`. The picker requires the sealed pool to match the recorded public `main` and the selected scheduled or approved manual run, checks the record freshness and 36-hour pool limit, and uses the pinned gate against the canonical ledger and captions. Keep the ledger, caption pool, policy, reference and all outputs on the server. For manual evidence, `--artifact` without a source record still uses the live [render kickoff source comparison](#manual-render-kickoff).
- Give each server invocation its own empty picker output directory. Run the shadow builder only if the picker exits zero and produced exactly one `pick-<runId>/candidate-pick.json` in that directory. A missing, stale or mismatched pool or private input, or insufficient eligible candidates or captions, holds the pick.
- For the portable offline gate, pass the same read-only `--locations` manifest and its approved `--locations-sha` to both commands. Use the gate and policy pinned by the protected kickoff policy. The gate validates its versioned location manifest, resolves the ledger, policy, caption pool and private companion within the custody archive, and checks the bound input digests. The shadow builder verifies the gate, policy and location manifest digests recorded by the pick.
- The picker and shadow builder use [one handoff verifier](scripts/pick_nightly_candidates.py) for the current ledger, approved caption pool, sealed candidate pool, and pick structure. The picker reports `NIGHTLY_PICK_READY` for an existing handoff, including one written by a concurrent picker, only when it also matches the newly computed two-day selection and reserves. A stale or invalid handoff holds the pick and is preserved.
- Build a private shadow day with `python -B -m scripts.build_nightly_shadow_day`, using the resulting `--pick`, current `--ledger`, pinned `--caption-pool`, `--gate` and `--policy`, and a `--reference` slot manifest and its `--reference-sha`. Give it a new private `--output` directory. It maps the picks to the reference's four UTC slots, copies the primaries and reserves, and verifies synthetic names, the approved red notice and layout, omitted justification, exact viewer-seat proof at 90% or higher, and loudness evidence bound to each exact video. It checks captions against the last eight posts and the approved pool and retired-phrase rules, screens every clip against the canonical ledger, and records Policy C for each reachable primary, reserve and no-post branch in `SLOT-COMBINATION-CHECKS.json`. `shadow-day.json` and `SHA256SUMS.txt` record the checks. Policy C can rule out individual fallback branches. A failed planned primary, a clip without an eligible combination, or unresolved canonical history holds the day and returns a nonzero exit status. Every output is marked `NEVER_POST`.
- The [shadow builder](scripts/build_nightly_shadow_day.py) pins supported historical versions, source commits, file paths and per-file SHA-256 digests. Stage 2 checks every retained and shared file against those pins before recomputing the original bundle fingerprint. New renders require the current renderer revision. The `python-wheelhouse` job compares the installed historical bytes with the pinned Git tree and qualifies synthetic pools sealed with both the [historical renderer fixture](tests/fixtures/shadow-render-bundle-7e88d8ee.json.gz.b64) and the current renderer.
- Qualify the route with one scheduled or approved manual server run that exits zero and reports `qaStatus: PASS` in `shadow-day.json`. Record its exit status, both `NEVER_POST` outputs and the verified `SHA256SUMS.txt`. Exact media QA and the approved clip release gate still control publication.
- The standing clip gate records the attempt ID and exact input digests in a private audit row. The controller advances only after exit 0, a matching `RELEASED` result and exactly one private record whose attempt ID, filename digest and decoded row match that result. The gate can commit the row before returning its result. When the result is missing or mismatched, or the gate returns `AUDIT_STATE_UNCERTAIN` (exit 3), hold posting and reconcile the attempt against the private audit store and posting history before retrying.
- Require independent media QA, [engine-interest and viewer-seat proof](docs/RESEARCH_SCENARIO_V4.md#engine-interest-v1), the [approved clip presentation](DESIGN.md#rendered-clips), caption policy and a current per-platform publication history. Hold a failing or unverified clip and record the reason.
- The [account-health guard](src/baloot_platform/publishing/account_health.py) reads all required sources at admission and after acknowledgement. Before submit it requires a fresh admission and verifies the current committed upload document. Its runtime needs qualified read-only observations, independent state custody, signature verification and a verified alert receipt route. Witness each checkpoint before reading. A ready pre-submit checkpoint stays open until its verified acknowledgement. Recover unfinished work to a hold before a fresh admission and retry pending alerts from the last witnessed state. A post-acknowledgement hold blocks future slots while preserving the confirmed outcome.

### Protected slot handoff

Install [`publish_slot`](src/baloot_platform/publishing/operator.py) with the reviewed [version 1 handoff](src/baloot_platform/publishing/contracts.py) and qualified ports. The operator receives a trusted scheduled account and UTC slot independently of the handoff. The protected input port verifies the sealed day pack, current day grant, exact opened media and caption, release packet, standing invocation, and committed audit and history pins. Supply the writer's versioned reply schema through protected configuration with an independent SHA-256 pin. Use `invoke_slot_gate` to record the account's pending action and canonical request digest before sending the gate command. Sample UTC and monotonic time at Studio observation, retain the qualified clock continuity and Tower offset bounds, and cap the original transport timeout by the remaining observation and slot budgets. Advance only when the original invocation satisfies the [standing gate audit check](#media-release), the writer reports zero pending records, and verification finishes within 20 seconds of observation on both clocks. Bind the durable admission receipt to the verified publisher UTC timestamp and use that timestamp for the publication join.

Preserve exit 3 and any other uncertain invocation as UNKNOWN with an account hold. `readback_slot_gate` reopens the original invocation without admitting dispatch. When the writer reports an invocation conflict, record both digests, use the writer's original digest for readback and retain the HOLD. A bound committed non-release records settlement after verified grant revocation. This includes a finalized refusal before the gate child starts. For a child refusal, bind the ordered execution timeline to the original stored observation and slot cutoff, and compare UTC duration with monotonic elapsed time using the protected receiver's qualified clock tolerance. A verified-absence reply can arrive while the original call is still in flight. Keep the reservation until the slot cutoff has passed and protected no-dispatch settlement acknowledges durable closure of that invocation. Preserve a durable UNKNOWN terminal and store the settlement evidence separately. If an admission exists or may have created a custody fence and the native intent is absent, bind the durable no-dispatch proof to the original invocation and terminal. Hold the account until the protected service independently verifies zero native presses and acknowledges settlement for that proof. Deliver settlement revocation and alerts outside the account and slot locks while the durable reservation remains. Verify the reservation and terminal again before clearing the reservation. The grant expires at the last approved slot's deadline. A preparation receipt carries no release authority.

Before arming dispatch, check the current grant, owned document, exact attachment and composer readbacks, current approval, account health, and resolved prior slot history. Bind the qualified native guard to those checks and the same approval authority at both event edges. The native emitter must enforce the original deadline at each actual event and reject deferred emission. Record the pending native action under the account lock before claiming the exclusive intent, and read it back before accessing the transport. This record blocks admission for later slots even if the first process stops before updating the day hold or delivering an alert. Clear it after verified custody readback. Missing capabilities or failed joins hold the slot. Use the trusted scheduled key to record a malformed handoff refusal.

Keep the intent and first terminal in a protected, grant-pinned state root that survives restart. Qualify file and directory synchronization and independent readback on the installed store. The reference file adapter requires hard links, atomic replacement, exclusive locks and directory synchronization. An installation with a different store must meet the same atomicity and durability at every crash boundary. Reopen the native transport's durable receipts by intent ID. Use the structured native attempt result to retain a reported day HOLD under the account lock, including when the native hold or notice could not be verified. Keep those receipts at their owning store. A possible late effect holds every later slot for that account until verified owner clearance, including after UTC rollover. Keep one hold record per triggering UTC day under the account lock and notify the Master through the protected channel. Use the hold digest as the notice idempotency key. Persist the verified notice acknowledgement under that digest and retry unacknowledged delivery with the same key. A later incident can replace a day record after verified owner clearance of the prior hold. Reopen any original intent for read-only recovery, preserving UNKNOWN and recording a separate, attributed reconciliation receipt when account-bound platform evidence resolves it. A missing post alone does not prove zero native presses. Record a late approval withdrawal and use read-only reconciliation. Revoke the affected day grant and alert on HOLD, UNKNOWN or rollback.

The operator invokes a protected custody port and holds no canonical ledger credentials. Stage the gate-owned outcome receipt in the packet's evidence directory under the verified execution pin and verify its exact digest. For confirmed posts, carry the verified actual caption digest, permalink account and ordered native-start-to-observation UTC range.

Send a durable native UNKNOWN terminal and its original intent to the protected receipt service as a typed update without reconciliation. The service verifies the evidence, installs its immutable envelope, and invokes the local custody intake. Accept the exact update digest after durable HOLD acknowledgement. Keep the admission fence while acknowledgement is uncertain and retry delivery of those same bytes. Stage any recovered evidence against the original intent after UNKNOWN intake is verified. The protected writer resolves a confirmed post or proven zero presses under a separate Master authorization. A durable enqueued or possibly late native event prevents zero-press reconciliation. The operator verifies the authorized resolution through canonical readback.

The Master alone issues day grants through the protected sealed, digest-chained journal. Revocations are appended entries. The protected grant port reads the authenticated current journal head and verifies the exact issue and any later revocation through that head. Bind the grant to the account, day pack, approved UTC slot and expiry. Qualify the custody receiver by proving it rechecks that authority under its mutation lock, validates the gate-owned receipt, compares the expected ledger preimage, and commits with idempotence by slot and confirmed post ID. Require independent readback of the committed resolution. A fresh operator issues its first append only after custody exit 4 returns canonical absence bound to the exact update digest and the operator commits a durable attempt record. Every restarted operator can only read the canonical ledger through custody. A custody transaction checks both its absolute UTC cutoff and its monotonic budget. Live work is bounded by the sealed slot deadline and the custody I/O window. Post-slot recovery shares one 20-second budget across UNKNOWN intake, execution-receipt staging and canonical readback. Grant reads and each command exchange use the remaining time. `exchange(raw, timeout_seconds)` bounds the caller's wait. The receiver must independently enforce the sealed UTC slot deadline under its mutation lock at append commit. Receipt adapters must stop waiting at the remaining time and report timeout by raising `TimeoutError` or `TimeoutExpired`. A timeout is uncertain. It preserves the pending reservation and any durable attempt for exact readback without append replay. Retain custody checks and verified refusals across restart and report custody uncertainty separately from platform outcome and account health. Keep dependent slots on HOLD while the outcome or custody write is uncertain. Resolve conflicts through custody with the original evidence.

Qualify the installed caller, guards and writer together with dispatch disabled and a harmless sink. Verify one simulated event pair on the allowed path, true zero on denial, restart after an interrupted event or lost acknowledgement, and one custody mutation with exact history readback. Keep proof on the protected evidence path and use synthetic fixtures in hosted CI. For rollback, revoke the grant and retain the original audit, intent, terminal and reconciliation records.

### Manual render kickoff

At each batch kickoff, run the following as the source checkout owner from a trusted public-main checkout with the project dependencies installed. Set `WORKER_IMAGE` to the selected local video-worker image. Use absolute paths for the clean, full-history `SOURCE_CHECKOUT`, the selected `BUILD_RECEIPT`, the new `KICKOFF_RECEIPT`, and the pre-created `OUTPUT_DIR`. Keep both receipts and the output directory outside the checkout. The [shared preflight](scripts/render_kickoff.py) writes its verdict to the kickoff receipt.

```sh
set -eu
IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$WORKER_IMAGE")
SOURCE_HEAD=$(git -C "$SOURCE_CHECKOUT" rev-parse HEAD)
SOURCE_TREE=$(git -C "$SOURCE_CHECKOUT" rev-parse 'HEAD^{tree}')

python -I -B scripts/render_kickoff.py --checkout "$SOURCE_CHECKOUT" \
  --source-head "$SOURCE_HEAD" --source-tree "$SOURCE_TREE" \
  --build-receipt "$BUILD_RECEIPT" --image-id "$IMAGE_ID" > "$KICKOFF_RECEIPT"
```

The command resolves public `main` outside any Git checkout and fetches the observed commit into the selected checkout's Git object store if needed. It checks its own script, policy and schema against that commit. The selected checkout must be clean and its pinned tree must match public `main` across the repository, subject to the [reviewed exclusions](scripts/render-kickoff.json). A pin outside main's history must contain every merged commit affecting that scope. The verdict identifies a missing merged commit when available and binds the input commit and tree to the selected worker image.

Stdout always carries one JSON verdict with `schemaVersion` (`1`), `status`, `sourceHead`, `sourceTree`, `imageId`, `packageLockSha256`, `mainHead`, `checkedAt` (UTC), `missingRendererCommit`, and `reason`. Unavailable evidence is `null`. Exit `0` carries `passed` or `help`, exit `1` carries a refusal, and exit `2` carries a usage error. Proceed with a `passed` verdict. The producer checks its own commit and tree and rejects future-dated receipts or receipts older than the configured limit. Run kickoff again before starting a producer with an expired receipt.

In the same shell, launch the producer with the inspected image ID. UID `10001` must own the checkout, be able to read both receipts, and have write access to the output directory.

```sh
docker run --rm --pull=never --network none --read-only --user 10001 \
  --workdir /checkout --tmpfs /tmp \
  --mount "type=bind,source=$SOURCE_CHECKOUT,target=/checkout,readonly" \
  --mount "type=bind,source=$BUILD_RECEIPT,target=/build-receipt.json,readonly" \
  --mount "type=bind,source=$KICKOFF_RECEIPT,target=/kickoff-receipt.json,readonly" \
  --mount "type=bind,source=$OUTPUT_DIR,target=/output" \
  --env BALOOT_ROOT=/checkout --env PYTHONPATH=/checkout/src \
  --env BALOOT_RENDER_BUILD_RECEIPT=/build-receipt.json \
  --env BALOOT_RENDER_KICKOFF_RECEIPT=/kickoff-receipt.json \
  --env "BALOOT_RENDER_IMAGE_ID=$IMAGE_ID" \
  "$IMAGE_ID" python -B -m scripts.render_research_notice \
    --source-head "$SOURCE_HEAD" --source-tree "$SOURCE_TREE" --output /output
```

Before building a render bundle, the public producer verifies that the recorded build digest, image stamp and installed Remotion lockfile match the checkout. It compares production npm dependencies to the lockfile and Python dependencies to the inventory recorded by the [video-worker build](Dockerfile). It rejects missing or extra packages, version drift, and Python constraints that differ from the checkout. It emits a JSON admission record on stderr with the source commit and tree, image ID, lockfile and constraints digests, and kickoff identity. Completed output carries the same bindings. The worker disables [persistent bundle caching](https://www.remotion.dev/docs/bundle#enablecaching) to keep the installed runtime read-only.

The hosted `remotion-image-parity` job exercises this preflight with the built image's default user and synthetic receipts. For deployed-worker qualification, capture the admission record from the approved receiving launcher with the exact public-main checkout, deployed image ID, build receipt and fresh kickoff receipt. A separate receiving launcher needs to invoke the same producer preflight and retain its receipt before starting a render.

## Rollback

- Apply the [revert-first procedure](#dev-promotion-and-revert-first) to Tier 2 and Tier 3 failures. For other failures on `main` or in the merge queue, revert the breaking change if the failure persists for 30 minutes. For a bad code release, start a revert branch at current `main`, run `git revert <squash-merge-sha>` and submit the revert through the [merge queue](#merge).
- For a media release regression, stop affected releases and restore the last approved release configuration and artifact pins. Reconcile any completed or uncertain publish in the audit ledger before resuming.

## Deviations

| Rule | BalootX reason | Review date |
| --- | --- | --- |
| Protected squash without a merge queue | The current queue remains the protected path during the three-tier migration. Remove it after all three tiers and PR privacy coverage have passed hosted verification. | 2026-12-06 |
| `ci-gate` runs without a skip condition | The manual viewer-seat proof and QA journey lanes run their own proof checks. | 2026-12-22 |
| Measured per-job limits in `.github/ci-timings.json` | BalootX Delivery needs [current per-job p95 samples](https://github.com/BalootX/balootx-platform/issues/156) before setting measured limits. | 2026-12-11 |
| Release tags and GitHub Releases | The first release awaits the milestone's approved commit. BalootX Delivery tracks the [tag and GitHub Release](https://github.com/BalootX/balootx-platform/issues/102). Clips follow the [media release path](#media-release). | 2026-12-22 |
| One attested artifact across environments | No single attested artifact is promoted across environments. Clip releases use individually verified media artifacts. | 2026-12-22 |
| Committed Python lockfile and locked CI installs | There is no Python lockfile. CI resolves dependencies from the ranges in [pyproject.toml](pyproject.toml) for installs and wheel builds. | 2026-12-22 |
| Tracked pre-commit and pre-push hooks | Hosted preflight runs lint and focused tests. Contributors run the [privacy guard](AGENTS.md#privacy-and-public-pushes) as a separate pre-push command. | 2026-12-22 |
| Private data and identifier screening in CI on branch pushes and merge groups | The [push guard](AGENTS.md#privacy-and-public-pushes) screens the pushes it handles. Review branch-push and merge-group coverage in [hosted enforcement](https://github.com/BalootX/balootx-platform/issues/158). | 2026-12-08 |
| PR size targets | BalootX Delivery needs the [generated-file markers](https://github.com/BalootX/balootx-platform/issues/252) before measuring PR size p50 and p95. | 2026-12-06 |
| Protection of network identifiers in source code | The push guard screens private values. General URL and IP literals in source await the [hosted source-literal check](https://github.com/BalootX/balootx-platform/issues/252) owned by BalootX Delivery. | 2026-12-06 |
| No-reply-only commit identities, which protect against committing a human-reachable address | Dependabot adds a GitHub role mailbox in its `Signed-off-by` trailer. GitHub provides no option to remove it, and the sign-off appears on both the [branch commit](https://github.com/BalootX/balootx-platform/commit/e27cc970f3cb8553fe19184e72101e7cec38447b) and the [squash on main](https://github.com/BalootX/balootx-platform/commit/79e25fa4cfef3c4dc934c26435428538db02c18e). The exact pair is approved for `Signed-off-by` only. Decided by BalootX Master, 26 Nov, after one independent review. Review the [commit-screen workflow](.github/workflows/commit-screen.yml) results on merged heads. [#159](https://github.com/BalootX/balootx-platform/issues/159#issuecomment-7192485136) | 2026-12-31 |
| PR feedback (`ci-gate`) p50 under 1 min and p95 under 2 min | `ci-gate` reports after every affected job finishes. The Python shards, Foundry Playwright suite and media renders contribute to that time. Measure p50 and p95 over first-attempt PR runs on the [Tier 1 gate](https://github.com/BalootX/balootx-platform/pull/335). Use the [CI timing samples](ci/TIMINGS.md) and [per-job measurements](https://github.com/BalootX/balootx-platform/issues/156) to identify the slow jobs. | 2026-12-07 |
