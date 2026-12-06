-- 034_e2_infra_cleanup.sql
-- Remediation area E, round 2 (R-E-19): migration 025 used to leave a permanent public.sz_add_check(text, text, text)
-- helper that concatenates a table name into ALTER TABLE. 025 now creates the helper in pg_temp; databases that applied
-- the earlier version of 025 still carry the public copy, which is removed here. Idempotent; nothing references it.
DROP FUNCTION IF EXISTS public.sz_add_check(text, text, text);
