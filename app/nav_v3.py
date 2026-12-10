"""ERP v3 Phase 0 shell (spec 06 section 6.2), live only while QUICK_WINS_V3=on.

* Grouped sidebar: Home, Work, Sales, Team, Money, System. Built in code from pages that exist today; `app_modules` is
  not migrated, so QUICK_WINS_V3=off keeps the v2 sidebar exactly (ADR-044). An item shows only when the user's v2 nav
  already lists its module (active module + `view` right, through `get_user_nav_items`) and, for the few items that need
  more than `view`, when `decide()` also grants that action.
* "+ New" menu and palette actions: links to existing create flows, each gated by the module right it needs.
* Palette record search: deliverables, clients, goals, staff, CRM contacts and deals. Every candidate row is checked
  with `app.entity_access.can_access_entity` before it is returned. SQL is parameterised; LIKE wildcards are escaped.
"""
from __future__ import annotations

import re
from typing import Any

from app.db import query_all
from app.entity_access import can_access_entity
from app.permissions import decide
from app.rbac import editor_scope_employee_id, get_user_nav_items, has_permission, is_pipeline_admin_user, is_superadmin_user

GROUP_ORDER = ("Home", "Work", "Sales", "Team", "Money", "System")

# (key, title, href, module_key, action, icon). Icons come from the set in static/js/brand.js.
NAV_GROUPS: tuple[tuple[str, tuple[tuple[str, str, str, str, str, str], ...]], ...] = (
    ("Home", (
        ("overview", "Overview", "/overview", "overview", "view", "chart"),
        ("inbox", "My Inbox", "/inbox", "inbox", "view", "bell"),
        ("calendar", "Calendar", "/calendar", "calendar", "view", "calendar"),
        ("goals", "Goals", "/goals", "goals", "view", "grid"),
        ("ai", "AI Queue", "/ai", "ai", "view", "file"),
        ("bi", "Reports", "/bi", "bi", "view", "chart"),
    )),
    ("Work", (
        ("production", "Board", "/production", "production", "view", "film"),
        ("time", "Time", "/time", "time", "view", "clock"),
        ("capacity", "Workload", "/capacity", "capacity", "view", "users"),
        ("helpdesk", "Helpdesk", "/helpdesk", "helpdesk", "view", "bell"),
        ("wiki", "Wiki and SOPs", "/wiki", "wiki", "view", "book"),
    )),
    ("Sales", (
        ("crm_pipeline", "Deals", "/crm/pipeline", "crm", "view", "briefcase"),
        ("crm", "Leads", "/crm", "crm", "view", "briefcase"),
        ("crm_people", "People", "/crm/people", "crm", "view", "users"),
        ("crm_organizations", "Organizations", "/crm/organizations", "crm", "view", "briefcase"),
        ("crm_meetings", "Meetings", "/crm/meetings", "crm", "view", "calendar"),
        ("clients", "Clients", "/clients", "clients", "view", "briefcase"),
        ("outreach", "Sequences", "/outreach", "outreach", "view", "file"),
        ("outreach_inbox", "Replies", "/outreach/inbox", "outreach", "view", "bell"),
        ("website", "Website", "/website", "website", "view", "monitor"),
    )),
    ("Team", (
        ("people", "People", "/people", "people", "view", "users"),
        ("points", "Points", "/points", "people", "view", "chart"),
        ("attendance", "Attendance", "/attendance", "attendance", "view", "clock"),
        ("leave", "Leave", "/leave-calendar", "attendance", "view", "calendar"),
        ("red_flags", "Red flags", "/people/red-flags", "people", "approve", "shield"),
    )),
    ("Money", (
        ("accounting", "Accounting", "/accounting", "accounting", "view", "card"),
        ("payroll", "Payroll", "/payroll", "payroll", "view", "card"),
        ("subscriptions", "Subscriptions", "/accounting/subscriptions", "subscriptions", "view", "card"),
        ("vendors", "Vendors", "/vendors", "vendors", "view", "file"),
    )),
    ("System", (
        ("settings", "Settings", "/settings", "settings", "view", "settings"),
        ("integrations", "Integrations", "/integrations", "integrations", "view", "monitor"),
        ("automations", "Automations", "/automations", "admin", "view", "grid"),
        ("admin", "Approvals", "/admin", "admin", "view", "shield"),
        ("audit", "Audit", "/audit", "audit", "view", "file"),
        ("assets", "Hardware and licenses", "/assets", "assets", "view", "monitor"),
    )),
)

# A module the map above does not place (a future or custom module) still shows, in the group its v2 nav group maps to.
_V2_GROUP_TO_V3 = {
    "Home": "Home",
    "Core": "Home",
    "Analytics": "Home",
    "Production": "Work",
    "Operations": "Work",
    "Growth": "Sales",
    "People": "Team",
    "Finance": "Money",
    "System": "System",
}

# "+ New": (label, href, module_key, action). Links to the page that already holds the create flow.
CREATE_MENU: tuple[tuple[str, str, str, str], ...] = (
    ("Task or deliverable", "/production", "production", "create"),
    ("Deal", "/crm/pipeline", "crm", "create"),
    ("Person (contact)", "/crm/people", "crm", "create"),
    ("Client", "/clients", "clients", "create"),
    ("Meeting or event", "/calendar?new=1", "calendar", "create"),
    ("Goal", "/goals", "goals", "create"),
    ("Expense", "/accounting", "accounting", "create"),
    ("Leave request", "/leave-calendar", "attendance", "view"),
)

# Palette actions: (label, href, module_key, action, keywords).
PALETTE_ACTIONS: tuple[tuple[str, str, str, str, str], ...] = (
    ("New task", "/production", "production", "create", "task deliverable video create"),
    ("Start timer", "/time", "time", "create", "timer track time clock"),
    ("Log call", "/crm/pipeline", "crm", "edit", "call deal activity note"),
    ("Review approvals", "/admin", "admin", "approve", "approve approval pending dual control"),
    ("Check in", "/attendance", "attendance", "create", "attendance check in remote"),
    ("Request leave", "/leave-calendar", "attendance", "view", "leave holiday off"),
)

PALETTE_QUERY_MAX = 80
PALETTE_MIN_RECORD_QUERY = 2
PALETTE_PER_TYPE = 5
PALETTE_CANDIDATES = 25


def can_open_settings(user: dict[str, Any] | None) -> bool:
    """Same rule as the /settings page itself (settings_hub._require_settings_access)."""
    return bool(user) and (
        is_superadmin_user(user) or has_permission(user, "settings", "view") or has_permission(user, "admin", "view")
    )


def _item_visible(user: dict[str, Any], visible_modules: set[str], module_key: str, action: str, key: str) -> bool:
    if key == "settings":
        return can_open_settings(user)
    if key == "points":
        from app.gamification import is_gamification_active

        return is_gamification_active()
    if module_key not in visible_modules:
        return False
    return action == "view" or decide(user, module_key, action).allowed


def grouped_nav(user: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Sidebar groups for `user`: [{group, items: [{key, title, link, icon, module}]}], empty groups dropped."""
    if not user:
        return []
    from app.crm_service import is_crm_v3

    crm_v3 = is_crm_v3()
    nav = get_user_nav_items(user)
    visible_modules = {str(m["module_key"]) for m in nav}
    placed_modules: set[str] = set()
    out: dict[str, list[dict[str, Any]]] = {name: [] for name in GROUP_ORDER}
    for group, items in NAV_GROUPS:
        if group == "Sales" and crm_v3:
            items = (
                ("crm_pipeline", "Deals", "/crm/pipeline", "crm", "view", "briefcase"),
                ("crm_people", "People", "/crm/people", "crm", "view", "users"),
                ("crm_organizations", "Organizations", "/crm/organizations", "crm", "view", "briefcase"),
                ("crm_meetings", "Meetings", "/crm/meetings", "crm", "view", "calendar"),
                ("outreach", "Sequences", "/outreach", "outreach", "view", "file"),
                ("outreach_inbox", "Replies", "/outreach/inbox", "outreach", "view", "bell"),
                ("crm_proposals", "Proposals", "/crm?tab=proposals", "crm", "view", "file"),
                ("clients", "Clients", "/clients", "clients", "view", "briefcase"),
                ("website", "Website", "/website", "website", "view", "monitor"),
            )
        for key, title, href, module_key, action, icon in items:
            placed_modules.add(module_key)
            if _item_visible(user, visible_modules, module_key, action, key):
                out[group].append({"key": key, "title": title, "link": href, "icon": icon, "module": module_key})
    for mod in nav:
        module_key = str(mod["module_key"])
        if module_key in placed_modules or module_key == "portal":
            continue
        group = _V2_GROUP_TO_V3.get(str(mod.get("module_group") or ""), "System")
        out[group].append({
            "key": module_key,
            "title": str(mod.get("module_title") or module_key),
            "link": str(mod.get("route_path") or "/"),
            "icon": "grid",
            "module": module_key,
        })
    return [{"group": name, "items": out[name]} for name in GROUP_ORDER if out[name]]


def create_menu(user: dict[str, Any] | None) -> list[dict[str, str]]:
    if not user:
        return []
    visible_modules = {str(m["module_key"]) for m in get_user_nav_items(user)}
    return [
        {"label": label, "href": href}
        for label, href, module_key, action in CREATE_MENU
        if module_key in visible_modules and (action == "view" or decide(user, module_key, action).allowed)
    ]


def palette_actions(user: dict[str, Any] | None) -> list[dict[str, str]]:
    if not user:
        return []
    visible_modules = {str(m["module_key"]) for m in get_user_nav_items(user)}
    return [
        {"label": label, "href": href, "keywords": keywords}
        for label, href, module_key, action, keywords in PALETTE_ACTIONS
        if module_key in visible_modules and (action == "view" or decide(user, module_key, action).allowed)
    ]


def clean_query(raw: Any) -> str:
    text = str(raw or "")
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:PALETTE_QUERY_MAX]


def _like(q: str) -> str:
    return "%" + re.sub(r"([%_\\])", r"\\\1", q) + "%"


def _matches(q: str, *texts: str) -> bool:
    needle = q.lower()
    return not needle or any(needle in (t or "").lower() for t in texts)


def _accessible(user: dict[str, Any], entity_type: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only rows `user` may open (row-level check per record), at most PALETTE_PER_TYPE."""
    kept: list[dict[str, Any]] = []
    for row in rows:
        if can_access_entity(user, entity_type, int(row["id"])):
            kept.append(row)
            if len(kept) >= PALETTE_PER_TYPE:
                break
    return kept


def search_records(user: dict[str, Any], q: str) -> list[dict[str, Any]]:
    """Records matching `q` that `user` may open. Module `view` gates each section; every row passes can_access_entity."""
    if len(q) < PALETTE_MIN_RECORD_QUERY:
        return []
    like = _like(q)
    out: list[dict[str, Any]] = []

    if has_permission(user, "production", "view"):
        scope_emp = editor_scope_employee_id(user)
        rows = query_all(
            """
            SELECT d.id, d.title, d.stage, c.company_name
            FROM deliverables d LEFT JOIN clients c ON c.id = d.client_id
            WHERE d.title ILIKE %s AND (%s::int IS NULL OR d.assigned_editor_id = %s::int)
            ORDER BY d.id DESC LIMIT %s
            """,
            (like, scope_emp, scope_emp, PALETTE_CANDIDATES),
        )
        for r in _accessible(user, "deliverable", rows):
            out.append({
                "type": "deliverable",
                "id": int(r["id"]),
                "label": r["title"],
                "meta": " · ".join(x for x in ("Deliverable", r.get("company_name") or "", (r.get("stage") or "").replace("_", " ")) if x),
                "href": f"/production?open={int(r['id'])}",
            })

    if has_permission(user, "clients", "view"):
        rows = query_all(
            "SELECT id, company_name, status FROM clients WHERE company_name ILIKE %s OR primary_contact_name ILIKE %s ORDER BY id DESC LIMIT %s",
            (like, like, PALETTE_CANDIDATES),
        )
        for r in _accessible(user, "client", rows):
            out.append({
                "type": "client",
                "id": int(r["id"]),
                "label": r["company_name"],
                "meta": f"Client · {r.get('status') or ''}".rstrip(" ·"),
                "href": f"/clients?client={int(r['id'])}",
            })

    if has_permission(user, "goals", "view"):
        rows = query_all(
            """
            SELECT g.id, g.title, g.period_id, p.label AS period_label
            FROM goals g LEFT JOIN goal_periods p ON p.id = g.period_id
            WHERE g.title ILIKE %s AND g.archived_at IS NULL
            ORDER BY g.id DESC LIMIT %s
            """,
            (like, PALETTE_CANDIDATES),
        )
        for r in _accessible(user, "goal", rows):
            out.append({
                "type": "goal",
                "id": int(r["id"]),
                "label": r["title"],
                "meta": f"Goal · {r.get('period_label') or ''}".rstrip(" ·"),
                "href": f"/goals?period_id={int(r['period_id'])}#goal-{int(r['id'])}",
            })

    if has_permission(user, "people", "view"):
        rows = query_all(
            """
            SELECT id, full_name, department FROM employees
            WHERE full_name ILIKE %s OR COALESCE(display_name, '') ILIKE %s OR COALESCE(employee_code, '') ILIKE %s
            ORDER BY id DESC LIMIT %s
            """,
            (like, like, like, PALETTE_CANDIDATES),
        )
        for r in _accessible(user, "employee", rows):
            out.append({
                "type": "employee",
                "id": int(r["id"]),
                "label": r["full_name"],
                "meta": f"Team · {r.get('department') or ''}".rstrip(" ·"),
                "href": f"/people/{int(r['id'])}",
            })

    if has_permission(user, "crm", "view"):
        own_only = not is_pipeline_admin_user(user) and decide(user, "crm", "view").scope == "own"
        rows = query_all(
            """
            SELECT id, lead_name, brand_name, stage FROM leads
            WHERE (lead_name ILIKE %s OR brand_name ILIKE %s) AND (%s = FALSE OR owner_id = %s OR owner_id IS NULL)
            ORDER BY id DESC LIMIT %s
            """,
            (like, like, own_only, int(user["id"]), PALETTE_CANDIDATES),
        )
        for r in _accessible(user, "lead", rows):
            out.append({
                "type": "deal",
                "id": int(r["id"]),
                "label": r["brand_name"] or r["lead_name"],
                "meta": f"Deal · {(r.get('stage') or '').replace('_', ' ')}".rstrip(" ·"),
                "href": "/crm/pipeline",
            })
        rows = query_all(
            """
            SELECT id, full_name, role_title FROM crm_people
            WHERE merged_into_id IS NULL AND full_name ILIKE %s
            ORDER BY id DESC LIMIT %s
            """,
            (like, PALETTE_CANDIDATES),
        )
        for r in _accessible(user, "person", rows):
            out.append({
                "type": "contact",
                "id": int(r["id"]),
                "label": r["full_name"],
                "meta": f"Contact · {r.get('role_title') or ''}".rstrip(" ·"),
                "href": f"/crm/people/{int(r['id'])}",
            })
    return out


def palette_payload(user: dict[str, Any], raw_q: Any) -> dict[str, Any]:
    q = clean_query(raw_q)
    pages = [
        {"label": it["title"], "meta": grp["group"], "href": it["link"]}
        for grp in grouped_nav(user)
        for it in grp["items"]
        if _matches(q, it["title"], grp["group"], it["link"])
    ]
    actions = [
        {"label": a["label"], "meta": "Action", "href": a["href"]}
        for a in palette_actions(user)
        if _matches(q, a["label"], a["keywords"])
    ]
    create = [
        {"label": f"New {c['label'].lower()}", "meta": "Create", "href": c["href"]}
        for c in create_menu(user)
        if q and _matches(q, c["label"], "new create")
    ]
    return {
        "ok": True,
        "query": q,
        "pages": pages[:12],
        "actions": (actions + create)[:10],
        "records": search_records(user, q),
    }
