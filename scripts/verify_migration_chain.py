"""Phase 4C migration-chain verification on a real PostgreSQL server.

Walks the chain ``b4f7c2d9e6a1`` -> ``c7d1e4f2a9b3`` -> ``e5a7b8c9d0e1`` (the
downgrade direction), then back up through ``c7d1e4f2a9b3`` to
``b4f7c2d9e6a1``, fingerprinting the data at every stop.

The point is not "did alembic exit 0" but "is the data still the same data":
row counts per table, and content checksums over the columns that matter
(products, medicine details, prices, stock, roles, invoices/payments).

Reports the server version it actually ran against, so a PG14 run cannot be
confused with the PG17 rehearsal.

Usage (from apps/api):

    DATABASE_URL=postgresql+psycopg://user@host:port/db \
      PYTHONPATH=. python ../../scripts/verify_migration_chain.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import psycopg

CHAIN = ["b4f7c2d9e6a1", "c7d1e4f2a9b3", "e5a7b8c9d0e1"]
REFUSE = {"shopflow_dev", "shopflow_prod", "postgres"}

# Tables whose *content* must survive the whole round trip. Counts alone would
# miss a column being dropped and re-added with a default.
FINGERPRINTS: dict[str, list[str]] = {
    "products": [
        "sku",
        "name_en",
        "stock_on_hand",
        "held_quantity",
        "is_active",
        "is_medicine",
    ],
    "medicine_details": [
        "brand_name",
        "generic_name",
        "strength",
        "mrp",
        "retail_price",
    ],
    "product_units": ["name", "conversion_factor", "selling_price", "is_base"],
    "roles": ["code", "is_system"],
    "invoices": ["invoice_number", "total", "paid_total", "status"],
    "payments": ["amount", "method"],
    "stock_movements": ["movement_type", "quantity", "reference_type"],
    "medicine_batches": ["batch_number", "quantity_on_hand", "expiry_date"],
}

COUNT_TABLES = [
    "products",
    "medicine_details",
    "product_units",
    "roles",
    "invoices",
    "invoice_items",
    "payments",
    "stock_movements",
    "medicine_batches",
    "suppliers",
]


def dsn() -> tuple[str, str]:
    raw = os.environ.get("DATABASE_URL", "")
    if not raw:
        sys.exit("DATABASE_URL is not set")
    plain = raw.replace("postgresql+psycopg://", "postgresql://")
    database = urlsplit(plain).path.lstrip("/")
    if database in REFUSE:
        sys.exit(f"Refusing to run against {database}")
    return raw, plain


def alembic(command: str, target: str, database_url: str) -> None:
    """Run ``alembic <command> <target>`` and abort on a non-zero exit."""
    env = {**os.environ, "DATABASE_URL": database_url}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", command, target],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(Path(__file__).resolve().parents[1] / "apps" / "api"),
    )
    if result.returncode != 0:
        sys.exit(
            f"alembic {command} {target} failed:\n{result.stdout}\n{result.stderr}"
        )


def snapshot(cur: psycopg.Cursor) -> dict:
    cur.execute("SELECT version_num FROM alembic_version")
    revision = cur.fetchone()[0]
    counts = {}
    for table in COUNT_TABLES:
        cur.execute(f"SELECT count(*) FROM {table}")
        counts[table] = cur.fetchone()[0]

    # A deterministic content hash per table: order the rows, hash the tuple.
    checksums = {}
    for table, columns in FINGERPRINTS.items():
        cols = ", ".join(columns)
        cur.execute(
            f"SELECT coalesce(md5(string_agg(t::text, '|' ORDER BY t::text)), '') "
            f"FROM (SELECT {cols} FROM {table}) t"
        )
        checksums[table] = cur.fetchone()[0]

    # Role permissions are tracked separately, not in FINGERPRINTS: the 4B
    # downgrade legitimately strips the two 4B grants at the intermediate stop,
    # so a per-stop comparison would fail on by-design behaviour. What must hold
    # is that the *head* grant state is restored exactly when the chain comes
    # back up — checked by the caller against this second fingerprint.
    cur.execute(
        "SELECT coalesce(md5(string_agg(t::text, '|' ORDER BY t::text)), '') "
        "FROM (SELECT code, is_system, permissions FROM roles) t"
    )
    grants = cur.fetchone()[0]
    return {
        "revision": revision,
        "counts": counts,
        "checksums": checksums,
        "grants": grants,
    }


def main() -> int:
    database_url, plain = dsn()
    with psycopg.connect(plain) as conn:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("SELECT version()")
        version = cur.fetchone()[0]
        cur.execute("SELECT current_database()")
        database = cur.fetchone()[0]
        print(f"database: {database}")
        print(f"server:   {version}")

        cur.execute("SELECT version_num FROM alembic_version")
        start = cur.fetchone()[0]
        print(f"start revision: {start}")

        # Fingerprint the head state first, then walk the documented chain
        # e5a7b8c9d0e1 -> c7d1e4f2a9b3 -> b4f7c2d9e6a1 and compare every stop
        # back to it. None of the fingerprinted columns are added or dropped by
        # these revisions, so a content difference is a real data change.
        baseline = snapshot(cur)
        print(f"\nbaseline (head) counts: {baseline['counts']}")

        steps = [
            ("downgrade", "e5a7b8c9d0e1"),
            ("upgrade", "c7d1e4f2a9b3"),
            ("upgrade", "b4f7c2d9e6a1"),
        ]
        stops = []
        counts_ok = True
        checksums_ok = True
        for command, target in steps:
            alembic(command, target, database_url)
            state = snapshot(cur)
            stops.append(
                {
                    "command": command,
                    "target": target,
                    "revision": state["revision"],
                    "grants_match_head": state["grants"] == baseline["grants"],
                }
            )
            unchanged_counts = state["counts"] == baseline["counts"]
            unchanged_content = state["checksums"] == baseline["checksums"]
            counts_ok = counts_ok and unchanged_counts
            checksums_ok = checksums_ok and unchanged_content
            print(f"\nafter {command} -> {target}: revision={state['revision']}")
            print(f"  counts preserved:   {unchanged_counts}")
            print(f"  contents preserved: {unchanged_content}")
            print(f"  grant state == head: {state['grants'] == baseline['grants']}")
            for table in COUNT_TABLES:
                if state["counts"][table] != baseline["counts"][table]:
                    print(
                        f"    {table}: {baseline['counts'][table]} "
                        f"-> {state['counts'][table]}"
                    )
            for table in FINGERPRINTS:
                if state["checksums"][table] != baseline["checksums"][table]:
                    print(f"    content changed: {table}")

        final = snapshot(cur)
        print(f"\nfinal revision: {final['revision']}")
        print(f"final counts:   {final['counts']}")

        # The 4B downgrade drops the two 4B grants and the 4C downgrade
        # deliberately does not re-grant them; coming back up must restore the
        # exact head grant state. This is the one thing a per-stop check cannot
        # assert (the intermediate stop differs by design).
        grants_restored = final["grants"] == baseline["grants"]
        print(f"head grant state restored: {grants_restored}")

        # The 4C indexes must exist at head and be usable on this server.
        cur.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname='public' "
            "AND indexname IN ("
            "'ix_medicine_details_brand_name_trgm',"
            "'ix_medicine_details_generic_name_trgm',"
            "'ix_medicine_details_manufacturer_trgm',"
            "'ix_medicine_details_strength_trgm',"
            "'ix_products_barcode_trgm',"
            "'ix_products_shop_id_is_active_name_en') ORDER BY indexname"
        )
        indexes = [row[0] for row in cur.fetchall()]
        cur.execute("SELECT count(*) FROM pg_extension WHERE extname='pg_trgm'")
        trgm_installed = cur.fetchone()[0] == 1
        print(f"\n4C indexes present: {len(indexes)} of 6 -> {indexes}")
        print(f"pg_trgm installed: {trgm_installed}")

        report = {
            "server_version": version,
            "database": database,
            "start_revision": start,
            "final_revision": final["revision"],
            "chain": stops,
            "counts_identical": counts_ok,
            "contents_identical": checksums_ok,
            "grants_restored": grants_restored,
            "indexes_present": indexes,
            "pg_trgm_installed": trgm_installed,
            "baseline_counts": baseline["counts"],
            "final_counts": final["counts"],
            "is_pg14": version.startswith("PostgreSQL 14"),
        }
        print("\n" + json.dumps(report, indent=2))
        ok = (
            counts_ok
            and checksums_ok
            and grants_restored
            and len(indexes) == 6
            and trgm_installed
        )
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
