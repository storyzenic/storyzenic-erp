-- 021_mfa_totp.sql
-- Batch 7: Optional RFC 6238 TOTP Multi-Factor Authentication columns on users

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS totp_secret_encrypted TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS totp_enabled BOOLEAN NOT NULL DEFAULT FALSE;
