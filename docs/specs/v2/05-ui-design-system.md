# 5. UI/UX and Design System

Server-rendered Jinja2 with Vanilla JS stays. No SPA, no CSS framework, no new front-end dependency except self-hosted font files. The existing tokens in `static/css/brand.css`, the theme switch (`localStorage('sz-theme')`), the toast stack and the `Ctrl/Cmd + K` modal in `static/js/brand.js` are the base and are extended, not replaced.

## 5.0 Direction

Linear and Attio both feel calm because they use one sans family, one accent, borders instead of shadows, dense tables and the keyboard for everything. StoryZenic keeps its brand (dark canvas `#030406`, yellow `#FFF33E`, light-mode accent `#8f7200`) and applies the same discipline:

| Rule | Detail |
|---|---|
| One accent, used for meaning | Yellow marks the primary action, the focus ring, the active nav item and selection. At most one solid yellow button per screen. Never used as decoration or background wash |
| Borders over shadows | Surfaces separate with `1px` borders. Shadows only on floating layers (popover, palette, drawer). The current `--br-shadow-card` (50 px blur) is retired from in-page cards |
| Density | Tables default to 36 px rows, 13 px text. A per-user `compact` density gives 32 px |
| Data first | Page title, filter bar, then the data. No hero banners, no gradient cards, no illustrations in empty states |
| Status is text plus shape | Every status chip carries a label and a glyph, never colour alone |
| Keyboard everywhere | Every list, board and form reachable and operable without a mouse (5.5, 5.8) |

Things this spec rules out because they read as template output: gradient backgrounds on app pages, glow shadows, emoji as icons, a different accent colour per card, centred marketing headings on internal pages, sparkle icons outside the AI Command Center, skeleton shimmer on loads under 300 ms, and toast messages for actions whose result is already visible.

## 5.1 Fonts

| Family | Role | Weights | Files in `static/fonts/` | License |
|---|---|---|---|---|
| Inter (variable) | All UI text, tables, numbers with `tnum` | 400 to 600 | `inter/InterVariable-latin.woff2` | SIL OFL 1.1 |
| JetBrains Mono | Timecodes (`04:37`), record ids (`DEL-1042`), hashes, the automation JSON editor | 400, 500 | `jetbrains-mono/JetBrainsMono-{400,500}-latin.woff2` | SIL OFL 1.1 |
| Hind Siliguri | Bangla UI runs, Bangla payslips (TTF for fpdf2) | 400, 500, 600 | `hind-siliguri/HindSiliguri-{400,500,600}-bengali.woff2`, `HindSiliguri-{Regular,SemiBold}.ttf` | SIL OFL 1.1 |

Inter is already the UI font, so it wins over Plus Jakarta Sans: no visual churn and no relearning. Space Grotesk is dropped from the app shell. `public_site.html` keeps it, self-hosted, only if the Website Studio owner wants it after review.

```css
@font-face {
  font-family: "Inter";
  src: url("/static/fonts/inter/InterVariable-latin.woff2") format("woff2");
  font-weight: 400 600;
  font-display: swap;
  unicode-range: U+0000-00FF, U+0131, U+0152-0153, U+02C6, U+02DA, U+02DC, U+2000-206F, U+20AC, U+2122, U+2212, U+2215;
}
@font-face {
  font-family: "Hind Siliguri";
  src: url("/static/fonts/hind-siliguri/HindSiliguri-400-bengali.woff2") format("woff2");
  font-weight: 400;
  font-display: swap;
  unicode-range: U+0980-09FF, U+200C-200D, U+25CC;
}
/* ...one block per weight and family */

:root {
  --font-sans: "Inter", ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
  --font-mono: "JetBrains Mono", ui-monospace, "Cascadia Mono", Consolas, monospace;
  --font-bangla: "Hind Siliguri", "Noto Sans Bengali", var(--font-sans);
}
:lang(bn) { font-family: var(--font-bangla); line-height: 1.6; }
```

The `unicode-range` split means a page with no Bangla text never downloads the Bangla file. The taka sign ৳ (`U+09F3`) is in the Bengali block, so tables print `BDT` as a column unit and keep ৳ for KPI tiles and payslips, where the Bangla file is wanted anyway. Only the Inter file is preloaded.

Provenance: `static/fonts/MANIFEST.md` lists each file's upstream release URL, version and SHA-256, and the OFL text sits beside the files. `tests/test_v2_fonts.py` recomputes every hash. Fonts are served with `Cache-Control: public, max-age=31536000, immutable`; a font update changes the filename.

## 5.2 CSP and template changes (Phase 1)

| File | Before | After |
|---|---|---|
| `app/__init__.py:256` | `style-src 'self' 'unsafe-inline' https://fonts.googleapis.com;` | `style-src 'self' 'unsafe-inline';` |
| `app/__init__.py:257` | `font-src 'self' https://fonts.gstatic.com data:;` | `font-src 'self';` |
| `Caddyfile:31` | same two directives | same change |
| `templates/base.html:10-13` | Google preconnect, stylesheet and `<noscript>` link | One `<link rel="preload" as="font" type="font/woff2" crossorigin>` for Inter |
| `templates/login.html:8-12` | same as base | same as base |
| `templates/public_site.html:54-58`, `:94` | Google links, Space Grotesk headings | Self-hosted, or Inter |
| `templates/print_document.html:8` | Space Grotesk headings | Inter 600 |
| `static/css/brand.css:23-24` | `--font-display: 'Space Grotesk', ...` | `--font-display` aliases `--font-sans` |

No CSS file or template uses `url(data:` or `@font-face` today, so dropping `data:` from `font-src` breaks nothing. `'unsafe-inline'` stays in `style-src` because templates still carry inline `style` attributes; removing it is a separate clean-up with its own test plan.

Acceptance: `rg -n "fonts.googleapis|fonts.gstatic" app templates static Caddyfile` returns nothing, and a Playwright run over `/login`, `/`, `/production`, `/payroll` records zero requests to any origin other than the app's own.

## 5.3 Tokens

Existing tokens keep their names and values (`--bg-*`, `--text-*`, `--brand-*`, `--br-*`). v2.0 adds:

| Group | Tokens |
|---|---|
| Space | `--sp-1: 4px`, `--sp-2: 8px`, `--sp-3: 12px`, `--sp-4: 16px`, `--sp-6: 24px`, `--sp-8: 32px`, `--sp-12: 48px` |
| Radius | `--r-sm: 4px` (chips, inputs), `--r-md: 6px` (buttons, cards), `--r-lg: 10px` (drawer, palette, modal), `--r-full: 999px` (avatars, pills) |
| Type | `--fs-xs: 12px/16px` meta, `--fs-sm: 13px/20px` tables and nav, `--fs-md: 14px/22px` body and forms, `--fs-lg: 16px/24px` section titles, `--fs-xl: 20px/28px` page titles, `--fs-2xl: 24px/32px` KPI values. Weights 400, 500, 600 only |
| Status | `--st-ok`, `--st-warn`, `--st-danger`, `--st-info`, `--st-neutral`, each with a `-bg` tint at 12 % (dark) and 10 % (light), mapped to the existing `--br-in`, `--br-warn`, `--br-out`, `--br-info`, `--text-muted` |
| Elevation | `--elev-0: none`, `--elev-1: 0 0 0 1px var(--border-subtle)`, `--elev-2: 0 8px 24px rgb(0 0 0 / .40), 0 0 0 1px var(--border-strong)` (dark); light uses `rgb(15 18 24 / .10)` |
| Focus | `--focus-ring: 0 0 0 2px var(--bg-canvas), 0 0 0 4px var(--brand-yellow)` |
| Motion | `--dur-1: 120ms`, `--dur-2: 200ms`, easing `--ease-out-quint` (existing). `prefers-reduced-motion: reduce` sets both to `0ms` |
| Layers | `--z-sticky: 10`, `--z-drawer: 40`, `--z-modal: 50`, `--z-palette: 60`, `--z-toast: 70` |
| Density | `[data-density="comfortable"]` row 36 px, control 32 px; `[data-density="compact"]` row 32 px, control 28 px |

Contrast, computed with the WCAG 2.x relative luminance formula on the existing values: `--text-muted` `#788190` on `--bg-surface` `#090b0f` is about 5.0:1; light-mode `--text-muted` `#647084` on `#ffffff` about 5.0:1; light-mode accent `#8f7200` on `#ffffff` about 4.6:1. All pass AA for body text, the last one narrowly, so the light accent is never used for text smaller than 13 px. `tests/test_v2_contrast.py` parses `brand.css` and recomputes every text/background pair listed in a fixture.

## 5.4 Shell and information architecture

```text
┌──────────────┬───────────────────────────────────────────────────────────────┐
│ ▣ StoryZenic │ Production / Board            ⌕ Search  Ctrl K   ● 01:12:40 ■   ⓘ 3  (DP) │
│              ├───────────────────────────────────────────────────────────────┤
│ HOME         │ [Board] List Table Gantt Calendar   View: My cuts ▾   + Filter    │
│  Overview    │ ┌─ Footage (4) ─┬─ Rough cut (6) ┬─ Sound/Colour ┬─ Internal QC ┐ │
│  Inbox    3  │ │ ▍Card         │ ▍Card          │               │              │ │
│  Goals       │ │ ▍Card         │                │               │              │ │
│  Calendar    │ └───────────────┴────────────────┴───────────────┴──────────────┘ │
│ PRODUCTION   │                                                               │
│  Production  │                                    ┌── Drawer 480px ─────────┐│
│  Time        │                                    │ DEL-1042  Rough cut ▾    ││
│  Capacity    │                                    │ Overview Checklist ...  ││
│ GROWTH ...   │                                    └─────────────────────────┘│
│ PEOPLE ...   │                                                               │
│ SYSTEM ...   │                                                               │
│ ◐ Check in   │                                                               │
└──────────────┴───────────────────────────────────────────────────────────────┘
```

- **Sidebar**, 240 px, collapsible to 56 px with `[`. Built from `app_modules` (`nav_group`, `sort_order`) filtered by `decide(user, module, "view")`, so a role only sees what it can open. Groups: Home, Production, Growth, People, Finance, Operations, Analytics, System. A pinned **Check in / Check out** control sits at the bottom when the web channel is enabled; otherwise it shows the Slack command to use.
- **Top bar**, 48 px: breadcrumb, palette trigger, running timer pill (deliverable title and elapsed time; click to stop), notifications with unread count, avatar menu (profile, theme, density, language, sign out).
- **Drawer**, 480 px from the right, for record detail (deliverable, task, lead, organization, employee). The list stays visible and keeps its scroll. `Esc` closes and returns focus to the row that opened it. Each drawer has a full-page URL for sharing.
- **Home for everyone is "My Work"** (`/`, the existing dashboard re-cut): today's attendance state with channel and time, the late streak counter ("2 of 3"), late days without an explanation, assigned work due this week, the timer, items waiting for the user's approval. Executive Overview is a separate module. **Inbox** (`/inbox`, 4.2.13) is the full triage list behind the sidebar count; each row names the decision and opens the page where it is made.
- **Mobile**, 390 px wide and up, is supported for: check-in, My Work, own attendance and explanations, own payslip, the approval inbox, the timer. Every other page is desktop-first and stays usable by horizontal scroll.

## 5.5 Command palette

`static/js/brand.js` already opens a modal on `Ctrl/Cmd + K` and queries `GET /api/command/search`. v2.0 extends both.

| Section | Contents | Source |
|---|---|---|
| Go to | Every module the user can view | `app_modules` + `decide` |
| Records | Clients, leads, deliverables (existing); organizations, people, tasks, wiki pages (new) | Server search, max 8 per section |
| Actions | Start timer on…, Stop timer, Check in, New lead, New task, Explain a late day, Open approval inbox, Toggle theme | Server returns only actions the user may perform |

Prefixes: `>` actions only, `#` deliverables and tasks, `@` people. Arrow keys move, `Tab` switches section, `Enter` runs, `Esc` closes. Response shape:

```json
{"sections": [{"key": "actions", "items": [{"label": "Start timer on DEL-1042 Thumbnail sprint", "action": "timer.start", "args": {"deliverable_id": 1042}, "shortcut": "T"}]}]}
```

Global shortcuts, ignored while focus is in an input, textarea or `contenteditable`: `G` then `H`/`P`/`C`/`I` for Home, Production, CRM, Inbox; `C` create in the current module; `T` start or stop the timer; `/` focus the list filter; `?` shortcut sheet. Target: palette search p95 under 150 ms at current data volume, measured in the E2E suite.

## 5.6 Page specifications

### 5.6.1 Executive Overview (`/overview`)

```text
Executive Overview                                  This month ▾   BDT ▾
┌ Revenue MTD ──┬ AR overdue ───┬ On-time delivery ┬ Pipeline weighted ┬ Team today ───┐
│ ৳ 18,40,000   │ ৳ 3,10,000  4 │ 92%  ▲ 3 pts     │ $ 24,500   11 open │ 21 / 24  2 ⚑ │
└───────────────┴───────────────┴──────────────────┴───────────────────┴──────────────┘
Goals Q4 ─────────────────────────────  Production at risk ───────────  Approvals waiting ──
Grow MRR to $40k     ███████░░░ 68%     DEL-1042  due 6h   R2/2          Payroll Nov  verify
Ship 120 videos      █████░░░░░ 51%     DEL-1077  overdue 3h             OT 5 pending
```

Every tile links to the filtered list behind it. Data: revenue and AR from the ledger and invoices, on-time from `deliverables.sla_status`, pipeline from `leads` × stage probability, team from today's `attendance_days` and open red flags, goals from 4.2.6. People figures show counts only; names appear one click deeper, behind `people.view`.

### 5.6.2 Production views

| View | Layout | Notes |
|---|---|---|
| Board | Columns = the 7 existing stages | Card: title, client, editor avatar, due chip coloured by `sla_status`, priority glyph, revisions `R2/2` turning amber at the included limit. Drag between columns calls the stage service; a refused move snaps back with the reason inline. When `production.wip_limits` sets a limit, the header reads `6 / 5` and turns amber at the limit; a drop into a full column asks for a one-line reason, saved on the stage change |
| List | Grouped by stage, assignee, client or due week | Collapsible groups with counts |
| Table | Spreadsheet columns, inline edit for priority, assignee, due, stage | Column order and widths saved in the saved view |
| Gantt | Weeks across, one row per item, SVG | Friday columns and holidays shaded, dependency arrows, milestones as diamonds, drag to reschedule shows the cascade preview (4.2.8) before applying. Hand-written renderer `static/js/gantt.js`, capped at 300 bars per view |
| Calendar | Month and week by `due_at` | Uses the existing calendar styles |

Saved views: a dropdown with "My views", "Shared with my role", "Everyone"; changes to filters show "Save" and "Save as". Drag on the board has a keyboard path: focus a card, `Space` to pick up, arrows to move, `Space` to drop, `Esc` to cancel, with an `aria-live` announcement at each step.

### 5.6.3 Deliverable drawer

Header: id, title, stage select, priority, assignee, due with SLA state. Tabs: **Overview** (brief, asset links, client style memory), **QC** (three pass sections, progress `7/10`, the gate message when blocked), **Subtasks**, **Review** (existing timecode comments), **Time** (entries, start timer, estimate vs logged), **Activity** (stage history with time in each stage from `v_deliverable_time_in_status`).

### 5.6.4 Attendance

Employee view: a month grid with one chip per day (Present, Late 25 m, Absent, Leave, Friday work). Late chips without an explanation show an **Explain** button that opens a short form (reason code, text, optional evidence link). Above the grid: the streak meter ("Late streak 2 of 3, resets on your next on-time day"), the month's overtime candidates with status, and any open red flag with the HR contact.

HR view, tab **Exceptions**: one queue for days in `conflict` or `pending_review`, pending explanations, pending overtime, pending off-day verification and `held_outage` flags. Each row has the evidence side by side (Slack time, door time, correction history) and the decision buttons. Bulk select for overtime.

### 5.6.5 Payroll run

```text
Payroll · November 2026      Draft ── Verified ── Finalized ── Paid
⚠ 2 blocking  · 1 day in conflict (Rafi, 12 Nov) · Lunch amount not set        [Resolve]
ⓘ 3 notes     · 4 overtime candidates pending, they roll to December
┌ Employee ─────────┬ Gross ──────┬ Deductions ┬ Net ─────────┬ ─────────┐
│ ▸ Anika R.        │ 32,375.00   │ 2,000.00   │ 30,375.00    │          │
│ ▸ Tanvir H.  HOLD │ 28,000.00   │ 1,000.00   │ 27,000.00    │ ⚑ 1 flag │
└───────────────────┴─────────────┴────────────┴──────────────┴──────────┘
Changes since previous draft: Anika +375.00 (overtime 14 Nov approved)
                                              [Verify]  (disabled: 2 blocking issues)
```

Expanding a row shows every `payroll_run_lines` row with the arithmetic column. Buttons are disabled with the reason written next to them, never hidden. Approve asks for MFA confirmation and states the total and the number of held payslips.

### 5.6.6 Employee profile

Header: DP (96 px, initials fallback on a colour derived from the employee id), name, job title (designation), department, manager, status badges (Active, On hold). Tabs: Overview (bio, skills with levels, contact), Attendance (the employee view above), Compensation (hidden per 3.5.3 and 4.2.1), Documents (last 4 digits only, reveal button for `people.approve`), Goals. The DP upload accepts drag or file picker, shows the square crop before upload, and states the 512 KB limit.

### 5.6.7 Sales pipeline

Columns are the stages of the default pipeline with count and weighted value in the header. Card: organization, subscriber tier chip, budget, owner avatar, next action with due date (red when overdue), age badge when the stage's `max_age_days` is exceeded. Dropping into a stage that needs fields opens a small inline form for exactly those fields. Organizations table view: name, tier, niche, cadence, LTV, owner, last touch; dedupe banner when candidates exist.

Organization and person records use one three-column page, the Attio pattern, also shown in the drawer at 480 px as a single column:

```text
┌ Attributes 280px ─────┬ Timeline ──────────────────────────────┬ Related 300px ───────┐
│ ◉ Northline Studio    │ [All] Notes Emails Stage Calls AI      │ People (3)           │
│ Tier  100k to 1M      │ 04 Dec  Stage Proposal → Negotiation   │  Sara K.  Producer   │
│ Niche Education       │ 03 Dec  Email replied  "Rates for..."  │ Leads (1)  $4,200    │
│ Cadence 6.0 / month   │ 01 Dec  Note by Rafi  @Anika           │ Contracts (2)        │
│ Refreshed 2 days ago  │ 28 Nov  AI audit approved              │ Invoices  ৳ 1,20,000 │
│ Owner  Anika R. ▾     │                                        │ Deliverables (14)    │
│ + custom fields       │ [ Write a note, @ to mention ]         │                      │
└───────────────────────┴────────────────────────────────────────┴──────────────────────┘
```

Attributes edit inline, one field at a time, each save audited. Custom fields (including `user` and `record_ref` types from migration 050) render below the fixed ones. The timeline merges `chatter_messages`, `lead_stage_history`, outreach thread events and approved AI jobs, newest first, with type filters. Related lists are links with counts; finance figures appear only with `accounting.view`.

### 5.6.8 AI Command Center

Left: queue table (type, entity, status, cost, age). Right, on selection: inputs used (field list), evidence links, the output in editable fields, a "Template" or model label, **Approve** and **Reject** with note. Top: month spend against budget as a single bar. Nothing on this page sends a message; the approve button label says where the result goes ("Approve, create outreach draft for review").

### 5.6.9 Settings Hub

Left section list. Each setting row: label, one-line description, control, and a class badge: **Applies now**, **Needs approval**, **Owner approval**. A pending change shows a banner with the approver's name and a cancel link. The HR Policy section edits a draft policy as one form, asks for an effective date, shows a field-level diff against the current version, and runs **Simulate on a past month** (4.2.12) before submission.

### 5.6.10 Role Builder

A matrix of modules (rows, grouped by nav group) × actions (columns). Each cell is a checkbox plus a scope select (`All`, `Team`, `Own`). Unsupported actions are absent, not disabled. Saving shows the diff ("+ payroll.export (all), − crm.delete") and requires recent auth. **Preview as role** renders the sidebar and a permission summary for that role without switching session.

## 5.7 Components

| Component | Notes |
|---|---|
| Button | `primary` (yellow, one per view), `secondary` (bordered), `ghost`, `danger`. Loading state keeps width. 32 px default |
| Input, Select, Textarea | 32 px, `--r-sm`, error text under the field, `aria-describedby` |
| Combobox | People and organization pickers with avatar and keyboard search |
| Date picker | Fridays dimmed, holidays marked with name on hover, "working days" counter for ranges |
| Chip | Status chips use `--st-*` plus a glyph |
| Avatar | 20, 24, 32, 48, 96 px; lazy loaded; initials fallback |
| Table | Sticky header, cursor pagination, row hover actions, column resize persisted in saved views |
| Drawer, Modal | Focus trap, `Esc` closes, focus returns to the opener. Risky actions (void, unblock, archive role) use a modal with a typed reason |
| Toast | Existing stack. Used for background results only |
| Empty state | One sentence and one action |
| Stepper | Payroll run states |
| KPI tile | Value, delta, link. Sparklines use the bundled `static/js/chart.umd.min.js` |

All interactions go through `data-click` handlers in `static/js/csp-actions.js` or page modules loaded with the CSP nonce. Drag and drop uses native HTML5 events plus the keyboard path in 5.6.2; no drag library is added.

## 5.8 Accessibility

Target WCAG 2.2 AA:

- Visible focus on every interactive element (`--focus-ring`), never removed.
- Every drag action has a keyboard and a menu alternative ("Move to stage…").
- Targets at least 24 × 24 px.
- `aria-live="polite"` for toasts, the timer pill and board moves.
- `lang="bn"` on every Bangla run so screen readers switch voice and the font rule applies.
- Tables use `<th scope>`; icon-only buttons have `aria-label`.
- `prefers-reduced-motion` disables drawer and palette transitions.

Verification: axe-core through Playwright (dev dependency only) on every page in both themes; zero serious or critical violations is a Phase gate.

## 5.9 Bangla

v2.0 ships an English UI with Bangla on the surfaces employees read most:

- Payslip PDF (`en`, `bn`, bilingual).
- Slack and Telegram attendance replies.
- Notification text for attendance, red flags and payslips.
- The employee's own attendance and payslip pages when `employees.preferred_language = 'bn'`.

Strings live in `app/i18n.py` as two dictionaries keyed by message id, with a test that every key exists in both. Full UI translation is out of scope for v2.0.

## 5.10 Visual verification

- Playwright captures every page in 5.6 at 1440 × 900 and 390 × 844, dark and light.
- Baselines are committed. A diff above 0.2 % of pixels fails CI and needs an explicit baseline update in the same PR.
- The same run asserts no console errors, no failed requests, and no third-party origins (5.2).
