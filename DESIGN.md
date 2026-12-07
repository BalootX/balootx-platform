# BalootX design

## Rendered clips

- Use the table-dominant vertical Saudi Arabic composition. Lead with the card-choice question, keep the cards and table legible through the choice and reveal, and use fictional player identities. The [premium profile](configs/video/premium.yaml) governs presentation and export presets.
- Keep the majlis palette from the profile's `majlis` section. The red theme uses warm wood and rug tones with sand text and brass accents. The [Remotion styles](src/baloot_platform/video/remotion/src/style.css) apply the governed palette.
- Use Noto Sans Arabic for reading, Noto Kufi Arabic Bold for short display text, and monospace for the session code. Keep Arabic text right-to-left and the code left-to-right.
- The profile flag `majlis.research_notice` enables the one-line Arabic research notice in the red header band. The numeric session-code box uses red styling. The [composition](src/baloot_platform/video/remotion/src/professional-prototype.tsx) uses separate graphics for audit media. Keep the on-screen question and the reveal clear of explanatory prose under the profile's presentation contract.
- The [research-notice renderer](scripts/render_research_notice.py) uses the [approved public v4 design binding](src/baloot_platform/video/render_bundle.py). See [Manual render kickoff](DELIVERY.md#manual-render-kickoff) for the build and kickoff receipts and the worker launch command.
- Use the safe area selected by the [premium profile's `safe_areas` section](configs/video/premium.yaml#L923) for essential text, cards and overlays. Leave the top and bottom overlay space and side gutters available. Decorative elements can extend beyond the content area.
- The [approved layout pin](src/baloot_platform/video/remotion/scripts/approved-layout-pin.json) supplies the exact table SHA-256 to the JavaScript layout gate and Python media and release validation. The [approved table](src/baloot_platform/video/remotion/scripts/approved-layout-adjacencies.json) defines the notice height and the measured overlap allowance for each element pair and phase. Recalibrate and review changes before updating the table and its pin together. Measurement renders stay out of release.

## Foundry dashboard

- Verify changed journeys in the running app using the [UI verification guide](docs/UI_VERIFICATION.md).
- The [Foundry dashboard](src/baloot_platform/service/foundry_dashboard/index.html) uses an Arabic, right-to-left layout. The [Foundry styles](src/baloot_platform/service/foundry_dashboard/src/styles.css) use Noto Sans Arabic, dark green surfaces, gold accents and semantic colors for status. Follow the existing panel, form and table patterns.
- Keep scenario authoring, proof, execution and results easy to find. Keep status understandable in text and controls operable by keyboard. Preserve responsive layouts and reduced-motion support. The scenario journey links scroll vertically with the form and can be scrolled horizontally on narrow screens. The sticky side panels and settings save bar sit below the status notice while it is shown. Focus scrolling uses the notice height to keep controls clear of it.
- The [accessibility spec](src/baloot_platform/service/foundry_dashboard/e2e/foundry_scenario_accessibility.spec.ts) supplies automated evidence for the WCAG 2.2 A and AA criteria it checks on the synthetic Foundry journeys. CI exercises notices, the overview and its readiness drawer, authoring, proof, execution, results and the advanced settings editor on desktop and mobile touch. The checks cover axe-core rules, target size, keyboard reachability, visible and unobscured focus, and live-region status. Use the [verification guide](docs/UI_VERIFICATION.md#record-what-ran) to inspect the running UI and judge additional criteria affected by the change.
- On the overview, keep readiness details disabled while their data loads and the layout is still settling. Once enabled, each detail opens by touch, mouse or keyboard.
- Keep the Foundry run drawer’s status, full title and Close control readable and operable while the body scrolls. Headings within the body scroll with their sections. Closing the drawer returns keyboard focus to the run that opened it.
- In Settings, keep the optional profile schedule collapsed and blank when cloning. Use the Settings catalogue for labels and errors, keep the zone hint visible while editing, and focus a refused field or the form message. When the server returns a matching revision outside the draft state, keep the source selected and retain the entered schedule. Show a saved draft schedule as read-only local bounds and zone.
- Prompt before switching revisions, families or workspaces with unsaved draft edits or unapplied advanced JSON text. Initial focus goes to Stay. Stay and Escape preserve the inputs and return focus to the triggering control. Discard proceeds with the requested switch. Keep both editors read-only while saving and refreshing the draft, then restore editing. A refused save leaves the edits available.
- A newer navigation choice takes precedence over a pending revision read. A pending comparison cannot open over the navigation confirmation.
- The served Settings page adds its [schedule and confirmation copy](configs/product/foundry_settings_copy_v1.yaml) to the active Settings catalogue. The localization usage manifest records those message receipts under `servedSettingsReceipts` and binds the catalogue file independently of the runtime product profile.
- The page budgets are p75 Largest Contentful Paint under 2.5 seconds and p75 Interaction to Next Paint under 200 ms.

## Browser requests

- The served pages and Foundry dashboard call the API through the [shared request deadlines](src/baloot_platform/service/static/shared/request.js). Interactive calls use the request deadline. Synchronous Research calls that run a solver or prepare a candidate use the long-call deadline, which exceeds the longest covered server budget by a stated margin. A request that reaches its deadline ends once, with no retry. It shows the profile's `request_timeout` message, which asks the person to refresh and check the result before trying again.
- Foundry uses the active bundle's shared timeout copy from the video profile when its product profile predates that message.
- The served pages load the request module through the [request loader](src/baloot_platform/service/static/shared/request-loader.js). A failed load shows the profile's `request_unavailable` message, which asks the person to try again and to refresh if it persists. The next request loads the module again.

## Served pages

- The `/app`, `/play` and `/c` pages take their visible copy from `challenge_copy` in the [premium profile](configs/video/premium.yaml). The page templates and scripts hold copy keys only. Keep the Arabic pages right-to-left, and mark room codes, game numbers and case numbers left-to-right.
- `/app` requires the full set of app copy keys declared in the [video schema](schemas/profiles/video.schema.json). The guest display name follows the identity service's length limit. Exact Research revisions keep the video payload they were saved with.
