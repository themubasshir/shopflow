"""opening_stock_and_medicine_search

Revision ID: b4f7c2d9e6a1
Revises: c7d1e4f2a9b3
Create Date: 2026-12-07 10:00:00.000000

Phase 4C: opening inventory, quick stock management and catalog search.

Additive — no column is dropped and no constraint is changed. The migration adds
the indexes the Phase 4C search path needs and corrects one role-grant defect
from Phase 4B. Both are safe to run on a live shop, and the downgrade never
loses data.

Data correction: Phase 4B role grants
-------------------------------------
``c7d1e4f2a9b3`` promised to backfill ``sales:price_override`` /
``sales:custom_item`` onto the *system* owner and manager roles only, but its
SQL filtered by ``code IN ('owner', 'manager')`` alone. On any shop that had a
custom role using one of those codes, the migration silently granted that role
two billing privileges the docs say belong to system roles. ``c7d1e4f2a9b3`` is
now fixed for fresh installs (its predicate requires ``is_system``), but
databases that already ran the buggy version keep the bad grants. This revision
removes them.

Scope of the revoke: non-system roles whose code is ``owner`` or ``manager``.
An owner who granted either permission to such a role *after* the Phase 4B
deploy loses that grant here and can re-add it through the role editor — the
alternative (leaving an unintended privilege grant in place) is the worse
failure. No other role is touched.

Why these indexes
-----------------
`GET /catalog/products?q=` now also searches the pharmacy attributes the UI
displays (brand, generic, strength, manufacturer) plus barcode. Those live on
``medicine_details`` — a 21,714-row table in a production-sized catalog — and
barcode lives on ``products``. Without trigram indexes every keystroke would
sequentially scan both tables.

``pg_trgm`` is created by ``a1b2c3d4e5f6``; ``CREATE EXTENSION IF NOT EXISTS``
keeps this migration self-sufficient when applied out of order in a scratch
database. Indexes are built with plain ``CREATE INDEX`` (matching the existing
trigram migration) rather than ``CONCURRENTLY`` so they can run inside Alembic's
transaction and on PostgreSQL 14. The lock is a short SHARE lock; the Phase 4C
report calls out running the upgrade in a maintenance window for a very large
catalog.

Indexes created:
* medicine_details.brand_name / generic_name / manufacturer / strength (trgm)
* products.barcode (trgm)
* products (shop_id, is_active, name_en) — stable paginated catalog ordering
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "b4f7c2d9e6a1"
down_revision: str | None = "c7d1e4f2a9b3"
branch_labels: str | None = None
depends_on: str | None = None

_TRGM_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("ix_medicine_details_brand_name_trgm", "medicine_details", "brand_name"),
    ("ix_medicine_details_generic_name_trgm", "medicine_details", "generic_name"),
    ("ix_medicine_details_manufacturer_trgm", "medicine_details", "manufacturer"),
    ("ix_medicine_details_strength_trgm", "medicine_details", "strength"),
    ("ix_products_barcode_trgm", "products", "barcode"),
)

_PHASE_4B_GRANTS = ("sales:price_override", "sales:custom_item")


def upgrade() -> None:
    _revoke_misdirected_grants()
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    for name, table, column in _TRGM_INDEXES:
        op.execute(
            f"CREATE INDEX IF NOT EXISTS {name} ON {table} USING gin ({column} gin_trgm_ops)"
        )
    # Paginated catalog browsing always filters by (shop_id, is_active) and
    # orders by name_en; this composite lets the planner avoid a sort.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_products_shop_id_is_active_name_en "
        "ON products (shop_id, is_active, name_en)"
    )


def _revoke_misdirected_grants() -> None:
    """Remove Phase 4B grants from non-system roles with a privileged code."""
    op.execute(
        sa.text(
            "UPDATE roles SET permissions = COALESCE(ARRAY("
            "  SELECT p FROM unnest(permissions) AS p WHERE p <> ALL(CAST(:grants AS text[]))"
            "), '{}'::text[]) "
            "WHERE NOT is_system AND code IN ('owner', 'manager')"
        ).bindparams(sa.bindparam("grants", value=list(_PHASE_4B_GRANTS)))
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_products_shop_id_is_active_name_en")
    for name, _table, _column in _TRGM_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
    # The role revoke is intentionally not reversed: re-granting an unintended
    # privilege on downgrade would re-introduce the defect.
