BEGIN;

CREATE INDEX IF NOT EXISTS oidc_transactions_expiry_idx
  ON security.oidc_transactions(expires_at, state);

CREATE FUNCTION security.prune_expired_oidc_transactions() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  IF NOT has_table_privilege(session_user, 'security.oidc_transactions', 'INSERT') THEN
    RAISE EXCEPTION 'OIDC transaction write access is required' USING ERRCODE = '42501';
  END IF;

  WITH expired AS (
    SELECT state FROM security.oidc_transactions
    WHERE expires_at <= statement_timestamp()
    ORDER BY expires_at, state
    LIMIT 64
    FOR UPDATE SKIP LOCKED
  )
  DELETE FROM security.oidc_transactions AS item
  USING expired
  WHERE item.state = expired.state;
END;
$$;

COMMIT;
