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

## Architecture and single sources

Edit the owning source and regenerate copies. See the [authority map](docs/architecture/authority-map.json) and [rules engine](src/baloot_platform/core/engine.py).

## Commands

In hosted CI, run `python -m pytest -q tests/test_package_resources.py` from the repository root for a focused check. See the [contributor commands](DELIVERY.md#contributor-commands) and [Foundry browser guide](docs/UI_VERIFICATION.md).

## Project limits

| Limit | Reason and what to do | Enforcement |
| --- | --- | --- |
| Keep tests, lint, builds, scrubs and renders off the posting PC. | They can starve posting. Use the [hosted profiles](DELIVERY.md#ci) or a [hosted QA journey](ci/TIMINGS.md#hosted-qa-journeys). | The [workflow](.github/workflows/ci.yml) checks focused preflight and selected jobs in `ci-gate`. |
| Keep sensitive material out of public Git, fixtures and logs. | Protect credentials, personal and customer data, account and session details, private infrastructure and instructions, live captions and publication records. Use synthetic fixtures, local test services and the target secret store. | Run the [privacy screen](#privacy-and-public-pushes). The [hosted commit screen](.github/workflows/commit-screen.yml) checks commit and PR opener identity. |
| Derive public evidence from the permitted observer view. | Hidden hands, future actions and unrestricted proof can expose information or invalidate results. Use the engine projection and [adjudication boundary](docs/ADJUDICATION_RESEARCH_BOUNDARY.md). | See the [safety-rule tests](#covered-safety-rules). |
| Change rules and contracts at their [owning source](#architecture-and-single-sources). | Parallel copies can disagree on legal play, proof or replay. | [Resource parity](tests/test_package_resources.py) and [OpenAPI drift](tests/test_openapi_drift.py) catch stale copies. |
| Keep research candidates marked `NEVER_POST` out of publication. | Use the [media release path](DELIVERY.md#media-release) for exact media QA, account history, caption clearance and release approval. | See the [safety-rule tests](#covered-safety-rules). |
| Keep the Arabic UI operable and readable. | Right-to-left layout and access are part of the product. Follow [Design](DESIGN.md) and verify the flow in the app. | The [Foundry accessibility spec](src/baloot_platform/service/foundry_dashboard/e2e/foundry_scenario_accessibility.spec.ts) checks keyboard, focus, touch, reflow and WCAG 2.2 AA. |

## Coding rules

- Reuse an existing component, rule or contract where it fits. When adding one, cite the search and primary sources in the PR. Use validated, versioned configuration for variable policies and keep its history attributable.
- Read callers and reproduce the failure before editing. Include focused regression evidence, update the owning docs and test trust boundaries with controlled inputs. Re-run the fix on landed `main` and record the result.
- Validate inputs at entry. Check actor, role and ownership on the server before providing protected data or changing state. Cover allowed and denied actions. Keep the previous client contract and schema working through rollouts and use forward migrations.
- Record instants in UTC and schedules in their named time zone. Give background work deduplication keys, use deadlines, and reconcile an uncertain external write before another attempt.
- Use request or trace IDs in structured logs and return safe errors. Page growing lists and check query plans for lookups. Keep a valid replay, a bounded result and exact proof distinct as described in the [Scenario V4 contract](docs/RESEARCH_SCENARIO_V4.md).

## Critical paths

Use [independent review](DELIVERY.md#merge) for [critical paths](ci/critical-paths.json) covering production, credentials, personal or customer data, uncovered safety rules, publication, hosts with real data, outside access, repository protection, CI and release gates, including the r8 clip gate. Non-critical DEV, CI and test host changes need passing tests and a ready rollback. Safety rules need review until every rule has recorded end-to-end coverage. New rules need review until their tests land.

Owner approval governs spending, owner-granted access, production deployments, release dates, destructive operations on real data, public disclosure of private material and project closure. Merge non-critical changes on green [required CI](DELIVERY.md#merge).

### Covered safety rules

- Replay synthetic scenarios through legal actions and verify scores. [Fixture replay](tests/test_nightly_candidates.py)
- Limit public evidence to visible hands and plays, and strip private proof. [Engine](tests/test_observer_information_projection.py), [research](tests/test_research_v4_observer_safety.py), [scenes](tests/test_scene_timeline.py)
- Require trusted access before returning operator proof. [Audit route](tests/test_research_api_contract_closure.py)
- Withhold governed challenge answers until the configured disclosure step. [Challenge publication](tests/test_foundry_challenge_publication.py)
- Keep sealed candidates and shadow-day outputs held for publication. [Pool seal, pickup and shadow day](tests/test_nightly_candidates.py)
- Bind clip admission evidence to the exact media and approved inputs. [Layout](tests/test_research_notice.py), [media seal](tests/test_nightly_candidates.py), [gate handoff](tests/test_slot_sequencer.py)

## Data safety

The service holds data outside Git. Consult the [personal-data retention inventory](docs/DATA_RETENTION.md) before changing storage, deletion or exports. Preserve immutable release evidence and follow the [rollback procedure](DELIVERY.md#rollback).

## Privacy and public pushes

Before pushing, run the project privacy guard on the exact candidate. It screens changed files, commit metadata, the branch name and the proposed PR title and body. Use the [pull request format](DELIVERY.md#pull-request-format).

Report an exposure through [private vulnerability reporting](SECURITY.md) and revoke and rotate any exposed credential immediately.
