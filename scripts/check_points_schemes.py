"""Read-only go-live check: who gets a custom points incentive scheme (run before GAMIFICATION_ENGINE=on).

Migration 055 attached Sakib's scheme to the first employee whose name or code contains "sakib", so a person must confirm it.

    python scripts/check_points_schemes.py                       # list the custom schemes
    python scripts/check_points_schemes.py --sakib-code SZ-0XX   # exit 1 unless the scheme belongs to exactly that person
"""
from __future__ import annotations

import argparse
import os
import sys

import psycopg

SAKIB_TIERS = [(200, 5000), (250, 10000)]


def custom_schemes(conn: psycopg.Connection) -> list[tuple[str, str, str, list[tuple[float, float]]]]:
    """Active custom schemes as (employee_code, full_name, scheme name, [(min_points, amount_bdt)])."""
    rows = conn.execute(
        """
        SELECT e.employee_code, e.full_name, s.name, t.min_points, t.amount_bdt, s.id
        FROM incentive_schemes s
        JOIN employees e ON e.id = s.employee_id
        LEFT JOIN incentive_tiers t ON t.scheme_id = s.id
        WHERE s.is_active
        ORDER BY e.employee_code, s.effective_from, s.id, t.min_points
        """
    ).fetchall()
    out: dict[int, tuple[str, str, str, list[tuple[float, float]]]] = {}
    for code, full_name, name, points, amount, scheme_id in rows:
        entry = out.setdefault(int(scheme_id), (code, full_name, name, []))
        if points is not None:
            entry[3].append((float(points), float(amount)))
    return list(out.values())


def sakib_problems(schemes: list[tuple[str, str, str, list[tuple[float, float]]]], code: str) -> list[str]:
    owners = sorted({s[0] for s in schemes if s[3] == SAKIB_TIERS})
    problems = [f"{other} also has Sakib's tiers (200 -> 5000, 250 -> 10000)." for other in owners if other != code]
    if code not in owners:
        problems.append(f"{code} has no active scheme with Sakib's tiers (200 -> 5000, 250 -> 10000).")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sakib-code", help="confirmed employee_code of Sakib")
    args = parser.parse_args(argv)
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.read_only = True
        schemes = custom_schemes(conn)
    for code, full_name, name, tiers in schemes:
        print(f"{code}  {full_name}  [{name}]  " + ", ".join(f"{p:g} -> {a:g} BDT" for p, a in tiers))
    if not schemes:
        print("No custom incentive scheme is active.")
    problems = sakib_problems(schemes, args.sakib_code) if args.sakib_code else []
    for problem in problems:
        print(f"ERROR: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
