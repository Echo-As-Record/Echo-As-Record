-- v1 → v2：首次配置管理员的状态与后续可修改的实例设置分开保存。
ALTER TABLE eupho_instance ADD COLUMN admin_initialized boolean NOT NULL DEFAULT false;

CREATE TABLE admin_settings (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    registration_enabled boolean NOT NULL DEFAULT false,
    session_days integer NOT NULL DEFAULT 90 CHECK (session_days BETWEEN 1 AND 3650),
    max_upload_bytes bigint NOT NULL DEFAULT 536870912 CHECK (max_upload_bytes >= 1)
);

INSERT INTO admin_settings DEFAULT VALUES;
