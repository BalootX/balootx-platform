# BalootX

Repository: [BalootX/balootx-platform](https://github.com/BalootX/balootx-platform) (`main`).
Related docs: [DELIVERY.md](DELIVERY.md), [DESIGN.md](DESIGN.md), [UI verification](docs/UI_VERIFICATION.md), [DATA_RETENTION.md](docs/DATA_RETENTION.md).

When this file disagrees with code or configuration, the code wins — update this file in the same PR.

## Product and architecture

BalootX combines a Saudi Baloot rules engine, the Foundry research dashboard, and rendered clips that explain card-play decisions for players and researchers.

- **Single rules authority**: The Python engine (`src/baloot_platform/`) owns legal play, state transitions, replay, and exact proof (with native C++ solver in `native/` and OR-Tools verification). Use [docs/architecture/authority-map.json](docs/architecture/authority-map.json) to locate contract owners and sync generated/packaged copies.
- **Observer-safe evidence**: Explanations and media must be derived strictly from the permitted observer view via the engine's observer projection and the [adjudication boundary](docs/ADJUDICATION_RESEARCH_BOUNDARY.md).
- **Arabic-first, RTL, accessible UI**: Foundry (`src/baloot_platform/service/foundry_dashboard/`) and rendered media (`src/baloot_platform/video/remotion/`) preserve Arabic-first, right-to-left, WCAG 2.2 AA experiences per [DESIGN.md](DESIGN.md).
- **Versioned configuration**: Vary organisation and channel policy through validated, versioned configuration rather than hardcoded branches.

## Commands

Run Python commands from the repository root and npm commands from `src/baloot_platform/service/foundry_dashboard` or `src/baloot_platform/video/remotion`. See [DELIVERY.md](DELIVERY.md#contributor-commands) for the full table.

- Lint: `python -m ruff check --select E9,F63,F7,F82 src scripts sdk/python tests ci/tier3.py`
- Fast checks: `python -m pytest -q tests/test_ci_hosted_contract.py tests/test_repository_structure.py tests/test_media_render_artifact.py tests/test_package_resources.py`
- Resource & OpenAPI sync: `python -P scripts/sync_package_resources.py && python -P scripts/generate_openapi.py`
- Foundry check & build: `npm run check && npm run build`
- Remotion check & tests: `npm run typecheck && npm test`

## Product invariants

| Invariant | Requirement | Verification |
| --- | --- | --- |
| Observer safety | Never leak hidden hands, future actions, or unrestricted solver state into public evidence or clips. | [test_observer_information_projection.py](tests/test_observer_information_projection.py), [test_research_v4_observer_safety.py](tests/test_research_v4_observer_safety.py) |
| Contract & resource parity | Edit rules, schemas, configs, migrations, and OpenAPI at their owning source and regenerate packaged copies. | [test_package_resources.py](tests/test_package_resources.py), [test_openapi_drift.py](tests/test_openapi_drift.py) |
| Candidate publication hold | Keep research candidates marked `NEVER_POST` out of publication until media QA, caption clearance, and release checks pass. | [test_nightly_candidates.py](tests/test_nightly_candidates.py) |
| Arabic RTL & accessibility | Keep supported Foundry views keyboard-, touch-, zoom-, reflow-, and screen-reader-accessible. | [foundry_scenario_accessibility.spec.ts](src/baloot_platform/service/foundry_dashboard/e2e/foundry_scenario_accessibility.spec.ts) |
| Secret & data hygiene | Keep credentials, personal/customer data, live captions, and private infrastructure out of public Git, fixtures, and logs; use synthetic fixtures only. | Report exposures via [SECURITY.md](SECURITY.md) |

## Coding guidelines

- Reuse existing components, rules, and contracts before introducing new ones.
- Read callers and reproduce failures before editing; add focused regression tests for bug fixes.
- Validate inputs at entry, enforce actor/role/ownership checks server-side (`src/baloot_platform/service/authorization.py`), and keep forward migrations backward-compatible across rollouts.
- Record timestamps in UTC and schedules in their named time zone; use deduplication keys and deadlines for background work.
- Include request/trace IDs in structured logs, return safe errors, paginate growing lists, and keep valid replay, bounded search, and exact proof distinct ([Scenario V4 contract](docs/RESEARCH_SCENARIO_V4.md)).
- Consult [docs/DATA_RETENTION.md](docs/DATA_RETENTION.md) before changing storage, deletion, or export behavior.

## Anti-Over-Engineering

- Never add custom agent hooks, git/gh publication wrappers, standing multi-lead schedules, or process-policing CI checks without an explicit owner request.
- No Prevention Decision Ladder: fix product bugs with product tests; never turn one-off LLM slips into permanent governance scripts or prompt bloat.
- Rely on native GitHub controls (branch rulesets, Secret Scanning, Push Protection, Environments) and OS/IAM environment isolation rather than custom Python guards.
- Use plain `git` and `gh` directly.
