"""Isolated, self-cleaning MedEx fixtures for the test-suite.

Why this module exists
----------------------
The MedEx tests used to isolate themselves by deleting rows that *looked* like
theirs::

    DELETE FROM medicine_catalog_staging;                      -- every row
    DELETE FROM products WHERE sku LIKE 'MED-%';               -- 21,714 rows

On the seeded demo database that happened to be harmless. On a
production-shaped database it is catastrophic: ``MED-%`` is the prefix
``comfortable_sku`` mints for *every* imported medicine, so those two
statements wipe the entire imported catalog (21,714 of 21,893 products) plus
all of its staging provenance. The tests also reused fixed external ids
(``13582``, ``4006``, ``6171``) that already exist as real staged medicines, so
a run would silently *overwrite* production staging rows before deleting them.

The fix is to stop identifying fixtures by shape and start identifying them by
*ownership*. Everything a test creates lives under a run-scoped
``MedicineCatalogSource`` whose ``code`` is ``test-medex-<random>``; nothing
outside that source is ever read or written. Cleanup deletes exactly that
source (its staging/manifest/run rows cascade), plus the products those staging
rows were explicitly linked to.

Properties this guarantees:

* A test can never purge, upsert or mutate a row it did not create.
* Cleanup is scoped by an ownership id, not a name pattern, so it cannot
  widen to real data.
* Products are collected through ``MedicineCatalogStaging.linked_product_id``
  — an explicit foreign key — rather than by SKU prefix.
* The append-only ledger trigger is respected: a product that has stock
  history is never deleted. The helper asserts that rather than tripping the
  trigger.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.integrations.medex.repository import stage_detail
from app.integrations.medex.schemas import MedicineDetail
from app.models import (
    MedicineBatch,
    MedicineCatalogMatch,
    MedicineCatalogSource,
    MedicineCatalogStaging,
    MedicineCatalogSyncHistory,
    Product,
    ProductUnit,
    StockMovement,
)
from app.models import (
    MedicineDetail as MedicineDetailRow,
)

TEST_SOURCE_PREFIX = "test-medex-"

# Rows that hang off a staging row and would otherwise block its delete.
_STAGING_CHILDREN = (MedicineCatalogSyncHistory, MedicineCatalogMatch)

DISPOSABLE_DATABASES = frozenset({"shopflow_test"})


def guard_disposable(db: Session) -> None:
    """Fail closed unless this session points at a disposable database.

    A mistyped ``DATABASE_URL`` must never reach a real shop. The suite only
    ever runs against ``shopflow_test``; the migration/rehearsal harnesses use
    separate database names, so they cannot be hit through this path either.
    """
    name = db.scalar(text("SELECT current_database()"))
    if name not in DISPOSABLE_DATABASES:
        raise RuntimeError(
            f"REFUSING destructive MedEx cleanup against database {name!r}: "
            "the suite only ever cleans a disposable test database."
        )


def create_test_source(db: Session) -> MedicineCatalogSource:
    """Create and commit a run-scoped source. Returns it detached-safe."""
    src = MedicineCatalogSource(
        id=uuid.uuid4(),
        code=f"{TEST_SOURCE_PREFIX}{uuid.uuid4().hex[:12]}",
        name="MedEx test source",
        base_url="https://medex.com.bd",
        consent_note="Synthetic test source; not a real collection.",
    )
    db.add(src)
    db.commit()
    return src


def stage(
    db: Session, source: MedicineCatalogSource, external_id: str, **overrides
) -> tuple[MedicineCatalogStaging, str]:
    """Stage one detail under *this* source (never the real MedEx one).

    Returns ``(row, action)`` exactly like ``repository.stage_detail``.
    """
    detail = MedicineDetail.model_validate(
        {
            "source_id": external_id,
            "url": f"https://medex.com.bd/brands/{external_id}/x",
            "slug": "x",
            "brand_name": "A-B1",
            "generic_name": "Thiamine Hydrochloride",
            "manufacturer": "ACME Laboratories Ltd.",
            "strength": "100 mg",
            "dosage_form": "Tablet",
            "unit_price": Decimal("0.86"),
            **overrides,
        }
    )
    return stage_detail(db, source, None, detail)


def linked_product_ids(db: Session, source_id: uuid.UUID) -> set[uuid.UUID]:
    """Products explicitly linked to a staging row owned by this source."""
    rows = db.scalars(
        select(MedicineCatalogStaging.linked_product_id).where(
            MedicineCatalogStaging.source_id == source_id,
            MedicineCatalogStaging.linked_product_id.is_not(None),
        )
    ).all()
    return {r for r in rows if r is not None}


def purge_source(db: Session, source_id: uuid.UUID) -> None:
    """Delete everything owned by one test source and the products it created.

    Scope is the source id. Never a SKU prefix, never a global table sweep.
    """
    guard_disposable(db)

    product_ids = linked_product_ids(db, source_id)
    if product_ids:
        # A product with ledger history must never be deleted: the movement
        # table is append-only by statement-level trigger, which fires even for
        # a zero-row delete. Imported medicines are created zero-stock and are
        # never sold in these tests, so this should always be empty.
        with_history = db.scalars(
            select(StockMovement.product_id)
            .where(StockMovement.product_id.in_(product_ids))
            .limit(1)
        ).first()
        if with_history is not None:
            raise RuntimeError(
                "refusing to delete test products that have stock movements: "
                f"product {with_history} has ledger history"
            )
        db.execute(delete(MedicineBatch).where(MedicineBatch.product_id.in_(product_ids)))
        db.execute(delete(MedicineDetailRow).where(MedicineDetailRow.product_id.in_(product_ids)))
        db.execute(delete(ProductUnit).where(ProductUnit.product_id.in_(product_ids)))
        db.execute(delete(Product).where(Product.id.in_(product_ids)))

    staging_ids = select(MedicineCatalogStaging.id).where(
        MedicineCatalogStaging.source_id == source_id
    )
    for child in _STAGING_CHILDREN:
        db.execute(delete(child).where(child.staging_id.in_(staging_ids)))
    db.execute(delete(MedicineCatalogStaging).where(MedicineCatalogStaging.source_id == source_id))
    # Import runs and manifests cascade from the source row.
    db.execute(delete(MedicineCatalogSource).where(MedicineCatalogSource.id == source_id))
    db.commit()
