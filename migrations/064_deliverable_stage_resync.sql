-- 064_deliverable_stage_resync.sql
-- Audit remediation (H3): with BOARD_STATUS_MODEL=v3 the app moved deliverables.status but left stage behind, while
-- reports, SLA alerts and capacity still read stage. The app now always writes both. This repairs rows that drifted:
-- deliverable_stages recorded the matching stage for every move, so the newest row that agrees with the current status
-- is the evidence. on_hold keeps the stage the work had before the hold. Rows without that evidence stay as they are.
-- updated_at is not touched (it is the optimistic-lock version). Idempotent.

WITH history AS (
    SELECT DISTINCT ON (deliverable_id) deliverable_id, to_status
    FROM deliverable_stages
    ORDER BY deliverable_id, created_at DESC, id DESC
), last_working AS (
    SELECT DISTINCT ON (deliverable_id) deliverable_id, to_stage
    FROM deliverable_stages
    WHERE to_status IS NOT NULL AND to_status <> 'on_hold'
    ORDER BY deliverable_id, created_at DESC, id DESC
)
UPDATE deliverables d
SET stage = w.to_stage
FROM history h
JOIN last_working w ON w.deliverable_id = h.deliverable_id
WHERE h.deliverable_id = d.id
  AND h.to_status = d.status
  AND d.stage <> w.to_stage;
