-- SQLite counterpart of ../036_api_load_indexes.sql.
-- SQLite's jobs primary key is named id. PostgreSQL uses job_id.
CREATE INDEX IF NOT EXISTS jobs_list_idx
    ON jobs(tenant_id, status, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS job_events_job_idx
    ON job_events(job_id, id);
