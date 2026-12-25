-- v5 新库：处理器授权、任务与回执。升级旧表时保留历史批次的空 run_id。
CREATE TABLE processor_access (
    user_id bigint NOT NULL REFERENCES users,
    processor text NOT NULL,
    enabled boolean NOT NULL,
    policy_revision uuid NOT NULL,
    approved_inputs text[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (user_id, processor)
);

CREATE TABLE processing_tasks (
    user_id bigint NOT NULL,
    id uuid NOT NULL,
    raw_data_id uuid NOT NULL,
    processor text NOT NULL,
    processor_version text NOT NULL,
    policy_revision uuid NOT NULL,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','succeeded','failed','cancelled','rejected')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    claim_id uuid,
    lease_until timestamptz,
    result_count integer CHECK (result_count >= 0),
    failure text,
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    run_id uuid,
    rejection_reason text,
    rejection_message text,
    CONSTRAINT processing_tasks_rejection_check CHECK (
        (status='rejected') = (rejection_reason IS NOT NULL) AND
        (status='rejected') = (rejection_message IS NOT NULL) AND
        (status<>'rejected' OR (run_id IS NOT NULL AND attempts>0
            AND length(rejection_reason) BETWEEN 1 AND 64
            AND length(rejection_message) BETWEEN 1 AND 256))),
    PRIMARY KEY (user_id, id),
    FOREIGN KEY (user_id, processor) REFERENCES processor_access,
    CHECK ((status = 'running') = (claim_id IS NOT NULL)),
    CHECK ((status = 'running') = (lease_until IS NOT NULL)),
    CHECK ((status = 'succeeded') = (result_count IS NOT NULL)),
    CHECK ((status = 'failed') = (failure IS NOT NULL))
);
CREATE UNIQUE INDEX one_active_processing ON processing_tasks (user_id, raw_data_id, processor)
    WHERE status IN ('queued','running');
CREATE INDEX processing_next ON processing_tasks (created_at, id) WHERE status IN ('queued','running');
CREATE INDEX processing_source ON processing_tasks (user_id, raw_data_id, processor, created_at, id);
CREATE INDEX processing_live_queue ON processing_tasks (run_id,created_at,id)
    WHERE run_id IS NOT NULL AND status IN ('queued','running');

-- 手工重新处理与失败重试都可重放同一请求，但不得重新产生副作用。
CREATE TABLE processing_requests (
    user_id bigint NOT NULL,
    request_id uuid NOT NULL,
    processing_id uuid NOT NULL,
    retry boolean NOT NULL,
    policy_revision uuid NOT NULL,
    PRIMARY KEY (user_id, request_id),
    FOREIGN KEY (user_id, processing_id) REFERENCES processing_tasks
);
