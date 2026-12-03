# Personal-data retention

The service can hold these records outside Git. See the [project data safety rules](../AGENTS.md#data-safety).

| Personal data | Retention and deletion |
| --- | --- |
| Account and guest IDs, usernames, display names, password hashes and salts, friend links and requests | The service has no automatic expiry or account deletion flow for these rows. |
| Session IDs, token and user-agent hashes, CSRF state, and activity timestamps | Guest and local-account sessions expire according to the [identity profile](../configs/identity/optional_simple_v1.yaml). Logout revokes access. The service has no automatic row purge. |
| Linked sign-in provider IDs and claims, which can include name and email, and passkey IDs, public keys, labels and usage metadata | The service has no automatic expiry or unlink/delete flow for these rows. OIDC begin and API maintenance prune expired sign-in transactions and first-use browser proofs in bounded batches. Maintenance also runs with sign-in disabled. PostgreSQL uses its database clock for expiry and cleanup. Passkey challenges and WebSocket tickets expire or become unusable after consumption, and their backing rows have no automatic purge. |
| Room memberships, player display names and live-room reconnect-token hashes, account-linked game and attempt history, review and adjudication records, consent and other actor-linked audit records | These records have no project-wide retention period or deletion procedure. Keep them out of public fixtures and artifacts. |
| Player IDs, ability estimates and challenge response timings | Estimates are updated in place and responses are stored separately. The service has no automatic expiry or deletion flow. PostgreSQL deletes responses when their player or challenge is deleted. |
| Reviewer IDs, role verification and reputation profiles | The current profile is updated in place. The service has no automatic expiry or deletion flow. |
| Free-text decision feedback and optional reviewer names | The service has no automatic expiry or deletion flow. PostgreSQL deletes feedback when its decision is deleted. |
| Request network addresses and rate-limit activity | When enabled, the limiter keeps client network addresses as keys in process memory until restart. A later request for the same key trims timestamps older than one minute. See [service logging](../DELIVERY.md#service-logging) for the application request log fields. Deployment-level access-log retention and deletion depend on the deployment. |
