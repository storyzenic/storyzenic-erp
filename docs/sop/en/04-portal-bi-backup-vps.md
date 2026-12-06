# SOP-04: Client Portal, Executive BI, Backups & Production VPS Operations

1. **Purpose:** Allow international clients to submit briefs and approve cuts safely without exposing internal editor names, track Executive BI metrics, and protect production data via verified nightly backups.
2. **When to use:** Client onboarding to `/portal`, weekly founder financial/production reviews on `/bi`, and monthly backup restore drills.
3. **Prerequisites:** Client account (`client` designation linked to `client_id`) for `/portal`; `Owner` / `Accounts` / `PM` for `/bi`; root/deploy SSH access for VPS backups.
4. **Step-by-step instructions:**
   1. Clients sign in at `/login` and are routed to `/portal`, where they see remaining retainer credits, review links, and invoices.
   2. Clients click **+ Submit Brief** to submit a new deliverable with a Drive/Dropbox footage link, or click **Approve Cut** / **Request Revision** on cuts in review.
   3. Owners inspect MRR, open AR, on-time delivery %, average TAT, and pay % of revenue at `/bi`.
   4. On the VPS, verify nightly backups in `/opt/storyzenic-erp/backups/daily/` and run `COMPOSE_DIR=/opt/storyzenic-erp COMPOSE_FILE=docker-compose.prod.yml BACKUP_AGE_IDENTITY=/root/storyzenic-backup.key ./scripts/restore_test.sh` once per month (`COMPOSE_FILE` is mandatory on a server; without it the script targets the dev stack).
5. **Visual/UI cues:** Client Portal shows `StoryZenic Studio Team` instead of internal editor names when `hide_editor_names` is enabled; `/bi` displays Chart.js revenue and AR aging charts.
6. **Expected result:** Clients stay strictly isolated to their own projects and invoices; backups restore cleanly with `tb_diff == 0.00`.
7. **Verification:** Log in as `client@creatorhub.example` and verify `/accounting`, `/payroll`, and `/admin` return `403 Forbidden`.
8. **Troubleshooting:** If charts fail to load, check `static/js/chart.umd.min.js` is served cleanly with HTTP 200.
9. **Approval stop-points:** Never deploy to production, modify DNS, or delete backups without explicit Owner authorization.
10. **Rollback/Recovery:** Follow Section 6 (Under-2-Hour Rebuild Procedure) of `DEPLOY_VPS.md` to restore from the latest offsite `.sql.gz.age` archive.
