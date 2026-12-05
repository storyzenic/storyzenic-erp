-- 016_adopt_leave_types.sql
-- Align leave_requests.leave_type CHECK constraint with ('casual', 'sick', 'annual', 'unpaid')
-- matching API & ZKTeco Pulse physical attendance categories.

DO $$
DECLARE
    cname TEXT;
BEGIN
    SELECT conname INTO cname
    FROM pg_constraint
    WHERE conrelid = 'leave_requests'::regclass
      AND contype = 'c'
      AND pg_get_constraintdef(oid) LIKE '%leave_type%';
    IF cname IS NOT NULL THEN
        EXECUTE format('ALTER TABLE leave_requests DROP CONSTRAINT %I', cname);
    END IF;
END $$;

UPDATE leave_requests
SET leave_type = CASE leave_type
    WHEN 'paid' THEN 'annual'
    WHEN 'short' THEN 'casual'
    ELSE leave_type
END
WHERE leave_type IN ('paid', 'short');

ALTER TABLE leave_requests
    ADD CONSTRAINT leave_requests_leave_type_check
    CHECK (leave_type IN ('casual', 'sick', 'annual', 'unpaid'));
