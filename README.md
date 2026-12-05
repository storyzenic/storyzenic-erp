# StoryZenic Digital ERP

Production-ready internal ERP for **StoryZenic Digital**, a creative video production agency serving international YouTube creators and brands.

## Tech Stack
- **Backend:** Python 3.12 + Flask 3.1 + plain SQL via `psycopg` v3 (zero ORM)
- **Database:** PostgreSQL 16 (`NUMERIC(14,2)` money + currency codes, UTC timestamps, `Asia/Dhaka` rendering)
- **Frontend:** Server-rendered Jinja2 templates + Vanilla JS + Chart.js (rebranded dark-mode agency shell with StoryZenic Yellow accents)
- **Packaging:** Docker Compose (`app`, `postgres`, `worker`, `caddy` prod profile)
- **Hardware Sync:** ZKTeco K40 (`pyzk`) LAN Sync Agent (`sync_agent/agent.py`) + mock generator (`sync_agent/mock_k40.py`)

## Quick Start (Local Docker)
```bash
cp .env.example .env
docker compose up -d --build
```
Open: `http://localhost:5050`

### Always-Live Localhost on Windows + WSL2
To keep `http://localhost:5050` continuously accessible without WSL2 auto-suspending:
```powershell
.\scripts\keep_erp_live.ps1
```

## Local Development Seed Accounts
`seed.py` creates local demo users (`owner@storyzenic.com`, `accounts@storyzenic.com`, `pm@storyzenic.com`, `editor@storyzenic.com`, `editor2@storyzenic.com`, `bd@storyzenic.com`, `client@creatorhub.example`) for local development and pytest only. Never run `seed.py` in production; provision real staff accounts with unique passwords (`>= 10` characters) and rotate secrets via `.env`.

## Running Tests
```bash
docker compose exec -T app pytest -v
```

## Non-Negotiable Rules Enforced in Code & DB
- **Links Only:** No binary video uploads; deliverables accept validated `http/https` external links only.
- **Void, Never Delete:** Voiding invoices posts reversing double-entry `journal_entries` and preserves audit history.
- **Dual-Control Approvals:** `approvals` and `pay_items`/`pay_profiles`/`punch_corrections` enforce `creator_id <> approver_id` in both Python and PostgreSQL `CHECK` constraints.
- **Double-Entry Accounting:** Every invoice, FX settlement, expense, subscription payment, and payroll run enforces `SUM(debit_bdt) == SUM(credit_bdt)`.
- **Immutable Audit Log:** PostgreSQL trigger `trg_audit_log_immutable` blocks `UPDATE` and `DELETE` on `audit_log`.

## Operational Documentation
- Deployment & Backups: [DEPLOY_VPS.md](DEPLOY_VPS.md)
- Decisions: [DECISIONS.md](DECISIONS.md)
- English SOPs: `docs/sop/en/`
- Bangla SOPs: `docs/sop/bn/`
