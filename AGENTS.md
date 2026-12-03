# BalootX

## Project facts

- Repository and main branch: [BalootX/balootx-platform](https://github.com/BalootX/balootx-platform), `main`.
- [Project board](https://github.com/orgs/BalootX/projects/1) and [release milestones](https://github.com/BalootX/balootx-platform/milestones).
- Leads: BalootX Master, BalootX Delivery, BalootX QA and BalootX Design.
- UI project: yes. [CI](DELIVERY.md#ci) is in use. [Application environments](DELIVERY.md#development-and-staging) are paused.

## Links

- [Delivery](DELIVERY.md), [design](DESIGN.md) and [UI verification](docs/UI_VERIFICATION.md).
- Engineering standard (version in [DELIVERY.md](DELIVERY.md)) and project-delivery orchestration skill.

When this file disagrees with code or configuration, the code wins. Correct this file in the same PR. Turn recurring mistakes into deterministic checks before adding another instruction.

## Product, vision and current goal

BalootX combines a Saudi Baloot rules engine, the Foundry research dashboard, and clips that explain card-play decisions for players and researchers.

**Vision (two years).** Make BalootX an Arabic-first place to learn and study Saudi Baloot through reproducible games, verifiable explanations, and lessons that teams can publish across supported channels.

**Built for the long run**
- Keep one authority for legal play, replay, and proof. Derive explanations and media from that evidence within the observer and role boundaries.
- Use versioned configuration to vary organisation and channel policy while reusing the same rules, evidence, and audit contracts.
- Preserve Arabic-first, right-to-left and accessible experiences across the dashboard and learning material.

**Current goal.** Turn legally replayable synthetic scenarios into verifiable, observer-safe explanations and media. Establish a two-day released buffer and a reliable four-post daily cadence.

## Commands

In hosted CI, run `python -m pytest -q tests/test_package_resources.py` from the repository root for a focused check. See the [contributor commands](DELIVERY.md#contributor-commands) and [Foundry browser guide](docs/UI_VERIFICATION.md).

## Project limits

| Limit | Reason and what to do | Enforcement |
| --- | --- | --- |
| Keep tests, lint, builds, scrubs and renders off the posting PC, including focused checks. | They can starve time-sensitive work. Use the [hosted profiles](DELIVERY.md#ci) or the [approved hosted QA journey](ci/TIMINGS.md#hosted-qa-journeys) for the affected check. | The [workflow](.github/workflows/ci.yml) runs focused preflight and the selected hosted jobs. Required `ci-gate` checks their results. |
| Keep sensitive material out of public Git, fixtures and logs. | Publication can expose real people or operations. Keep credentials, personal and customer data, account and session details, private infrastructure and instructions, live captions and publication records private. Use synthetic fixtures and local test services, with deploy credentials in the target secret store. | Run the [pre-push privacy screen](#privacy-and-public-pushes). The [hosted commit screen](.github/workflows/commit-screen.yml) checks commit and PR opener identity. |
| Derive public evidence from the permitted observer view. | Hidden hands, future actions and unrestricted solver evidence can invalidate a result or expose restricted information. Use the engine's observer projection and the [adjudication boundary](docs/ADJUDICATION_RESEARCH_BOUNDARY.md). | [Projection](tests/test_observer_information_projection.py) and [research observer-safety checks](tests/test_research_v4_observer_safety.py) reject out-of-scope evidence. |
| Change rules and contracts at their owning source. | Parallel copies can disagree on legal play, proof or replay. The Python engine owns rules, transitions and replay. Use the [authority map](docs/architecture/authority-map.json) to find the owners of other contracts, then update their packaged and generated copies. | [Resource parity](tests/test_package_resources.py) and [OpenAPI drift](tests/test_openapi_drift.py) catch stale copies. |
| Keep research candidates marked `NEVER_POST` out of publication. | A candidate may lack exact QA, account history, caption clearance or release approval. Use the [media release path](DELIVERY.md#media-release) to obtain those checks before release. | The [nightly seal and shadow-day regression checks](tests/test_nightly_candidates.py) bind candidate evidence and verify the hold on preparation outputs. |
| Keep the Arabic UI operable and readable across its supported views. | Right-to-left layout and access are part of the product. Use the [design contract](DESIGN.md) and verify the changed flow in the running app. | The [Foundry accessibility spec](src/baloot_platform/service/foundry_dashboard/e2e/foundry_scenario_accessibility.spec.ts) exercises keyboard, focus, touch, reflow and WCAG 2.2 AA checks in CI. |

## Coding rules

- Reuse an existing component, rule or contract where it fits. When adding one, cite the search and primary sources in the PR. Use validated, versioned configuration for variable policies and keep its history attributable.
- Read callers and reproduce the failure before editing. Include focused regression evidence, update the owning docs and test trust boundaries with controlled inputs. Re-run the fix on landed `main` and record the result.
- Validate inputs at entry. Check actor, role and ownership on the server before providing protected data or changing state. Cover allowed and denied actions. Keep the previous client contract and schema working through rollouts and use forward migrations.
- Record instants in UTC and schedules in their named time zone. Give background work deduplication keys, use deadlines, and reconcile an uncertain external write before another attempt.
- Use request or trace IDs in structured logs and return safe errors. Page growing lists and check query plans for lookups. Keep a valid replay, a bounded result and exact proof distinct as described in the [Scenario V4 contract](docs/RESEARCH_SCENARIO_V4.md).

## Critical paths

Critical paths get one independent review; every other change merges on green CI with no review.

Use [Delivery's independent review procedure](DELIVERY.md#merge) for the [critical paths](ci/critical-paths.json). Those paths cover production, credentials, personal or customer data, uncovered safety rules, publication, hosts that hold real data, rules that open outside access, and repository protection, CI and release controls. DEV, CI and test host changes use passing tests and a ready rollback when none of the critical classes apply. The r8 clip release gate requires its independent review. Once every project safety rule has end-to-end coverage recorded here, covered rules merge on green CI. A new safety rule needs review until its test lands.

## Data safety

The service holds data outside Git. Consult the [personal-data retention inventory](docs/DATA_RETENTION.md) before changing storage, deletion or exports. Preserve immutable release evidence and follow the [rollback procedure](DELIVERY.md#rollback).

## Privacy and public pushes

Before pushing, run the project privacy guard on the exact candidate. It screens changed files, commit metadata, the branch name and the proposed PR title and body. Use the [pull request format](DELIVERY.md#pull-request-format).

Report an exposure through [private vulnerability reporting](SECURITY.md) and revoke and rotate any exposed credential immediately.
