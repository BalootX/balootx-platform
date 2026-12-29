-- Cover tenant-scoped queue listings and ordered event polling without a sort.
CREATE INDEX IF NOT EXISTS jobs_list_idx
    ON jobs(tenant_id, status, created_at DESC, job_id DESC);
CREATE INDEX IF NOT EXISTS job_events_job_idx
    ON job_events(job_id, id);
