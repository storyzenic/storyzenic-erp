-- Least-privilege runtime DML role for production PostgreSQL (M2)
-- Run as the PostgreSQL superuser / schema owner AFTER running `python migrate.py`.
-- Then set runtime app DATABASE_URL to connect as `storyzenic_app` (no DDL/trigger alter rights).

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'storyzenic_app') THEN
        CREATE ROLE storyzenic_app LOGIN PASSWORD 'CHANGE_ME_STRONG_APP_PASSWORD';
    END IF;
END $$;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO storyzenic_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO storyzenic_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO storyzenic_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO storyzenic_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO storyzenic_app;
