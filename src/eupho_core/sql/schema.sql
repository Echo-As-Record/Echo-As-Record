-- 只在独立空库中显式初始化一次；重复运行不得重置身份或覆盖旧数据。
CREATE TABLE eupho_instance (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    schema_version integer NOT NULL,
    instance_id uuid NOT NULL,
    cursor_key bytea NOT NULL
);

CREATE TABLE users (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username text NOT NULL UNIQUE,
    display_name text NOT NULL,
    is_admin boolean NOT NULL DEFAULT false,
    password_hash text NOT NULL
);

CREATE TABLE sessions (
    user_id bigint NOT NULL REFERENCES users,
    device_id uuid NOT NULL,
    token_hash bytea NOT NULL UNIQUE,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (user_id, device_id)
);

CREATE TABLE raw_data (
    user_id bigint NOT NULL REFERENCES users,
    id uuid NOT NULL,
    type text NOT NULL,
    source_type text,
    source_id uuid,
    capture_device_id uuid NOT NULL,
    started_at timestamptz NOT NULL,
    ended_at timestamptz,
    timezone text,
    file_name text,
    media_type text,
    format text,
    file_size_bytes bigint NOT NULL CHECK (file_size_bytes >= 0),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    capture_note text,
    uploaded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (user_id, id),
    CHECK (ended_at IS NULL OR ended_at > started_at),
    CHECK (source_id IS NULL OR source_type IS NOT NULL)
);

CREATE INDEX raw_event_order ON raw_data (user_id, started_at, id);
CREATE INDEX raw_upload_order ON raw_data (user_id, uploaded_at, id);
