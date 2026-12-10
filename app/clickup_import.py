"""ERP v3 Phase 4: ClickUp Importer (Steps A-F), Rate Pacer (<80 req/min), Parallel Drift Report & Cutover."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
import json
import logging
import re
import time
from typing import Any, Callable
from urllib.parse import urlencode

from psycopg.types.json import Jsonb

from app.adapters import safe_http_request
from app.audit import log_audit, push_notification
from app.board_v3 import legacy_stage_for_status
from app.crypto_vault import decrypt_credentials
from app.db import db_cursor, query_all, query_one
from app.safe_input import validate_asset_link
from app.settings_engine import get_custom_fields, get_setting
from app.utils import utc_now

logger = logging.getLogger("storyzenic.clickup_import")

CLICKUP_API_BASE = "https://api.clickup.com/api/v2"
CLICKUP_MAX_RPM_LIMIT = 80
CLICKUP_DEFAULT_RPM = 75
CLICKUP_COMMENT_PAGE_SIZE = 25
MAX_TIME_ENTRY_SECONDS = 16 * 3600

_DEFAULT_STATUS_ALIASES: dict[str, str] = {
    "to do": "to_do",
    "todo": "to_do",
    "to_do": "to_do",
    "open": "to_do",
    "awaiting assets": "awaiting_assets",
    "awaiting_assets": "awaiting_assets",
    "in progress": "in_progress",
    "in_progress": "in_progress",
    "in review": "in_review",
    "in_review": "in_review",
    "internal qc": "in_review",
    "in revision": "in_revision",
    "in_revision": "in_revision",
    "revisions": "in_revision",
    "delivered": "delivered",
    "client review": "delivered",
    "client's feedback": "client_feedback",
    "clients feedback": "client_feedback",
    "client feedback": "client_feedback",
    "client_feedback": "client_feedback",
    "completed": "completed",
    "complete": "completed",
    "done": "completed",
    "closed": "completed",
    "rejected": "rejected",
    "on-hold": "on_hold",
    "on hold": "on_hold",
    "on_hold": "on_hold",
}

_SUBTASK_STATUS_ALIASES: dict[str, str] = {
    "to do": "todo",
    "todo": "todo",
    "open": "todo",
    "awaiting assets": "todo",
    "in progress": "in_progress",
    "in_progress": "in_progress",
    "in review": "in_progress",
    "in revision": "in_progress",
    "done": "done",
    "complete": "done",
    "completed": "done",
    "closed": "done",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "rejected": "cancelled",
}

_TASK_PREFIX_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9]{1,11})\s*#\d+\b")
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


class ClickUpRateLimitError(RuntimeError):
    """Raised when ClickUp returns HTTP 429 so the importer can save cursor_json and pause."""

    def __init__(self, retry_after: int = 60, message: str = "ClickUp API rate limit (429)") -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after or 60))


class ClickUpRatePacer:
    """Sliding-window + minimum-interval pacer enforcing strictly < 80 requests/minute."""

    def __init__(
        self,
        max_per_minute: int = CLICKUP_DEFAULT_RPM,
        *,
        clock_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        if max_per_minute < 1 or max_per_minute >= CLICKUP_MAX_RPM_LIMIT:
            raise ValueError(f"max_per_minute must be in 1..{CLICKUP_MAX_RPM_LIMIT - 1} (strictly < 80)")
        self.max_per_minute = int(max_per_minute)
        self.min_interval = 60.0 / float(self.max_per_minute)
        self._clock = clock_fn or time.monotonic
        self._sleep = sleep_fn or time.sleep
        self._window: deque[float] = deque()
        self.recorded_timestamps: list[float] = []
        self.sleep_calls: list[float] = []

    def acquire(self) -> None:
        now = float(self._clock())
        while self._window and now - self._window[0] >= 60.0:
            self._window.popleft()

        wait_sec = 0.0
        if len(self._window) >= self.max_per_minute:
            wait_sec = max(wait_sec, 60.0 - (now - self._window[0]))
        if self._window:
            since_last = now - self._window[-1]
            if since_last < self.min_interval:
                wait_sec = max(wait_sec, self.min_interval - since_last)

        if wait_sec > 0.0:
            self.sleep_calls.append(wait_sec)
            self._sleep(wait_sec)
            now = float(self._clock())
            while self._window and now - self._window[0] >= 60.0:
                self._window.popleft()

        self._window.append(now)
        self.recorded_timestamps.append(now)


class LiveClickUpTransport:
    """Live ClickUp API v2 transport using safe_http_request (only instantiated when explicitly enabled)."""

    def __init__(self, token: str, timeout: int = 15) -> None:
        self._token = token
        self._timeout = timeout

    def __call__(self, method: str, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        qs = urlencode({k: v for k, v in (params or {}).items() if v is not None})
        url = f"{CLICKUP_API_BASE}{path}" + (f"?{qs}" if qs else "")
        status_code, raw = safe_http_request(
            url,
            method=method,
            headers={"Authorization": self._token, "Accept": "application/json"},
            timeout=self._timeout,
        )
        if status_code == 429:
            raise ClickUpRateLimitError(retry_after=60, message="ClickUp HTTP 429 rate limited")
        if status_code < 200 or status_code >= 300:
            raise RuntimeError(f"ClickUp HTTP {status_code} on {path}")
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {"items": data}


class FixtureClickUpTransport:
    """Offline ClickUp API v2 transport backed by recorded JSON fixtures for tests."""

    def __init__(self, bundle: dict[str, Any], *, fail_on_call: int | None = None) -> None:
        self.bundle = bundle
        self.fail_on_call = fail_on_call
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def __call__(self, method: str, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        call_no = len(self.calls) + 1
        req_params = dict(params or {})
        self.calls.append((method, path, req_params))
        if self.fail_on_call is not None and call_no == self.fail_on_call:
            raise ClickUpRateLimitError(retry_after=30, message=f"Simulated 429 on call #{call_no} ({path})")

        if path == "/team":
            return {"teams": list(self.bundle.get("teams") or [])}
        m_space = re.fullmatch(r"/team/([^/]+)/space", path)
        if m_space:
            tid = m_space.group(1)
            return {"spaces": list((self.bundle.get("spaces_by_team") or {}).get(tid) or self.bundle.get("spaces") or [])}
        m_folder = re.fullmatch(r"/space/([^/]+)/folder", path)
        if m_folder:
            sid = m_folder.group(1)
            return {"folders": list((self.bundle.get("folders_by_space") or {}).get(sid) or [])}
        m_flist = re.fullmatch(r"/space/([^/]+)/list", path)
        if m_flist:
            sid = m_flist.group(1)
            return {"lists": list((self.bundle.get("folderless_lists_by_space") or {}).get(sid) or [])}
        m_list = re.fullmatch(r"/folder/([^/]+)/list", path)
        if m_list:
            fid = m_list.group(1)
            return {"lists": list((self.bundle.get("lists_by_folder") or {}).get(fid) or [])}
        m_fields = re.fullmatch(r"/list/([^/]+)/field", path)
        if m_fields:
            lid = m_fields.group(1)
            return {"fields": list((self.bundle.get("fields_by_list") or {}).get(lid) or [])}
        m_tasks = re.fullmatch(r"/list/([^/]+)/task", path)
        if m_tasks:
            lid = m_tasks.group(1)
            all_tasks = list((self.bundle.get("tasks_by_list") or {}).get(lid) or [])
            if str(req_params.get("include_closed", "false")).lower() != "true":
                all_tasks = [t for t in all_tasks if str((t.get("status") or {}).get("type") or "").lower() != "closed"]
            if req_params.get("date_updated_gt"):
                gt_ms = int(req_params["date_updated_gt"])
                all_tasks = [t for t in all_tasks if int(t.get("date_updated") or 0) > gt_ms]
            page = int(req_params.get("page") or 0)
            page_size = int(self.bundle.get("task_page_size") or 100)
            slice_tasks = all_tasks[page * page_size:(page + 1) * page_size]
            return {"tasks": slice_tasks, "last_page": (page + 1) * page_size >= len(all_tasks)}
        m_cmt = re.fullmatch(r"/task/([^/]+)/comment", path)
        if m_cmt:
            tid = m_cmt.group(1)
            all_cmts = list((self.bundle.get("comments_by_task") or {}).get(tid) or [])
            start_id = str(req_params.get("start_id") or "")
            idx = 0
            if start_id:
                for i, cm in enumerate(all_cmts):
                    if str(cm.get("id")) == start_id:
                        idx = i + 1
                        break
            elif req_params.get("page") is not None:
                idx = int(req_params["page"]) * CLICKUP_COMMENT_PAGE_SIZE
            return {"comments": all_cmts[idx:idx + CLICKUP_COMMENT_PAGE_SIZE]}
        m_te = re.fullmatch(r"/task/([^/]+)/time_in_status|/task/([^/]+)/time", path)
        if m_te:
            tid = m_te.group(1) or m_te.group(2)
            if path.endswith("/time_in_status"):
                return {"status_history": list((self.bundle.get("history_by_task") or {}).get(tid) or [])}
            return {"data": list((self.bundle.get("time_entries_by_task") or {}).get(tid) or [])}
        m_task = re.fullmatch(r"/task/([^/]+)", path)
        if m_task:
            tid = m_task.group(1)
            task_obj = (self.bundle.get("tasks_by_id") or {}).get(tid)
            if task_obj is None:
                for tasks in (self.bundle.get("tasks_by_list") or {}).values():
                    for t in tasks:
                        if str(t.get("id")) == tid:
                            task_obj = t
                            break
                        for sub in t.get("subtasks") or []:
                            if str(sub.get("id")) == tid:
                                task_obj = sub
                                break
            return dict(task_obj or {"id": tid})
        return {}


class ClickUpClient:
    """Rate-paced ClickUp v2 API wrapper (strictly < 80 requests/minute)."""

    def __init__(
        self,
        transport: Callable[[str, str, dict[str, Any] | None], dict[str, Any]],
        *,
        pacer: ClickUpRatePacer | None = None,
    ) -> None:
        self._transport = transport
        self.pacer = pacer or ClickUpRatePacer()

    def request(self, method: str, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.pacer.acquire()
        return self._transport(method, path, params)

    def get_teams(self) -> list[dict[str, Any]]:
        return list(self.request("GET", "/team").get("teams") or [])

    def get_spaces(self, team_id: str) -> list[dict[str, Any]]:
        return list(self.request("GET", f"/team/{team_id}/space", {"archived": "false"}).get("spaces") or [])

    def get_folders(self, space_id: str) -> list[dict[str, Any]]:
        return list(self.request("GET", f"/space/{space_id}/folder", {"archived": "false"}).get("folders") or [])

    def get_folderless_lists(self, space_id: str) -> list[dict[str, Any]]:
        return list(self.request("GET", f"/space/{space_id}/list", {"archived": "false"}).get("lists") or [])

    def get_folder_lists(self, folder_id: str) -> list[dict[str, Any]]:
        return list(self.request("GET", f"/folder/{folder_id}/list", {"archived": "false"}).get("lists") or [])

    def get_list_fields(self, list_id: str) -> list[dict[str, Any]]:
        return list(self.request("GET", f"/list/{list_id}/field").get("fields") or [])

    def get_list_tasks_page(
        self,
        list_id: str,
        *,
        page: int = 0,
        include_closed: bool = True,
        subtasks: bool = True,
        date_updated_gt: int | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        params: dict[str, Any] = {
            "page": int(page),
            "include_closed": "true" if include_closed else "false",
            "subtasks": "true" if subtasks else "false",
        }
        if date_updated_gt is not None and int(date_updated_gt) > 0:
            params["date_updated_gt"] = int(date_updated_gt)
        res = self.request("GET", f"/list/{list_id}/task", params)
        tasks = list(res.get("tasks") or [])
        last_page = bool(res.get("last_page", len(tasks) < 100))
        return tasks, last_page

    def get_all_list_tasks(
        self,
        list_id: str,
        *,
        include_closed: bool = True,
        subtasks: bool = True,
        date_updated_gt: int | None = None,
    ) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        page = 0
        while True:
            tasks, last_page = self.get_list_tasks_page(
                list_id,
                page=page,
                include_closed=include_closed,
                subtasks=subtasks,
                date_updated_gt=date_updated_gt,
            )
            collected.extend(tasks)
            if last_page or not tasks:
                break
            page += 1
        return collected

    def get_task(self, task_id: str) -> dict[str, Any]:
        return self.request("GET", f"/task/{task_id}")

    def get_task_comments_page(
        self,
        task_id: str,
        *,
        start: int | None = None,
        start_id: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if start is not None:
            params["start"] = int(start)
        if start_id:
            params["start_id"] = str(start_id)
        res = self.request("GET", f"/task/{task_id}/comment", params)
        return list(res.get("comments") or [])

    def get_task_time_entries(self, task_id: str) -> list[dict[str, Any]]:
        res = self.request("GET", f"/task/{task_id}/time")
        return list(res.get("data") or res.get("time_entries") or [])


def get_clickup_client(*, pacer: ClickUpRatePacer | None = None) -> ClickUpClient | None:
    """Return a live ClickUpClient ONLY if ClickUp is enabled, non-sandboxed, and has a token."""
    if not bool(get_setting("production", "clickup_sync_enabled", True)):
        return None
    conn = query_one("SELECT is_enabled, sandbox_mode, credentials_encrypted FROM integration_connections WHERE provider = 'clickup'")
    if not conn or not conn.get("is_enabled") or conn.get("sandbox_mode"):
        return None
    creds = decrypt_credentials(conn.get("credentials_encrypted") or "")
    token = (creds.get("access_token") or creds.get("api_token") or "").strip()
    if not token:
        return None
    return ClickUpClient(LiveClickUpTransport(token), pacer=pacer)


def _normalize_status_name(raw_status: Any) -> str:
    if isinstance(raw_status, dict):
        return str(raw_status.get("status") or raw_status.get("label") or "").strip().lower()
    return str(raw_status or "").strip().lower()


def _map_status_key(raw_status: Any, status_map: dict[str, str] | None = None) -> str:
    norm = _normalize_status_name(raw_status)
    if not norm:
        return "to_do"
    if status_map:
        for k, v in status_map.items():
            if str(k).strip().lower() == norm and v:
                return str(v).strip()
    return _DEFAULT_STATUS_ALIASES.get(norm, "")


def _map_subtask_status(raw_status: Any) -> str:
    norm = _normalize_status_name(raw_status)
    return _SUBTASK_STATUS_ALIASES.get(norm, "todo")


def _extract_task_prefix(title: str) -> str:
    m = _TASK_PREFIX_RE.match(title or "")
    return m.group(1).upper() if m else ""


def _parse_cu_ms(raw: Any) -> datetime | None:
    if raw in (None, ""):
        return None
    try:
        ms = int(raw)
        if ms <= 0:
            return None
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    except (TypeError, ValueError):
        return None


def _slugify_tag(name: str) -> str:
    slug = _SLUG_RE.sub("-", (name or "").strip().lower()).strip("-")
    return slug[:60] if slug else "tag"


def _classify_link_kind(url: str, title: str, status_key: str) -> str:
    low = f"{title} {url}".lower()
    if "final" in low:
        return "final_delivery"
    if "review" in low or "frame.io" in low:
        return "review_v"
    if "project" in low or "premiere" in low or "resolve" in low or "ae" in low:
        return "working_project"
    if status_key in ("in_review", "delivered"):
        return "review_v"
    if status_key == "completed":
        return "final_delivery"
    return "raw_footage"


def _resolve_binding_row(binding_id: int | None) -> dict[str, Any] | None:
    if binding_id is None:
        return None
    return query_one("SELECT * FROM clickup_list_bindings WHERE id = %s", (binding_id,))


def _insert_issue(cur: Any, run_id: int, remote_id: str, kind: str, message: str) -> None:
    cur.execute(
        """
        INSERT INTO clickup_import_issues (run_id, remote_id, kind, message)
        VALUES (%s, %s, %s, %s)
        """,
        (run_id, str(remote_id or "")[:200], str(kind or "warning")[:60], str(message or "")[:2000]),
    )


def _fallback_actor_user_id(cur: Any, actor_user_id: int | None) -> int | None:
    if actor_user_id is not None:
        return int(actor_user_id)
    cur.execute("SELECT id FROM users WHERE status = 'active' ORDER BY id LIMIT 1")
    row = cur.fetchone()
    return int(row["id"]) if row else None


# ---------------------------------------------------------------------------
# Step A: Inventory (read-only against ClickUp)
# ---------------------------------------------------------------------------
def run_inventory(
    client: ClickUpClient,
    *,
    workspace_id: str | None = None,
    binding_id: int | None = None,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Step A: Read spaces, folders, lists, statuses, custom fields, members, and task counts per status."""
    started_at = utc_now()
    teams = client.get_teams()
    if workspace_id:
        teams = [t for t in teams if str(t.get("id")) == str(workspace_id)] or teams

    spaces_out: list[dict[str, Any]] = []
    lists_out: list[dict[str, Any]] = []
    members_seen: dict[str, dict[str, Any]] = {}
    statuses_seen: dict[str, dict[str, Any]] = {}
    custom_fields_out: list[dict[str, Any]] = []
    tags_seen: set[str] = set()
    counts_by_status: dict[str, int] = {}
    total_tasks = 0
    total_folders = 0

    for team in teams:
        tid = str(team.get("id") or "")
        for m in team.get("members") or []:
            u = m.get("user") if isinstance(m.get("user"), dict) else m
            if not isinstance(u, dict):
                continue
            email = str(u.get("email") or "").strip().lower()
            key = email or str(u.get("id") or u.get("username") or "")
            if key:
                members_seen[key] = {
                    "id": str(u.get("id") or ""),
                    "email": email,
                    "username": str(u.get("username") or u.get("initials") or ""),
                }

        for sp in client.get_spaces(tid):
            sid = str(sp.get("id") or "")
            spaces_out.append({"id": sid, "name": sp.get("name") or "", "team_id": tid})
            raw_lists: list[tuple[str, dict[str, Any]]] = []

            for fl in client.get_folders(sid):
                total_folders += 1
                fid = str(fl.get("id") or "")
                fname = str(fl.get("name") or "")
                for lst in client.get_folder_lists(fid):
                    raw_lists.append((fname, lst))
            for lst in client.get_folderless_lists(sid):
                raw_lists.append(("", lst))

            for folder_name, lst in raw_lists:
                lid = str(lst.get("id") or "")
                for st in lst.get("statuses") or []:
                    st_name = _normalize_status_name(st)
                    if st_name:
                        statuses_seen[st_name] = {"status": st_name, "type": st.get("type") or "", "color": st.get("color") or ""}
                fields = client.get_list_fields(lid)
                for cf in fields:
                    custom_fields_out.append({"list_id": lid, "id": str(cf.get("id") or ""), "name": str(cf.get("name") or ""), "type": str(cf.get("type") or "")})

                tasks = client.get_all_list_tasks(lid, include_closed=True, subtasks=True)
                list_status_counts: dict[str, int] = {}
                for t in tasks:
                    total_tasks += 1
                    st_name = _normalize_status_name(t.get("status")) or "unknown"
                    list_status_counts[st_name] = list_status_counts.get(st_name, 0) + 1
                    counts_by_status[st_name] = counts_by_status.get(st_name, 0) + 1
                    if st_name not in statuses_seen:
                        statuses_seen[st_name] = {"status": st_name, "type": (t.get("status") or {}).get("type") or "", "color": ""}
                    for tag in t.get("tags") or []:
                        tname = str(tag.get("name") if isinstance(tag, dict) else tag).strip()
                        if tname:
                            tags_seen.add(tname)
                    for asg in t.get("assignees") or []:
                        if isinstance(asg, dict):
                            em = str(asg.get("email") or "").strip().lower()
                            k = em or str(asg.get("id") or "")
                            if k and k not in members_seen:
                                members_seen[k] = {"id": str(asg.get("id") or ""), "email": em, "username": str(asg.get("username") or "")}

                lists_out.append({
                    "id": lid,
                    "name": str(lst.get("name") or ""),
                    "space_id": sid,
                    "folder_name": folder_name,
                    "task_count": len(tasks),
                    "counts_by_status": list_status_counts,
                })

    inventory = {
        "spaces": spaces_out,
        "lists": lists_out,
        "statuses": list(statuses_seen.values()),
        "custom_fields": custom_fields_out,
        "members": list(members_seen.values()),
        "tags": sorted(tags_seen),
        "counts_by_status": counts_by_status,
    }
    counts = {
        "teams": len(teams),
        "spaces": len(spaces_out),
        "folders": total_folders,
        "lists": len(lists_out),
        "statuses": len(statuses_seen),
        "custom_fields": len(custom_fields_out),
        "members": len(members_seen),
        "tags": len(tags_seen),
        "tasks": total_tasks,
        "counts_by_status": counts_by_status,
    }
    finished_at = utc_now()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO clickup_import_runs
                (binding_id, status, phase, counts_json, mapping_json, started_at, finished_at, created_by)
            VALUES (%s, 'completed', 'A', %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (binding_id, Jsonb(counts), Jsonb({"inventory": inventory}), started_at, finished_at, actor_user_id),
        )
        run_id = int(cur.fetchone()["id"])
        log_audit(
            "clickup_import_inventory",
            "clickup_import_run",
            run_id,
            new_data={"binding_id": binding_id, "counts": counts},
            actor_id=actor_user_id,
            cur=cur,
        )
    return {"ok": True, "run_id": run_id, "phase": "A", "counts": counts, "inventory": inventory}


# ---------------------------------------------------------------------------
# Step B: Mapping proposal & owner sign-off
# ---------------------------------------------------------------------------
def build_mapping_proposal(
    inventory: dict[str, Any],
    *,
    binding_id: int | None = None,
    actor_user_id: int | None = None,
    default_project_id: int | None = None,
    default_work_type_key: str = "long_form",
) -> dict[str, Any]:
    """Step B: Map statuses -> work_statuses, members -> employees, lists/prefixes -> clients, custom fields & tags."""
    started_at = utc_now()
    valid_statuses = {r["key"] for r in query_all("SELECT key FROM work_statuses WHERE is_active = TRUE")}
    employees = query_all("SELECT id, user_id, full_name, LOWER(work_email) AS email FROM employees WHERE status = 'active'")
    emp_by_email = {r["email"]: dict(r) for r in employees if r.get("email")}
    clients = query_all("SELECT id, company_name, UPPER(task_prefix) AS task_prefix FROM clients ORDER BY id")
    projects = query_all("SELECT id, client_id, title, status FROM projects ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, id")
    proj_by_client: dict[int, int] = {}
    for p in projects:
        proj_by_client.setdefault(int(p["client_id"]), int(p["id"]))

    client_by_prefix = {r["task_prefix"]: int(r["id"]) for r in clients if r.get("task_prefix")}
    client_by_name = {str(r["company_name"]).strip().lower(): int(r["id"]) for r in clients if r.get("company_name")}

    cf_defs = get_custom_fields("deliverable")
    cf_by_key = {str(c["field_key"]).lower(): c["field_key"] for c in cf_defs}
    cf_by_label = {str(c["label"]).strip().lower(): c["field_key"] for c in cf_defs}

    existing_tags = {str(r["slug"]).lower(): r["slug"] for r in query_all("SELECT slug FROM tags")}

    status_map: dict[str, str] = {}
    unmapped_statuses: list[str] = []
    for st in inventory.get("statuses") or []:
        st_name = _normalize_status_name(st)
        if not st_name:
            continue
        mapped = _map_status_key(st_name)
        if mapped and mapped in valid_statuses:
            status_map[st_name] = mapped
        else:
            unmapped_statuses.append(st_name)

    member_map: dict[str, dict[str, Any]] = {}
    unmatched_members: list[dict[str, Any]] = []
    for mem in inventory.get("members") or []:
        em = str(mem.get("email") or "").strip().lower()
        emp = emp_by_email.get(em) if em else None
        if emp:
            member_map[em] = {"employee_id": int(emp["id"]), "user_id": emp.get("user_id"), "full_name": emp["full_name"]}
        else:
            unmatched_members.append({"email": em, "username": mem.get("username") or "", "id": mem.get("id") or ""})

    list_client_map: dict[str, dict[str, Any]] = {}
    for lst in inventory.get("lists") or []:
        lid = str(lst.get("id") or "")
        lname = str(lst.get("name") or "").strip()
        cid = client_by_name.get(lname.lower())
        if cid is None:
            for cname, cand_id in client_by_name.items():
                if cname and (cname in lname.lower() or lname.lower() in cname):
                    cid = cand_id
                    break
        list_client_map[lid] = {
            "list_name": lname,
            "client_id": cid,
            "project_id": proj_by_client.get(cid) if cid is not None else default_project_id,
        }

    prefix_map = {prefix: {"client_id": cid, "project_id": proj_by_client.get(cid)} for prefix, cid in client_by_prefix.items()}

    custom_field_map: dict[str, str] = {}
    for cf in inventory.get("custom_fields") or []:
        cname = str(cf.get("name") or "").strip()
        cf_slug = _slugify_tag(cname).replace("-", "_")
        matched_key = cf_by_key.get(cf_slug) or cf_by_label.get(cname.lower())
        if matched_key:
            custom_field_map[str(cf.get("id") or cname)] = matched_key

    tag_map: dict[str, str] = {}
    for tag in inventory.get("tags") or []:
        slug = _slugify_tag(str(tag))
        tag_map[str(tag)] = existing_tags.get(slug, slug)

    mapping = {
        "approved": False,
        "status_map": status_map,
        "member_map": member_map,
        "list_client_map": list_client_map,
        "prefix_map": prefix_map,
        "custom_field_map": custom_field_map,
        "tag_map": tag_map,
        "default_project_id": default_project_id,
        "default_work_type_key": default_work_type_key,
        "unmapped_statuses": unmapped_statuses,
        "unmatched_members": unmatched_members,
    }
    counts = {
        "statuses_mapped": len(status_map),
        "unmapped_statuses": len(unmapped_statuses),
        "members_matched": len(member_map),
        "members_unmatched": len(unmatched_members),
        "lists": len(list_client_map),
        "custom_fields_mapped": len(custom_field_map),
        "tags": len(tag_map),
    }
    finished_at = utc_now()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO clickup_import_runs
                (binding_id, status, phase, counts_json, mapping_json, started_at, finished_at, created_by)
            VALUES (%s, 'completed', 'B', %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (binding_id, Jsonb(counts), Jsonb(mapping), started_at, finished_at, actor_user_id),
        )
        run_id = int(cur.fetchone()["id"])
        log_audit(
            "clickup_import_mapping_proposed",
            "clickup_import_run",
            run_id,
            new_data=counts,
            actor_id=actor_user_id,
            cur=cur,
        )
    return {"ok": True, "run_id": run_id, "phase": "B", "counts": counts, "mapping": mapping}


def approve_mapping(
    run_id: int,
    mapping_updates: dict[str, Any] | None = None,
    *,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Step B sign-off: validate mapped work_statuses and persist approved mapping."""
    valid_statuses = {r["key"] for r in query_all("SELECT key FROM work_statuses WHERE is_active = TRUE")}
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM clickup_import_runs WHERE id = %s FOR UPDATE", (run_id,))
        run = cur.fetchone()
        if not run:
            return {"ok": False, "error": "Import run not found", "code": "not_found"}
        mapping = dict(run.get("mapping_json") or {})
        if mapping_updates:
            for key in ("status_map", "member_map", "list_client_map", "prefix_map", "custom_field_map", "tag_map"):
                if isinstance(mapping_updates.get(key), dict):
                    merged = dict(mapping.get(key) or {})
                    merged.update(mapping_updates[key])
                    mapping[key] = merged
            if "default_project_id" in mapping_updates:
                mapping["default_project_id"] = mapping_updates["default_project_id"]
            if mapping_updates.get("default_work_type_key"):
                mapping["default_work_type_key"] = str(mapping_updates["default_work_type_key"])

        for cu_st, erp_st in (mapping.get("status_map") or {}).items():
            if erp_st not in valid_statuses:
                return {"ok": False, "error": f"Unknown ERP work_status '{erp_st}' for '{cu_st}'", "code": "validation_error"}

        mapping["approved"] = True
        mapping["approved_by"] = actor_user_id
        mapping["approved_at"] = utc_now().isoformat()
        cur.execute(
            """
            UPDATE clickup_import_runs
            SET mapping_json = %s, phase = 'B', updated_at = NOW()
            WHERE id = %s
            """,
            (Jsonb(mapping), run_id),
        )
        log_audit(
            "clickup_import_mapping_approved",
            "clickup_import_run",
            run_id,
            new_data={"approved": True},
            actor_id=actor_user_id,
            cur=cur,
        )
    return {"ok": True, "run_id": run_id, "mapping": mapping}


# ---------------------------------------------------------------------------
# Resolution helpers shared across Dry Run (Step C) & Import (Step D)
# ---------------------------------------------------------------------------
def _resolve_client_and_project(
    task: dict[str, Any],
    list_id: str,
    mapping: dict[str, Any],
    lookup_cache: dict[str, Any],
) -> tuple[int | None, int | None]:
    prefix = _extract_task_prefix(str(task.get("name") or ""))
    prefix_map = mapping.get("prefix_map") or {}
    if prefix and prefix in prefix_map:
        entry = prefix_map[prefix]
        if isinstance(entry, dict):
            cid = entry.get("client_id")
            pid = entry.get("project_id") or (lookup_cache["proj_by_client"].get(int(cid)) if cid else None)
            if cid and pid:
                return int(cid), int(pid)
        elif isinstance(entry, int):
            pid = lookup_cache["proj_by_client"].get(entry)
            if pid:
                return entry, int(pid)
    if prefix and prefix in lookup_cache["client_by_prefix"]:
        cid = lookup_cache["client_by_prefix"][prefix]
        pid = lookup_cache["proj_by_client"].get(cid)
        if pid:
            return cid, pid

    list_map = (mapping.get("list_client_map") or {}).get(str(list_id))
    if isinstance(list_map, dict) and list_map.get("client_id"):
        cid = int(list_map["client_id"])
        pid = list_map.get("project_id") or lookup_cache["proj_by_client"].get(cid)
        if pid:
            return cid, int(pid)

    def_pid = mapping.get("default_project_id")
    if def_pid and int(def_pid) in lookup_cache["client_by_project"]:
        return lookup_cache["client_by_project"][int(def_pid)], int(def_pid)
    return None, None


def _build_lookup_cache() -> dict[str, Any]:
    emps = query_all("SELECT id, user_id, LOWER(work_email) AS email FROM employees WHERE status = 'active'")
    emp_by_email = {r["email"]: {"employee_id": int(r["id"]), "user_id": r.get("user_id")} for r in emps if r.get("email")}
    clients = query_all("SELECT id, UPPER(task_prefix) AS task_prefix FROM clients")
    client_by_prefix = {r["task_prefix"]: int(r["id"]) for r in clients if r.get("task_prefix")}
    projects = query_all("SELECT id, client_id FROM projects ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, id")
    proj_by_client: dict[int, int] = {}
    client_by_project: dict[int, int] = {}
    for p in projects:
        cid, pid = int(p["client_id"]), int(p["id"])
        proj_by_client.setdefault(cid, pid)
        client_by_project[pid] = cid
    work_statuses = {r["key"] for r in query_all("SELECT key FROM work_statuses WHERE is_active = TRUE")}
    work_types = {r["key"] for r in query_all("SELECT key FROM work_types WHERE is_active = TRUE")}
    cf_defs = {c["field_key"]: c for c in get_custom_fields("deliverable")}
    return {
        "emp_by_email": emp_by_email,
        "client_by_prefix": client_by_prefix,
        "proj_by_client": proj_by_client,
        "client_by_project": client_by_project,
        "work_statuses": work_statuses,
        "work_types": work_types,
        "cf_defs": cf_defs,
    }


def _resolve_employee(email: str, mapping: dict[str, Any], cache: dict[str, Any]) -> tuple[int | None, int | None]:
    em = (email or "").strip().lower()
    if not em:
        return None, None
    mapped = (mapping.get("member_map") or {}).get(em)
    if isinstance(mapped, dict) and mapped.get("employee_id"):
        return int(mapped["employee_id"]), (int(mapped["user_id"]) if mapped.get("user_id") else None)
    if isinstance(mapped, int):
        return mapped, None
    row = cache["emp_by_email"].get(em)
    if row:
        return row["employee_id"], (int(row["user_id"]) if row.get("user_id") else None)
    return None, None


# ---------------------------------------------------------------------------
# Step C: Dry Run (zero production writes)
# ---------------------------------------------------------------------------
def run_dry_run(
    client: ClickUpClient,
    list_id: str,
    mapping: dict[str, Any],
    *,
    binding_id: int | None = None,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Step C: Validate mapping against ClickUp tasks and record issues without persisting production tasks."""
    started_at = utc_now()
    cache = _build_lookup_cache()
    tasks = client.get_all_list_tasks(str(list_id), include_closed=True, subtasks=True)
    existing_links = {
        r["external_id"]
        for r in query_all("SELECT external_id FROM external_object_links WHERE provider = 'clickup' AND entity_kind = 'deliverable'")
    }

    counts_by_status: dict[str, int] = {}
    unmatched_people: set[str] = set()
    tasks_without_client: list[dict[str, str]] = []
    duplicates: list[str] = []
    invalid_attachments: list[dict[str, str]] = []
    failures: list[dict[str, str]] = []
    issues_to_log: list[tuple[str, str, str]] = []
    seen_ids: set[str] = set()
    total_subtasks = 0

    for t in tasks:
        tid = str(t.get("id") or "").strip()
        title = str(t.get("name") or "").strip()
        if not tid or not title:
            failures.append({"remote_id": tid, "reason": "Missing task id or title"})
            issues_to_log.append((tid, "missing_required", "ClickUp task missing id or name"))
            continue
        if tid in seen_ids or tid in existing_links:
            duplicates.append(tid)
        seen_ids.add(tid)

        st_key = _map_status_key(t.get("status"), mapping.get("status_map"))
        if not st_key or st_key not in cache["work_statuses"]:
            failures.append({"remote_id": tid, "reason": f"Unmapped status '{_normalize_status_name(t.get('status'))}'"})
            issues_to_log.append((tid, "unmapped_status", f"Unmapped ClickUp status: {_normalize_status_name(t.get('status'))}"))
        else:
            counts_by_status[st_key] = counts_by_status.get(st_key, 0) + 1

        cid, pid = _resolve_client_and_project(t, str(list_id), mapping, cache)
        if not cid or not pid:
            tasks_without_client.append({"remote_id": tid, "name": title})
            issues_to_log.append((tid, "missing_client", f"Could not resolve client/project for task '{title}'"))

        for asg in t.get("assignees") or []:
            em = str(asg.get("email") or "").strip().lower() if isinstance(asg, dict) else ""
            if em:
                emp_id, _ = _resolve_employee(em, mapping, cache)
                if not emp_id and em not in unmatched_people:
                    unmatched_people.add(em)
                    issues_to_log.append((tid, "unmatched_person", f"Unmatched assignee email: {em}"))

        for att in t.get("attachments") or []:
            url = str((att or {}).get("url") or (att or {}).get("url_w_query") or "").strip()
            if url and not validate_asset_link(url):
                invalid_attachments.append({"remote_id": tid, "url": url[:200]})
                issues_to_log.append((tid, "invalid_attachment", f"Rejected unsafe attachment URL on {tid}"))

        total_subtasks += len(t.get("subtasks") or [])

    counts = {
        "total_tasks": len(tasks),
        "total_subtasks": total_subtasks,
        "counts_by_status": counts_by_status,
        "unmatched_people": sorted(unmatched_people),
        "tasks_without_client_count": len(tasks_without_client),
        "tasks_without_client": tasks_without_client[:50],
        "duplicates_count": len(duplicates),
        "duplicates": duplicates[:50],
        "invalid_attachments_count": len(invalid_attachments),
        "failures_count": len(failures),
        "ready_to_import": max(0, len(tasks) - len(tasks_without_client) - len(failures) - len(duplicates)),
    }
    finished_at = utc_now()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO clickup_import_runs
                (binding_id, status, phase, counts_json, mapping_json, started_at, finished_at, created_by)
            VALUES (%s, 'completed', 'C', %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (binding_id, Jsonb(counts), Jsonb(mapping), started_at, finished_at, actor_user_id),
        )
        run_id = int(cur.fetchone()["id"])
        for rem_id, kind, msg in issues_to_log:
            _insert_issue(cur, run_id, rem_id, kind, msg)
        log_audit(
            "clickup_import_dry_run",
            "clickup_import_run",
            run_id,
            new_data={"list_id": str(list_id), "total_tasks": len(tasks), "failures": len(failures)},
            actor_id=actor_user_id,
            cur=cur,
        )
    return {"ok": True, "run_id": run_id, "phase": "C", "counts": counts}


# ---------------------------------------------------------------------------
# Step D: Resumable Idempotent Import
# ---------------------------------------------------------------------------
def _upsert_tag(cur: Any, tag_name: str, slug: str, actor_user_id: int | None) -> int:
    cur.execute(
        """
        INSERT INTO tags (name, slug, created_by)
        VALUES (%s, %s, %s)
        ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name
        RETURNING id
        """,
        (tag_name[:60], slug[:60], actor_user_id),
    )
    return int(cur.fetchone()["id"])


def _import_deliverable_core(
    cur: Any,
    task: dict[str, Any],
    list_id: str,
    mapping: dict[str, Any],
    cache: dict[str, Any],
    actor_user_id: int | None,
) -> tuple[int | None, bool, str]:
    """Create deliverable + link if not already imported. Returns (deliv_id, created_bool, status_key)."""
    tid = str(task.get("id") or "").strip()
    cur.execute(
        """
        SELECT entity_id
        FROM external_object_links
        WHERE provider = 'clickup' AND entity_kind = 'deliverable' AND external_id = %s
        """,
        (tid,),
    )
    existing = cur.fetchone()
    st_key = _map_status_key(task.get("status"), mapping.get("status_map")) or "to_do"
    if st_key not in cache["work_statuses"]:
        st_key = "to_do"

    if existing:
        return int(existing["entity_id"]), False, st_key

    cid, pid = _resolve_client_and_project(task, str(list_id), mapping, cache)
    if not cid or not pid:
        return None, False, st_key

    title = str(task.get("name") or "").strip()[:300] or f"ClickUp {tid}"
    brief = str(task.get("description") or task.get("text_content") or "").strip()[:4000]
    stage = legacy_stage_for_status(st_key)

    pri_raw = task.get("priority")
    priority = 3
    if isinstance(pri_raw, dict) and pri_raw.get("id") is not None:
        try:
            priority = max(1, min(4, int(pri_raw["id"])))
        except (TypeError, ValueError):
            priority = 3
    elif isinstance(pri_raw, int):
        priority = max(1, min(4, pri_raw))

    created_dt = _parse_cu_ms(task.get("date_created")) or utc_now()
    due_dt = _parse_cu_ms(task.get("due_date")) or (created_dt + timedelta(hours=72))
    start_dt = _parse_cu_ms(task.get("start_date"))
    closed_dt = _parse_cu_ms(task.get("date_closed"))
    est_ms = task.get("time_estimate")
    est_hours = round(max(0.0, float(est_ms) / 3600000.0), 2) if est_ms else 12.0

    emp_id = None
    assignees = task.get("assignees") or []
    if isinstance(assignees, list) and assignees and isinstance(assignees[0], dict):
        emp_id, _ = _resolve_employee(str(assignees[0].get("email") or ""), mapping, cache)

    wt_key = str(mapping.get("default_work_type_key") or "long_form")
    if wt_key not in cache["work_types"]:
        wt_key = "long_form"

    sla_status = "delivered" if st_key == "completed" else "on_track"
    delivered_at = closed_dt or (utc_now() if st_key in ("delivered", "completed") else None)
    client_approved_at = closed_dt if st_key == "completed" else None

    cur.execute(
        """
        INSERT INTO deliverables (
            project_id, client_id, title, deliverable_type, stage, status, work_type_key,
            assigned_editor_id, priority, estimated_hours, sla_hours, footage_received_at,
            start_on, due_at, sla_status, delivered_at, client_approved_at, brief_notes
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 72, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            pid,
            cid,
            title,
            wt_key,
            stage,
            st_key,
            wt_key,
            emp_id,
            priority,
            est_hours,
            created_dt,
            start_dt.date() if start_dt else None,
            due_dt,
            sla_status,
            delivered_at,
            client_approved_at,
            brief,
        ),
    )
    deliv_id = int(cur.fetchone()["id"])
    cur.execute(
        """
        INSERT INTO external_object_links
            (provider, external_id, external_container_id, entity_kind, entity_id, remote_updated_at, last_direction, last_synced_at, sync_state)
        VALUES ('clickup', %s, %s, 'deliverable', %s, %s, 'pull', NOW(), 'linked')
        """,
        (tid, str(list_id), deliv_id, _parse_cu_ms(task.get("date_updated"))),
    )
    cur.execute(
        """
        INSERT INTO deliverable_stages (deliverable_id, from_stage, to_stage, from_status, to_status, changed_by, note, created_at)
        VALUES (%s, NULL, %s, NULL, %s, %s, 'imported from ClickUp', %s)
        """,
        (deliv_id, stage, st_key, actor_user_id, created_dt),
    )
    log_audit(
        "deliverable_imported_clickup",
        "deliverable",
        deliv_id,
        new_data={"external_id": tid, "status": st_key, "list_id": str(list_id)},
        source="clickup_import",
        actor_id=actor_user_id,
        cur=cur,
    )
    return deliv_id, True, st_key


def _import_task_metadata(
    cur: Any,
    run_id: int,
    deliv_id: int,
    task: dict[str, Any],
    st_key: str,
    mapping: dict[str, Any],
    cache: dict[str, Any],
    actor_user_id: int | None,
    counts: dict[str, int],
) -> None:
    tid = str(task.get("id") or "")
    # Tags
    for tag in task.get("tags") or []:
        tname = str(tag.get("name") if isinstance(tag, dict) else tag).strip()
        if not tname:
            continue
        slug = (mapping.get("tag_map") or {}).get(tname) or _slugify_tag(tname)
        tag_id = _upsert_tag(cur, tname, slug, actor_user_id)
        cur.execute(
            "INSERT INTO deliverable_tags (deliverable_id, tag_id, created_by) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (deliv_id, tag_id, actor_user_id),
        )

    # Attachments -> links only (never upload/download files)
    for att in task.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        url = str(att.get("url") or att.get("url_w_query") or "").strip()
        if not url:
            continue
        # https, public and on production.allowed_link_domains, like every other asset link (ADR-051)
        if not validate_asset_link(url):
            counts["attachments_rejected"] += 1
            _insert_issue(cur, run_id, tid, "invalid_attachment", f"Rejected unsafe attachment link: {url[:200]}")
            continue
        cur.execute("SELECT 1 FROM asset_links WHERE deliverable_id = %s AND url = %s LIMIT 1", (deliv_id, url))
        if not cur.fetchone():
            att_title = str(att.get("title") or "ClickUp Attachment")[:80]
            lkind = _classify_link_kind(url, att_title, st_key)
            cur.execute(
                """
                INSERT INTO asset_links (deliverable_id, link_kind, version_label, url, access_note, added_by)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (deliv_id, lkind, att_title or "v1", url[:2048], "imported from ClickUp", actor_user_id),
            )
            counts["attachments_linked"] += 1

    # Custom fields
    cf_map = mapping.get("custom_field_map") or {}
    for cf in task.get("custom_fields") or []:
        if not isinstance(cf, dict):
            continue
        cf_id = str(cf.get("id") or "")
        cf_name = str(cf.get("name") or "")
        fkey = cf_map.get(cf_id) or cf_map.get(cf_name)
        if not fkey or fkey not in cache["cf_defs"]:
            continue
        val = cf.get("value")
        if val is None or val == "":
            continue
        cur.execute(
            """
            INSERT INTO custom_field_values (entity_type, entity_id, field_key, value_text, updated_at)
            VALUES ('deliverable', %s, %s, %s, NOW())
            ON CONFLICT (entity_type, entity_id, field_key) DO UPDATE SET
                value_text = EXCLUDED.value_text,
                updated_at = NOW()
            """,
            (deliv_id, fkey, str(val)[:2000]),
        )

    # Checklists
    checked_user = _fallback_actor_user_id(cur, actor_user_id)
    for cl in task.get("checklists") or []:
        if not isinstance(cl, dict):
            continue
        for idx, item in enumerate(cl.get("items") or []):
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "").strip()
            if not item_id:
                continue
            ext_id = f"chk:{item_id}"
            cur.execute("SELECT 1 FROM external_object_links WHERE provider = 'clickup' AND external_id = %s", (ext_id,))
            if cur.fetchone():
                continue
            resolved = bool(item.get("resolved"))
            label = str(item.get("name") or "Checklist item").strip()[:300]
            cur.execute(
                """
                INSERT INTO deliverable_checklist_items
                    (deliverable_id, template_item_id, pass_no, label, is_required, revision_round, checked_by, checked_at, sort_order)
                VALUES (%s, NULL, 1, %s, TRUE, 0, %s, %s, %s)
                RETURNING id
                """,
                (
                    deliv_id,
                    label,
                    checked_user if (resolved and checked_user) else None,
                    utc_now() if (resolved and checked_user) else None,
                    int(item.get("orderindex") if item.get("orderindex") is not None else idx * 10),
                ),
            )
            dci_id = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO external_object_links
                    (provider, external_id, external_container_id, entity_kind, entity_id, last_direction, last_synced_at, sync_state)
                VALUES ('clickup', %s, %s, 'checklist_item', %s, 'pull', NOW(), 'linked')
                """,
                (ext_id, tid, dci_id),
            )
            counts["checklists_imported"] += 1

    # History -> Activity rows marked "imported from ClickUp"
    for h_idx, hist in enumerate(task.get("history") or []):
        if not isinstance(hist, dict):
            continue
        hid = str(hist.get("id") or f"{tid}:h:{h_idx}").strip()
        ext_hid = f"hist:{hid}"
        cur.execute("SELECT 1 FROM external_object_links WHERE provider = 'clickup' AND external_id = %s", (ext_hid,))
        if cur.fetchone():
            continue
        field_name = str(hist.get("field") or "update")
        after_val = hist.get("after")
        if isinstance(after_val, dict):
            after_val = after_val.get("status") or after_val.get("name") or json.dumps(after_val)
        body = f"imported from ClickUp: {field_name} -> {str(after_val or '')[:400]}".strip()
        h_dt = _parse_cu_ms(hist.get("date")) or utc_now()
        cur.execute(
            """
            INSERT INTO chatter_messages (entity_type, entity_id, author_id, message_type, body, created_at)
            VALUES ('deliverable', %s, %s, 'system', %s, %s)
            RETURNING id
            """,
            (deliv_id, actor_user_id, body, h_dt),
        )
        cm_id = int(cur.fetchone()["id"])
        cur.execute(
            """
            INSERT INTO external_object_links
                (provider, external_id, external_container_id, entity_kind, entity_id, last_direction, last_synced_at, sync_state)
            VALUES ('clickup', %s, %s, 'comment', %s, 'pull', NOW(), 'linked')
            """,
            (ext_hid, tid, cm_id),
        )


def _import_subtasks(
    cur: Any,
    client: ClickUpClient,
    deliv_id: int,
    task: dict[str, Any],
    mapping: dict[str, Any],
    cache: dict[str, Any],
    actor_user_id: int | None,
    counts: dict[str, int],
) -> dict[str, int]:
    """Import subtasks for a task and return {remote_sub_id: erp_subtask_id}."""
    tid = str(task.get("id") or "")
    sub_id_map: dict[str, int] = {}
    for idx, sub in enumerate(task.get("subtasks") or []):
        if not isinstance(sub, dict):
            continue
        sid = str(sub.get("id") or "").strip()
        if not sid:
            continue
        cur.execute("SELECT entity_id FROM external_object_links WHERE provider = 'clickup' AND external_id = %s", (sid,))
        existing = cur.fetchone()
        if existing:
            sub_id_map[sid] = int(existing["entity_id"])
            continue
        if mapping.get("fetch_subtask_details"):
            detail = client.get_task(sid)
            sub = {**sub, **detail}
        st_title = str(sub.get("name") or f"Subtask {sid}").strip()
        if len(st_title) < 2:
            st_title = f"Task {st_title}"
        st_title = st_title[:300]
        sub_status = _map_subtask_status(sub.get("status"))
        assignees = sub.get("assignees") or []
        sub_emp = None
        if isinstance(assignees, list) and assignees and isinstance(assignees[0], dict):
            sub_emp, _ = _resolve_employee(str(assignees[0].get("email") or ""), mapping, cache)
        due_dt = _parse_cu_ms(sub.get("due_date"))
        est_ms = sub.get("time_estimate")
        est_min = max(0, int(int(est_ms) // 60000)) if est_ms else None
        cur.execute(
            """
            INSERT INTO deliverable_subtasks
                (deliverable_id, title, status, assignee_employee_id, due_on, estimate_minutes, sort_order, created_by, completed_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                deliv_id,
                st_title,
                sub_status,
                sub_emp,
                due_dt.date() if due_dt else None,
                est_min,
                idx * 10,
                actor_user_id,
                utc_now() if sub_status == "done" else None,
            ),
        )
        new_sid = int(cur.fetchone()["id"])
        sub_id_map[sid] = new_sid
        cur.execute(
            """
            INSERT INTO external_object_links
                (provider, external_id, external_container_id, entity_kind, entity_id, last_direction, last_synced_at, sync_state)
            VALUES ('clickup', %s, %s, 'subtask', %s, 'pull', NOW(), 'linked')
            """,
            (sid, tid, new_sid),
        )
        counts["subtasks_imported"] += 1
    return sub_id_map


def _import_time_entries(
    cur: Any,
    run_id: int,
    client: ClickUpClient,
    deliv_id: int,
    task_id: str,
    sub_id_map: dict[str, int],
    mapping: dict[str, Any],
    cache: dict[str, Any],
    actor_user_id: int | None,
    counts: dict[str, int],
) -> None:
    entries = client.get_task_time_entries(task_id)
    for te in entries:
        if not isinstance(te, dict):
            continue
        te_id = str(te.get("id") or "").strip()
        if not te_id:
            continue
        ext_te = f"te:{te_id}"
        cur.execute("SELECT 1 FROM external_object_links WHERE provider = 'clickup' AND external_id = %s", (ext_te,))
        if cur.fetchone():
            continue
        user_obj = te.get("user") if isinstance(te.get("user"), dict) else {}
        email = str(user_obj.get("email") or "").strip().lower()
        emp_id, _ = _resolve_employee(email, mapping, cache)
        if not emp_id:
            _insert_issue(cur, run_id, task_id, "unmatched_time_user", f"Time entry {te_id} skipped: unmatched user '{email}'")
            continue

        started_dt = _parse_cu_ms(te.get("start")) or utc_now()
        ended_dt = _parse_cu_ms(te.get("end"))
        if ended_dt is None and te.get("duration"):
            try:
                dur_sec = max(60, int(abs(int(te["duration"])) // 1000))
                ended_dt = started_dt + timedelta(seconds=dur_sec)
            except (TypeError, ValueError):
                ended_dt = None
        if ended_dt is None or ended_dt <= started_dt:
            ended_dt = started_dt + timedelta(minutes=15)
        if (ended_dt - started_dt).total_seconds() > MAX_TIME_ENTRY_SECONDS:
            ended_dt = started_dt + timedelta(seconds=MAX_TIME_ENTRY_SECONDS)

        te_task_id = str((te.get("task") or {}).get("id") or task_id)
        sub_id = sub_id_map.get(te_task_id)
        note_raw = str(te.get("description") or "").strip()
        note = f"[imported from ClickUp] {note_raw}".strip()[:500]
        cur.execute(
            """
            INSERT INTO time_entries
                (employee_id, deliverable_id, subtask_id, started_at, ended_at, source, is_billable, note, status, created_by)
            VALUES (%s, %s, %s, %s, %s, 'manual', %s, %s, 'active', %s)
            RETURNING id
            """,
            (emp_id, deliv_id, sub_id, started_dt, ended_dt, bool(te.get("billable", True)), note, actor_user_id),
        )
        new_te_id = int(cur.fetchone()["id"])
        cur.execute(
            """
            INSERT INTO external_object_links
                (provider, external_id, external_container_id, entity_kind, entity_id, last_direction, last_synced_at, sync_state)
            VALUES ('clickup', %s, %s, 'time_entry', %s, 'pull', NOW(), 'linked')
            """,
            (ext_te, task_id, new_te_id),
        )
        counts["time_entries_imported"] += 1


def _update_run_cursor(
    run_id: int,
    cursor_state: dict[str, Any],
    counts: dict[str, int],
    *,
    status: str = "running",
    error: str = "",
    finished: bool = False,
) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE clickup_import_runs
            SET status = %s,
                cursor_json = %s,
                counts_json = %s,
                error = %s,
                finished_at = CASE WHEN %s THEN NOW() ELSE finished_at END,
                updated_at = NOW()
            WHERE id = %s
            """,
            (status, Jsonb(cursor_state), Jsonb(counts), error[:1000], finished, run_id),
        )


def run_import(
    client: ClickUpClient,
    list_id: str,
    mapping: dict[str, Any] | None = None,
    *,
    run_id: int | None = None,
    binding_id: int | None = None,
    actor_user_id: int | None = None,
    since_ms: int | None = None,
    phase: str = "D",
) -> dict[str, Any]:
    """Step D: Resumable, idempotent, <80 req/min ClickUp import (tasks, closed, subtasks, checklists, paged comments, time, links, history)."""
    cache = _build_lookup_cache()
    if run_id is not None:
        existing_run = query_one("SELECT * FROM clickup_import_runs WHERE id = %s", (run_id,))
        if not existing_run:
            return {"ok": False, "error": "Import run not found", "code": "not_found"}
        cursor_state = dict(existing_run.get("cursor_json") or {})
        counts = dict(existing_run.get("counts_json") or {})
        eff_mapping = dict(mapping or existing_run.get("mapping_json") or {})
        if binding_id is None:
            binding_id = existing_run.get("binding_id")
    else:
        cursor_state = {
            "page": 0,
            "task_index": 0,
            "last_task_id": None,
            "substep": "task",
            "comment_start": None,
            "comment_start_id": None,
        }
        counts = {
            "tasks_created": 0,
            "tasks_skipped_existing": 0,
            "tasks_skipped_no_client": 0,
            "subtasks_imported": 0,
            "checklists_imported": 0,
            "comments_imported": 0,
            "time_entries_imported": 0,
            "attachments_linked": 0,
            "attachments_rejected": 0,
        }
        eff_mapping = dict(mapping or {})
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO clickup_import_runs
                    (binding_id, status, phase, cursor_json, counts_json, mapping_json, started_at, created_by)
                VALUES (%s, 'running', %s, %s, %s, %s, NOW(), %s)
                RETURNING id
                """,
                (binding_id, phase, Jsonb(cursor_state), Jsonb(counts), Jsonb(eff_mapping), actor_user_id),
            )
            run_id = int(cur.fetchone()["id"])

    _update_run_cursor(run_id, cursor_state, counts, status="running", error="")
    page = int(cursor_state.get("page") or 0)
    task_index = int(cursor_state.get("task_index") or 0)

    try:
        while True:
            tasks, last_page = client.get_list_tasks_page(
                str(list_id),
                page=page,
                include_closed=True,
                subtasks=True,
                date_updated_gt=since_ms,
            )
            for idx in range(task_index, len(tasks)):
                task = tasks[idx]
                tid = str(task.get("id") or "").strip()
                if not tid:
                    continue
                resuming_this_task = cursor_state.get("last_task_id") == tid
                substep = cursor_state.get("substep", "task") if resuming_this_task else "task"

                with db_cursor(commit=True) as cur:
                    deliv_id, created, st_key = _import_deliverable_core(
                        cur, task, str(list_id), eff_mapping, cache, actor_user_id
                    )
                    if deliv_id is None:
                        counts["tasks_skipped_no_client"] += 1
                        _insert_issue(cur, run_id, tid, "missing_client", f"Skipped task '{task.get('name', tid)}': no matching client/project")
                        cursor_state.update({"page": page, "task_index": idx + 1, "last_task_id": None, "substep": "task", "comment_start": None, "comment_start_id": None})
                        continue
                    if not resuming_this_task:
                        if created:
                            counts["tasks_created"] += 1
                        else:
                            counts["tasks_skipped_existing"] += 1
                    if substep == "task":
                        _import_task_metadata(cur, run_id, deliv_id, task, st_key, eff_mapping, cache, actor_user_id, counts)
                        sub_id_map = _import_subtasks(cur, client, deliv_id, task, eff_mapping, cache, actor_user_id, counts)
                    else:
                        cur.execute(
                            "SELECT external_id, entity_id FROM external_object_links WHERE provider = 'clickup' AND entity_kind = 'subtask' AND external_container_id = %s",
                            (tid,),
                        )
                        sub_id_map = {r["external_id"]: int(r["entity_id"]) for r in cur.fetchall()}

                cursor_state.update({"page": page, "task_index": idx, "last_task_id": tid, "substep": "comments"})
                _update_run_cursor(run_id, cursor_state, counts, status="running")

                # Paged comments (25 per page)
                if substep in ("task", "comments"):
                    c_start = cursor_state.get("comment_start") if resuming_this_task else None
                    c_start_id = cursor_state.get("comment_start_id") if resuming_this_task else None
                    while True:
                        cmts = client.get_task_comments_page(tid, start=c_start, start_id=c_start_id)
                        if not cmts:
                            break
                        with db_cursor(commit=True) as cur:
                            for cm in cmts:
                                cm_id = str(cm.get("id") or "").strip()
                                if not cm_id:
                                    continue
                                ext_cm = f"cmt:{cm_id}"
                                cur.execute("SELECT 1 FROM external_object_links WHERE provider = 'clickup' AND external_id = %s", (ext_cm,))
                                if cur.fetchone():
                                    continue
                                u = cm.get("user") if isinstance(cm.get("user"), dict) else {}
                                _, author_uid = _resolve_employee(str(u.get("email") or ""), eff_mapping, cache)
                                author_label = str(u.get("username") or u.get("email") or "ClickUp User")
                                raw_text = str(cm.get("comment_text") or "").strip()
                                if not raw_text and isinstance(cm.get("comment"), list):
                                    raw_text = "".join(str(p.get("text") or "") for p in cm["comment"] if isinstance(p, dict)).strip()
                                body = raw_text if author_uid else f"[{author_label} via ClickUp] {raw_text}".strip()
                                cm_dt = _parse_cu_ms(cm.get("date")) or utc_now()
                                cur.execute(
                                    """
                                    INSERT INTO chatter_messages (entity_type, entity_id, author_id, message_type, body, created_at)
                                    VALUES ('deliverable', %s, %s, 'note', %s, %s)
                                    RETURNING id
                                    """,
                                    (deliv_id, author_uid, body[:4000] or "(empty comment)", cm_dt),
                                )
                                new_cm_id = int(cur.fetchone()["id"])
                                cur.execute(
                                    """
                                    INSERT INTO external_object_links
                                        (provider, external_id, external_container_id, entity_kind, entity_id, last_direction, last_synced_at, sync_state)
                                    VALUES ('clickup', %s, %s, 'comment', %s, 'pull', NOW(), 'linked')
                                    """,
                                    (ext_cm, tid, new_cm_id),
                                )
                                counts["comments_imported"] += 1
                        if len(cmts) < CLICKUP_COMMENT_PAGE_SIZE:
                            break
                        last_cm = cmts[-1]
                        c_start = int(last_cm["date"]) if last_cm.get("date") else None
                        c_start_id = str(last_cm.get("id") or "")
                        cursor_state.update({"comment_start": c_start, "comment_start_id": c_start_id})
                        _update_run_cursor(run_id, cursor_state, counts, status="running")

                cursor_state.update({"substep": "time_entries", "comment_start": None, "comment_start_id": None})
                _update_run_cursor(run_id, cursor_state, counts, status="running")

                with db_cursor(commit=True) as cur:
                    _import_time_entries(cur, run_id, client, deliv_id, tid, sub_id_map, eff_mapping, cache, actor_user_id, counts)

                cursor_state.update({
                    "page": page,
                    "task_index": idx + 1,
                    "last_task_id": None,
                    "substep": "task",
                    "comment_start": None,
                    "comment_start_id": None,
                })
                _update_run_cursor(run_id, cursor_state, counts, status="running")

            if last_page or not tasks:
                break
            page += 1
            task_index = 0
            cursor_state.update({"page": page, "task_index": 0, "last_task_id": None, "substep": "task"})
            _update_run_cursor(run_id, cursor_state, counts, status="running")

    except ClickUpRateLimitError as exc:
        _update_run_cursor(run_id, cursor_state, counts, status="paused_rate_limit", error=str(exc))
        return {
            "ok": False,
            "paused_rate_limit": True,
            "retry_after": exc.retry_after,
            "run_id": run_id,
            "phase": phase,
            "cursor": cursor_state,
            "counts": counts,
            "error": str(exc),
        }
    except Exception as exc:
        _update_run_cursor(run_id, cursor_state, counts, status="failed", error=str(exc))
        raise

    _update_run_cursor(run_id, cursor_state, counts, status="completed", error="", finished=True)
    with db_cursor(commit=True) as cur:
        log_audit(
            "clickup_import_completed",
            "clickup_import_run",
            run_id,
            new_data=counts,
            actor_id=actor_user_id,
            cur=cur,
        )
    return {"ok": True, "run_id": run_id, "phase": phase, "status": "completed", "cursor": cursor_state, "counts": counts}


# ---------------------------------------------------------------------------
# Step E: Parallel Run & Daily Drift Report
# ---------------------------------------------------------------------------
def _notify_drift_recipients(cur: Any, binding: dict[str, Any], message: str) -> None:
    targets: set[int] = set()
    if binding.get("project_id"):
        cur.execute("SELECT pm_id FROM projects WHERE id = %s", (binding["project_id"],))
        pr = cur.fetchone()
        if pr and pr.get("pm_id"):
            targets.add(int(pr["pm_id"]))
    if binding.get("created_by"):
        targets.add(int(binding["created_by"]))
    if not targets:
        cur.execute(
            """
            SELECT u.id
            FROM users u
            LEFT JOIN roles r ON r.id = u.role_id
            LEFT JOIN designations d ON d.id = u.designation_id
            WHERE u.status = 'active' AND (COALESCE(r.is_superadmin, FALSE) = TRUE OR d.code = 'owner')
            ORDER BY u.id LIMIT 3
            """
        )
        for row in cur.fetchall():
            targets.add(int(row["id"]))
    for uid in sorted(targets):
        cur.execute(
            """
            INSERT INTO notifications (user_id, role_code, title, body, link, severity)
            VALUES (%s, NULL, %s, %s, '/integrations#clickup-import', 'warn')
            """,
            (uid, f"ClickUp Drift Detected (List {binding['clickup_list_id']})", message[:500]),
        )


def run_clickup_drift_report(
    client: ClickUpClient | None = None,
    *,
    binding_id: int | None = None,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Step E / Worker job: compare ERP vs ClickUp on active bindings, flagging status mismatches & missing tasks."""
    if not bool(get_setting("production", "clickup_sync_enabled", True)):
        return {"skipped": "disabled", "bindings_checked": 0, "total_drift": 0}

    if binding_id is not None:
        bindings = query_all("SELECT * FROM clickup_list_bindings WHERE id = %s AND is_enabled = TRUE", (binding_id,))
    else:
        bindings = query_all("SELECT * FROM clickup_list_bindings WHERE is_enabled = TRUE ORDER BY id")

    if not bindings:
        return {"bindings_checked": 0, "total_drift": 0, "runs": []}

    eff_client = client if client is not None else get_clickup_client()
    if eff_client is None:
        return {"skipped": "adapter_disabled_or_sandbox", "bindings_checked": 0, "total_drift": 0}

    results: list[dict[str, Any]] = []
    total_drift = 0

    for binding in bindings:
        list_id = str(binding["clickup_list_id"])
        status_map = binding.get("status_map_json") or {}
        tasks = eff_client.get_all_list_tasks(list_id, include_closed=True, subtasks=False)
        remote_by_id = {str(t.get("id")): t for t in tasks if t.get("id")}

        linked_rows = query_all(
            """
            SELECT eol.external_id, eol.entity_id, eol.sync_state, d.status AS erp_status, d.stage AS erp_stage, d.title
            FROM external_object_links eol
            JOIN deliverables d ON d.id = eol.entity_id
            WHERE eol.provider = 'clickup'
              AND eol.entity_kind = 'deliverable'
              AND eol.external_container_id = %s
            """,
            (list_id,),
        )
        linked_by_ext = {str(r["external_id"]): r for r in linked_rows}

        issues: list[tuple[str, str, str]] = []
        status_mismatches = 0
        missing_in_erp = 0
        missing_in_clickup = 0

        for ext_id, rtask in remote_by_id.items():
            erp_row = linked_by_ext.get(ext_id)
            if not erp_row or erp_row["sync_state"] == "unlinked":
                missing_in_erp += 1
                issues.append((ext_id, "missing_in_erp", f"ClickUp task {ext_id} ('{rtask.get('name', '')}') is missing in ERP"))
                continue
            cu_status = _map_status_key(rtask.get("status"), status_map)
            if cu_status and cu_status != erp_row["erp_status"]:
                status_mismatches += 1
                issues.append((
                    ext_id,
                    "status_mismatch",
                    f"Status mismatch on {ext_id} ('{erp_row['title']}'): ClickUp='{cu_status}' vs ERP='{erp_row['erp_status']}'",
                ))

        for ext_id, erp_row in linked_by_ext.items():
            if erp_row["sync_state"] == "linked" and ext_id not in remote_by_id:
                missing_in_clickup += 1
                issues.append((ext_id, "missing_in_clickup", f"ERP deliverable #{erp_row['entity_id']} ('{erp_row['title']}') missing in ClickUp list {list_id}"))

        drift_count = status_mismatches + missing_in_erp + missing_in_clickup
        total_drift += drift_count
        counts = {
            "checked_remote": len(remote_by_id),
            "checked_erp": len(linked_by_ext),
            "status_mismatches": status_mismatches,
            "missing_in_erp": missing_in_erp,
            "missing_in_clickup": missing_in_clickup,
            "total_drift": drift_count,
        }

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO clickup_import_runs
                    (binding_id, status, phase, counts_json, started_at, finished_at, created_by)
                VALUES (%s, 'completed', 'E', %s, NOW(), NOW(), %s)
                RETURNING id
                """,
                (binding["id"], Jsonb(counts), actor_user_id),
            )
            run_id = int(cur.fetchone()["id"])
            for rem_id, kind, msg in issues:
                _insert_issue(cur, run_id, rem_id, kind, msg)
            if drift_count > 0:
                _notify_drift_recipients(
                    cur,
                    binding,
                    f"{drift_count} drift issue(s): {status_mismatches} status mismatch, {missing_in_erp} missing in ERP, {missing_in_clickup} missing in ClickUp.",
                )
            log_audit(
                "clickup_drift_report_run",
                "clickup_import_run",
                run_id,
                new_data=counts,
                actor_id=actor_user_id,
                cur=cur,
            )

        results.append({"run_id": run_id, "binding_id": binding["id"], "list_id": list_id, "counts": counts})

    return {"bindings_checked": len(results), "total_drift": total_drift, "runs": results}


# ---------------------------------------------------------------------------
# Step F: Cutover & Retirement
# ---------------------------------------------------------------------------
def evaluate_retirement_readiness(binding_id: int | None = None) -> dict[str, Any]:
    """Check 5-working-day zero-drift exit criteria and task completeness."""
    open_issues_row = query_one(
        """
        SELECT COUNT(*) AS c
        FROM clickup_import_issues cii
        JOIN clickup_import_runs cir ON cir.id = cii.run_id
        WHERE cii.resolved_at IS NULL
          AND (%s::INTEGER IS NULL OR cir.binding_id = %s)
        """,
        (binding_id, binding_id),
    )
    open_issues = int((open_issues_row or {}).get("c") or 0)

    incomplete_row = query_one(
        """
        SELECT COUNT(*) AS c
        FROM deliverables
        WHERE status NOT IN ('completed', 'rejected')
          AND (assigned_editor_id IS NULL OR client_id IS NULL OR due_at IS NULL)
        """
    )
    incomplete_active = int((incomplete_row or {}).get("c") or 0)

    drift_runs = query_all(
        """
        SELECT DISTINCT ON ((finished_at AT TIME ZONE 'Asia/Dhaka')::date)
               (finished_at AT TIME ZONE 'Asia/Dhaka')::date AS run_day,
               COALESCE((counts_json->>'total_drift')::INTEGER, 0) AS drift
        FROM clickup_import_runs
        WHERE phase = 'E' AND status = 'completed'
          AND (%s::INTEGER IS NULL OR binding_id = %s)
        ORDER BY (finished_at AT TIME ZONE 'Asia/Dhaka')::date DESC, id DESC
        LIMIT 5
        """,
        (binding_id, binding_id),
    )
    zero_drift_days = sum(1 for r in drift_runs if int(r["drift"] or 0) == 0)
    return {
        "open_issues": open_issues,
        "incomplete_active_tasks": incomplete_active,
        "zero_drift_days_observed": zero_drift_days,
        "zero_drift_5_days_met": zero_drift_days >= 5 and len(drift_runs) >= 5,
        "ready_for_retirement": open_issues == 0 and incomplete_active == 0 and zero_drift_days >= 5,
    }


def run_cutover(
    client: ClickUpClient | None,
    binding_id: int,
    *,
    mapping: dict[str, Any] | None = None,
    actor_user_id: int | None = None,
    notify_owner: bool = True,
) -> dict[str, Any]:
    """Step F: Final delta import, disable/archive ClickUp binding, and generate cutover summary report."""
    binding = _resolve_binding_row(binding_id)
    if not binding:
        return {"ok": False, "error": "Binding not found", "code": "not_found"}

    eff_client = client if client is not None else get_clickup_client()
    delta_counts: dict[str, Any] = {"skipped_delta": True}
    if eff_client is not None:
        since_ms = int(binding["last_full_sync_at"].timestamp() * 1000) if binding.get("last_full_sync_at") else None
        eff_mapping = dict(mapping or {})
        if "status_map" not in eff_mapping and binding.get("status_map_json"):
            eff_mapping["status_map"] = binding["status_map_json"]
        if binding.get("project_id") and not eff_mapping.get("default_project_id"):
            eff_mapping["default_project_id"] = binding["project_id"]
        delta_res = run_import(
            eff_client,
            str(binding["clickup_list_id"]),
            eff_mapping,
            binding_id=binding_id,
            actor_user_id=actor_user_id,
            since_ms=since_ms,
            phase="D",
        )
        if not delta_res.get("ok"):
            return delta_res
        delta_counts = delta_res.get("counts") or {}

    readiness = evaluate_retirement_readiness(binding_id)
    summary_counts = {
        "binding_id": binding_id,
        "clickup_list_id": binding["clickup_list_id"],
        "binding_archived": True,
        "delta": delta_counts,
        "readiness": readiness,
    }
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE clickup_list_bindings
            SET is_enabled = FALSE, last_full_sync_at = NOW()
            WHERE id = %s
            """,
            (binding_id,),
        )
        cur.execute(
            """
            INSERT INTO clickup_import_runs
                (binding_id, status, phase, counts_json, mapping_json, started_at, finished_at, created_by)
            VALUES (%s, 'completed', 'F', %s, %s, NOW(), NOW(), %s)
            RETURNING id
            """,
            (binding_id, Jsonb(summary_counts), Jsonb({"readiness": readiness}), actor_user_id),
        )
        run_id = int(cur.fetchone()["id"])
        log_audit(
            "clickup_binding_cutover",
            "clickup_list_binding",
            binding_id,
            old_data={"is_enabled": bool(binding["is_enabled"])},
            new_data={"is_enabled": False, "cutover_run_id": run_id},
            actor_id=actor_user_id,
            cur=cur,
        )
    if notify_owner and actor_user_id:
        push_notification(
            title=f"ClickUp Cutover Complete (List {binding['clickup_list_id']})",
            body="Final delta imported and ClickUp list binding disabled. Export CSV backup and set ClickUp read-only.",
            link="/integrations#clickup-import",
            severity="success",
            user_id=actor_user_id,
        )
    return {"ok": True, "run_id": run_id, "phase": "F", "summary": summary_counts}


def resolve_import_issue(issue_id: int, *, actor_user_id: int | None = None) -> dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE clickup_import_issues
            SET resolved_at = COALESCE(resolved_at, NOW())
            WHERE id = %s
            RETURNING id, run_id, remote_id, kind, resolved_at
            """,
            (issue_id,),
        )
        row = cur.fetchone()
        if not row:
            return {"ok": False, "error": "Issue not found", "code": "not_found"}
        log_audit(
            "clickup_import_issue_resolved",
            "clickup_import_issue",
            issue_id,
            new_data={"kind": row["kind"], "remote_id": row["remote_id"]},
            actor_id=actor_user_id,
            cur=cur,
        )
    return {"ok": True, "issue": dict(row)}


def list_import_overview(limit: int = 20) -> dict[str, Any]:
    runs = query_all(
        """
        SELECT r.id, r.binding_id, r.status, r.phase, r.cursor_json, r.counts_json, r.error,
               r.started_at, r.finished_at, r.created_at, b.clickup_list_id
        FROM clickup_import_runs r
        LEFT JOIN clickup_list_bindings b ON b.id = r.binding_id
        ORDER BY r.id DESC
        LIMIT %s
        """,
        (max(1, min(100, int(limit))),),
    )
    issues = query_all(
        """
        SELECT cii.id, cii.run_id, cii.remote_id, cii.kind, cii.message, cii.resolved_at, cii.created_at,
               cir.phase, cir.binding_id
        FROM clickup_import_issues cii
        JOIN clickup_import_runs cir ON cir.id = cii.run_id
        ORDER BY (cii.resolved_at IS NULL) DESC, cii.id DESC
        LIMIT 50
        """
    )
    readiness = evaluate_retirement_readiness()
    return {"runs": runs, "issues": issues, "readiness": readiness}
