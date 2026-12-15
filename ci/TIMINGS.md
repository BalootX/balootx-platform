# Hosted CI timing

Baseline from [Actions run 44068917758](https://github.com/BalootX/balootx-platform/actions/runs/44068917758), attempt 1. Times use the job API and retained execution receipts. Workflow span from the first job start to the final job completion was 36m 19s. The API run span including setup and finalization was 36m 21s.

| Metric | Baseline | Replacement |
| --- | ---: | --- |
| Workflow API span | 36m 21s | 13m 39s |
| Workflow job span | 2,179 s | 816 s |
| Job duration p50 / p90 (33 baseline, 42 replacement jobs) | 553 s / 889 s | 352 s / 609 s |
| Created-to-start p90, including matrix cap | 944 s | 2 s |
| Slot-release-to-start, four waiting fast legs | 1-3 s | NOT_RUN |
| Slowest fast producer | 1,065 s | 763 s |
| Slowest backend producer | 867 s | NOT_RUN |
| Slowest heavy producer | 889 s | NOT_RUN |
| Media producer / render step | 735 s / 575 s | NOT_RUN |
| Fast single-file shard / other fast shards | 1.02 / 2.92-3.24 cores | NOT_RUN |
| Heavy shard average CPU occupancy | 1.02 of 4 cores | NOT_RUN |
| Sampled package cache lookups | 0 hits / 13 | NOT_RUN |

The previous concurrency cap held late Python shards in the queue. The replacement run sampled a cap of 10 per Python matrix. See the [CI workflow](../.github/workflows/ci.yml) for current matrix limits. The file worker pool retains four cores and the node runners use four isolated subprocesses. Recorded file and node phase timings balance the work. The unified executor and four other slow files with complete passing phase receipts join the existing two-version node matrix. The golden resource test and the timing-sensitive serial lanes keep their existing file-level checks. Native release and Python wheels are built once per applicable toolchain. Media outputs fan out from the same generated bundles and retain parity, decode and release-evidence checks.

The replacement figures come from [run 44170428047](https://github.com/BalootX/balootx-platform/actions/runs/44170428047) at `951ecbc4`. That run failed qualification. All 22 Python producers started within two seconds, and the slowest job was Python 3.12 fast shard 1.

Use the next exact-head run to recalculate this table. Compare job durations, queue time and per-job CPU use before adding shards. The repository cache budget is 10 GB. Each key has one producer that saves on main pushes, while PR and shard jobs restore.

Report scoped PR timings by change type. A docs-only run exercises the smoke path, while SDK and Foundry runs exercise their named producers and the Python 3.12 and 3.13 affected-test jobs. Record the full fallback separately because workflow changes select it.

Each PR has one CI concurrency group. A new run for that PR supersedes the previous run. Main pushes, workflow dispatches and merge-group runs each use a distinct run-ID group with cancellation disabled. Track cancelled runs and their runner minutes separately from completed PR gate timings.

CI builds the committed Dockerfile's full `video-worker` target on main pushes and on PRs that change worker inputs, including Foundry UI changes copied with `src`. It verifies that the built image's recorded SHA-256 and installed Remotion production dependencies match the checkout's lockfile. Main pushes populate the BuildKit cache, and PRs can restore it.

The worker build uses the digest in [the BuildKit image declaration](Dockerfile.buildkit). The Python base image digest also selects the Debian archive snapshot recorded by that image. Dockerfile Python installs use [the exact constraints](../requirements-docker.txt), and worker parity checks the installed Python versions alongside Remotion. The existing Docker and pip Dependabot updates cover these inputs. When a Python dependency changes its requirements, refresh the affected constraints together so the hosted build can verify the result.

For the main merge queue, GitHub requests checks on the temporary merge-group ref. CI verifies the checkout against the event's head SHA and runs the same full producer and Python shard profile as a main push. The gate reports on that SHA. PRs keep scoped feedback, and main pushes keep the full post-merge run. Merge groups can restore caches. Only main pushes save them.

## Commit screening queues

On 2026-12-08 at 09:57 UTC the Actions API listed 44 pending standalone screens and 10 pending PR screens routed to the same group as the PR `plan` job. The oldest of the pending standalone screens had waited 1h 44m since job creation. [Oldest screen](https://github.com/BalootX/balootx-platform/actions/runs/48017510270/job/147310074974)

The screening workflow gives topic pushes, PRs, main pushes and merge groups separate concurrency keys on the same shared GitHub-hosted runners. Each queue allows one active screen and up to 100 waiting jobs. As before, GitHub cancels new arrivals when their queue is full. Topic pushes can fill their own queue only. Check the standalone workflow's cancelled runs on the affected push SHA for screens that did not run. `ci-gate` fails if a required screen is cancelled. Earlier runs keep their original group until they finish. [Screening workflow](../.github/workflows/commit-screen.yml) · [GitHub queue limits](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)

## PR hosted job slots

The standing PR heavy-pool size is five, temporarily raised to ten. Set `PR_HOSTED_SLOT_COUNT` back to five when pending PR jobs stay under 20 for 2 h, by 2026-12-11T10:00Z at the latest, or immediately if the release-cut CI queues. Main-push and merge-group jobs each use four producer keys. Other CI events share the first four standard producer keys with PR jobs. [Configured workflow](../.github/workflows/ci.yml)

## CI gating queues

Each of the standard, main-push and merge-group families has one `plan` key and one key shared by `preflight` and `ci-gate`. Each key allows one active job, adding up to six concurrent runner jobs. With ten PR producer slots the repository-controlled ceiling is 30 jobs (18 producer slots, six gating keys, four screening keys and two main fast guard jobs), or 35 with one five-job managed CodeQL run. The shared 180-job enterprise ceiling also covers other repositories and workflows, so GitHub may still delay pickup. [Shared hosted capacity](https://github.com/WasalX/wasalx-platform/issues/952#issuecomment-7407846644) · [Managed CodeQL sample](https://github.com/BalootX/balootx-platform/actions/runs/48035661902)

| Sample | PR `plan` time from creation to runner pickup |
| --- | --- |
| Before isolation | 95m 47s on 2026-12-08, followed by 8s of execution. [Completed plan](https://github.com/BalootX/balootx-platform/actions/runs/48017519265/job/147618967057) |
| After isolation | `NOT_RUN` |

Two other plans waited 49m 34s and 57m 59s before newer runs for their respective PRs superseded them. Both ended without a runner step. A slot 1 media producer ran while another PR's plan was pending. With `queue: max`, up to 100 jobs can wait in each group and new arrivals are cancelled if it fills. [First superseded plan](https://github.com/BalootX/balootx-platform/actions/runs/48109298471/job/147638383919) · [Second superseded plan](https://github.com/BalootX/balootx-platform/actions/runs/48106631268/job/147633190755) · [Slot 1 producer](https://github.com/BalootX/balootx-platform/actions/runs/48024779201/job/147627054590) · [Pending plan](https://github.com/BalootX/balootx-platform/actions/runs/48103244216/job/147629078031) · [GitHub concurrency semantics](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency#using-concurrency-in-different-scenarios)

Compare job creation to runner pickup for standalone `screen`, reusable `commit-screen / screen`, and PR `plan` on the first overlapping runs after rollout. Record `ci-gate` separately because it also waits for required producers.

## Hosted QA journeys

In Actions, open the [ci workflow](../.github/workflows/ci.yml), choose **Run workflow**, and select one `qa-journey` on the intended ref. Leave `viewer-seat-proof` off. The default `none` preserves the existing manual CI and viewer-seat dispatches.

| Choice | Synthetic checks | Coverage gaps |
| --- | --- | --- |
| `foundry` | Arabic RTL authoring, validation and estimate against a local service. The run and result views use synthetic campaign responses. A Python check compiles and replays a synthetic research auction. | Full solver execution from the browser remains open. Screenshots cover Foundry's supported dark presentation in desktop and phone Chromium. |
| `api-sdk` | In-process research API, Python SDK request and response contracts, Go client tests, and TypeScript compilation. | TypeScript runtime, full transport and role coverage remain open. |
| `replay-adjudication` | Replay audit, restricted referee evidence in a temporary store, and observer-safe projection. | Reviewer and observer UI coverage remains open. |
| `clip-render-bundle` | Deterministic observer-safe bundles, rejection of mixed perspectives, and synthetic player names and Arabic RTL scene metadata. | Pixel rendering and playback are exercised by the full CI media jobs. |

Each `qa-journey-<choice>-results` artifact retains the dispatched commit and tree and the selected test reports or logs. The SDK lane verifies fresh Go test and package outcomes from its JSON event stream. The Foundry lane requires a passing named case per project and validates the exact six PNGs retained in `qa-journey-foundry-screenshots`. Artifacts are retained for seven days. Inspect the run conclusion before treating its artifacts as passing evidence.

Each `media-render` shard requires a `media-stage-logs-<shard>-attempt-<attempt>` artifact. Its `status.json` binds the workflow stages and child receipts to the checkout commit and tree, Actions run and attempt, and shard. It records failed, cancelled and never-started stages, and retains stage logs and child receipts. A cancelled job can retain partial logs when the runner reaches finalization. If GitHub stops the runner before upload, use the Actions cancellation record and treat diagnostics as unavailable.

The [public producer admission preflight](../DELIVERY.md#manual-render-kickoff) runs the checksum and installed dependency comparisons inside the selected worker. Use the deployed launcher's source-bound admission record to qualify that worker.

CODEOWNERS protects the CI control plane, including the gate, plan, coverage guard, launchers, and their startup and import paths. Media and release verifiers are product checks reviewed with the product. Existing ownership of verifier scripts governs review of changes to those files.

### Scene Preview WebVTT safe-area check

BalootX QA performs this step for each target player that displays a WebVTT sidecar. Use the exact hosted render's generated Scene Preview, clip, track and render bundle. Serve the preview and media together over HTTP, select the clip, and enable captions. Native video players expose the active cue text and timing through `TextTrack`. The browser draws the cue boxes internally and exposes no standard DOM rectangle for them.

Inspect every cue while it is active, both with the player's controls visible and after they hide. Use the displayed video image rectangle, excluding letterboxing. Convert each `vertical_social_v1` inset in the bundle's `presentation.safe_areas` from composition pixels to display pixels using the displayed image width and height. Use those boundaries for comparison because Scene Preview's inset toggle draws a generic guide. Pass only when every visible cue box lies wholly within those four boundaries in every supported playback mode that displays the sidecar. An unreadable track or unavailable target mode leaves the check unverified. Record an empty sidecar as not applicable after confirming it contains no cues.

Record PASS, FAIL, unverified or not applicable on the private media QA item for the exact clip. Include the hosted run and attempt, player and version, playback modes, clip and track SHA-256, and screenshots of the cues with the calculated boundaries marked. Record the cue timestamp and crossed edge for any failure.
