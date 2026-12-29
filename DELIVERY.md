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
