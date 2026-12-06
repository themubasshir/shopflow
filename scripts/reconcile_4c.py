"""Phase 4C inventory reconciliation against a restored production-shaped copy.

Compares the ``products.stock_on_hand`` projection with the append-only
``stock_movements`` ledger, and checks the invariants Phase 4C is responsible
for: no negative stock, no stock on untracked products, medicine batches that
agree with their projection, no purchasing side-effects, and no Phase 4B
privilege grants left on non-system roles.

Run after ``alembic upgrade head`` on a **disposable** database. The script
refuses production database names, mirroring ``rehearse_4c_migration.py``.

Usage:
  $env:DATABASE_URL="postgresql+psycopg://shopflow_app:...@localhost:5432/shopflow_test"
  python scripts/reconcile_4c.py

Exits non-zero if any check fails. A pre-existing projection mismatch is
reported and counted — repairing it is a stock count's job, not a script's.
"""

from __future__ import annotations

import os
import sys
from urllib.parse import urlsplit

import psycopg

# Known-bad rows that predate Phase 4C. Reported, never repaired here: a
# projection fix outside a count operation is exactly what 4C forbids.
KNOWN_PREEXISTING = {"DELGUARD-1"}

REFUSE = {"shopflow_dev", "shopflow_prod", "postgres"}


def dsn() -> str:
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        sys.exit("DATABASE_URL is not set")
    plain = url.replace("postgresql+psycopg://", "postgresql://")
    database = urlsplit(plain).path.lstrip("/")
    if database in REFUSE:
        sys.exit(f"Refusing to reconcile against {database}")
    return plain


def main() -> int:
    with psycopg.connect(dsn()) as conn:
        cur = conn.cursor()

        def one(sql: str, params: tuple = ()) -> object:
            cur.execute(sql, params)
            return cur.fetchone()[0]

        cur.execute("SELECT current_database()")
        print("database:", cur.fetchone()[0])
        cur.execute("SELECT version_num FROM alembic_version")
        print("revision:", cur.fetchone()[0])

        opening_rows = one(
            "SELECT count(*) FROM stock_movements WHERE movement_type = 'opening'"
        )
        print("products:", one("SELECT count(*) FROM products"))
        print(
            "stock_movements:",
            one("SELECT count(*) FROM stock_movements"),
            "rows",
            f"({opening_rows} opening)",
        )
        print(
            "opening quantity posted:",
            one(
                "SELECT coalesce(sum(quantity), 0) FROM stock_movements "
                "WHERE movement_type = 'opening'"
            ),
        )

        mismatched = one(
            """
            SELECT count(*)
            FROM products p
            LEFT JOIN (
                SELECT product_id, sum(quantity) AS ledger
                FROM stock_movements GROUP BY product_id
            ) m ON m.product_id = p.id
            WHERE p.is_stock_tracked AND p.stock_on_hand <> coalesce(m.ledger, 0)
            """
        )
        print("projection != ledger:", mismatched)

        # Products this phase could have written. Scoped by movement_type, not
        # reference_type: the pre-4C catalog already carries 174 `opening`
        # movements whose reference_type is NULL, so scoping on
        # reference_type='opening' would silently match nothing and make the
        # check vacuous. The population is printed so that stays visible.
        opening_scope = one(
            """
            SELECT count(*) FROM products p
            WHERE p.is_stock_tracked
              AND EXISTS (
                SELECT 1 FROM stock_movements m
                WHERE m.product_id = p.id
                  AND (m.movement_type = 'opening' OR m.reference_type = 'opening')
              )
            """
        )
        print("opening-scoped products:", opening_scope)
        # Known pre-existing rows are excluded from the phase check as well, so
        # the verdict asks "did 4C break anything", not "is this legacy row
        # still there". Surface it separately rather than hiding it.
        opening_mismatch = one(
            """
            WITH ledger AS (
                SELECT product_id, sum(quantity) AS total
                FROM stock_movements GROUP BY product_id
            )
            SELECT count(*)
            FROM products p JOIN ledger ON ledger.product_id = p.id
            WHERE p.is_stock_tracked AND p.stock_on_hand <> ledger.total
              AND p.sku <> ALL(%s)
              AND EXISTS (
                SELECT 1 FROM stock_movements m
                WHERE m.product_id = p.id
                  AND (m.movement_type = 'opening' OR m.reference_type = 'opening')
              )
            """,
            (list(KNOWN_PREEXISTING),),
        )
        print("unexpected mismatches among opening-scoped products:", opening_mismatch)
        if opening_scope == 0:
            print("NOTE: no opening-scoped products — that check had no population")

        negative = one(
            """
            SELECT count(*) FROM products
            WHERE is_stock_tracked
              AND (stock_on_hand < 0 OR held_quantity < 0
                   OR stock_on_hand - held_quantity < 0)
            """
        )
        print("negative physical/saleable:", negative)

        untracked = one(
            "SELECT count(*) FROM products WHERE NOT is_stock_tracked AND stock_on_hand <> 0"
        )
        print("untracked products holding stock:", untracked)

        batch_mismatch = one(
            """
            SELECT count(*)
            FROM products p
            WHERE p.is_medicine AND p.is_stock_tracked AND p.stock_on_hand <> 0
              AND p.stock_on_hand <> coalesce(
                (SELECT sum(b.quantity_on_hand) FROM medicine_batches b
                 WHERE b.product_id = p.id), 0)
            """
        )
        print("medicines whose batches != projection:", batch_mismatch)

        # The four tables opening stock must never touch.
        for table in ("purchases", "supplier_ledger", "payments", "invoices"):
            print(f"{table}: {one(f'SELECT count(*) FROM {table}')}")

        cur.execute(
            """
            SELECT r.code, r.is_system,
                   array_agg(DISTINCT p.permission ORDER BY p.permission)
            FROM roles r, unnest(r.permissions) AS p(permission)
            WHERE p.permission IN ('sales:price_override', 'sales:custom_item')
            GROUP BY r.code, r.is_system
            ORDER BY r.code
            """
        )
        grants = cur.fetchall()
        for code, is_system, perms in grants:
            print(f"grant {code} (is_system={is_system}): {perms}")
        misdirected = [g for g in grants if not g[1]]
        print("granted to non-system roles:", len(misdirected))

        # The check above can only fail if a non-system role exists at all.
        # These catalogs have none, so the "0" would otherwise be vacuous — the
        # same trap that made the opening-scope check meaningless. State the
        # population, and say plainly when the revoke had nothing to act on.
        revoke_population = one(
            "SELECT count(*) FROM roles WHERE NOT is_system AND code IN ('owner','manager')"
        )
        print(
            "non-system roles with a privileged code (revoke population):",
            revoke_population,
        )
        if revoke_population == 0:
            print(
                "NOTE: no non-system owner/manager role exists, so this database "
                "cannot demonstrate the 4B revoke; it is proven separately by "
                "seeding such a role (see the migration report)."
            )

        unexpected: list = []
        if mismatched:
            # Must mirror the counting query's LEFT JOIN: a product with stock
            # but no ledger history at all is a mismatch too, and an inner join
            # would silently omit it from the detail (and so from the verdict).
            cur.execute(
                """
                SELECT p.sku, p.stock_on_hand, coalesce(m.ledger, 0), p.created_at
                FROM products p
                LEFT JOIN (
                    SELECT product_id, sum(quantity) AS ledger
                    FROM stock_movements GROUP BY product_id
                ) m ON m.product_id = p.id
                WHERE p.is_stock_tracked AND p.stock_on_hand <> coalesce(m.ledger, 0)
                ORDER BY p.sku
                """
            )
            rows = cur.fetchall()
            print("mismatch detail:")
            for row in rows:
                marker = " (pre-existing, known)" if row[0] in KNOWN_PREEXISTING else ""
                print("   ", row, marker)
            unexpected = [r for r in rows if r[0] not in KNOWN_PREEXISTING]
            if unexpected:
                print(f"unexpected mismatches: {len(unexpected)}")

    ok = not (
        opening_mismatch
        or negative
        or untracked
        or batch_mismatch
        or misdirected
        or unexpected
    )
    print("RESULT:", "ok" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
