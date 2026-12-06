# AGENTS.md — StoryZenic Digital ERP

Follow `CLAUDE.md` as the primary project context.

## Agent Rules
1. Never commit `.env`, secrets, or real client credentials.
2. Never use ORMs; write parameterized `psycopg` SQL queries with `%s` placeholders.
3. Preserve all existing comments and docstrings unrelated to your changes.
4. Keep `PROGRESS.md` and `DECISIONS.md` updated at every stage exit gate.
5. Every money-moving endpoint must validate CSRF, check RBAC server-side, verify `SUM(debit) == SUM(credit)` in base currency (BDT) and transaction currency, and write an `audit_log` entry inside the same DB transaction.
6. Every stage exit gate must pass `pytest` 100% before moving to the next stage.
7. Never `DELETE` or `TRUNCATE` financial history tables (invoices, payments, journals, payroll, approvals, expenses, purchase orders, credit notes, commissions, `audit_log`): void and post reversing entries instead; the runtime DB role has no `DELETE` on them.
8. Inline `<script>` tags must use `nonce="{{ csp_nonce }}"` and templates must not use inline `on*=` handlers (`script-src-attr 'none'`; use `data-click` etc., see `static/js/csp-actions.js`); read JSON bodies with `app.utils.get_json_object()`; write audit entries with `cur=cur` inside the same transaction as the change.
9. Add every new environment variable read by the code to `.env.example` (grouped, commented, with a safe empty placeholder for secrets), and every dynamic-SQL site to `docs/security/SQL_REVIEW.md`.
