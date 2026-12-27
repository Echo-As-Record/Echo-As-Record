-- Eupho v1 记录与格式。没有级联写入或删除。
-- 仅按整份读取，不按 JSON 内部字段检索；保留整数/浮点表示，避免格式重读后渲染改变。
CREATE TABLE record_formats (
    format text PRIMARY KEY,
    definition json NOT NULL CHECK (json_typeof(definition) = 'object'),
    template text NOT NULL CHECK (template <> '')
);

CREATE TABLE records (
    user_id bigint NOT NULL REFERENCES users,
    id uuid NOT NULL,
    -- 只追溯来源，不引用副本的生命周期。创建者在同一账号的收件/处理事务中确定它。
    raw_data_id uuid NOT NULL,
    producer text NOT NULL CHECK (producer <> ''),
    producer_version text NOT NULL CHECK (producer_version <> ''),
    processing_id uuid,
    started_at timestamptz NOT NULL,
    ended_at timestamptz,
    timezone text,
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    revision uuid NOT NULL,
    type text NOT NULL CHECK (type <> ''),
    evidence text NOT NULL CHECK (evidence IN ('observed', 'computed', 'inferred', 'user_stated')),
    content text NOT NULL CHECK (octet_length(content) <= 65536 AND content ~ '[^[:space:]]'),
    format text REFERENCES record_formats,
    data json,
    PRIMARY KEY (user_id, id),
    CHECK (ended_at IS NULL OR ended_at > started_at),
    CHECK (updated_at >= created_at),
    CHECK ((format IS NULL) = (data IS NULL)),
    CHECK (format IS NULL OR (format <> '' AND json_typeof(data) = 'object')),
    CHECK ((type = 'base') = (processing_id IS NULL)),
    CONSTRAINT records_base_source CHECK (type <> 'base' OR (producer = 'eupho.core.main' AND format IS NULL))
);

CREATE UNIQUE INDEX one_base_per_source ON records (user_id, raw_data_id) WHERE type = 'base';
CREATE INDEX records_by_source ON records (user_id, raw_data_id, started_at, id);
CREATE INDEX records_by_event ON records (user_id, started_at, id);
CREATE INDEX records_by_update ON records (user_id, updated_at, id);
