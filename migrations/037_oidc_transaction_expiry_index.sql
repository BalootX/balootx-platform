CREATE INDEX CONCURRENTLY IF NOT EXISTS oidc_transactions_expiry_idx
  ON security.oidc_transactions(expires_at, state);
