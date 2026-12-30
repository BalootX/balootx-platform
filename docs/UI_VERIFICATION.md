# UI verification

See [the design contract](../DESIGN.md) for visual and accessibility requirements.

## Run Foundry

Use the [Foundry job](../.github/workflows/ci.yml) for normal hosted checks or the [hosted Foundry QA journey](../ci/TIMINGS.md#hosted-qa-journeys) for its focused desktop and mobile case. For a targeted reproduction on Linux, match CI's Python 3.13 and Node.js 22 and start from the repository root in a clean test environment (see [CI overview](../DELIVERY.md#ci)).

```sh
python -m pip install -e '.[dev,grpc,security]'
cd src/baloot_platform/service/foundry_dashboard
npm ci --ignore-scripts --no-audit --no-fund
foundry_run_dir=$(mktemp -d)
./node_modules/.bin/playwright install --with-deps chromium
BALOOT_REUSE_OPERATOR_E2E_SERVER=0 \
PLAYWRIGHT_JSON_OUTPUT_FILE="$foundry_run_dir/results.json" \
npm run test:operator-e2e -- --reporter=json
```

The [Playwright configuration](../src/baloot_platform/service/foundry_dashboard/e2e/playwright.config.cjs) starts the [fixture API](../tests/browser/serve_foundry_operator_e2e.py) on demand and waits for loopback port 8174 to report healthy. It uses a temporary local data store, synthetic family data and a generated test API key. The tests navigate to `/foundry` and use the installed package's assets on the normal service route. The config selects Chromium desktop, mobile touch, reduced motion and zoom coverage by test tag. Leave server reuse disabled for exact-source verification.

Import `test` from the [Foundry fixture module](../src/baloot_platform/service/foundry_dashboard/e2e/openapiFixtures.ts) when adding a spec. The hosted suite checks fulfilled API responses against [OpenAPI](../api/openapi.json) using their request method and path and their response status and media type. Pages created outside the test context need the `watchApiFixtures` fixture, as in the performance sampler. The [validator](../tests/browser/validate_foundry_api_fixtures.py) records narrowly scoped exceptions for intentional failures.

## Feature map

| Journey | Fixture and coverage | Remaining coverage |
| --- | --- | --- |
| Select a bundle, author a scenario and estimate the plan | The [catalog spec](../src/baloot_platform/service/foundry_dashboard/e2e/foundry_catalog_authoring.spec.ts) uses the seeded local catalog and exercises public bundle selection, recipe constraints, rule authority and estimate feedback. | Add cases for a changed bundle or operator role when its behavior goes beyond these fixtures. |
| Edit and reload a private family | The [family spec](../src/baloot_platform/service/foundry_dashboard/e2e/foundry_family_configuration.spec.ts) exercises the typed form against a disposable configuration store. | Real account and production persistence are outside the fixture. |
| Schedule a profile draft in Settings | The [schedule spec](../src/baloot_platform/service/foundry_dashboard/e2e/foundry_profile_schedule.spec.ts) follows `/configuration-studio` in Arabic RTL desktop and phone projects with a UTC browser. It checks scope preservation, including the `*` room key, validation, reload, the cleared schedule, refusals for an existing published match, and denied writes against the disposable store. | The Foundry receipt retains the saved and refused states. |
| Recover when Settings reads fail | The [recovery spec](../src/baloot_platform/service/foundry_dashboard/e2e/foundry_settings_recovery.spec.ts) uses the normal Settings redirect at 1280 CSS px and on a 390 CSS px touch viewport. It checks registry, revision and schema failures, Tab and Enter or touch retry, focus after access refusal and recovery, both 503 and 403 response orders, independent notices, and typed editing after a family change. The [accessibility spec](../src/baloot_platform/service/foundry_dashboard/e2e/foundry_scenario_accessibility.spec.ts) also checks that switching families on a phone during startup opens the selected draft in the JSON editor. | Browser checks cover live-region semantics and focus. Screen-reader speech requires separate verification. |
| Validate, run and inspect proof or results | The [operator journey](../src/baloot_platform/service/foundry_dashboard/e2e/foundry_ortools_operator.spec.ts) and [live-result spec](../src/baloot_platform/service/foundry_dashboard/e2e/research_live_result_latency.spec.ts) exercise browser state and evidence displays with synthetic campaign responses where indicated. | Full solver execution initiated from the browser remains open. |
| Navigate and read Arabic UI | The [accessibility spec](../src/baloot_platform/service/foundry_dashboard/e2e/foundry_scenario_accessibility.spec.ts) checks keyboard and touch navigation, focus restoration, live regions, zoom, reflow and reduced motion. The [workspace navigation spec](../src/baloot_platform/service/foundry_dashboard/e2e/foundry_workspace_navigation.spec.ts) checks first-viewport actions and touch targets, Arabic label fit and keyboard order, the current workspace, and the reduced-motion jump. The [audit-card spec](../src/baloot_platform/service/foundry_dashboard/e2e/audit_cards.spec.ts) captures the rendered card variants. | Use visual inspection and the applicable WCAG criteria for any changed state outside the existing cases. |
| Recover from an expired Foundry request | The [timeout spec](../src/baloot_platform/service/foundry_dashboard/e2e/foundry_request_timeout.spec.ts) expires one request in the default served dashboard and checks the Arabic guidance in the status notice. | |
| Verify served play or media surfaces | The [QA journeys](../ci/TIMINGS.md#hosted-qa-journeys) record replay, adjudication and clip-bundle scope. The [media CI jobs](../DELIVERY.md#ci) exercise rendering and playback checks. | Foundry's browser suite does not cover `/app`, `/play`, `/c` or live posting. |

## Record what ran

For a UI change, exercise the affected state in the running app on the exact candidate. Record the commit, route, browser project, fixture, actions and observed result. Link the report and a screenshot or trace that shows the changed state. Inspect the hosted artifacts or a browser on the approved executor. A build or type check alone cannot confirm the visible behavior. Expand coverage to touch or keyboard, RTL, zoom or reduced motion when the change affects it.

For a bug fix, run the same focused case against the old revision, then against the candidate. Retain the expected failure and the passing result with the PR. For a browser regression, append the spec and `--grep` selectors to the existing command and keep the fixture constant. After merge, re-run the case against the landed `main` SHA and attach that receipt to the issue. Record whether each result came from the hosted lane or the approved executor.
