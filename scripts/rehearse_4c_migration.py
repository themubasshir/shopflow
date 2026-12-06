"""Phase 4C migration rehearsal: downgrade → upgrade on a production-shaped copy.

Run against a disposable database only. Measures the two directions of
``b4f7c2d9e6a1`` (opening stock + medicine search indexes, plus the Phase 4B
grant revoke), captures index sizes, and times the catalog search the migration
exists to make fast. Prints a JSON report to stdout.

Usage:
  $env:DATABASE_URL="postgresql+psycopg://shopflow_app:...@localhost:5432/shopflow_test"
  $env:PYTHONPATH="."
  python scripts/rehearse_4c_migration.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import psycopg

REVISION = "b4f7c2d9e6a1"
PRIOR = "c7d1e4f2a9b3"

# Queries the migration is meant to accelerate. Each runs five times; the
# fastest is reported so a cold first call does not dominate the number.
SEARCH_TERMS = ("Paracetamol", "Square", "500 mg", "Beximco")


def dsn() -> str:
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        sys.exit("DATABASE_URL is not set")
    parts = urlsplit(url.replace("postgresql+psycopg://", "postgresql://"))
    if parts.path.lstrip("/") in {"shopflow_dev", "shopflow_prod", "postgres"}:
        sys.exit(f"Refusing to rehearse against {parts.path.lstrip('/')}")
    return url.replace("postgresql+psycopg://", "postgresql://")


def alembic(*args: str, database_url: str) -> float:
    env = {**os.environ, "DATABASE_URL": database_url}
    start = time.perf_counter()
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(Path(__file__).resolve().parents[1] / "apps" / "api"),
    )
    elapsed = time.perf_counter() - start
    if result.returncode != 0:
        sys.exit(f"alembic {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}")
    return elapsed


def counts(cur: psycopg.Cursor) -> dict[str, int]:
    out = {}
    for table in ("products", "medicine_details", "stock_movements", "roles", "users", "invoices"):
        cur.execute(f"SELECT count(*) FROM {table}")
        out[table] = cur.fetchone()[0]
    return out


def index_state(cur: psycopg.Cursor) -> dict[str, int]:
    cur.execute(
        "SELECT indexname FROM pg_indexes "
        "WHERE indexname LIKE '%trgm%' OR indexname = 'ix_products_shop_id_is_active_name_en'"
    )
    names = [row[0] for row in cur.fetchall()]
    sizes: dict[str, int] = {}
    for name in names:
        cur.execute("SELECT pg_relation_size(to_regclass(%s))", (name,))
        sizes[name] = cur.fetchone()[0]
    return sizes


def search_timings(cur: psycopg.Cursor) -> dict[str, float]:
    """Time the trigram-backed searches the catalog now runs per keystroke."""
    timings: dict[str, float] = {}
    for term in SEARCH_TERMS:
        like = f"%{term}%"
        best = float("inf")
        for _ in range(5):
            start = time.perf_counter()
            cur.execute(
                "SELECT count(*) FROM medicine_details "
                "WHERE brand_name ILIKE %s OR generic_name ILIKE %s "
                "OR strength ILIKE %s OR manufacturer ILIKE %s",
                (like, like, like, like),
            )
            cur.fetchone()
            best = min(best, time.perf_counter() - start)
        timings[term] = round(best * 1000, 2)
    return timings


def plan_uses_index(cur: psycopg.Cursor, term: str) -> bool:
    cur.execute(
        "EXPLAIN SELECT id FROM medicine_details WHERE generic_name ILIKE %s",
        (f"%{term}%",),
    )
    return any("trgm" in row[0] for row in cur.fetchall())


def main() -> None:
    url = dsn()
    report: dict[str, object] = {"revision": REVISION, "prior": PRIOR, "database": urlsplit(url).path.lstrip("/")}

    with psycopg.connect(url) as conn:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("SELECT version_num FROM alembic_version")
        report["start_revision"] = cur.fetchone()[0]
        report["rows"] = counts(cur)

        # --- downgrade ---------------------------------------------------
        if report["start_revision"] == REVISION:
            report["downgrade_seconds"] = round(alembic("downgrade", PRIOR, database_url=url), 2)
        cur.execute("SELECT version_num FROM alembic_version")
        report["after_downgrade"] = cur.fetchone()[0]
        report["indexes_before"] = index_state(cur)
        report["search_ms_before"] = search_timings(cur)
        report["plan_before"] = {t: plan_uses_index(cur, t) for t in ("Paracetamol",)}

        # --- upgrade -----------------------------------------------------
        report["upgrade_seconds"] = round(alembic("upgrade", "head", database_url=url), 2)
        cur.execute("SELECT version_num FROM alembic_version")
        report["after_upgrade"] = cur.fetchone()[0]
        report["indexes_after"] = index_state(cur)
        report["search_ms_after"] = search_timings(cur)
        report["plan_after"] = {t: plan_uses_index(cur, t) for t in ("Paracetamol",)}
        report["rows_after"] = counts(cur)

        # --- the corrective grant revoke --------------------------------
        cur.execute(
            "SELECT count(*) FROM roles WHERE NOT is_system AND code IN ('owner','manager')"
        )
        report["non_system_privileged_roles"] = cur.fetchone()[0]
        cur.execute(
            "SELECT count(*) FROM roles WHERE permissions && ARRAY['sales:price_override','sales:custom_item']"
        )
        report["roles_with_4b_grants"] = cur.fetchone()[0]

    report["data_preserved"] = report["rows"] == report["rows_after"]
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
