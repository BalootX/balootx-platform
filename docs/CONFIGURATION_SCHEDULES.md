# Configuration revision schedules

Profile and bundle creation accept optional effective bounds in both REST API
versions. Use an ISO date-time with `Z` or an explicit UTC offset for
`effectiveFrom`, `effectiveUntil` and `atTime`. The v1 registry retains its
legacy UTC interpretation of offsetless input and stores new bounds in UTC.
Before schedule support, v2 treated offsetless absolute bounds as UTC. The v2
profile and bundle creation routes now return HTTP 422 for those bounds. If
your client relied on implicit UTC, append `Z` to the values it sends. Use the
ISO `T` separator for local wall times.

For a local schedule, supply an IANA zone and at least one wall-time bound in
`localSchedule`. The configuration studio sends this shape directly.
Omit `localSchedule` for instant-only or unscheduled revisions.

```json
{
  "localSchedule": {
    "timeZone": "America/New_York",
    "effectiveFrom": "2026-07-01T12:00"
  }
}
```

Supply each bound once. The start is inclusive and the end is exclusive.
Nonexistent and ambiguous local times are rejected with the field name. For a
repeated hour, choose an unambiguous wall time or specify the intended instant
with its explicit offset.

A bounded bundle publication keeps the existing publication for the previous
release and records the scheduled revision in the same scope. In a scope used
by packaged runtime bootstrap, publish a verified replacement with no time
bounds and 100% rollout before publishing or promoting a bounded revision.
If that underlying publication is missing or unusable, the store refuses the
bounded publication before changing the bundle or its audit history. The current
release verifies the complete scheduled predecessor chain before using the
first revision whose window includes the requested instant.
Only a NULL successor link denotes an absent successor. A malformed link
leaves the runtime unavailable until an administrator restores a valid revision.
The selected revision remains subject to its rollout policy. An immediate,
unscheduled publication ends the schedule. The previous release continues to
use the underlying publication before, during and after a scheduled window.
The current service reads the anchor, linked history, selected components,
audit verification, and invalidation epoch in one database snapshot. Concurrent
retirement can select the schedule from before or after the commit, with all
these values from the same state.
Packaged Research scopes retain their packaged publication for the previous
service during immediate replacements as well. The current service can use a
replacement in that same scope. Both Research scopes are registered before the
global startup check, so authenticated recovery cannot publish a Research
replacement that would strand the previous service. Restore an unbounded,
full-rollout revision with the packaged content before replacing it in a scope
that lacks a usable packaged publication.
Processes load a verified runtime bundle at startup. Restart them at a
scheduled boundary to load the newly effective bundle. Startup selects within
its configured scope and has no rollout subject, so a partial rollout cannot
become effective for startup. Historical replay can still read the exact
revision by ID.

New revisions retain the wall times and zone in `localSchedule` and continue
returning UTC instants in `effectiveFrom` and `effectiveUntil`. Identical
content and schedules reuse the existing revision. A different schedule for
existing content returns HTTP 409 and identifies the conflicting revision.
The gRPC create messages have no schedule fields and keep their original
content-only reuse behavior.

The server reads zone rules from the pinned IANA data package and records the
rule version in `localSchedule.zoneDataVersion`. On resolution it checks that
the current rules still yield the saved UTC instants. On a fresh lookup, the
resolver visits candidate scopes in precedence order. Within each scope it
can inspect several published bundle histories when `bundleId` is omitted.
It verifies the links and schedules in each history it reaches before checking
the effective window and rollout eligibility. An invalid history visited
before selection aborts the lookup, even if its bad revision is outside the
window. The first eligible bundle ends the search. Only the selected bundle's
component revisions are checked, and a component failure aborts resolution
without trying a later bundle. Later histories and lower-priority scopes are
outside that lookup. Supplying `bundleId` limits the search to that bundle.

For schedule integrity failures, REST reports HTTP 503 and gRPC reports
`UNAVAILABLE`. An authenticated configuration administrator can see the failed
revision or research environment in the REST diagnosis. Other callers receive
a safe message and a request ID. Startup logs record the revision ID and
environment as structured fields.

Profile resolution verifies each candidate's schedule as it reaches the
candidate and stops at the first eligible revision. Lookups without
`atTime` apply the current clock at the next schedule boundary, including
when a higher-priority profile takes effect. Legacy Research
replay requires a unique verified match across retained published history. A
scheduled handoff preserves the underlying publication's saved recipe identity.
An unreadable revision can be ruled out when its retained publication digests
prove that it cannot match. Replay requires readjudication when an unreadable
candidate could match the recipe.

## Recover configuration after a startup failure

If no runtime bundle is effective or its verification fails at startup, HTTP
serves liveness, readiness, metrics and the authenticated configuration-admin
recovery routes.
Readiness returns HTTP 503 when configuration is unavailable. The
`baloot_research_configuration_unavailable` gauge counts affected research
environments. A research-only failure leaves the verified runtime's HTTP
routes available. The gRPC service exits before binding a port and the video
worker exits before claiming a job when either startup check fails.

While the runtime is unavailable, configuration administrators can list or
create profiles and bundles with `GET` and `POST` on `/profiles` and `/bundles`
under `/api/v1/configuration-registry` or `/api/v2/configuration`. The v1 bundle
rollback route is also available. Separate publish, retire and compile
actions, single-revision reads, event history, sign-in and token issuance
are blocked.

1. Use the configured service API key in `X-API-Key` or an unexpired
   administrator bearer token from the default tenant issued before the
   outage. The credential must authorize `baloot.config.admin` and, for v1
   list routes, `baloot.read`. API keys use the `service` role by default or
   the role specified in `X-Baloot-Role`.
2. Read `/readyz` with that credential and list the profiles and bundles in
   the affected scope. Use the lists and known-good configuration to identify
   the replacement components or rollback target.
3. Restore an effective bundle in the affected scope.
   - For a replacement, create any needed profiles with `publish: true` and
     confirm they are published before creating the bundle. A packaged
     Research scope with no usable packaged publication needs its unbounded,
     full-rollout packaged content restored first. Create the replacement
     bundle with verified published components, `publish: true`, no time
     bounds and 100% rollout. Confirm the create responses show the intended
     published revisions. Identical content can return an existing draft.
   - To restore known-good content, send
     `POST /api/v1/configuration-registry/bundles/{revisionId}:rollback` for a
     published or superseded target and supply a new semantic version in
     `newVersion`. This publishes a fresh, unscheduled revision and records
     the target and replaced publication in the same transaction.
4. Restart the affected processes and verify that the HTTP service returns
   ready at `/readyz`. A successful write alone leaves the startup failure
   in the running process.

A refused publication leaves the active revision and audit history intact.
Replace any published bundle that uses a component before retiring that
component. This includes the underlying and reachable scheduled revisions.
A retirement request for a scheduled bundle is refused if a later publication
has already displaced it, even if the revision's ETag is unchanged.
Bundle retirement commits the schedule change and both audit events together.
If the reason cannot be recorded, the current schedule stays in effect and the
same request can be retried.
Registry responses show only links the caller is authorized to read. Audit
verification covers the original stored events.

## Apply database migrations

Apply PostgreSQL migrations 033 and 034 with the current
[migration runner](../scripts/migrate_postgres.py) before starting new service
code. They follow the two identity index migrations. The migrator role needs
`CREATE` on the database to create the `baloot_migrations` receipt schema,
along with the privileges needed to execute the migrations. The first run on
an existing database without receipts replays the migration history once.
Later runs use `baloot_migrations.applied` to verify recorded migrations and
apply pending ones. The runner also rebuilds missing or invalid concurrent
indexes.
Each checksum is SHA-256 over the raw SQL file bytes, so converting LF to CRLF
on a previously recorded file triggers `Applied migration has changed`. Use
the tracked LF files from the release checkout.

SQLite adds the nullable column on open and converts historical empty bounds
to NULL when it adds the column. Historical bounds retain their effective
instants and carry no local schedule. SQLite reads legacy text without a UTC
offset as UTC and an empty bound as absent. Older timed publications without
a recorded predecessor enter the recovery flow when their window has no
effective bundle.

The schema retains content-only uniqueness. The PostgreSQL CI job writes
schedules with the new code, runs the previous revision's migration runner,
and opens both databases with the previous stores to verify their UTC reads.
It also starts both service releases before, during and after a scheduled
window on each store.
