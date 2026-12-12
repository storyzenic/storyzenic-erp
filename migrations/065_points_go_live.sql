-- 065_points_go_live.sql
-- Audit remediation (H4, ADR-052): work delivered while GAMIFICATION_ENGINE=shadow but completed after go-live must pay
-- once. The dry-run award can never become payable (059), so completion adds one payable award next to it. The old unique
-- index allowed a single award per source and employee; now there can be one dry-run and one payable award. Idempotent.

DROP INDEX IF EXISTS uq_point_awards_source_emp;
CREATE UNIQUE INDEX uq_point_awards_source_emp
    ON point_awards (source_kind, source_id, employee_id)
    WHERE source_kind <> 'adjustment' AND created_engine_mode IS DISTINCT FROM 'on';

DROP INDEX IF EXISTS uq_point_awards_source_emp_on;
CREATE UNIQUE INDEX uq_point_awards_source_emp_on
    ON point_awards (source_kind, source_id, employee_id)
    WHERE source_kind <> 'adjustment' AND created_engine_mode = 'on';

-- What people see: a dry-run award that has a payable copy is hidden, so the same work is never shown or summed twice.
CREATE OR REPLACE VIEW v_point_awards_visible AS
SELECT pa.*
FROM point_awards pa
WHERE pa.created_engine_mode = 'on'
   OR pa.source_kind = 'adjustment'
   OR NOT EXISTS (
       SELECT 1 FROM point_awards live
       WHERE live.source_kind = pa.source_kind AND live.source_id = pa.source_id
         AND live.employee_id = pa.employee_id AND live.created_engine_mode = 'on'
   );
