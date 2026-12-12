# StoryZenic Digital ERP v3 Go-Live Checklist

## 1. Local Live v3 Preview (Owner Walkthrough)

- **Preview URL:** `http://127.0.0.1:5050`
- **Database:** `storyzenic_v3_preview` (PostgreSQL 16 in WSL, migrations `001` through `061` applied, runtime role `storyzenic_app`)
- **Active Preview Feature Flags:**
  - `QUICK_WINS_V3=on`
  - `BOARD_STATUS_MODEL=v3`
  - `GAMIFICATION_ENGINE=shadow`
  - `CRM_UI=v3`
  - `CALENDLY_WEBHOOKS=off`
- **External Adapters:** All disabled (`INTEGRATION_TELEGRAM_ENABLED=0`, `INTEGRATION_SLACK_ENABLED=0`, `INTEGRATION_EMAIL_ENABLED=0`, `INTEGRATION_GDRIVE_ENABLED=0`, `INTEGRATION_DISCORD_ENABLED=0`, `AI_GATEWAY_ENABLED=0`, `API_V1_PUSH_ENABLED=0`, `ENABLE_DIRECT_K40_WORKER_SYNC=0`).

### Seeded Demo Login Accounts

| Email | Password | Name | Designation | Role (`roles.code`) | Role Title |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `owner@storyzenic.com` | `StoryZenic!2026` | Hasan Rizvee | `owner` | `super_admin` | Super Admin / CEO |
| `accounts@storyzenic.com` | `Accounts!2026` | Nadia Rahman | `accounts` | `cfo_acc_hr` | CFO + Acc + HR |
| `pm@storyzenic.com` | `PM!2026` | Tariq Ahmed | `pm` | `project_manager` | Project Manager |
| `editor@storyzenic.com` | `Editor!2026` | Rafiqul Islam | `editor` | `editor` | Editor |
| `editor2@storyzenic.com` | `Editor!2026` | Sadia Karim | `editor` | `editor` | Editor |
| `bd@storyzenic.com` | `BD!2026` | Farhan Chowdhury | `bd` | `business_development` | Business Development |

### Walkthrough Routes

- `/login`, `/overview`, `/production`, `/time`, `/capacity`, `/points`, `/crm/pipeline`, `/crm/organizations/1`, `/ai`, `/sw.js`, `/healthz`

## 2. Hostinger KVM 2 Production Deployment Checklist

Follow [DEPLOY_VPS.md](../../../DEPLOY_VPS.md) for full VPS hardening, key escrow, and recovery procedures. Only use `docker-compose.prod.yml` in production (`/opt/storyzenic-erp`).

### Step 1: Pre-Deploy Inspection & Encrypted Backup Drill

1. Inspect incoming commits and new migrations (`051` through `065`):
   ```bash
   cd /opt/storyzenic-erp
   git fetch && git log --oneline HEAD..origin/main
   ```
2. Record the current running image tag for rollback awareness:
   ```bash
   docker image ls storyzenic-erp
   ```
3. Run a fresh encrypted backup and verify it with a restore drill before touching production containers:
   ```bash
   sudo COMPOSE_DIR=/opt/storyzenic-erp COMPOSE_FILE=docker-compose.prod.yml /opt/storyzenic-erp/scripts/backup.sh
   sudo COMPOSE_DIR=/opt/storyzenic-erp COMPOSE_FILE=docker-compose.prod.yml BACKUP_AGE_IDENTITY=/root/storyzenic-backup.key /opt/storyzenic-erp/scripts/restore_test.sh
   ```
4. Confirm `.env` keeps `ALLOW_INSECURE_DEV=0`, `FLASK_ENV=production`, strong distinct `SECRET_KEY`, `INTEGRATION_ENCRYPTION_KEY`, `DEVICE_PUSH_SHARED_SALT`, `POSTGRES_PASSWORD`, `APP_DB_PASSWORD`, and HTTPS `APP_BASE_URL` / `PUBLIC_SITE_URL`.

### Step 2: Keep v3 Feature Flags and External Adapters Off at Cutover

Verify `.env` preserves safe defaults on initial deploy so existing v2 workflows stay stable until operator inputs are ready:

- `QUICK_WINS_V3=off`
- `BOARD_STATUS_MODEL=legacy`
- `GAMIFICATION_ENGINE=off`
- `CALENDLY_WEBHOOKS=off`
- `CRM_UI=v2`
- Keep external adapters disabled (`INTEGRATION_TELEGRAM_ENABLED=0`, `INTEGRATION_SLACK_ENABLED=0`, `INTEGRATION_EMAIL_ENABLED=0`, `INTEGRATION_GDRIVE_ENABLED=0`, `INTEGRATION_DISCORD_ENABLED=0`, `AI_GATEWAY_ENABLED=0`, `API_V1_PUSH_ENABLED=0`, `ENABLE_DIRECT_K40_WORKER_SYNC=0`) until each integration is explicitly configured and tested.

### Step 3: Deploy, Migrate (`001`–`065`), and Apply Least-Privilege DB Roles

1. Re-install the deploy wrapper once (`sudo bash scripts/vps_hardening.sh`, see [DEPLOY_VPS.md](../../../DEPLOY_VPS.md)): the older one drops the rate-limited Caddy build. Then deploy `origin/main` via the hardened root wrapper (or compose build/up as root):
   ```bash
   sudo /usr/local/sbin/sz-deploy origin/main
   ```
   Equivalent manual compose step as root:
   ```bash
   RELEASE=$(git rev-parse --short HEAD) docker compose -f docker-compose.prod.yml up -d --build --remove-orphans
   ```
2. Verify `migrate` ran `001` through `065` and check checksums:
   ```bash
   docker compose -f docker-compose.prod.yml run --rm migrate python migrate.py --check
   ```
3. Verify `db-roles` executed `scripts/setup_dml_role.sql` after the migrations, revoking `DELETE` and `TRUNCATE` on `incentive_schemes` and `incentive_tiers` from `APP_DB_USER` (`storyzenic_app`):
   ```bash
   docker compose -f docker-compose.prod.yml exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\dp incentive_schemes" -c "\dp incentive_tiers"
   ```
4. **Native / Mobile `/api/v1` Re-Login Notice (`060_api_token_hardening.sql`):** Migration `060` binds `/api/v1` refresh tokens to `session_version`, `mfa_verified`, `auth_at`, and token rotation `family_id`. Any existing `api_refresh_tokens` rows created before `060` lack `session_version` and will stop refreshing; notify native app users to sign in again after the upgrade.
5. **Gamification Mode Guard (`059_points_engine_mode.sql`):** Migration `059` tags `point_awards` with `created_engine_mode` and `confirmed_engine_mode`. Payroll only pays awards created AND confirmed while `GAMIFICATION_ENGINE=on`; dry-run `shadow` awards never pay out. Work delivered in `shadow` but completed after the switch gets one payable award (`065_points_go_live.sql`). While the flag is `on`, a payroll month can be finalized only after it has ended.

### Step 4: Post-Deploy Smoke Checks

1. Verify `/login` returns HTTP `200` with a single `Content-Security-Policy` header containing a `nonce-` script source, and `/healthz` reports `{"db":true,"status":"ok"}`:
   ```bash
   curl -sI https://<APP_DOMAIN>/login
   curl -fsS https://<APP_DOMAIN>/healthz
   ```
2. Sign in with Owner/Accounts MFA, verify `/accounting` Trial Balance difference equals `0.00`, confirm single `worker` container heartbeat is healthy, and inspect container logs:
   ```bash
   docker compose -f docker-compose.prod.yml logs --tail=100 app worker
   ```

## 3. Required Operator Inputs Before Enabling v3 Flags

Complete and sign off on all six items below (tracked in [SWARM_HANDOVER_FOR_CLAUDE_REVIEW.md](SWARM_HANDOVER_FOR_CLAUDE_REVIEW.md)) before gradually switching v3 feature flags in `.env`:

1. **Calendly Paid Plan & Webhook Subscription (Q6):** Confirm the Calendly workspace is on a Standard+ paid plan, register the inbound webhook targeting `<APP_BASE_URL>/api/v1/webhooks/calendly`, and configure `CALENDLY_WEBHOOK_SIGNING_KEY` plus OAuth/PAT credentials in `/integrations` before setting `CALENDLY_WEBHOOKS=on`.
2. **Live ClickUp API/MCP Token & Parallel Drift Cutover (D1):** Configure live ClickUp API token / MCP credentials in `/integrations`, complete Step A (Inventory) and Step B (Mapping) sign-off, run parallel sync monitoring (`run_clickup_drift_report`) for 2 to 4 weeks, and execute Step F (Cutover) only after 5 consecutive zero-drift days.
3. **Owner-Set Subtask Point Values (D7):** `subtask_types.points` is seeded to `0`. Set production subtask point values via the dual-control approval workflow before switching `GAMIFICATION_ENGINE=on`.
4. **Sakib Employee Code Confirmation (`055_points_ledger.sql`):** Confirm Sakib's canonical `employee_code` and verify or apply his custom incentive tier scheme (`200 -> 5000`, `250 -> 10000`) if his employee record was created after migration `055`. The migration attached the scheme to the first employee whose name or code contains "sakib", so check the owner with his confirmed code (exit code 1 means it is wrong):
   ```bash
   docker compose -f docker-compose.prod.yml run --rm app python scripts/check_points_schemes.py --sakib-code <EMPLOYEE_CODE>
   ```
   A scheme on the wrong person is corrected with a new approved scheme for that person that has the default tiers and the same start date.
5. **HR Policy Rule Values & Dual-Control Approval (ADR-043):** Submit production HR rule values (`late grace` 15 to 20 minutes and `Friday lunch BDT`) and complete second-person approval before generating live payroll.
6. **Attendance/Payroll Shadow Sign-Off & Gradual Flag Rollout:** Complete a 1-month `ATTENDANCE_ENGINE=shadow` diff review and sign-off before switching `ATTENDANCE_ENGINE=v2` and `PAYROLL_ENGINE=v2`, then enable `QUICK_WINS_V3=on`, `BOARD_STATUS_MODEL=v3`, `GAMIFICATION_ENGINE=shadow` then `on`, `CALENDLY_WEBHOOKS=on`, and `CRM_UI=v3`.
