# SOP-15: Mobile Responsive Shell, PWA Install & `/api/v1` Native App Readiness

> **Purpose:** Operate StoryZenic Digital ERP on 375 px mobile phones (bottom navigation, table-to-card views, 44 px tap targets), install the static-shell PWA without caching sensitive API/HTML data, and integrate mobile/native clients via `/api/v1/*`.

## 1. Mobile Responsive Layout & Bottom Navigation (`<= 640 px`)

- **Breakpoints:** `1024 px` (tablet grids collapse cleanly) and `640 px` (phone layout).
- **Bottom Navigation Bar:** Shown on authenticated pages at `<= 640 px` (`Home`, `Tasks`, `Inbox`, `Time`, `More`), with safe bottom clearance so page content, toasts, and bulk bars never sit behind the bar.
  - **Home:** Routes to `/overview` when `overview.view` is granted, or `/` otherwise.
  - **Tasks / Inbox / Time:** Shown only when the user's role permits the module (`production.view`, `inbox.view`, `time.view`).
  - **More Drawer:** Opens an accessible modal drawer grouping all permitted modules (`Home`, `Work`, `Sales`, `Team`, `Money`, `System`), plus quick **Search / Jump** (`Ctrl+K` palette) and **Toggle Theme** (Dark default / Light parity).
- **Tables as Cards & 44 px Tap Targets:** Below `640 px`, `.br-table-wrap` and `.br-table` rows stack vertically with `data-label` field captions and `>= 44 px` touch targets across buttons, inputs, selects, tabs, and timer toggles (`scrollWidth <= innerWidth` at `375 px`).

## 2. Core Mobile Flows (`375 px`)

1. **My Tasks & Board (`/production`):** One status column at a time with horizontal swipe or chip bar switching; tap a status chip or long-press a card (`520 ms`) to open the **Set Status** picker; full-screen Task View with subtasks, checklists, and comments.
2. **Time (`/time`):** Full-width Start/Stop timer CTA, today's entries as stacked cards with 44 px Edit/Void actions, and mobile-friendly manual entry & weekly cells.
3. **Approvals (`/admin`):** Dual-control requests collapse into labeled cards with Approve/Reject buttons (`>= 44 px`).
4. **Attendance (`/attendance`):** Quick Check-In / Check-Out bar, 1-tap **Explain Late** jump, and direct **Leave Request** link (`/leave-calendar`).
5. **Deals (`/crm/pipeline`):** One stage column at a time with horizontal swipe, full-screen Deal Record drawer (`Log call`, `Move Stage...`), and stacked table view.
6. **Overview & Inbox (`/overview`, `/inbox`):** Single-column clickable KPI tiles and stacked inbox triage rows with filter tabs (`All`, `Approvals`, `Notifications`, `Mentions`) and 1-tap `Open` / `Done`.

## 3. Installable PWA Shell & Privacy Rules (`static/manifest.webmanifest`, `static/sw.js`)

- **Install:** Open the ERP in Chrome/Edge (Android) or Safari (iOS) and choose **Install App** / **Add to Home Screen**. The manifest configures `display: "standalone"`, `start_url: "/"`, and `#090b0f` dark theme colors.
- **Strict Static-Only Service Worker (`static/sw.js`):**
  - Caches **only** GET static shell assets under `/static/` (`brand.css`, `v3-mobile.css`, `brand.js`, `csp-actions.js`, `v3-mobile.js`, fonts, SVG icons, `manifest.webmanifest`).
  - **Never caches** `/api/*`, `*/api/*`, non-GET mutations (`POST`/`PATCH`/`PUT`/`DELETE`), or authenticated HTML document navigations (`text/html`). Personal, HR, and financial records always require a live network response.

## 4. `/api/v1/` Native App Readiness & Token Auth

- **Token Auth:**
  - `POST /api/v1/auth/token`: Exchange `email`, `password`, and optional `totp_code` (when MFA is enabled) + `device_id` / `platform` (`android|ios|web`) for a short-lived HMAC Bearer `access_token` (`API_V1_ACCESS_TTL_SECONDS`, default `900` s) and a DB-backed `refresh_token` (`api_refresh_tokens`, `API_V1_REFRESH_TTL_DAYS`, default `30` days).
  - `POST /api/v1/auth/refresh`: Rotate refresh token and issue a fresh access token.
  - `POST /api/v1/auth/revoke`: Revoke by refresh token, `device_id`, or `all_devices`.
- **API Conventions:**
  - Shared error envelope: `{"error": {"code": "...", "message": "...", "fields": {...}}, "request_id": "..."}`.
  - Cursor pagination (`cursor`, `limit`) and incremental sync (`updated_since` ISO timestamp) on list endpoints (`GET /api/v1/tasks/my`, `GET /api/v1/deals`, `GET /api/v1/approvals`).
  - Optimistic concurrency (`updated_at` check returning `409` with current row) and `Idempotency-Key` header support on creating `POST` endpoints (`api_idempotency_keys`).
  - `GET /api/v1/openapi.json` (and checked-in `docs/api/openapi.json`) exposes the live OpenAPI 3.1 contract.
- **Device Push Registration (`POST /api/v1/devices/register`):** Encrypts device push tokens via the Vault (`api_devices.push_token_encrypted`). `PushNotificationAdapter` (FCM/APNs) remains **disabled by default** (`API_V1_PUSH_ENABLED=off`).
