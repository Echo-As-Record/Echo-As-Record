-- v6。设置不引用授权行；停用和撤销不删除。声明改变时清空指纹，不复用旧值。
CREATE TABLE module_settings (
    module_id text NOT NULL REFERENCES module_roles,
    user_id bigint NOT NULL REFERENCES users,
    revision uuid NOT NULL,
    schema_hash bytea CHECK (octet_length(schema_hash) = 32),
    settings json NOT NULL CHECK (json_typeof(settings) = 'object'),
    PRIMARY KEY (module_id, user_id)
);
