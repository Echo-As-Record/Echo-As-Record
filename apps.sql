-- 版本 4。Core 只保存已审核的交付快照、访问策略和模块私有分区标识。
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

-- 仅记录历史随机交付证明的摘要，防止卸载后复用同一份暂存包。
CREATE TABLE used_deliveries (digest bytea PRIMARY KEY);
