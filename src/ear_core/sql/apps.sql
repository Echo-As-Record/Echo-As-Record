-- v5 只持久化业务身份、用户分区与授权上限，不保存在线服务或交付凭据。
CREATE TABLE module_roles (
    module_id text PRIMARY KEY,
    role text NOT NULL CHECK (role IN ('app','processor'))
);

CREATE TABLE app_access (
    module_id text NOT NULL REFERENCES module_roles,
    user_id bigint NOT NULL REFERENCES users,
    subject uuid NOT NULL UNIQUE,
    policy_revision uuid NOT NULL,
    enabled boolean NOT NULL,
    permissions text[] NOT NULL,
    approved_scopes json NOT NULL CHECK (json_typeof(approved_scopes) = 'array'),
    PRIMARY KEY (module_id, user_id)
);
