"""MedEx staging / approval tests — shopflow_test only.

The live scraper was removed; the catalog is populated offline via the
dataset importer. These tests exercise the surviving pipeline — the real
``medicine_catalog_*`` tables, staging upserts, deduplication, matching, and
the zero-stock product-creation path — proving it never touches stock or
ledgers. ``MedicineDetail`` records are built directly rather than parsed
from scraped HTML.

Isolation: every fixture is staged under a run-scoped source (see
``tests/medex_isolation.py``) and cleaned up by owner id. These tests
deliberately do **not** delete by ``MED-%`` SKU prefix — on a production-shaped
database that prefix matches the entire imported catalog.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from tests.medex_isolation import create_test_source, purge_source, stage

from app.api.deps import Principal
from app.core.errors import ConflictError
from app.db.session import SessionLocal
from app.integrations.medex.approver import approve_staging, reject_staging, set_match_status
from app.integrations.medex.repository import (
    find_match_candidates,
    list_staging,
    staging_stats,
)
from app.models import (
    MedicineCatalogSource,
    MedicineCatalogStaging,
    Product,
    Shop,
    StockMovement,
    User,
)

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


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


@pytest.fixture
def source() -> MedicineCatalogSource:
    """A run-scoped source; only rows owned by it are ever created or deleted."""
    with SessionLocal() as db:
        src = create_test_source(db)
        source_id = src.id
        try:
            yield src
        finally:
            purge_source(db, source_id)


@pytest.fixture
def isolated_shop() -> Iterator[Shop]:
    """A throwaway shop, so a match scan sees only this test's products.

    ``find_match_candidates`` loads at most 5,000 medicines from the shop
    before comparing keys. On a production-shaped catalog (21k medicines) a
    product created by the test can fall outside that window, so candidate
    matching would silently find nothing. Scoping to an empty shop keeps the
    test about matching semantics rather than about the window.
    """
    from sqlalchemy import delete
    from tests.medex_isolation import guard_disposable

    from app.models import Role, User

    with SessionLocal() as db:
        guard_disposable(db)
        shop = Shop(
            id=uuid.uuid4(),
            name_en="MedEx match shop",
            name_bn="MedEx match shop",
            slug=f"medex-match-{uuid.uuid4().hex[:10]}",
        )
        db.add(shop)
        db.flush()
        role = Role(
            id=uuid.uuid4(),
            shop_id=shop.id,
            code="owner",
            name_en="Owner",
            name_bn="Owner",
            permissions=list({"catalog:read", "catalog:write", "sales:write", "inventory:write"}),
            is_system=True,
        )
        db.add(role)
        db.flush()
        user = User(
            id=uuid.uuid4(),
            shop_id=shop.id,
            role_id=role.id,
            name="Owner",
            email=f"owner-{uuid.uuid4().hex[:8]}@shopflow.test",
            password_hash="x",
        )
        db.add(user)
        db.commit()
        shop_id = shop.id
        try:
            yield shop
        finally:
            # Delete the products this shop owns (zero-stock, never sold, so no
            # ledger rows reference them).
            db.execute(
                delete(Product).where(
                    Product.shop_id == shop_id,
                    Product.id.notin_(
                        select(StockMovement.product_id).where(StockMovement.shop_id == shop_id)
                    ),
                )
            )
            # Then deactivate only. Deleting a shop cascades into the
            # statement-level append-only ledger trigger, and deleting a user
            # nulls loyalty_transactions.created_by, which that trigger also
            # rejects. A renamed, deactivated shop is inert and obvious.
            db.execute(
                text(
                    "UPDATE users SET is_active = false, "
                    "email = 'deactivated-' || :sfx || '-' || email "
                    "WHERE shop_id = :sid"
                ),
                {"sid": shop_id, "sfx": uuid.uuid4().hex[:8]},
            )
            db.execute(
                text(
                    "UPDATE shops SET is_active = false, "
                    "slug = 'deactivated-' || :sfx || '-' || slug "
                    "WHERE id = :sid"
                ),
                {"sid": shop_id, "sfx": uuid.uuid4().hex[:8]},
            )
            db.commit()


def _stage(db, src, external_id: str, **over):
    return stage(db, src, external_id, **over)


# --- Staging / dedup ----------------------------------------------------------
# External ids here are test-owned: they live under the run-scoped source, so
# they cannot collide with — or overwrite — the real catalog's staged rows.


def test_staging_insert_and_idempotent_update(actor, source):
    with SessionLocal() as db:
        row, action = _stage(db, source, "13582")
        assert action in {"inserted", "updated", "unchanged"}
        assert row.external_id == "13582"
        assert row.validation_status == "valid"
        db.commit()

        # Re-stage same medicine -> same row, still exactly one record for it.
        row2, _action2 = _stage(db, source, "13582")
        assert row2.id == row.id
        db.commit()

        n = db.scalar(
            select(func.count())
            .select_from(MedicineCatalogStaging)
            .where(
                MedicineCatalogStaging.source_id == source.id,
                MedicineCatalogStaging.external_id == "13582",
            )
        )
        assert n == 1


def test_staging_uniqueness_external_id(actor, source):
    with SessionLocal() as db:
        _stage(db, source, "6171")
        _stage(db, source, "6171")
        db.commit()
        n = db.scalar(
            select(func.count())
            .select_from(MedicineCatalogStaging)
            .where(
                MedicineCatalogStaging.source_id == source.id,
                MedicineCatalogStaging.external_id == "6171",
            )
        )
        assert n == 1


def test_staging_search_and_filters(actor, source):
    with SessionLocal() as db:
        _stage(db, source, "13582")
        _stage(db, source, "6171", generic_name="Omeprazole")
        _stage(db, source, "38307", unit_price=None, generic_name="Test Generic")
        db.commit()
        rows, total = list_staging(db, source.id, q="cefixime")
        assert total == 0  # cefixime is not among these three
        rows, total = list_staging(db, source.id, generic="Thiamine Hydrochloride")
        assert total >= 1 and all(r.generic_name == "Thiamine Hydrochloride" for r in rows)
        rows, total = list_staging(db, source.id, q="a-b1")
        assert total >= 1 and any(r.brand_name == "A-B1" for r in rows)
        stats = staging_stats(db, source.id)
        assert stats["total"] >= 3
        assert stats["missing_price"] >= 1


# --- Matching / approval ------------------------------------------------------


def test_zero_stock_product_on_approve(actor, source):
    with SessionLocal() as db:
        row, _ = _stage(db, source, "88002")
        db.commit()
        before_moves = db.scalar(select(func.count(StockMovement.id)))
        approved = approve_staging(db, actor, row.id, selling_price=Decimal("1.00"))
        db.commit()
        assert approved.import_status == "imported"
        product = db.get(Product, approved.linked_product_id)
        assert product is not None
        assert product.stock_on_hand == 0  # zero initial stock, always
        assert product.is_medicine is True
        assert product.medicine.generic_name == "Thiamine Hydrochloride"
        # reference price kept as MRP, sellable price is the explicit one
        assert product.medicine.mrp == Decimal("0.86")
        # no stock movement was created by the import
        after_moves = db.scalar(select(func.count(StockMovement.id)))
        assert after_moves == before_moves


def test_approve_twice_blocked(actor, source):
    with SessionLocal() as db:
        row, _ = _stage(db, source, "88003", dosage_form="Capsule", generic_name="Cloxacillin")
        db.commit()
        approve_staging(db, actor, row.id)
        db.commit()
        with pytest.raises(ConflictError):
            approve_staging(db, actor, row.id)


def test_match_and_confirm(actor, source, isolated_shop):
    """Create a real product first, then stage a duplicate -> match + confirm."""
    shop_id = isolated_shop.id
    scoped = Principal(
        user_id=actor.user_id,
        shop_id=shop_id,
        name=actor.name,
        email=actor.email,
        role_code="owner",
        permissions=frozenset({"catalog:read", "catalog:write", "sales:write"}),
    )
    with SessionLocal() as db:
        # stage + approve -> creates a real product in the isolated shop
        row, _ = _stage(db, source, "88001")
        db.commit()
        approved = approve_staging(db, scoped, row.id)
        product_id = approved.linked_product_id
        db.commit()

        # Stage a DIFFERENT staging row for the same medicine identity by
        # pointing at a new external_id with same brand/form/mfr.
        duprow, _ = _stage(db, source, "99999")
        db.commit()
        cands = find_match_candidates(db, shop_id, duprow)
        db.commit()
        assert cands, "expected at least one match candidate"
        target = next(c for c in cands if c.product_id == product_id)
        # confirm the match to the product we created
        m = set_match_status(db, scoped, target.id, confirm=True)
        db.commit()
        assert m.status == "confirmed"
        assert db.get(MedicineCatalogStaging, duprow.id).linked_product_id == product_id


def test_reject_staging(actor, source):
    with SessionLocal() as db:
        row, _ = _stage(db, source, "4006", dosage_form="Syrup")
        db.commit()
        r = reject_staging(db, actor, row.id)
        assert r.import_status == "rejected"


def test_unauthorized_import_blocked(shop, source):
    """A cashier-like principal (no catalog:write) cannot approve."""
    with SessionLocal() as db:
        row, _ = _stage(db, source, "13582")
        db.commit()
        cashier = Principal(
            user_id=uuid4(),
            shop_id=shop.id,
            name="c",
            email="c@x",
            role_code="cashier",
            permissions=frozenset({"catalog:read"}),
        )
        with pytest.raises(HTTPException):
            approve_staging(db, cashier, row.id)


def test_content_hash_update_records_sync_history(actor, source):
    """Re-staging with a changed detail updates the row + writes a
    MedicineCatalogSyncHistory entry for the changed tracked field."""
    from app.models import MedicineCatalogSyncHistory

    with SessionLocal() as db:
        row, _ = _stage(db, source, "88004")
        db.commit()
        # mutate a tracked field and re-stage
        row2, action = _stage(
            db, source, "88004", brand_name="A-B1 Renamed", content_hash="deadbeef" * 8
        )
        db.commit()
        assert row2.id == row.id and action == "updated"
        hist = db.scalars(
            select(MedicineCatalogSyncHistory).where(
                MedicineCatalogSyncHistory.staging_id == row.id
            )
        ).all()
        assert any(h.field == "brand_name" for h in hist)


def test_staging_malformed_detail_flags_warning(actor, source):
    """A detail missing required fields stages as warning/invalid, flagged —
    rather than crashing the importer."""
    with SessionLocal() as db:
        row, _ = _stage(db, source, "88099", brand_name=None, generic_name=None)
        db.commit()
        assert row.external_id == "88099"
        assert row.validation_status in {"warning", "invalid"}
        assert row.parse_warnings  # something was flagged


def test_existing_catalog_untouched_by_staging(actor, source):
    """Staging a batch of medicines changes no products, prices, stock, or
    batches — the staging area is inert until owner approval."""
    from app.models import MedicineBatch, ProductUnit

    with SessionLocal() as db:
        before_products = db.scalar(select(func.count(Product.id)))
        before_units = db.scalar(select(func.count(ProductUnit.id)))
        before_batches = db.scalar(select(func.count(MedicineBatch.id)))
        before_moves = db.scalar(select(func.count(StockMovement.id)))
        _stage(db, source, "88011")
        _stage(db, source, "88012")
        _stage(db, source, "88013")
        _stage(db, source, "88014")
        db.commit()
        assert db.scalar(select(func.count(Product.id))) == before_products
        assert db.scalar(select(func.count(ProductUnit.id))) == before_units
        assert db.scalar(select(func.count(MedicineBatch.id))) == before_batches
        assert db.scalar(select(func.count(StockMovement.id))) == before_moves
