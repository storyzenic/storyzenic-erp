"""Website contact to deal with no human copy-paste (ERP v3 spec 05 section 5.1), behind QUICK_WINS_V3.

Flow for one `website_submissions` row in `intake_status = 'pending'`:

1. spam / quality check: a failure leaves the submission in `needs_review` with no deal (manual convert stays);
2. dedupe the person by e-mail (`crm_people`), else create;
3. organization from the company field, else the e-mail domain unless it is a free mail domain;
4. reuse the person's open deal (`leads` in an `open` pipeline stage), else create one at stage `new`, source `website`;
5. owner from the active CRM assignment rule (round robin / load balance, skipping anyone on approved leave);
6. first-response task "Reply to <name>" due within `crm.first_response_hours` working hours (Asia/Dhaka office day);
7. approve-first AI reply draft via `app/ai_center.py` (`_untrusted()` wrapped inputs, deterministic fallback when AI adapter is disabled, never auto-sent);
8. in-app notification to the owner and Slack notification adapter hook (disabled by default; clean no-op when off).

Everything from step 2 to 6 commits in one transaction; steps 7 and 8 run error-tolerantly afterwards so AI or Slack issues never break lead creation.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from app.audit import log_audit, push_notification
from app.db import db_cursor
from app.quick_wins import quick_wins_enabled
from app.settings_engine import get_setting
from app.utils import DHAKA_TZ, today_dhaka, utc_now

logger = logging.getLogger("storyzenic.lead_intake")

INTAKE_BATCH = 50
WEBSITE_SOURCE = "website"
_URL_RE = re.compile(r"(https?://|www\.)", re.IGNORECASE)
_LETTER_RE = re.compile(r"[^\W\d_]", re.UNICODE)
_MAX_LINKS_IN_BRIEF = 3
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def quality_issues(sub: dict[str, Any]) -> list[str]:
    """Deterministic spam / quality signals. Any hit sends the submission to 'needs_review' with no deal."""
    issues: list[str] = []
    name = str(sub.get("name") or "")
    brief = str(sub.get("brief") or "")
    if _URL_RE.search(name):
        issues.append("link in name")
    if len(_URL_RE.findall(brief)) > _MAX_LINKS_IN_BRIEF:
        issues.append(f"more than {_MAX_LINKS_IN_BRIEF} links in brief")
    if not _LETTER_RE.search(brief):
        issues.append("brief has no words")
    return issues


def email_domain(email: str) -> str:
    return (email or "").rpartition("@")[2].strip().lower()


def free_mail_domains() -> set[str]:
    raw = get_setting("crm", "free_mail_domains", []) or []
    return {str(d).strip().lower() for d in raw if isinstance(d, str) and d.strip()}


def _office_time(key: str, fallback: str) -> time:
    raw = str(get_setting("hr", key, fallback) or fallback)
    m = _HHMM_RE.fullmatch(raw.strip())
    if not m:
        m = _HHMM_RE.fullmatch(fallback)
    return time(int(m.group(1)), int(m.group(2)))


def add_working_hours(
    start: datetime,
    hours: float,
    holidays: set[date],
    office_start: time,
    office_end: time,
    weekly_holiday: str,
) -> datetime:
    """Add `hours` of office time to `start` (Asia/Dhaka office day, weekly holiday and holidays skipped). UTC result."""
    remaining = timedelta(hours=float(hours))
    cursor = start.astimezone(DHAKA_TZ)
    for _ in range(800):
        day = cursor.date()
        next_open = datetime.combine(day + timedelta(days=1), office_start, tzinfo=DHAKA_TZ)
        if day.strftime("%A") == weekly_holiday or day in holidays:
            cursor = next_open
            continue
        day_start = datetime.combine(day, office_start, tzinfo=DHAKA_TZ)
        day_end = datetime.combine(day, office_end, tzinfo=DHAKA_TZ)
        if cursor < day_start:
            cursor = day_start
        if cursor >= day_end:
            cursor = next_open
            continue
        available = day_end - cursor
        if remaining <= available:
            return (cursor + remaining).astimezone(timezone.utc)
        remaining -= available
        cursor = next_open
    raise ValueError("could not place the due time inside 800 days of office hours")


def first_response_due(cur: Any, received_at: datetime) -> datetime:
    hours = float(get_setting("crm", "first_response_hours", 2) or 2)
    cur.execute("SELECT holiday_date FROM holidays")
    holidays = {r["holiday_date"] for r in cur.fetchall()}
    return add_working_hours(
        received_at,
        hours,
        holidays,
        _office_time("office.start", "10:00"),
        _office_time("office.end", "19:00"),
        str(get_setting("hr", "office.weekly_holiday", "Friday") or "Friday"),
    )


# ---------------------------------------------------------------------------
# Assignment rules
# ---------------------------------------------------------------------------

def _pool_user_ids(cur: Any, pool: Any) -> list[int]:
    """Active users in the rule's pool (JSON array of user ids, or a role code), in stable id order."""
    if isinstance(pool, list):
        ids = sorted({int(x) for x in pool if isinstance(x, int) and not isinstance(x, bool)})
        if not ids:
            return []
        cur.execute("SELECT id FROM users WHERE id = ANY(%s) AND status = 'active' ORDER BY id", (ids,))
    elif isinstance(pool, str):
        cur.execute(
            """
            SELECT u.id FROM users u JOIN roles r ON r.id = u.role_id
            WHERE r.code = %s AND r.archived_at IS NULL AND u.status = 'active'
            ORDER BY u.id
            """,
            (pool,),
        )
    else:
        return []
    return [int(r["id"]) for r in cur.fetchall()]


def _users_on_leave(cur: Any, user_ids: list[int], on_day: date) -> set[int]:
    if not user_ids:
        return set()
    cur.execute(
        """
        SELECT DISTINCT e.user_id FROM leave_requests lr JOIN employees e ON e.id = lr.employee_id
        WHERE lr.status = 'approved' AND lr.leave_date = %s AND e.user_id = ANY(%s)
        """,
        (on_day, user_ids),
    )
    return {int(r["user_id"]) for r in cur.fetchall()}


def _open_deal_counts(cur: Any, user_ids: list[int]) -> dict[int, int]:
    cur.execute(
        """
        SELECT l.owner_id, COUNT(*) AS c FROM leads l
        JOIN crm_pipeline_stages s ON s.pipeline_id = l.pipeline_id AND s.stage_key = l.stage
        WHERE s.outcome = 'open' AND l.owner_id = ANY(%s)
        GROUP BY l.owner_id
        """,
        (user_ids,),
    )
    counts = {uid: 0 for uid in user_ids}
    for r in cur.fetchall():
        counts[int(r["owner_id"])] = int(r["c"])
    return counts


def find_rule(cur: Any, module: str, source: str) -> dict[str, Any] | None:
    cur.execute(
        """
        SELECT * FROM assignment_rules
        WHERE module = %s AND is_active = TRUE
          AND (condition_json = '{}'::jsonb OR condition_json ->> 'source' = %s)
        ORDER BY (condition_json ->> 'source' = %s) DESC NULLS LAST, id
        LIMIT 1
        FOR UPDATE
        """,
        (module, source, source),
    )
    return cur.fetchone()


def pick_assignee(cur: Any, rule: dict[str, Any], on_day: date | None = None) -> int | None:
    """Next owner under the rule, skipping users on approved leave today; updates last_assigned_user_id."""
    candidates = _pool_user_ids(cur, rule.get("user_pool"))
    away = _users_on_leave(cur, candidates, on_day or today_dhaka())
    available = [uid for uid in candidates if uid not in away]
    if not available:
        return None
    last = rule.get("last_assigned_user_id")
    # Rotation order: the first user after the last assignee, wrapping around.
    after = [uid for uid in available if last is not None and uid > int(last)]
    rotation = after + [uid for uid in available if uid not in after]
    if rule.get("strategy") == "load_balance":
        counts = _open_deal_counts(cur, available)
        fewest = min(counts.values())
        chosen = next(uid for uid in rotation if counts[uid] == fewest)
    else:
        chosen = rotation[0]
    cur.execute(
        "UPDATE assignment_rules SET last_assigned_user_id = %s WHERE id = %s",
        (chosen, rule["id"]),
    )
    return chosen


# ---------------------------------------------------------------------------
# Intake
# ---------------------------------------------------------------------------

def _find_or_create_person(cur: Any, sub: dict[str, Any]) -> tuple[int, bool]:
    cur.execute(
        "SELECT id FROM crm_people WHERE email_lower = lower(%s) AND merged_into_id IS NULL ORDER BY id LIMIT 1",
        (sub["email"],),
    )
    row = cur.fetchone()
    if row:
        return int(row["id"]), False
    cur.execute(
        "INSERT INTO crm_people (full_name, email) VALUES (%s, %s) RETURNING id",
        ((sub["name"] or sub["email"])[:200], sub["email"]),
    )
    return int(cur.fetchone()["id"]), True


def _find_or_create_org(cur: Any, sub: dict[str, Any], person_id: int, owner_id: int | None) -> tuple[int | None, bool]:
    cur.execute(
        """
        SELECT o.id FROM organization_people op JOIN organizations o ON o.id = op.organization_id
        WHERE op.person_id = %s AND o.merged_into_id IS NULL
        ORDER BY op.is_primary DESC, o.id LIMIT 1
        """,
        (person_id,),
    )
    row = cur.fetchone()
    if row:
        return int(row["id"]), False
    company = (sub.get("company") or "").strip()
    domain = email_domain(sub["email"])
    is_free = domain in free_mail_domains()
    org_id: int | None = None
    created = False
    if not is_free and domain:
        cur.execute("SELECT id FROM organizations WHERE primary_domain = %s AND merged_into_id IS NULL LIMIT 1", (domain,))
        hit = cur.fetchone()
        if hit:
            org_id = int(hit["id"])
    if org_id is None and company:
        cur.execute("SELECT id FROM organizations WHERE lower(name) = lower(%s) AND merged_into_id IS NULL ORDER BY id LIMIT 1", (company,))
        hit = cur.fetchone()
        if hit:
            org_id = int(hit["id"])
    if org_id is None and (company or (domain and not is_free)):
        from app.crm_service import normalize_domain

        store_domain = None if is_free else normalize_domain(domain)
        name = company or domain
        cur.execute(
            """
            INSERT INTO organizations (name, primary_domain, owner_user_id, source, lifecycle)
            VALUES (%s, %s, %s, 'website', 'prospect')
            RETURNING id
            """,
            (name[:200], store_domain, owner_id),
        )
        org_id = int(cur.fetchone()["id"])
        created = True
    if org_id is not None:
        cur.execute("SELECT 1 AS has_primary FROM organization_people WHERE organization_id = %s AND is_primary", (org_id,))
        has_primary = cur.fetchone() is not None
        cur.execute(
            """
            INSERT INTO organization_people (organization_id, person_id, relationship, is_primary)
            VALUES (%s, %s, 'contact', %s)
            ON CONFLICT (organization_id, person_id) DO NOTHING
            """,
            (org_id, person_id, not has_primary),
        )
    return org_id, created


def _find_open_deal(cur: Any, person_id: int, email: str) -> dict[str, Any] | None:
    cur.execute(
        """
        SELECT l.* FROM leads l
        JOIN crm_pipeline_stages s ON s.pipeline_id = l.pipeline_id AND s.stage_key = l.stage
        WHERE s.outcome = 'open'
          AND (l.primary_person_id = %s OR (l.primary_person_id IS NULL AND lower(l.contact_email) = lower(%s)))
        ORDER BY l.created_at DESC, l.id DESC
        LIMIT 1
        FOR UPDATE OF l
        """,
        (person_id, email),
    )
    return cur.fetchone()


def _owner_employee_id(cur: Any, user_id: int | None) -> int | None:
    if user_id is None:
        return None
    cur.execute("SELECT id FROM employees WHERE user_id = %s", (user_id,))
    row = cur.fetchone()
    return int(row["id"]) if row else None


def process_website_submission(sub_id: int) -> dict[str, Any]:
    """Run the automatic intake for one pending submission (idempotent; a no-op unless QUICK_WINS_V3=on)."""
    if not quick_wins_enabled():
        return {"status": "disabled"}
    notify: tuple[int, str, str] | None = None
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM website_submissions WHERE id = %s FOR UPDATE SKIP LOCKED", (sub_id,))
        sub = cur.fetchone()
        if not sub or sub.get("intake_status") != "pending":
            return {"status": "skipped"}
        issues = quality_issues(sub)
        if issues:
            note = "; ".join(issues)
            cur.execute(
                """
                UPDATE website_submissions
                SET status = 'needs_review', intake_status = 'needs_review', intake_note = %s, intake_processed_at = NOW()
                WHERE id = %s
                """,
                (note[:500], sub_id),
            )
            log_audit("website_submission_needs_review", "website_submission", sub_id, new_data={"issues": issues}, actor_id=None, cur=cur)
            return {"status": "needs_review", "issues": issues}

        person_id, person_created = _find_or_create_person(cur, sub)
        deal = _find_open_deal(cur, person_id, sub["email"])
        reused_deal = deal is not None
        owner_id: int | None = int(deal["owner_id"]) if deal and deal.get("owner_id") else None
        rule_id = None
        if owner_id is None:
            rule = find_rule(cur, "crm", WEBSITE_SOURCE)
            if rule:
                rule_id = int(rule["id"])
                owner_id = pick_assignee(cur, rule)
        org_id, org_created = _find_or_create_org(cur, sub, person_id, owner_id)
        attribution = sub.get("attribution_json") if isinstance(sub.get("attribution_json"), dict) else {}

        if deal is None:
            company = (sub.get("company") or "").strip()
            cur.execute(
                """
                INSERT INTO leads
                    (lead_name, brand_name, contact_email, creator_channel_url, source, service_interest, stage, owner_id,
                     idempotency_key, notes, email_unverified, utm_source, utm_campaign, organization_id, primary_person_id)
                VALUES (%s, %s, %s, %s, %s, %s, 'new', %s, %s, %s, TRUE, %s, %s, %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING *
                """,
                (
                    sub["name"][:200],
                    (company or sub["name"])[:200],
                    sub["email"],
                    sub.get("reference_url") or "",
                    WEBSITE_SOURCE,
                    sub.get("project_type") or "",
                    owner_id,
                    f"websub:{sub_id}",
                    sub.get("brief") or "",
                    str(attribution.get("utm_source") or "")[:200],
                    str(attribution.get("utm_campaign") or "")[:200],
                    org_id,
                    person_id,
                ),
            )
            deal = cur.fetchone()
            if deal is None:
                cur.execute("SELECT * FROM leads WHERE idempotency_key = %s FOR UPDATE", (f"websub:{sub_id}",))
                deal = cur.fetchone()
                reused_deal = True
            else:
                cur.execute(
                    "INSERT INTO lead_stage_history (lead_id, from_stage, to_stage, changed_by, next_action) VALUES (%s, NULL, 'new', NULL, %s)",
                    (deal["id"], f"Reply to {sub['name']}"[:300]),
                )
        else:
            updates: list[str] = []
            params: list[Any] = []
            if deal.get("organization_id") is None and org_id is not None:
                updates.append("organization_id = %s")
                params.append(org_id)
            if deal.get("primary_person_id") is None:
                updates.append("primary_person_id = %s")
                params.append(person_id)
            if updates:
                cur.execute(
                    f"UPDATE leads SET {', '.join(updates)}, updated_at = NOW() WHERE id = %s",  # nosec B608  # fixed column literals, values bound, see docs/security/SQL_REVIEW.md
                    (*params, deal["id"]),
                )
        lead_id = int(deal["id"])
        owner_id = int(deal["owner_id"]) if deal.get("owner_id") else owner_id

        due_at = first_response_due(cur, sub["created_at"] or utc_now())
        cur.execute(
            "SELECT id FROM internal_tasks WHERE lead_id = %s AND status IN ('todo', 'in_progress', 'blocked') ORDER BY id LIMIT 1",
            (lead_id,),
        )
        open_task = cur.fetchone()
        task_id: int | None = int(open_task["id"]) if open_task else None
        if task_id is None:
            cur.execute(
                """
                INSERT INTO internal_tasks (title, description_md, status, priority, assignee_employee_id, due_on, due_at, lead_id)
                VALUES (%s, %s, 'todo', 2, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    f"Reply to {sub['name']}"[:300],
                    f"Website inquiry #{sub_id} for deal #{lead_id}. First reply due within "
                    f"{get_setting('crm', 'first_response_hours', 2)} working hours.",
                    _owner_employee_id(cur, owner_id),
                    due_at.astimezone(DHAKA_TZ).date(),
                    due_at,
                    lead_id,
                ),
            )
            task_id = int(cur.fetchone()["id"])

        from app.crm_journey import recompute_lead_score, record_touchpoint

        if not reused_deal:
            recompute_lead_score(lead_id, cur=cur)
        record_touchpoint(
            lead_id,
            None,
            "website_inquiry" if reused_deal else "lead_created",
            "Repeat website inquiry" if reused_deal else "Website contact (automatic intake)",
            (sub.get("brief") or "")[:200],
            metadata={"submission_id": sub_id, "attribution": attribution},
            actor_id=None,
            cur=cur,
        )
        cur.execute(
            """
            UPDATE website_submissions
            SET status = 'converted', converted_lead_id = %s, intake_status = 'done', intake_processed_at = NOW(), intake_note = ''
            WHERE id = %s
            """,
            (lead_id, sub_id),
        )
        result = {
            "status": "done",
            "submission_id": sub_id,
            "person_id": person_id,
            "person_created": person_created,
            "organization_id": org_id,
            "organization_created": org_created,
            "lead_id": lead_id,
            "reused_deal": reused_deal,
            "owner_id": owner_id,
            "assignment_rule_id": rule_id,
            "task_id": task_id,
            "due_at": due_at.isoformat(),
        }
        log_audit("website_submission_auto_intake", "website_submission", sub_id, new_data=result, actor_id=None, cur=cur)
        if owner_id is not None:
            notify = (owner_id, f"New website lead: {sub['name']}"[:200], f"Reply due {due_at.astimezone(DHAKA_TZ):%d %b %H:%M} (Asia/Dhaka)")
    if notify is not None:
        try:
            push_notification(title=notify[1], body=notify[2], link="/crm", severity="info", user_id=notify[0])
        except Exception:  # noqa: BLE001 - the deal is committed; a lost in-app ping must not fail the intake
            logger.warning("owner notification failed for website submission %s", sub_id, exc_info=True)
    if not result.get("owner_id"):
        try:
            push_notification(title="Website lead has no owner", body=f"Deal #{lead_id}: no available user in the assignment rule", link="/crm", severity="warn", role_code="bd")
        except Exception:  # noqa: BLE001 - best effort
            logger.warning("unassigned lead notification failed for website submission %s", sub_id, exc_info=True)

    ai_job_id, ai_job_status = _create_ai_reply_draft(sub_id, lead_id)
    slack_status = _notify_slack_lead(sub_id, lead_id, sub, due_at, owner_id, ai_job_id)
    result["ai_job_id"] = ai_job_id
    result["ai_job_status"] = ai_job_status
    result["slack_status"] = slack_status
    return result


def _create_ai_reply_draft(sub_id: int, lead_id: int) -> tuple[int | None, str | None]:
    """Queue and run an approve-first AI reply draft for the lead (error-tolerant, never auto-sent)."""
    try:
        from app.ai_center import process_one_ai_job, queue_ai_job

        job = queue_ai_job(None, "outreach_draft", "lead", lead_id)  # type: ignore[arg-type]
        if job.get("status") == "queued":
            processed = process_one_ai_job(int(job["id"]))
            if processed.get("id"):
                job = processed
        job_id = int(job["id"]) if job.get("id") else None
        status = str(job.get("status") or "") or None
        return job_id, status
    except Exception:  # noqa: BLE001 - deal is committed; AI draft failure must not break lead creation
        logger.warning("AI reply draft failed for website submission %s (lead %s)", sub_id, lead_id, exc_info=True)
        return None, None


def _notify_slack_lead(
    sub_id: int,
    lead_id: int,
    sub: dict[str, Any],
    due_at: datetime,
    owner_id: int | None,
    ai_job_id: int | None,
) -> str | None:
    """Trigger the Slack notification adapter hook (disabled by default; error-tolerant)."""
    try:
        from app.adapters import NotificationAdapter
        from app.safe_input import clean_text

        lead_label = clean_text(str(sub.get("name") or sub.get("email") or "Website lead"), 120, keep_newlines=False)
        due_str = due_at.astimezone(DHAKA_TZ).strftime("%d %b %H:%M")
        owner_note = f"Owner #{owner_id}" if owner_id is not None else "Unassigned"
        draft_note = f"; AI draft #{ai_job_id} awaiting review" if ai_job_id else ""
        slack_text = (
            f"New website lead: {lead_label} (Deal #{lead_id}, {owner_note}). "
            f"Reply due {due_str} Asia/Dhaka{draft_note}."
        )
        res = NotificationAdapter.send_slack(
            "",
            slack_text,
            idempotency_key=f"websub:{sub_id}:slack",
        )
        return str((res or {}).get("status") or "") or None
    except Exception:  # noqa: BLE001 - deal is committed; Slack failure must not break lead creation
        logger.warning("Slack notification failed for website submission %s (lead %s)", sub_id, lead_id, exc_info=True)
        return None


def run_website_lead_intake(limit: int = INTAKE_BATCH) -> dict[str, int]:
    """Worker step: retry submissions still pending (the inline run after the insert failed or was skipped)."""
    if not quick_wins_enabled():
        return {"processed": 0}
    from app.db import query_all

    rows = query_all(
        "SELECT id FROM website_submissions WHERE intake_status = 'pending' ORDER BY created_at, id LIMIT %s",
        (limit,),
    )
    done = 0
    failed = 0
    for r in rows:
        try:
            res = process_website_submission(int(r["id"]))
            if res.get("status") in ("done", "needs_review"):
                done += 1
        except Exception:  # noqa: BLE001 - one bad row must not stop the batch; it stays pending for the next tick
            failed += 1
            logger.exception("website lead intake failed for submission %s", r["id"])
    return {"processed": done, "failed": failed}
