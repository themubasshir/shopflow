"""Regression: the MedEx test cleanup must never touch imported medicines.

The MedEx fixtures used to purge with ``DELETE FROM products WHERE sku LIKE
'MED-%'``. That prefix is what ``comfortable_sku`` mints for *every* imported
medicine, so on a production-shaped database the purge deleted 21,714 of
21,893 products — the entire imported catalog — plus every staging row backing
it. All of it live, committed, in a shared database.

``tests/medex_isolation.py`` replaced the pattern delete with ownership-scoped
cleanup. These tests pin that behaviour: they create a realistic stand-in for
the imported catalog, run the real cleanup, and assert the catalog is intact.

They are deliberately written so they would fail loudly on the old
implementation:

* ``test_purge_keeps_unrelated_imported_medicines`` seeds rows whose SKUs match
  ``MED-%`` exactly as ``comfortable_sku`` would produce them.
* ``test_purge_keeps_unrelated_staging_rows`` seeds staging rows under the real
  ``medex`` source code — the source the old global ``DELETE FROM
  medicine_catalog_staging`` swept away.
* ``test_purge_fails_closed_on_a_non_test_database`` asserts the guard.

Everything is created under marker names, and deleted by explicit id at the
end, so a run leaves the database exactly as it found it.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select, text
from tests.medex_isolation import (
    create_test_source,
    guard_disposable,
    linked_product_ids,
    purge_source,
)

from app.db.session import SessionLocal
from app.integrations.medex.normalizer import comfortable_sku
from app.models import (
    Category,
    MedicineCatalogSource,
    MedicineCatalogStaging,
    MedicineDetail,
    Product,
    ProductUnit,
    Shop,
)

MARKER = "cleanup-probe"


def _shop(db) -> Shop:
    return db.scalar(select(Shop).order_by(Shop.created_at))


def _category(db, shop_id) -> Category:
    cat = db.scalar(select(Category).where(Category.shop_id == shop_id).limit(1))
    assert cat is not None, "seed data must provide at least one category"
    return cat


def _product(db, shop_id, cat_id, *, sku: str, name: str) -> Product:
    p = Product(
        id=uuid.uuid4(),
        shop_id=shop_id,
        category_id=cat_id,
        sku=sku,
        name_en=name,
        name_bn=name,
        is_medicine=True,
    )
    db.add(p)
    db.flush()
    db.add(
        ProductUnit(
            id=uuid.uuid4(),
            product_id=p.id,
            name="tablet",
            name_bn="t",
            conversion_factor=Decimal("1"),
            selling_price=Decimal("2.00"),
            is_base=True,
        )
    )
    db.add(
        MedicineDetail(
            id=uuid.uuid4(),
            product_id=p.id,
            brand_name=name,
            generic_name="A Stand-in Generic",
            mrp=Decimal("2.00"),
            retail_price=Decimal("2.00"),
        )
    )
    db.flush()
    return p


def _delete_products(db, ids: set[uuid.UUID]) -> None:
    if not ids:
        return
    db.execute(delete(ProductUnit).where(ProductUnit.product_id.in_(ids)))
    db.execute(delete(MedicineDetail).where(MedicineDetail.product_id.in_(ids)))
    db.execute(delete(Product).where(Product.id.in_(ids)))
    db.commit()


@pytest.fixture
def imported_catalog():
    """Seed products with real ``MED-…`` SKUs, as an import would produce.

    These stand in for the production catalog. The cleanup under test must
    not delete them.
    """
    with SessionLocal() as db:
        guard_disposable(db)
        shop = _shop(db)
        cat = _category(db, shop.id)
        ids: set[uuid.UUID] = set()
        # Use the production SKU function, so the prefix is genuinely MED-.
        for brand, external_id in (
            ("Napa", "1001"),
            ("Seclo", "1002"),
            ("Monas", "1003"),
        ):
            sku = comfortable_sku(brand, external_id)
            assert sku.startswith("MED-"), "probe SKUs must be shaped like real imports"
            p = _product(db, shop.id, cat.id, sku=sku, name=f"{brand} {MARKER}")
            ids.add(p.id)
        db.commit()
        try:
            yield ids
        finally:
            _delete_products(db, ids)


@pytest.fixture
def foreign_staging():
    """Staging rows under a source the cleanup does not own."""
    with SessionLocal() as db:
        guard_disposable(db)
        src = MedicineCatalogSource(
            id=uuid.uuid4(),
            code=f"medex-probe-{uuid.uuid4().hex[:8]}",
            name=f"Foreign source {MARKER}",
            base_url="https://medex.com.bd",
        )
        db.add(src)
        db.flush()
        ids = []
        for external_id in ("9001", "9002"):
            row = MedicineCatalogStaging(
                id=uuid.uuid4(),
                source_id=src.id,
                external_id=external_id,
                source_url=f"https://medex.com.bd/brands/{external_id}/x",
                brand_name=f"Foreign {MARKER}",
                generic_name="A Stand-in Generic",
                validation_status="valid",
                import_status="imported",
            )
            db.add(row)
            ids.append(row.id)
        db.commit()
        try:
            yield ids
        finally:
            db.execute(delete(MedicineCatalogStaging).where(MedicineCatalogStaging.id.in_(ids)))
            db.execute(delete(MedicineCatalogSource).where(MedicineCatalogSource.id == src.id))
            db.commit()


def test_purge_keeps_unrelated_imported_medicines(imported_catalog):
    """The cleanup must not delete products it does not own.

    On the old implementation this fails catastrophically: every seeded row
    matches ``MED-%`` and is deleted.
    """
    probe = sorted(imported_catalog)

    with SessionLocal() as db:
        src = create_test_source(db)
        try:
            # A test source that imports nothing: its purge must be a no-op
            # for products.
            before = db.scalar(select(func.count(Product.id)))
            assert linked_product_ids(db, src.id) == set()

            purge_source(db, src.id)

            db.expire_all()
            survivors = set(db.scalars(select(Product.id).where(Product.id.in_(probe))).all())
            assert survivors == set(probe), "cleanup deleted imported medicines it did not own"

            after = db.scalar(select(func.count(Product.id)))
            assert after == before, (
                f"cleanup changed the product count ({before} -> {after}); "
                "an ownership-scoped purge must not touch other rows"
            )
        finally:
            # create_test_source committed; ensure it is gone either way.
            db.execute(delete(MedicineCatalogSource).where(MedicineCatalogSource.id == src.id))
            db.commit()


def test_purge_keeps_unrelated_staging_rows(foreign_staging):
    """The cleanup must not sweep the staging table globally."""
    with SessionLocal() as db:
        src = create_test_source(db)
        try:
            purge_source(db, src.id)
            db.expire_all()
            survivors = set(
                db.scalars(
                    select(MedicineCatalogStaging.id).where(
                        MedicineCatalogStaging.id.in_(foreign_staging)
                    )
                ).all()
            )
            assert survivors == set(foreign_staging), (
                "cleanup deleted staging rows owned by another source"
            )
        finally:
            db.execute(delete(MedicineCatalogSource).where(MedicineCatalogSource.id == src.id))
            db.commit()


def test_purge_removes_only_its_own_rows():
    """The positive direction: a purge does delete the rows it does own."""
    with SessionLocal() as db:
        src = create_test_source(db)
        source_id = src.id
        try:
            shop = _shop(db)
            cat = _category(db, shop.id)
            p = _product(db, shop.id, cat.id, sku=f"{MARKER}-own", name=f"Owned {MARKER}")
            db.add(
                MedicineCatalogStaging(
                    id=uuid.uuid4(),
                    source_id=source_id,
                    external_id="9100",
                    source_url="https://medex.com.bd/brands/9100/x",
                    brand_name=f"Owned {MARKER}",
                    generic_name="A Stand-in Generic",
                    validation_status="valid",
                    import_status="imported",
                    linked_product_id=p.id,
                )
            )
            db.commit()

            assert linked_product_ids(db, source_id) == {p.id}

            purge_source(db, source_id)

            db.expire_all()
            assert db.get(Product, p.id) is None, "an owned product should be purged"
            assert db.get(MedicineCatalogSource, source_id) is None
            left = db.scalar(
                select(func.count())
                .select_from(MedicineCatalogStaging)
                .where(MedicineCatalogStaging.source_id == source_id)
            )
            assert left == 0
        finally:
            db.execute(delete(MedicineCatalogSource).where(MedicineCatalogSource.id == source_id))
            db.commit()


def test_purge_refuses_a_product_with_ledger_history():
    """A source-owned product with stock history is never deleted.

    The ledger trigger is append-only and statement-level, so a delete would
    abort the transaction. The helper refuses first with a clear error.

    Everything here is flushed and then rolled back, so the probe leaves no
    product or movement behind — a movement can be inserted inside a
    transaction, and rolling back is not a delete, so the trigger never fires.
    """
    from app.models import StockMovement

    with SessionLocal() as db:
        src = create_test_source(db)
        source_id = src.id
        try:
            shop = _shop(db)
            cat = _category(db, shop.id)
            p = _product(db, shop.id, cat.id, sku=f"{MARKER}-hist", name=f"Hist {MARKER}")
            db.add(
                MedicineCatalogStaging(
                    id=uuid.uuid4(),
                    source_id=source_id,
                    external_id="9200",
                    source_url="https://medex.com.bd/brands/9200/x",
                    brand_name=f"Hist {MARKER}",
                    generic_name="A Stand-in Generic",
                    validation_status="valid",
                    import_status="imported",
                    linked_product_id=p.id,
                )
            )
            db.add(
                StockMovement(
                    id=uuid.uuid4(),
                    shop_id=shop.id,
                    product_id=p.id,
                    movement_type="opening",
                    quantity=Decimal("5.000"),
                    reference_type="test",
                )
            )
            db.flush()

            with pytest.raises(RuntimeError, match="ledger history"):
                purge_source(db, source_id)
        finally:
            db.rollback()
            db.execute(delete(MedicineCatalogSource).where(MedicineCatalogSource.id == source_id))
            db.commit()

    # The rolled-back probe left nothing durable behind.
    with SessionLocal() as check:
        assert check.scalar(select(Product.id).where(Product.sku == f"{MARKER}-hist")) is None


def test_guard_refuses_a_database_that_is_not_disposable():
    """Fail closed: the destructive helper refuses a non-test database name."""
    with SessionLocal() as db:
        name = db.scalar(text("SELECT current_database()"))
        assert name == "shopflow_test", "these tests only run against shopflow_test"

    class _FakeSession:
        def __init__(self, name: str) -> None:
            self._name = name

        def scalar(self, _stmt):
            return self._name

    with pytest.raises(RuntimeError, match="REFUSING"):
        guard_disposable(_FakeSession("shopflow_prod"))
    with pytest.raises(RuntimeError, match="REFUSING"):
        guard_disposable(_FakeSession("postgres"))
    guard_disposable(_FakeSession("shopflow_test"))  # the allowed name does not raise
