-- 冻结的 v4 增量，仅用于在同一停服事务中把 v3 补到旧迁移起点。
CREATE TABLE module_installations (
    id text PRIMARY KEY,
    installation_id uuid NOT NULL UNIQUE,
    app_revision uuid NOT NULL UNIQUE,
    definition json NOT NULL CHECK (json_typeof(definition) = 'object'),
    pages json NOT NULL CHECK (json_typeof(pages) = 'object'),
    icon bytea,
    proof_digest bytea,
    CHECK ((definition->>'role' = 'app') = (proof_digest IS NOT NULL))
);

CREATE TABLE module_access (
    installation_id uuid NOT NULL REFERENCES module_installations(installation_id) ON DELETE CASCADE,
    user_id bigint NOT NULL REFERENCES users,
    subject uuid NOT NULL UNIQUE,
    policy_revision uuid NOT NULL,
    enabled boolean NOT NULL,
    permissions text[] NOT NULL,
    scopes text[] NOT NULL,
    PRIMARY KEY (installation_id, user_id)
);

CREATE TABLE used_deliveries (digest bytea PRIMARY KEY);
