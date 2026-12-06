# SOP-03: Multi-Currency Accounting, Payroll, ZKTeco K40 Attendance & Assets

1. **Purpose:** Maintain balanced double-entry accounting in BDT with automatic FX Gain/Loss on USD/EUR/GBP settlements, protect project margins with payout ceilings, sync ZKTeco K40 biometric punches safely, and track hardware/software assets.
2. **When to use:** Issuing client invoices, recording Wise/Payoneer/Bank settlements, running monthly payroll, syncing K40 attendance, and allocating workstations or software seats.
3. **Prerequisites:** `Accounts` or `Owner` role for Finance/Payroll; `PM` or `Owner` for Attendance & Assets.
4. **Step-by-step instructions:**
   1. **Invoices & FX Settlement:** Open `/accounting`, click **+ New Invoice** to issue an invoice (posts `DR 1100 Accounts Receivable / CR Revenue` at invoice-date BDT rate). Click **Settle** when paid, enter `Actual BDT Received` and `Gateway Fee (BDT)`—the ERP posts FX Gain (`4200`) or FX Loss (`5300`) automatically.
   2. **Voiding:** Click **Void** with a reason; a second user approves in `/admin#approvals` to post an immutable reversing journal entry.
   3. **Payroll & Ceiling Guard:** Open `/payroll`. Bonuses, deductions, or per-project payouts above `payout_budget_ceiling_percent` trigger a **CEILING EXCEEDED** red alert. Once a second approver clicks **Approve**, click **Run Monthly Payroll** to snapshot `payslips` and post payroll journal entries.
   4. **ZKTeco K40 Sync:** Run `set the `DEVICE_TOKEN` environment variable, then run `python -m sync_agent.agent --erp-url https://<your-erp-domain> --ip <device-ip>` (HTTPS is required except for localhost; install `sync_agent/requirements.txt`; the token must not be passed on the command line)` on the office PC (or click **Simulate K40 Punch Sync** locally in `/attendance`). Map any unmapped device IDs in the review queue.
   5. **Assets:** Manage workstations/NAS and SaaS seats at `/assets`.
5. **Visual/UI cues:** Green `0.00 BDT` Trial Balance imbalance badge; red `CEILING EXCEEDED` badge in Payroll; amber `STALE` or `WARNING` badge on K40 devices.
6. **Expected result:** Trial Balance stays strictly at `0.00 BDT` difference; payslips freeze monthly snapshots; K40 punches deduplicate within 2 minutes and handle midnight-crossing shifts.
7. **Verification:** Check `/accounting` Trial Balance tab (`Imbalance == 0.00 BDT`) and `/attendance` worked/OT/late columns.
8. **Troubleshooting:** If K40 fails on TCP, pass `--transport udp`. If internet drops, `sync_agent/queue.json` buffers punches automatically until reconnected.
9. **Approval stop-points:** Dual-Control approval mandatory for invoice voids, pay profiles, bonuses/deductions, and punch corrections; never expose K40 port 4370 to the public internet.
10. **Rollback/Recovery:** Never delete invoices or journal rows—void via Dual-Control to emit reversing entries; restore `sync_agent/queue.json` if needed without duplicating `raw_punches`.
