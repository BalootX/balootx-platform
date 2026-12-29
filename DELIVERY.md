# BalootX delivery

## CI

[The CI workflow](.github/workflows/ci.yml) runs on GitHub-hosted runners and reports the required `ci-gate` status check on `main`.

| Event or lane | Checks |
| --- | --- |
| Pull request | Every PR runs `plan`, `preflight`, dependency review, and the required `ci-gate`. Ordinary PRs use [affected checks](scripts/ci_scope.py) with Python source/test changes mapped to affected tests plus observer, research-safety, package-resource, and OpenAPI parity invariants. Foundry, Remotion, native, SDK, identity/PostgreSQL, and Docker ownership selects only its owning checks. `full-ci` restores the complete profile. |
| Main push and merge group | Full profile: Python 3.12/3.13 wheelhouse and fast/backend/heavy shards with coverage verification, native C++ build and ASan/UBSan sanitizers, Windows-only pytest nodes, PostgreSQL configuration and identity migrations, Foundry Vitest + Playwright + bundle parity, SDK tests, Remotion checks, video-worker image parity, media render and release smoke, and dev-runtime container smoke test. |
| Scheduled full suite (every 6 h) | Full profile on `main` under `Nightly full suite result`, followed by managed CodeQL and attested runtime provenance checks (`ci/tier3.py`) for last-known-good (LKGR) qualification. |
| Manual dispatch | Full diagnostics (`CI diagnostic result`), [viewer-seat proof cohort](.github/workflows/viewer-seat-proof.yml), or one [hosted QA journey](ci/TIMINGS.md#hosted-qa-journeys) (`foundry`, `api-sdk`, `replay-adjudication`, `clip-render-bundle`). |
| [Nightly candidates](.github/workflows/nightly-candidates.yml) | Generates, proves, and seals synthetic candidate clips daily at 00:17 UTC and runs the viewer-seat proof cohort. |

Any new `tests/test_*.py` file needs `seconds` and `shardSeconds` entries in [.github/python-test-durations.json](.github/python-test-durations.json). Keep actions pinned by commit SHA and workflow permissions minimal.

## Contributor commands

Run Python commands from the repository root and npm commands from `src/baloot_platform/service/foundry_dashboard` or `src/baloot_platform/video/remotion`.

| Task | Command |
| --- | --- |
| Python setup (3.12 or 3.13) | `python -m pip install -e ".[dev,grpc,security]"` |
| Foundry / Remotion setup | `npm ci --ignore-scripts --no-audit --no-fund` |
| Python lint | `python -m ruff check --select E9,F63,F7,F82 src scripts sdk/python tests ci/tier3.py` |
| Format Python | `python -m ruff format <files>` |
| Typecheck | Foundry `npm run check`; Remotion `npm run typecheck` |
| Fast test | `python -m pytest -q tests/test_ci_hosted_contract.py tests/test_repository_structure.py tests/test_media_render_artifact.py tests/test_package_resources.py` |
| Build | Python `python -m pip wheel --no-deps .`; Foundry `npm run build` |
| Local dev server | Build Foundry, set `BALOOT_HOST=127.0.0.1`, run `baloot-api`, open `/foundry` (see [UI verification](docs/UI_VERIFICATION.md)) |

## Merging and releases

- Target `main` via pull request using squash merge. Merge once `ci-gate` and CodeQL checks are green.
- Tag approved release commits with annotated `vX.Y.Z` tags and publish via `gh release create --verify-tag`.
- Run `python -P scripts/sync_package_resources.py` and `python -P scripts/generate_openapi.py` whenever authoritative schemas, configs, migrations, or API contracts change.
- For Foundry bundle or OpenAPI client drift in CI, inspect the uploaded candidate/repair artifact and update the committed assets in `src/baloot_platform/service/static/foundry` or `src/baloot_platform/service/foundry_dashboard/src/api/generated`.

## Service logging

`baloot-api` (HTTP) and `baloot-mcp` (`BALOOT_MCP_TRANSPORT=streamable-http`) emit structured logs with request IDs and status codes to stderr (keeping MCP stdio stdout clean for JSON-RPC). HTTP routes and gRPC methods are governed by [authorization policy](src/baloot_platform/service/authorization.py). For OIDC deployment and PostgreSQL migrations, see [OIDC operations](docs/OIDC_OPERATIONS.md).

## Media release

- Hosted synthetic pools (`nightly-synthetic-candidates`) are sealed with `SHA256SUMS.txt` and `candidate-index.json`, use synthetic names from [synthetic-clip-identity.json](examples/synthetic-clip-identity.json), and remain marked `NEVER_POST`.
- Independent media QA, [viewer-seat proof](docs/RESEARCH_SCENARIO_V4.md#engine-interest-v1), [clip design](DESIGN.md#rendered-clips), loudness verification ([media_validation.py](src/baloot_platform/video/media_validation.py)), and [account-health checks](src/baloot_platform/publishing/account_health.py) gate live publication.
- Prepare offline picks and shadow days with `scripts/pick_nightly_candidates.py` and `scripts/build_nightly_shadow_day.py`.
- At the first-post freeze, recovery from a source hold requires an approved manual dispatch of [Nightly synthetic candidates](.github/workflows/nightly-candidates.yml) on the live protected `main` head on D-2 only, two days before the first post. Use the successful run with `--dispatch-run-id` and apply the same seal, tree and freshness checks. If no eligible pool has been picked up by 18:00 UTC on D-2, drop that first-post date and notify the Master that turn. A queued or running dispatch does not meet the cutoff.

### Protected slot handoff

Install [`publish_slot`](src/baloot_platform/publishing/operator.py) with the reviewed [version 1 handoff](src/baloot_platform/publishing/contracts.py) and qualified ports. The operator receives a trusted scheduled account and UTC slot independently of the handoff. The protected input port verifies the sealed day pack, current day grant, exact opened media and caption, release packet, standing invocation, and committed audit and history pins. Supply the writer's versioned reply schema through protected configuration with an independent SHA-256 pin. Use `invoke_slot_gate` to record the account's pending action and canonical request digest before sending the gate command. Advance only on the durable receipt for the original invocation's exit 0, `RELEASED`, and exactly one matching committed audit row with none pending. Preserve an uncertain invocation as UNKNOWN with an account hold. `readback_slot_gate` reopens the original invocation and supplies evidence for reconciliation. Settle a reserved action on verified gate readback or a recorded no-submit terminal with a verified absent native intent. The grant expires at the last approved slot's deadline. A preparation receipt carries no release authority.

Before arming dispatch, check the current grant, owned document, exact attachment and composer readbacks, current approval, account health, and resolved prior slot history. Bind the qualified native guard to those checks and the same approval authority at both event edges. The native emitter must enforce the original deadline at each actual event and reject deferred emission. Record the pending native action under the account lock before claiming the exclusive intent, and read it back before accessing the transport. This record blocks admission for later slots even if the first process stops before updating the day hold or delivering an alert. Clear it after verified custody readback. Missing capabilities or failed joins hold the slot. Use the trusted scheduled key to record a malformed handoff refusal.

Keep the intent and first terminal in a protected, grant-pinned state root that survives restart. Qualify file and directory synchronization and independent readback on the installed store. The reference file adapter requires hard links, atomic replacement, exclusive locks and directory synchronization. An installation with a different store must meet the same atomicity and durability at every crash boundary. Reopen the native transport's durable receipts by intent ID. Use the structured native attempt result to retain a reported day HOLD under the account lock, including when the native hold or notice could not be verified. Keep those receipts at their owning store. A possible late effect holds every later slot for that account until verified owner clearance, including after UTC rollover. Keep one hold record per triggering UTC day under the account lock and notify the Master through the protected channel. Use the hold digest as the notice idempotency key. Persist the verified notice acknowledgement under that digest and retry unacknowledged delivery with the same key. A later incident can replace a day record after verified owner clearance of the prior hold. Reopen any original intent for read-only recovery, preserving UNKNOWN and recording a separate, attributed reconciliation receipt when account-bound platform evidence resolves it. A missing post alone does not prove zero native presses. Record a late approval withdrawal and use read-only reconciliation. Revoke the affected day grant and alert on HOLD, UNKNOWN or rollback.

The operator invokes a protected custody port and holds no canonical ledger credentials. Stage the gate-owned outcome receipt in the packet's evidence directory under the verified execution pin and verify its exact digest.

Send a durable native UNKNOWN terminal and its original intent to the protected receipt service as a typed update without reconciliation. The service verifies the evidence, installs its immutable envelope, and invokes the local custody intake. Accept the exact update digest after durable HOLD acknowledgement. Keep the admission fence while acknowledgement is uncertain and retry delivery of those same bytes. Stage any recovered evidence against the original intent for the separately authorized writer after UNKNOWN intake is verified.

The Master alone issues day grants through the protected sealed, digest-chained journal. Revocations are appended entries. The protected grant port reads the authenticated current journal head and verifies the exact issue and any later revocation through that head. Bind the grant to the account, day pack, approved UTC slot and expiry. Qualify the custody receiver by proving it rechecks that authority under its mutation lock, validates the gate-owned receipt, compares the expected ledger preimage, and commits with idempotence by slot and confirmed post ID. Require independent readback of the committed resolution. A fresh operator issues its first append only after custody exit 4 returns canonical absence bound to the exact update digest and the operator commits a durable attempt record. Every restarted operator can only read the canonical ledger through custody. Retain custody checks and verified refusals across restart and report custody uncertainty separately from platform outcome and account health. Keep dependent slots on HOLD while the outcome or custody write is uncertain. Resolve conflicts through custody with the original evidence.

Qualify the installed caller, guards and writer together with dispatch disabled and a harmless sink. Verify one simulated event pair on the allowed path, true zero on denial, restart after an interrupted event or lost acknowledgement, and one custody mutation with exact history readback. Keep proof on the protected evidence path and use synthetic fixtures in hosted CI. For rollback, revoke the grant and retain the original audit, intent, terminal and reconciliation records.

### Manual render kickoff

Generate a source-bound kickoff receipt with `scripts/render_kickoff.py` before invoking the `video-worker` container (`scripts/render_research_notice.py`):

```sh
IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$WORKER_IMAGE")
SOURCE_HEAD=$(git -C "$SOURCE_CHECKOUT" rev-parse HEAD)
SOURCE_TREE=$(git -C "$SOURCE_CHECKOUT" rev-parse 'HEAD^{tree}')
python -I -B scripts/render_kickoff.py --checkout "$SOURCE_CHECKOUT" \
  --source-head "$SOURCE_HEAD" --source-tree "$SOURCE_TREE" \
  --build-receipt "$BUILD_RECEIPT" --image-id "$IMAGE_ID" > "$KICKOFF_RECEIPT"
```

Run the read-only `video-worker` image (`--network none --read-only --user 10001`) mounting the checkout, build receipt, kickoff receipt, and output directory.

## Rollback

- For a breaking commit on `main`, branch from `main`, run `git revert <squash-merge-sha>`, and merge through a pull request.
- For a media release regression, pause affected releases, restore the last approved configuration and artifact pins, and reconcile uncertain publishes in the audit ledger before resuming.
