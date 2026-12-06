"""weight_based_grocery_billing

Revision ID: c7d1e4f2a9b3
Revises: e5a7b8c9d0e1
Create Date: 2026-11-21 09:15:00.000000

Phase 4B: weight-based grocery billing.

Two additive changes, no data rewritten:

* ``products.is_stock_tracked`` — false only for loose weighed items created
  straight from the billing screen. Those sales are audited and invoiced like
  any other line, but post no stock movement, so an untracked item can never
  drive physical inventory negative. Default true keeps every existing product
  tracked exactly as before.

* ``sales:price_override`` / ``sales:custom_item`` grants on the seeded system
  roles. Owners and managers are meant to hold every billing grant, so this
  backfills both system roles; cashiers deliberately gain neither. Custom
  roles are left untouched — an owner may grant either explicitly.

Downgrade is symmetric: the permission strings are removed from every role and
the column is dropped. Dropping the permission strings is safe because
``Principal.require`` treats an unknown permission as denied, never granted.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "c7d1e4f2a9b3"
down_revision: str | None = "e5a7b8c9d0e1"
branch_labels: str | None = None
depends_on: str | None = None

_NEW_PERMISSIONS = ("sales:price_override", "sales:custom_item")
# Owners and managers may override a price or sell a loose item; cashiers may not.
# ``is_system`` is REQUIRED: a shop may create a custom role whose code happens to
# be 'owner' or 'manager', and granting it billing privileges it never asked for
# would be a silent privilege escalation. The seeded system roles are the only
# rows this backfill may touch.
_PRIVILEGED_ROLES = "code IN ('owner', 'manager') AND is_system"


def upgrade() -> None:
    op.add_column(
        "products",
        sa.Column(
            "is_stock_tracked",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
            comment=(
                "False only for loose weighed items created from the billing screen. "
                "Their sales are auditable but post no stock movement."
            ),
        ),
    )
    op.create_check_constraint(
        "untracked_has_no_stock",
        "products",
        "is_stock_tracked OR (stock_on_hand = 0 AND held_quantity = 0)",
    )
    op.create_check_constraint(
        "untracked_not_medicine",
        "products",
        "is_stock_tracked OR NOT is_medicine",
    )

    # Backfill the two Phase 4B grants onto the privileged system roles. Using
    # the column as-is (rather than permissions_for_role) preserves any per-shop
    # customisation an owner already made to that role.
    op.execute(
        sa.text(
            "UPDATE roles SET permissions = ("
            "  SELECT array_agg(DISTINCT p ORDER BY p) FROM ("
            "    SELECT unnest(permissions || CAST(:grants AS text[])) AS p"
            "  ) merged"
            ") WHERE " + _PRIVILEGED_ROLES
        ).bindparams(sa.bindparam("grants", value=list(_NEW_PERMISSIONS)))
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE roles SET permissions = ARRAY("
            "  SELECT p FROM unnest(permissions) AS p WHERE p <> ALL(CAST(:grants AS text[]))"
            ") WHERE " + _PRIVILEGED_ROLES
        ).bindparams(sa.bindparam("grants", value=list(_NEW_PERMISSIONS)))
    )
    op.drop_constraint("untracked_not_medicine", "products", type_="check")
    op.drop_constraint("untracked_has_no_stock", "products", type_="check")
    op.drop_column("products", "is_stock_tracked")
