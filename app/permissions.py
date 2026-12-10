"""StoryZenic Digital ERP v2.0 — Dynamic RBAC Decision Engine, Scope Resolvers & Role Builder."""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any

from flask import current_app, g, has_app_context, has_request_context

from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.safe_input import sql_identifier
from app.utils import insecure_dev_allowed

logger = logging.getLogger("storyzenic.permissions")

ALL_ACTIONS = ("view", "create", "edit", "delete", "approve", "export", "manage_settings")
VALID_SCOPES = ("all", "team", "own")
SCOPE_RANK = {"none": 0, "own": 1, "team": 2, "all": 3}
ROLE_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
SENSITIVE_GRANT_WARNINGS = frozenset({("people", "approve"), ("payroll", "approve")})


@dataclass(frozen=True)
class Decision:
    allowed: bool
    scope: str = "none"
    reason: str = ""


def rbac_engine_mode() -> str:
    raw = None
    if has_app_context():
        raw = current_app.config.get("RBAC_ENGINE")
    if raw is None:
        raw = os.environ.get("RBAC_ENGINE", "dynamic")
    mode = str(raw).strip().lower()
    return "legacy" if mode == "legacy" else "dynamic"


def _mfa_enforcement_active() -> bool:
    """Match auth.py MFA policy: active in production, or when explicitly enabled in dev/test."""
    if has_app_context() and current_app.config.get("ENFORCE_ROLE_MFA"):
        return True
    explicit = os.environ.get("REQUIRE_MFA_DESIGNATIONS")
    if explicit is not None:
        return bool(explicit.strip())
    if has_app_context() and current_app.config.get("REQUIRE_MFA_DESIGNATIONS") is not None:
        return bool(str(current_app.config["REQUIRE_MFA_DESIGNATIONS"]).strip())
    if has_app_context() and current_app.config.get("TESTING"):
        return False
    return not insecure_dev_allowed()


def _load_role_for_user(user: dict[str, Any]) -> dict[str, Any] | None:
    role_id = user.get("role_id")
    if role_id is None:
        desig_id = user.get("designation_id")
        if desig_id is None:
            return None
        row = query_one(
            "SELECT * FROM roles WHERE legacy_designation_id = %s AND archived_at IS NULL",
            (int(desig_id),),
        )
        return row
    if "role_code" in user and "is_superadmin" in user and "role_updated_at" in user:
        return {
            "id": int(role_id),
            "code": user["role_code"],
            "name": user.get("role_name") or user["role_code"],
            "is_superadmin": bool(user["is_superadmin"]),
            "requires_mfa": bool(user.get("role_requires_mfa", False)),
            "archived_at": user.get("role_archived_at"),
            "updated_at": user["role_updated_at"],
        }
    if has_request_context():
        rcache = getattr(g, "_sz_role_row_cache", None)
        if rcache is None:
            rcache = {}
            g._sz_role_row_cache = rcache
        if int(role_id) in rcache:
            return rcache[int(role_id)]
    row = query_one("SELECT * FROM roles WHERE id = %s", (int(role_id),))
    if has_request_context():
        g._sz_role_row_cache[int(role_id)] = row
    return row


def is_superadmin_user(user: dict[str, Any] | None) -> bool:
    if not user or user.get("status", "active") != "active":
        return False
    if rbac_engine_mode() == "legacy":
        from app.rbac import is_legacy_owner
        return is_legacy_owner(user)
    role = _load_role_for_user(user)
    if not role or role.get("archived_at") is not None:
        return False
    if role.get("requires_mfa") and _mfa_enforcement_active() and not user.get("totp_enabled"):
        return False
    return bool(role.get("is_superadmin"))


def _load_app_modules() -> dict[str, dict[str, Any]]:
    if has_request_context():
        cached = getattr(g, "_sz_app_modules_cache", None)
        if cached is not None:
            return cached
    rows = query_all("SELECT * FROM app_modules ORDER BY sort_order, title")
    by_key = {r["module_key"]: r for r in rows}
    if has_request_context():
        g._sz_app_modules_cache = by_key
    return by_key


def _load_user_grants(user: dict[str, Any], role: dict[str, Any]) -> tuple[dict[tuple[str, str], str], dict[tuple[str, str], dict[str, Any]]]:
    cache_key = (int(user["id"]), int(user.get("permissions_version") or 1), str(role.get("updated_at") or ""))
    if has_request_context():
        cache = getattr(g, "_sz_rbac_v2_cache", None)
        if cache is None:
            cache = {}
            g._sz_rbac_v2_cache = cache
        if cache_key in cache:
            return cache[cache_key]

    rp_rows = query_all(
        "SELECT module_key, action, data_scope FROM role_permissions WHERE role_id = %s",
        (role["id"],),
    )
    role_perms = {(r["module_key"], r["action"]): r["data_scope"] for r in rp_rows}

    ov_rows = query_all(
        """
        SELECT module_key, action, effect, data_scope
        FROM user_permission_overrides
        WHERE user_id = %s AND (expires_at IS NULL OR expires_at > NOW())
        """,
        (user["id"],),
    )
    overrides = {(r["module_key"], r["action"]): r for r in ov_rows}

    if has_request_context():
        g._sz_rbac_v2_cache[cache_key] = (role_perms, overrides)
    return role_perms, overrides


def _user_employee_id(user: dict[str, Any]) -> int:
    uid = int(user["id"])
    if has_request_context():
        ecache = getattr(g, "_sz_emp_id_cache", None)
        if ecache is None:
            ecache = {}
            g._sz_emp_id_cache = ecache
        if uid in ecache:
            return ecache[uid]
    row = query_one("SELECT id FROM employees WHERE user_id = %s", (uid,))
    eid = int(row["id"]) if row else -1
    if has_request_context():
        g._sz_emp_id_cache[uid] = eid
    return eid


def _team_employee_ids(user: dict[str, Any]) -> list[int]:
    """Employee id of the user plus all direct/indirect reports (depth cap 20)."""
    eid = _user_employee_id(user)
    if eid <= 0:
        return []
    if has_request_context():
        tcache = getattr(g, "_sz_team_emp_cache", None)
        if tcache is None:
            tcache = {}
            g._sz_team_emp_cache = tcache
        if eid in tcache:
            return tcache[eid]
    rows = query_all(
        """
        WITH RECURSIVE reports(id, depth) AS (
            SELECT %s::integer, 0
            UNION ALL
            SELECT e.id, r.depth + 1
            FROM employees e
            JOIN reports r ON e.manager_employee_id = r.id
            WHERE r.depth < 20
        )
        SELECT DISTINCT id FROM reports
        """,
        (eid,),
    )
    ids = [int(r["id"]) for r in rows]
    if has_request_context():
        g._sz_team_emp_cache[eid] = ids
    return ids


def _team_user_ids(user: dict[str, Any]) -> list[int]:
    """User id of the user plus user_ids of their team employees."""
    uid = int(user["id"])
    eids = _team_employee_ids(user)
    if not eids:
        return [uid]
    rows = query_all("SELECT DISTINCT user_id FROM employees WHERE id = ANY(%s) AND user_id IS NOT NULL", (eids,))
    uids = {uid} | {int(r["user_id"]) for r in rows}
    return sorted(uids)


def in_scope(user: dict[str, Any], module_key: str, scope: str, record: dict[str, Any]) -> bool:
    """Check whether a record dict falls inside `scope` ('all'|'team'|'own') for `module_key`."""
    if scope == "all":
        return True
    if scope == "none":
        return False

    uid = int(user["id"])
    emp_id = _user_employee_id(user)

    if module_key in ("production", "time"):
        assigned = record.get("assigned_editor_id")
        if assigned is None and "employee_id" in record:
            assigned = record.get("employee_id")
        if scope == "own":
            return emp_id > 0 and assigned == emp_id
        # team: PM of the project OR assigned to self/reports
        team_eids = set(_team_employee_ids(user))
        if record.get("pm_id") == uid:
            return True
        if assigned is not None and assigned in team_eids:
            return True
        proj_id = record.get("project_id")
        if proj_id:
            prow = query_one("SELECT pm_id FROM projects WHERE id = %s", (int(proj_id),))
            if prow and prow["pm_id"] == uid:
                return True
        return False

    if module_key in ("people", "attendance", "payroll"):
        rec_emp_id = record.get("employee_id")
        if rec_emp_id is None and "user_id" in record:
            # Employee row itself passed directly as record
            rec_emp_id = record.get("id")
        if scope == "own":
            return emp_id > 0 and rec_emp_id == emp_id
        team_eids = set(_team_employee_ids(user))
        return rec_emp_id is not None and int(rec_emp_id) in team_eids

    if module_key in ("crm", "outreach"):
        owner_id = record.get("owner_id")
        if owner_id is None:
            owner_id = record.get("owner_user_id")
        if owner_id is None:
            return True
        if scope == "own":
            return int(owner_id) == uid
        return int(owner_id) in set(_team_user_ids(user))

    if module_key == "goals":
        # v3 Phase 0: a goal (or key result) belongs to its owner; team scope covers the user's reports.
        owners = {int(x) for x in (record.get("owner_user_id"), record.get("kr_owner_user_id")) if x is not None}
        if not owners:
            return False
        if scope == "own":
            return uid in owners
        return bool(owners & set(_team_user_ids(user)))

    return True


def scope_employee_ids(user: dict[str, Any] | None, module_key: str, action: str = "view") -> list[int] | None:
    """Employee ids the user may see for an employee-keyed module (people, attendance, payroll).

    None means every employee (scope "all"); an empty list means none. Use it as a bound array parameter:
    `(%s::int[] IS NULL OR employee_id = ANY(%s::int[]))`, so no SQL text is built from the scope.
    """
    if module_key not in ("people", "attendance", "payroll"):
        raise ValueError(f"scope_employee_ids does not support module {module_key!r}")
    if not user:
        return []
    dec = decide(user, module_key, action)
    if not dec.allowed:
        return []
    if dec.scope == "all":
        return None
    if dec.scope == "own":
        emp_id = _user_employee_id(user)
        return [int(emp_id)] if emp_id else []
    return [int(e) for e in (_team_employee_ids(user) or [])]


def scope_sql(user: dict[str, Any] | None, module_key: str, action: str = "view", alias: str = "t") -> tuple[str, tuple]:
    """Return a literal SQL predicate and bound parameters enforcing the user's data_scope."""
    alias = sql_identifier(alias)
    if not user:
        return "FALSE", ()
    dec = decide(user, module_key, action)
    if not dec.allowed:
        return "FALSE", ()
    if dec.scope == "all":
        return "TRUE", ()

    uid = int(user["id"])
    emp_id = _user_employee_id(user)

    if module_key in ("people", "attendance", "payroll"):
        col = f"{alias}.id" if module_key == "people" else f"{alias}.employee_id"
        if dec.scope == "own":
            return f"{col} = %s", (emp_id,)
        team_eids = _team_employee_ids(user) or [-1]
        return f"{col} = ANY(%s)", (team_eids,)

    if module_key == "production":
        if dec.scope == "own":
            return f"{alias}.assigned_editor_id = %s", (emp_id,)
        team_eids = _team_employee_ids(user) or [-1]
        return (
            f"({alias}.assigned_editor_id = ANY(%s) OR EXISTS (SELECT 1 FROM projects pr WHERE pr.id = {alias}.project_id AND pr.pm_id = %s))",  # nosec B608  # alias sanitized by sql_identifier; ids bound, see docs/security/SQL_REVIEW.md
            (team_eids, uid),
        )

    if module_key == "time":
        if dec.scope == "own":
            return f"{alias}.employee_id = %s", (emp_id,)
        team_eids = _team_employee_ids(user) or [-1]
        return (
            f"({alias}.employee_id = ANY(%s) OR EXISTS (SELECT 1 FROM deliverables dv JOIN projects pr ON pr.id = dv.project_id WHERE dv.id = {alias}.deliverable_id AND pr.pm_id = %s))",  # nosec B608  # alias sanitized by sql_identifier; ids bound, see docs/security/SQL_REVIEW.md
            (team_eids, uid),
        )

    if module_key in ("crm", "outreach"):
        if dec.scope == "own":
            return f"({alias}.owner_id = %s OR {alias}.owner_id IS NULL)", (uid,)
        team_uids = _team_user_ids(user)
        return f"({alias}.owner_id = ANY(%s) OR {alias}.owner_id IS NULL)", (team_uids,)

    return "TRUE", ()


def decide(user: dict[str, Any] | None, module_key: str, action: str = "view", record: dict[str, Any] | None = None) -> Decision:
    """Evaluate dynamic RBAC permission + data scope for (user, module_key, action[, record])."""
    if module_key == "portal":
        return Decision(False, "none", "portal retired")
    if not user or user.get("status", "active") != "active":
        return Decision(False, "none", "inactive")

    if rbac_engine_mode() == "legacy":
        from app.rbac import legacy_decide
        return legacy_decide(user, module_key, action, record)

    role = _load_role_for_user(user)
    if role is None or role.get("archived_at") is not None:
        return Decision(False, "none", "no active role")

    if role.get("requires_mfa") and _mfa_enforcement_active() and not user.get("totp_enabled"):
        return Decision(False, "none", "mfa required")

    if role.get("is_superadmin"):
        return Decision(True, "all", "superadmin")

    modules = _load_app_modules()
    module = modules.get(module_key)
    if not module or not module.get("is_active"):
        return Decision(False, "none", "module")
    if action not in (module.get("supported_actions") or ()):
        return Decision(False, "none", "action")

    role_perms, overrides = _load_user_grants(user, role)
    needed_actions = (action,) if action == "view" else ("view", action)
    effective_scopes: list[str] = []
    for needed in needed_actions:
        ov = overrides.get((module_key, needed))
        if ov and ov["effect"] == "deny":
            return Decision(False, "none", "override")
        if ov and ov["effect"] == "grant":
            effective_scopes.append(ov["data_scope"])
        else:
            rp_scope = role_perms.get((module_key, needed))
            if not rp_scope:
                return Decision(False, "none", "not granted")
            effective_scopes.append(rp_scope)

    scope = min(effective_scopes, key=lambda s: SCOPE_RANK.get(s, 0))
    if record is not None and not in_scope(user, module_key, scope, record):
        return Decision(False, "none", "scope")
    return Decision(True, scope, "allowed")


def get_effective_nav_modules(user: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return active app_modules visible to `user` in sidebar sort order."""
    if not user:
        return []
    if rbac_engine_mode() == "legacy":
        from app.rbac import legacy_get_user_nav_items
        return legacy_get_user_nav_items(user)
    modules = _load_app_modules()
    out: list[dict[str, Any]] = []
    for mod in modules.values():
        if not mod.get("is_active"):
            continue
        if decide(user, mod["module_key"], "view").allowed:
            out.append({
                "module_key": mod["module_key"],
                "module_title": mod["title"],
                "module_group": mod["nav_group"],
                "route_path": mod["route_path"],
                "icon_key": mod["icon_key"],
                "sort_order": mod["sort_order"],
            })
    out.sort(key=lambda x: (x.get("sort_order", 100), x.get("module_title", "")))
    return out


def invalidate_v2_rbac_cache() -> None:
    if not has_request_context():
        return
    for attr in ("_sz_rbac_v2_cache", "_sz_role_row_cache", "_sz_app_modules_cache", "_sz_emp_id_cache", "_sz_team_emp_cache"):
        cache = getattr(g, attr, None)
        if isinstance(cache, dict):
            cache.clear()


# ---------------------------------------------------------------------------
# Role Builder Service (3.6.4 Guardrails)
# ---------------------------------------------------------------------------

def _normalize_grant_list(grants: list[dict[str, Any]], modules: dict[str, dict[str, Any]]) -> dict[tuple[str, str], str]:
    normalized: dict[tuple[str, str], str] = {}
    if not isinstance(grants, list):
        raise ValueError("permissions must be a list of {module_key, action, data_scope}")
    for item in grants:
        if not isinstance(item, dict):
            raise ValueError("Each permission entry must be an object")
        mkey = str(item.get("module_key") or "").strip()
        act = str(item.get("action") or "").strip()
        scope = str(item.get("data_scope") or "all").strip()
        mod = modules.get(mkey)
        if not mod:
            raise ValueError(f"Unknown module_key '{mkey}'")
        if act not in (mod.get("supported_actions") or ()):
            raise ValueError(f"Action '{act}' is not supported by module '{mkey}'")
        if scope not in VALID_SCOPES:
            raise ValueError(f"Invalid data_scope '{scope}'")
        normalized[(mkey, act)] = scope
    return normalized


def compute_permission_diff(before: dict[tuple[str, str], str], after: dict[tuple[str, str], str]) -> dict[str, list[str]]:
    added: list[str] = []
    removed: list[str] = []
    changed: list[str] = []
    for k in sorted(set(before) | set(after)):
        b = before.get(k)
        a = after.get(k)
        label = f"{k[0]}.{k[1]}"
        if b is None and a is not None:
            added.append(f"+ {label} ({a})")
        elif b is not None and a is None:
            removed.append(f"- {label}")
        elif b != a:
            changed.append(f"~ {label} ({b} -> {a})")
    return {"added": added, "removed": removed, "changed": changed}


def create_role(
    *,
    code: str,
    name: str,
    description: str,
    requires_mfa: bool,
    is_superadmin: bool,
    clone_from_role_id: int | None,
    actor: dict[str, Any],
) -> dict[str, Any]:
    if not is_superadmin_user(actor):
        raise PermissionError("Only a Super Admin can create roles")
    clean_code = str(code or "").strip().lower()
    clean_name = str(name or "").strip()
    if not ROLE_CODE_RE.fullmatch(clean_code) or clean_code == "client":
        raise ValueError("Invalid role code (lowercase alphanumeric/underscore, 'client' is reserved)")
    if not (2 <= len(clean_name) <= 60):
        raise ValueError("Role name must be between 2 and 60 characters")
    if is_superadmin:
        requires_mfa = True
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO roles (code, name, description, is_superadmin, is_system, requires_mfa, cloned_from_role_id, created_by)
            VALUES (%s, %s, %s, %s, FALSE, %s, %s, %s)
            RETURNING *
            """,
            (clean_code, clean_name, str(description or "")[:500], bool(is_superadmin), bool(requires_mfa), clone_from_role_id, actor["id"]),
        )
        role = cur.fetchone()
        if clone_from_role_id is not None:
            cur.execute(
                """
                INSERT INTO role_permissions (role_id, module_key, action, data_scope, granted_by)
                SELECT %s, module_key, action, data_scope, %s
                FROM role_permissions
                WHERE role_id = %s
                ON CONFLICT DO NOTHING
                """,
                (role["id"], actor["id"], int(clone_from_role_id)),
            )
        log_audit("role_created", "role", role["id"], new_data={"code": clean_code, "name": clean_name, "cloned_from": clone_from_role_id}, cur=cur)
    invalidate_v2_rbac_cache()
    return role


def replace_role_permissions(
    role_id: int,
    grants: list[dict[str, Any]],
    *,
    actor: dict[str, Any],
    confirm_sensitive: bool = False,
) -> dict[str, Any]:
    if not is_superadmin_user(actor):
        raise PermissionError("Only a Super Admin can modify role permissions")
    if actor.get("role_id") == role_id:
        raise PermissionError("You cannot modify your own role's permissions")
    modules = _load_app_modules()
    after = _normalize_grant_list(grants, modules)
    sensitive_hits = [
        f"{m}.{a}"
        for (m, a) in after
        if (m, a) in SENSITIVE_GRANT_WARNINGS or a == "manage_settings"
    ]
    if sensitive_hits and not confirm_sensitive:
        raise ValueError(f"Confirmation required for sensitive permissions: {', '.join(sorted(sensitive_hits))}")

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM roles WHERE id = %s FOR UPDATE", (role_id,))
        role = cur.fetchone()
        if not role:
            raise LookupError("Role not found")
        cur.execute("SELECT module_key, action, data_scope FROM role_permissions WHERE role_id = %s", (role_id,))
        before = {(r["module_key"], r["action"]): r["data_scope"] for r in cur.fetchall()}
        cur.execute("DELETE FROM role_permissions WHERE role_id = %s", (role_id,))
        for (mkey, act), scope in sorted(after.items()):
            cur.execute(
                """
                INSERT INTO role_permissions (role_id, module_key, action, data_scope, granted_by)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (role_id, mkey, act, scope, actor["id"]),
            )
        cur.execute("UPDATE roles SET updated_at = NOW() WHERE id = %s", (role_id,))
        diff = compute_permission_diff(before, after)
        log_audit("role_permissions_updated", "role", role_id, old_data={"grants": len(before)}, new_data=diff, cur=cur)
    invalidate_v2_rbac_cache()
    return {"role_id": role_id, "diff": diff, "count": len(after)}


def archive_role(role_id: int, *, actor: dict[str, Any]) -> dict[str, Any]:
    if not is_superadmin_user(actor):
        raise PermissionError("Only a Super Admin can archive roles")
    if actor.get("role_id") == role_id:
        raise PermissionError("You cannot archive your own role")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM roles WHERE id = %s FOR UPDATE", (role_id,))
        role = cur.fetchone()
        if not role:
            raise LookupError("Role not found")
        if role.get("archived_at") is not None:
            raise ValueError("Role is already archived")
        cur.execute("SELECT COUNT(*) AS c FROM users WHERE role_id = %s AND status = 'active'", (role_id,))
        if int(cur.fetchone()["c"]) > 0:
            raise RuntimeError("Cannot archive role while active users still hold it")
        cur.execute("UPDATE roles SET archived_at = NOW(), updated_at = NOW() WHERE id = %s RETURNING *", (role_id,))
        updated = cur.fetchone()
        log_audit("role_archived", "role", role_id, old_data={"code": role["code"]}, new_data={"archived": True}, cur=cur)
    invalidate_v2_rbac_cache()
    return updated


def assign_user_role(target_user_id: int, role_id: int, *, actor: dict[str, Any]) -> dict[str, Any]:
    if not is_superadmin_user(actor):
        raise PermissionError("Only a Super Admin can assign user roles")
    if target_user_id == actor["id"]:
        raise PermissionError("You cannot change your own role")
    from app.auth import revoke_user_sessions

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM users WHERE id = %s FOR UPDATE", (target_user_id,))
        target = cur.fetchone()
        if not target:
            raise LookupError("User not found")
        cur.execute("SELECT * FROM roles WHERE id = %s AND archived_at IS NULL", (role_id,))
        role = cur.fetchone()
        if not role:
            raise ValueError("Target role does not exist or is archived")
        cur.execute(
            """
            UPDATE users
            SET role_id = %s, session_version = session_version + 1, permissions_version = permissions_version + 1, updated_at = NOW()
            WHERE id = %s
            RETURNING id, email, role_id, permissions_version, session_version
            """,
            (role_id, target_user_id),
        )
        updated = cur.fetchone()
        revoke_user_sessions(cur, target_user_id)
        log_audit("user_role_assigned", "user", target_user_id, old_data={"role_id": target.get("role_id")}, new_data={"role_id": role_id, "role_code": role["code"]}, cur=cur)
    invalidate_v2_rbac_cache()
    return updated


def set_user_overrides(target_user_id: int, overrides: list[dict[str, Any]], *, actor: dict[str, Any]) -> dict[str, Any]:
    if not is_superadmin_user(actor):
        raise PermissionError("Only a Super Admin can set user permission overrides")
    if target_user_id == actor["id"]:
        raise PermissionError("You cannot modify your own permission overrides")
    if not isinstance(overrides, list):
        raise ValueError("overrides must be a list")
    modules = _load_app_modules()
    cleaned: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for ov in overrides:
        if not isinstance(ov, dict):
            raise ValueError("Each override must be an object")
        mkey = str(ov.get("module_key") or "").strip()
        act = str(ov.get("action") or "").strip()
        eff = str(ov.get("effect") or "").strip()
        scope = str(ov.get("data_scope") or "own").strip()
        reason = str(ov.get("reason") or "").strip()
        expires_at = ov.get("expires_at") or None
        mod = modules.get(mkey)
        if not mod or act not in (mod.get("supported_actions") or ()):
            raise ValueError(f"Unsupported permission {mkey}.{act}")
        if eff not in ("grant", "deny"):
            raise ValueError("effect must be 'grant' or 'deny'")
        if scope not in VALID_SCOPES:
            raise ValueError(f"Invalid data_scope '{scope}'")
        if len(reason) < 10:
            raise ValueError("Override reason must be at least 10 characters")
        if (mkey, act) in seen:
            raise ValueError(f"Duplicate override for {mkey}.{act}")
        seen.add((mkey, act))
        cleaned.append({"module_key": mkey, "action": act, "effect": eff, "data_scope": scope, "reason": reason, "expires_at": expires_at})

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (target_user_id,))
        if not cur.fetchone():
            raise LookupError("User not found")
        cur.execute("DELETE FROM user_permission_overrides WHERE user_id = %s", (target_user_id,))
        for ov in cleaned:
            cur.execute(
                """
                INSERT INTO user_permission_overrides
                    (user_id, module_key, action, effect, data_scope, reason, expires_at, granted_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (target_user_id, ov["module_key"], ov["action"], ov["effect"], ov["data_scope"], ov["reason"], ov["expires_at"], actor["id"]),
            )
        cur.execute("UPDATE users SET permissions_version = permissions_version + 1, updated_at = NOW() WHERE id = %s", (target_user_id,))
        log_audit("user_overrides_updated", "user", target_user_id, new_data={"count": len(cleaned)}, cur=cur)
    invalidate_v2_rbac_cache()
    return {"user_id": target_user_id, "count": len(cleaned)}
