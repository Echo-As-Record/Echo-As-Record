-- v2 → v3：只放宽可发布的终态。旧 succeeded 仍是完整成功，不推断或回填覆盖信息。
-- processing.sql 在 PostgreSQL 17 上的第三个匿名表级 CHECK 约束的是 result_count 的有无。
-- 不删除非负、领取、失败或打回约束；旧约束缺失时拒绝升级。
ALTER TABLE processing_tasks
    DROP CONSTRAINT processing_tasks_status_check,
    DROP CONSTRAINT processing_tasks_check2,
    ADD COLUMN coverage jsonb,
    ADD CONSTRAINT processing_tasks_status_check CHECK (
        status IN ('queued','running','succeeded','partial','failed','cancelled','rejected')),
    ADD CONSTRAINT processing_tasks_result_presence CHECK (
        (status IN ('succeeded','partial')) = (result_count IS NOT NULL)),
    ADD CONSTRAINT processing_tasks_coverage_check CHECK (
        (status = 'partial') = (coverage IS NOT NULL) AND
        (coverage IS NULL OR (
            jsonb_typeof(coverage) = 'object' AND
            jsonb_typeof(coverage->'succeeded_units') = 'number' AND
            coverage->>'succeeded_units' ~ '^[1-9][0-9]*$' AND
            jsonb_typeof(coverage->'failed_units') = 'number' AND
            coverage->>'failed_units' ~ '^[1-9][0-9]*$' AND
            jsonb_typeof(coverage->'gaps') = 'array' AND
            jsonb_typeof(coverage->'gaps_truncated') = 'boolean' AND
            coverage - ARRAY['succeeded_units','failed_units','gaps','gaps_truncated'] = '{}'::jsonb
        ) IS TRUE));
