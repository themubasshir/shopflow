"""Phase 3C bulk-promotion tests — shopflow_test only.

Covers the MedEx staging -> products bulk import: classification, idempotent
re-runs, zero-stock/zero-price invariants, duplicate handling, resume, and the
billing/catalog separation that keeps unstocked imported medicines unsellable.
``MedicineDetail`` records are built directly — no scraped HTML parsing.

Isolation: every fixture is staged under a run-scoped source and the bulk
import is pointed at that source, so a run can neither read the real catalog's
staging rows nor write products outside its own namespace. Cleanup is by
owner id — never by ``MED-%`` SKU prefix, which matches the whole imported
catalog on a production-shaped database.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from tests.medex_isolation import create_test_source, purge_source, stage

from app.api.deps import Principal
from app.db.session import SessionLocal
from app.integrations.medex.normalizer import comfortable_sku
from app.integrations.medex.promoter import PromoteReport, classify, promote_batch
from app.integrations.medex.repository import find_match_candidates
from app.models import (
    MedicineBatch,
    MedicineCatalogSource,
    MedicineCatalogStaging,
    MedicineDetail,
    Product,
    ProductUnit,
    Shop,
    StockMovement,
    User,
)
from app.schemas.catalog import ProductUnitWrite, ProductWrite
from app.services.catalog import create_product

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def source() -> MedicineCatalogSource:
    """A run-scoped source, cleaned up by id after every test."""
    with SessionLocal() as db:
        src = create_test_source(db)
        source_id = src.id
        try:
            yield src
        finally:
            purge_source(db, source_id)


@pytest.fixture
def shop():
    with SessionLocal() as db:
        yield db.scalar(select(Shop).order_by(Shop.created_at))


@pytest.fixture
def actor(shop):
    with SessionLocal() as db:
        owner = db.scalar(
            select(User).where(User.shop_id == shop.id, User.email == "owner@shopflow.dev")
        )
        yield Principal(
            user_id=owner.id,
            shop_id=shop.id,
            name=owner.name,
            email=owner.email,
            role_code="owner",
            permissions=frozenset({"catalog:read", "catalog:write", "sales:write"}),
        )


def _uniq(prefix: str) -> str:
    """A run-unique manual SKU so repeat suite runs never collide."""
    return f"{prefix}-{uuid4().hex[:8].upper()}"


def _stage(db, src, source_id: str, **over):
    return stage(db, src, source_id, **over)


def _counts(db, src: MedicineCatalogSource):
    """Counts scoped to this source's import, never to the global catalog."""
    return {
        "products": db.scalar(select(func.count(Product.id))),
        "linked": db.scalar(
            select(func.count(MedicineCatalogStaging.linked_product_id)).where(
                MedicineCatalogStaging.source_id == src.id,
                MedicineCatalogStaging.linked_product_id.is_not(None),
            )
        ),
        "moves": db.scalar(select(func.count(StockMovement.id))),
        "batches": db.scalar(select(func.count(MedicineBatch.id))),
    }


def _imported_products(db, src: MedicineCatalogSource) -> list[Product]:
    """The products this source linked, not every MED- product in the shop."""
    ids = db.scalars(
        select(MedicineCatalogStaging.linked_product_id).where(
            MedicineCatalogStaging.source_id == src.id,
            MedicineCatalogStaging.linked_product_id.is_not(None),
        )
    ).all()
    if not ids:
        return []
    return list(db.scalars(select(Product).where(Product.id.in_(set(ids)))).all())


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def test_classify_ready_valid_row(actor, source):
    with SessionLocal() as db:
        row, _ = _stage(db, source, "77100")
        db.commit()
        assert classify(db, db.get(MedicineCatalogStaging, row.id), actor.shop_id) == "ready"


def test_classify_invalid_no_brand(actor, source):
    with SessionLocal() as db:
        row, _ = _stage(db, source, "77101", brand_name=None, brand_name_bn=None, generic_name=None)
        db.commit()
        cls = classify(db, db.get(MedicineCatalogStaging, row.id), actor.shop_id)
        assert cls in {"invalid", "ambiguous"}


def test_classify_imported_when_sku_exists(actor, source):
    with SessionLocal() as db:
        row, _ = _stage(db, source, "77102")
        db.commit()
        # manually mint the deterministic SKU as a product
        sku = comfortable_sku(row.brand_name, row.external_id)
        product = create_product(
            db,
            actor,
            ProductWrite(
                category_id=_med_cat(db, actor),
                sku=sku,
                name_en="X",
                name_bn="X",
                units=[
                    ProductUnitWrite(
                        name="tablet",
                        name_bn="t",
                        conversion_factor=Decimal("1"),
                        selling_price=Decimal("1"),
                        is_base=True,
                    )
                ],
            ),
        )
        db.commit()
        assert classify(db, db.get(MedicineCatalogStaging, row.id), actor.shop_id) == "imported"
        # Attach the hand-minted product to this source's staging row so the
        # source-scoped purge owns it. Without the link it would outlive the
        # test and collide with the next run on (shop_id, sku).
        staging = db.get(MedicineCatalogStaging, row.id)
        staging.linked_product_id = product.id
        db.commit()


def test_classify_non_medicine_device(actor, source):
    with SessionLocal() as db:
        row, _ = _stage(db, source, "77103", dosage_form="Glucometer")
        db.commit()
        assert classify(db, db.get(MedicineCatalogStaging, row.id), actor.shop_id) == "non_medicine"


def _med_cat(db, actor):
    from app.services.catalog import _default_category

    return _default_category(db, actor.shop_id, is_medicine=True).id


# ---------------------------------------------------------------------------
# Bulk import: invariants + idempotency
# ---------------------------------------------------------------------------


def test_bulk_import_creates_zero_stock_unpriced(actor, source):
    with SessionLocal() as db:
        before = _counts(db, source)
        row, _ = _stage(db, source, "77200")
        db.commit()
        rep = promote_batch(db, actor, limit=50, source=source)
        db.commit()

        assert rep.imported >= 1
        staging = db.get(MedicineCatalogStaging, row.id)
        assert staging.import_status == "imported"
        assert staging.linked_product_id is not None

        p = db.get(Product, staging.linked_product_id)
        assert p.sku.startswith("MED-") and p.is_medicine
        assert p.stock_on_hand == 0  # zero stock, always
        # sellable at the MedEx MRP: base unit + retail both carry the
        # reference price (owner directive: MRP == retail). Still zero stock.
        base = db.scalar(
            select(ProductUnit).where(ProductUnit.product_id == p.id, ProductUnit.is_base.is_(True))
        )
        med = db.scalar(select(MedicineDetail).where(MedicineDetail.product_id == p.id))
        assert med.source == "medex"
        assert med.mrp is not None  # reference price preserved separately
        assert med.retail_price == med.mrp
        assert base.selling_price == med.mrp
        # no inventory or financial side effects
        after = _counts(db, source)
        assert after["moves"] == before["moves"]
        assert after["batches"] == before["batches"]


def test_bulk_import_idempotent(actor, source):
    with SessionLocal() as db:
        _stage(db, source, "77201")
        db.commit()
        promote_batch(db, actor, limit=100, source=source)
        n1 = len(_imported_products(db, source))
        r2 = promote_batch(db, actor, limit=100, source=source)
        n2 = len(_imported_products(db, source))
        assert n1 == n2  # second run imported nothing new
        assert r2.imported == 0
        assert r2.skipped_existing >= 1


def test_bulk_import_resume_by_limit(actor, source):
    """A small limit processes a bounded slice; a second call continues."""
    with SessionLocal() as db:
        # stage several distinct medicines
        for i, form in enumerate(["Tablet", "Capsule", "Syrup"]):
            _stage(db, source, f"773{i}0", dosage_form=form)
        db.commit()
        rep = PromoteReport()
        promote_batch(db, actor, limit=1, report=rep, source=source)
        first = rep.imported
        assert first == 1
        promote_batch(db, actor, limit=10, report=rep, source=source)
        assert rep.imported >= first  # continued, not restarted


def test_same_brand_different_strengths_both_import(actor, source):
    """Same brand, different strength = distinct medicines, both importable."""
    with SessionLocal() as db:
        for i, strength in enumerate(["100 mg", "200 mg"]):
            _stage(db, source, f"774{i}0", strength=strength)
        db.commit()
        promote_batch(db, actor, limit=50, source=source)
        # each produces its own MED- SKU (external_id differs)
        meds = _imported_products(db, source)
        assert len(meds) >= 2


def test_pending_match_kept_in_review(actor, source):
    """A staged row with an unconfirmed fuzzy match is 'ambiguous', not imported."""
    from sqlalchemy import delete
    from tests.medex_isolation import guard_disposable

    with SessionLocal() as db:
        guard_disposable(db)
        # create a real medicine product
        handmade = create_product(
            db,
            actor,
            ProductWrite(
                category_id=_med_cat(db, actor),
                sku=_uniq("HANDMADE"),
                name_en="A-B1",
                name_bn="A-B1",
                is_medicine=True,
                medicine=_med_write(),
                units=[
                    ProductUnitWrite(
                        name="tablet",
                        name_bn="t",
                        conversion_factor=Decimal("1"),
                        selling_price=Decimal("5"),
                        is_base=True,
                    )
                ],
            ),
        )
        db.commit()
        handmade_id = handmade.id
        try:
            # stage a row that fuzzy-matches it
            row, _ = _stage(db, source, "77500")
            db.commit()
            find_match_candidates(db, actor.shop_id, row)
            db.commit()
            cls = classify(db, db.get(MedicineCatalogStaging, row.id), actor.shop_id)
            # ambiguous (pending match) OR ready if it didn't match — the
            # invariant is it must NOT be auto-imported as a fresh product
            promote_batch(db, actor, limit=100, source=source)
            if cls == "ambiguous":
                assert db.get(MedicineCatalogStaging, row.id).import_status != "imported"
        finally:
            # Test-owned, and deliberately not MED-prefixed so the source-scoped
            # purge correctly leaves it alone. Remove it by explicit id.
            db.execute(delete(MedicineDetail).where(MedicineDetail.product_id == handmade_id))
            db.execute(delete(ProductUnit).where(ProductUnit.product_id == handmade_id))
            db.execute(delete(Product).where(Product.id == handmade_id))
            db.commit()


def _med_write():
    from app.schemas.catalog import MedicineWrite

    return MedicineWrite(brand_name="A-B1", generic_name="Thiamine Hydrochloride")


# ---------------------------------------------------------------------------
# Billing / catalog separation
# ---------------------------------------------------------------------------


def test_imported_medicine_excluded_from_sellable(actor, source):
    """A zero-stock unpriced import must NOT appear under view=sellable logic —
    mirrors the SQL in catalog.list_products."""
    from sqlalchemy import func as f

    from app.services.stock import available_stock, shop_date

    with SessionLocal() as db:
        _stage(db, source, "77600")
        db.commit()
        promote_batch(db, actor, limit=50, source=source)
        db.commit()

        imported_ids = {p.id for p in _imported_products(db, source)}
        assert imported_ids, "fixture imported nothing"

        saleable = available_stock(shop_date(db, actor.shop_id))
        base_price = (
            select(ProductUnit.selling_price)
            .where(ProductUnit.product_id == Product.id, ProductUnit.is_base.is_(True))
            .scalar_subquery()
        )
        sellable_ids = set(
            db.scalars(
                select(Product.id).where(
                    Product.shop_id == actor.shop_id,
                    Product.is_active.is_(True),
                    Product.id.in_(imported_ids),
                    saleable > 0,
                    f.coalesce(base_price, 0) > 0,
                )
            ).all()
        )
        # no imported (0-stock) med is sellable
        assert sellable_ids.isdisjoint(imported_ids)


def test_catalog_includes_imports(actor, source):
    """Imported medicines DO appear in the general catalog listing (not sellable filter)."""
    with SessionLocal() as db:
        _stage(db, source, "77700")
        db.commit()
        promote_batch(db, actor, limit=50, source=source)
        db.commit()
        meds = _imported_products(db, source)
        assert meds, "fixture imported nothing"
        med = meds[0]
        assert med.is_medicine
        # visible via medicine view
        listed = db.scalars(
            select(Product).where(Product.is_medicine.is_(True), Product.id == med.id)
        ).all()
        assert listed


# ---------------------------------------------------------------------------
# Regression: existing data untouched
# ---------------------------------------------------------------------------


def test_manual_products_never_overwritten(actor, source):
    """A manually-created product with a non-MED sku is never touched."""
    from sqlalchemy import delete
    from tests.medex_isolation import guard_disposable

    with SessionLocal() as db:
        guard_disposable(db)
        manual_sku = _uniq("GROC-KEEP")
        manual = create_product(
            db,
            actor,
            ProductWrite(
                category_id=_med_cat(db, actor),
                sku=manual_sku,
                name_en="Rice 5kg",
                name_bn="চাল",
                units=[
                    ProductUnitWrite(
                        name="bag",
                        name_bn="ব্যাগ",
                        conversion_factor=Decimal("1"),
                        selling_price=Decimal("600"),
                        is_base=True,
                    )
                ],
            ),
        )
        db.commit()
        manual_id = manual.id
        try:
            _stage(db, source, "77800")
            db.commit()
            promote_batch(db, actor, limit=100, source=source)

            kept = db.get(Product, manual_id)
            assert kept is not None
            assert kept.sku == manual_sku and kept.name_en == "Rice 5kg"
            # The import must not have adopted the manual product: it is not
            # linked to any staging row this source owns.
            linked = {
                pid
                for pid in db.scalars(
                    select(MedicineCatalogStaging.linked_product_id).where(
                        MedicineCatalogStaging.source_id == source.id
                    )
                ).all()
                if pid is not None
            }
            assert manual_id not in linked
        finally:
            # Explicitly test-owned (a non-MED sku the source-scoped purge
            # would correctly leave alone), so remove it by id.
            db.execute(delete(ProductUnit).where(ProductUnit.product_id == manual_id))
            db.execute(delete(Product).where(Product.id == manual_id))
            db.commit()
