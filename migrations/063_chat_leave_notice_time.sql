-- 063_chat_leave_notice_time.sql
-- Audit remediation (N2): chk_leave_backdate compared the provider's message time with the insert time, so a Slack or
-- Telegram leave notice delivered more than a minute late was rejected and lost. A chat notice is tied to its raw
-- attendance event, whose provider timestamp is the notice time, so it is not a backdated entry. Idempotent.

ALTER TABLE leave_requests DROP CONSTRAINT IF EXISTS chk_leave_backdate;
ALTER TABLE leave_requests ADD CONSTRAINT chk_leave_backdate
    CHECK (
        notified_at >= created_at - INTERVAL '1 minute'
        OR (notified_via = 'hr_manual' AND length(btrim(backdate_reason)) >= 10)
        OR (notified_via IN ('slack', 'telegram') AND source_event_id IS NOT NULL)
    );
