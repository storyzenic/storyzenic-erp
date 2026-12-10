# SOP-12: Scheduling, Calendly Webhooks & Google Calendar Two-Way Sync

> **Purpose:** Standardize StoryZenic discovery call booking via Calendly (`Get a call`), webhook ingestion (`CALENDLY_WEBHOOKS=on`), call prep/outcome workflows, and Google Calendar two-way watch sync.

## 1. Main Site "Get a call" & Booking Policy (D9)

- StoryZenic never self-hosts an external booking slot picker inside the ERP. All call scheduling redirects prospects to the configured `https://` Calendly scheduling URL stored in **Integrations Hub -> Calendly**.
- `/site` shows **Get a call** in the header and hero, and renders **Book a call now** immediately after contact form submission, automatically prefilling `name`, `email`, and page `utm_*` attribution parameters.

## 2. Calendly Webhook Integration (`Integrations Hub`)

1. Set `CALENDLY_WEBHOOKS=on` in production environment config only after storing the encrypted Personal Access Token, Webhook Signing Key, Organization URI, and public Scheduling URL in `/integrations`. (When `off`, `POST /api/v1/webhooks/calendly` returns `404`.)
2. Every webhook delivery verifies `Calendly-Webhook-Signature: t=<unix>,v1=<hex>` via constant-time HMAC-SHA256 over `<t>.<raw_body>` within a 3-minute replay window (`401` on invalid signature or stale timestamp) and dedupes via `webhook_receipts`.
3. **Handled events:**
   - `invitee.created`: creates/matches contact (`crm_people`), organization (skipping free-mail domains), and `leads` deal (`discovery`), maps host by email or active `assignment_rules`, records the UTC `meetings` row, schedules `"Prep: call with <name>"` due 2h prior (with 15m reminder and approve-first `_untrusted()` AI brief), and schedules `"Log call outcome"` due 30m after end.
   - `invitee.canceled` (reschedule): marks old meeting `canceled`, links `rescheduled_from_id` on the new meeting, and shifts prep/outcome tasks cleanly; plain cancel schedules a follow-up task and pending AI draft.
   - `invitee_no_show.created`: marks meeting `no_show`, increments `no_show_count`, and queues a follow-up task and pending AI draft.
   - `routing_form_submission.created`: creates contact + lead (`new`) even without a booked call.

## 3. CRM Meetings & Call Outcome Logging (`/crm/meetings`, `/calendar`)

- Open **Sales -> Meetings** (`/crm/meetings`) or toggle the **Meetings** layer in `/calendar` to see scheduled calls in `Asia/Dhaka` display time alongside Studio events.
- Click **Log Outcome** after a call to mark status (`completed`, `follow_up`, `no_show`, `canceled`), update estimated deal value, close the `meeting_outcome` task, and create the next scheduled activity atomically.
- Scheduled `meetings` hours automatically deduct from employee daily capacity in `/capacity` (`Workload`).

## 4. Google Calendar Two-Way Sync & Privacy

- Google push notifications (`POST /api/v1/webhooks/google-calendar`) authenticate via constant-time `token_hash` check on `calendar_watch_channels`, store incremental `sync_token_encrypted`, and perform a full-window resync if Google returns `410` (`SyncTokenInvalid`).
- Google events carrying a Calendly booking URI or matching start window + invitee email link onto the existing `meetings` row via `external_object_links` so calls never appear twice on Master Calendar.
- Personal Google Calendar events (`visibility='restricted'`) show full details only to the channel owner (`owner_user_id`) and HR/Admin; colleagues see `"Busy"` with no title or notes.
- Daily worker maintenance renews Google watch channels expiring within 48 hours (`calendar_watch_renewal`) and prunes `webhook_receipts` older than 90 days.
