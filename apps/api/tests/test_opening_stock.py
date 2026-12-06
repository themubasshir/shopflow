"""Phase 4C: opening inventory, stock counts, bulk import, catalog search, RBAC.

Runs against the isolated ``shopflow_test`` database. Every product created here
is deactivated at teardown so other modules keep a clean catalog. Stock
assertions compare the physical projection against the append-only ledger,
because that identity is the whole point of routing opening stock through
``post_stock``.
"""

from __future__ import annotations

import io
import uuid
from datetime import date
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from app.api.deps import Principal
from app.core.errors import ConflictError, ValidationError
from app.db.session import SessionLocal
from app.main import app
from app.models import (
    AuditLog,
    Category,
    MedicineBatch,
    MedicineDetail,
    Product,
    ProductUnit,
    Purchase,
    Role,
    Shop,
    StockLot,
    StockMovement,
    Supplier,
    SupplierLedger,
    User,
)
from app.schemas.opening_stock import (
    CountCorrectionWrite,
    OpeningBatchLine,
    OpeningImportCommit,
    OpeningImportRow,
    OpeningStockWrite,
)
from app.services import opening_import
from app.services.opening_stock import correct_stock_count, post_opening_stock
from fixtures import post_opening_stock as seed_opening

DEV_PASSWORD = "ShopFlow#Dev123"
FUTURE = date(2030, 1, 1)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def shop() -> Shop:
    with SessionLocal() as db:
        return db.execute(select(Shop).order_by(Shop.created_at)).scalars().first()


@pytest.fixture(scope="module")
def manager(shop) -> Principal:
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == "manager@shopflow.dev")).scalar_one()
        role = db.get(Role, user.role_id)
        return Principal(
            user_id=user.id,
            shop_id=user.shop_id,
            email=user.email,
            name=user.name,
            role_code=role.code,
            permissions=frozenset(role.permissions or []),
        )


@pytest.fixture()
def make_product(shop):
    """Factory for a tracked grocery product with a base unit; deactivated after."""
    created: list[uuid.UUID] = []

    def _make(
        *,
        unit: str = "piece",
        price: str = "50.00",
        tracked: bool = True,
        extra_units: tuple[tuple[str, str], ...] = (),
    ) -> Product:
        with SessionLocal() as db:
            cat = db.execute(
                select(Category).where(Category.shop_id == shop.id, Category.slug == "grocery")
            ).scalar_one()
            product = Product(
                shop_id=shop.id,
                category_id=cat.id,
                sku=f"C4-{uuid.uuid4().hex[:10]}",
                name_en="Opening Test Grocery",
                name_bn="ওপেনিং টেস্ট মুদি",
                unit=unit,
                is_active=True,
                is_stock_tracked=tracked,
                low_stock_threshold=Decimal("5"),
            )
            db.add(product)
            db.flush()
            db.add(
                ProductUnit(
                    product_id=product.id,
                    name=unit,
                    name_bn="একক",
                    conversion_factor=Decimal(1),
                    selling_price=Decimal(price),
                    is_base=True,
                )
            )
            for name, factor in extra_units:
                db.add(
                    ProductUnit(
                        product_id=product.id,
                        name=name,
                        name_bn=name,
                        conversion_factor=Decimal(factor),
                        selling_price=Decimal(price) * Decimal(factor),
                        is_base=False,
                    )
                )
            db.commit()
            created.append(product.id)
        with SessionLocal() as db:
            return db.get(Product, created[-1])

    yield _make
    with SessionLocal() as db:
        for pid in created:
            row = db.get(Product, pid)
            if row is not None:
                row.is_active = False
        db.commit()


@pytest.fixture()
def make_medicine(shop):
    """Factory for a medicine product; deactivated after."""
    created: list[uuid.UUID] = []

    def _make() -> Product:
        with SessionLocal() as db:
            cat = (
                db.execute(
                    select(Category).where(
                        Category.shop_id == shop.id, Category.is_medicine.is_(True)
                    )
                )
                .scalars()
                .first()
            )
            product = Product(
                shop_id=shop.id,
                category_id=cat.id,
                sku=f"C4M-{uuid.uuid4().hex[:10]}",
                name_en="Opening Test Medicine",
                name_bn="ওপেনিং টেস্ট ঔষধ",
                unit="piece",
                is_active=True,
                is_medicine=True,
                low_stock_threshold=Decimal("5"),
            )
            db.add(product)
            db.flush()
            db.add(
                ProductUnit(
                    product_id=product.id,
                    name="piece",
                    name_bn="টি",
                    conversion_factor=Decimal(1),
                    selling_price=Decimal("10.00"),
                    is_base=True,
                )
            )
            db.commit()
            created.append(product.id)
        with SessionLocal() as db:
            return db.get(Product, created[-1])

    yield _make
    with SessionLocal() as db:
        for pid in created:
            row = db.get(Product, pid)
            if row is not None:
                row.is_active = False
        db.commit()


def _ledger(db, product_id: uuid.UUID) -> Decimal:
    return db.scalar(
        select(func.coalesce(func.sum(StockMovement.quantity), 0)).where(
            StockMovement.product_id == product_id
        )
    )


def _line(**over) -> OpeningBatchLine:
    base = {
        "batch_number": f"B{uuid.uuid4().hex[:6].upper()}",
        "expiry_date": FUTURE,
        "quantity": Decimal("20"),
        "unit_cost": Decimal("12.50"),
    }
    base.update(over)
    return OpeningBatchLine(**base)


# ---------------------------------------------------------------------------
# Opening stock — core behaviour
# ---------------------------------------------------------------------------


def test_opening_stock_posts_ledger_and_preserves_supplier_debt(shop, manager, make_product):
    product = make_product()
    with SessionLocal() as db:
        suppliers_before = db.scalar(select(func.count()).select_from(Supplier))
        purchases_before = db.scalar(select(func.count()).select_from(Purchase))
        ledger_before = db.scalar(select(func.count()).select_from(SupplierLedger))

        result = post_opening_stock(
            db,
            manager,
            OpeningStockWrite(
                product_id=product.id,
                quantity=Decimal("24"),
                unit_cost=Decimal("180.00"),
                reason="Physical shelf count at go-live",
            ),
            str(uuid.uuid4()),
        )
        assert result.quantity_on_hand == Decimal("24")
        assert result.available == Decimal("24")
        assert result.value == Decimal("4320.00")
        assert result.unvalued_quantity == Decimal("0")
        assert result.movement_type == "opening"

        # Opening inventory is NOT a purchase: no supplier, purchase or debt.
        assert db.scalar(select(func.count()).select_from(Supplier)) == suppliers_before
        assert db.scalar(select(func.count()).select_from(Purchase)) == purchases_before
        assert db.scalar(select(func.count()).select_from(SupplierLedger)) == ledger_before

        movement = db.scalar(select(StockMovement).where(StockMovement.product_id == product.id))
        assert movement.movement_type == "opening"
        assert movement.reference_type == "opening"
        assert movement.created_by == manager.user_id

        audit = db.scalar(
            select(AuditLog).where(
                AuditLog.entity_id == product.id, AuditLog.action == "stock.opening"
            )
        )
        assert audit is not None and audit.actor_user_id == manager.user_id


def test_opening_stock_is_idempotent_per_key(shop, manager, make_product):
    product = make_product()
    key = str(uuid.uuid4())
    body = OpeningStockWrite(
        product_id=product.id, quantity=Decimal("10"), reason="Idempotent opening"
    )
    with SessionLocal() as db:
        first = post_opening_stock(db, manager, body, key)
    with SessionLocal() as db:
        second = post_opening_stock(db, manager, body, key)
        assert second.quantity_on_hand == first.quantity_on_hand == Decimal("10")
        assert _ledger(db, product.id) == Decimal("10")


def test_opening_stock_rejects_conflicting_idempotency_body(shop, manager, make_product):
    product = make_product()
    key = str(uuid.uuid4())
    with SessionLocal() as db:
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(product_id=product.id, quantity=Decimal("5"), reason="First"),
            key,
        )
    with SessionLocal() as db, pytest.raises(Exception, match="different request"):
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(product_id=product.id, quantity=Decimal("9"), reason="Second"),
            key,
        )


def test_opening_stock_rejects_fraction_of_a_discrete_unit(shop, manager, make_product):
    product = make_product(unit="piece")
    with SessionLocal() as db, pytest.raises(ValidationError, match="whole base-unit"):
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(
                product_id=product.id, quantity=Decimal("2.5"), reason="Half a piece"
            ),
            str(uuid.uuid4()),
        )


def test_opening_stock_accepts_three_decimal_kilograms(shop, manager, make_product):
    product = make_product(unit="kg")
    with SessionLocal() as db:
        result = post_opening_stock(
            db,
            manager,
            OpeningStockWrite(
                product_id=product.id, quantity=Decimal("0.250"), reason="250 grams of rice"
            ),
            str(uuid.uuid4()),
        )
        assert result.quantity_on_hand == Decimal("0.250")
        assert _ledger(db, product.id) == Decimal("0.250")


def test_untracked_loose_product_cannot_receive_opening_stock(shop, manager, make_product):
    product = make_product(tracked=False)
    with SessionLocal() as db, pytest.raises(ValidationError, match="Untracked"):
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(product_id=product.id, quantity=Decimal("5"), reason="Should fail"),
            str(uuid.uuid4()),
        )


def test_opening_stock_without_cost_is_reported_as_unvalued(shop, manager, make_product):
    product = make_product()
    with SessionLocal() as db:
        result = post_opening_stock(
            db,
            manager,
            OpeningStockWrite(product_id=product.id, quantity=Decimal("7"), reason="Unknown cost"),
            str(uuid.uuid4()),
        )
        assert result.unvalued_quantity == Decimal("7")
        assert result.value == Decimal("0")
        lot = db.scalar(select(StockLot).where(StockLot.product_id == product.id))
        assert lot is not None and lot.cost_amount is None


# ---------------------------------------------------------------------------
# Opening stock — medicine batches
# ---------------------------------------------------------------------------


def test_medicine_opening_creates_batches_and_orders_by_expiry(shop, manager, make_medicine):
    product = make_medicine()
    near = _line(batch_number="FEFO-NEAR", expiry_date=date(2027, 1, 1))
    far = _line(batch_number="FEFO-FAR", expiry_date=date(2029, 1, 1))
    with SessionLocal() as db:
        result = post_opening_stock(
            db,
            manager,
            OpeningStockWrite(
                product_id=product.id, batches=[far, near], reason="Opening pharmacy stock"
            ),
            str(uuid.uuid4()),
        )
        assert result.quantity_on_hand == Decimal("40")
        assert [b.batch_number for b in result.batches] == ["FEFO-NEAR", "FEFO-FAR"]
        batches = db.scalars(
            select(MedicineBatch).where(MedicineBatch.product_id == product.id)
        ).all()
        assert {b.batch_number for b in batches} == {"FEFO-NEAR", "FEFO-FAR"}
        assert all(b.quantity_on_hand == Decimal("20") for b in batches)
        assert all(b.purchase_cost == Decimal("12.50") for b in batches)
        assert all(b.supplier_id is None for b in batches)
        assert _ledger(db, product.id) == Decimal("40")


def test_medicine_opening_rejects_duplicate_batch_in_one_request(shop, manager, make_medicine):
    product = make_medicine()
    line = _line(batch_number="DUP-1")
    duplicate = _line(batch_number="dup-1")
    with SessionLocal() as db, pytest.raises(ConflictError, match="Duplicate batch"):
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(product_id=product.id, batches=[line, duplicate], reason="Two lines"),
            str(uuid.uuid4()),
        )


def test_medicine_opening_rejects_conflicting_expiry_for_existing_batch(
    shop, manager, make_medicine
):
    product = make_medicine()
    with SessionLocal() as db:
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(
                product_id=product.id,
                batches=[_line(batch_number="CONFLICT", expiry_date=date(2030, 1, 1))],
                reason="First import",
            ),
            str(uuid.uuid4()),
        )
    with SessionLocal() as db, pytest.raises(ConflictError, match="conflicting details"):
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(
                product_id=product.id,
                batches=[_line(batch_number="CONFLICT", expiry_date=date(2031, 1, 1))],
                reason="Different expiry",
            ),
            str(uuid.uuid4()),
        )


def test_medicine_opening_rejects_expired_batch(shop, manager, make_medicine):
    product = make_medicine()
    with SessionLocal() as db, pytest.raises(ValidationError, match="expired batch"):
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(
                product_id=product.id,
                batches=[_line(expiry_date=date(2000, 1, 1))],
                reason="Already expired",
            ),
            str(uuid.uuid4()),
        )


def test_medicine_opening_requires_a_batch(shop, manager, make_medicine):
    product = make_medicine()
    with SessionLocal() as db, pytest.raises(ValidationError, match="at least one batch"):
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(product_id=product.id, quantity=Decimal("5"), reason="No batch"),
            str(uuid.uuid4()),
        )


# ---------------------------------------------------------------------------
# Stock count correction
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_count_and_opening_endpoints_return_the_shapes_the_dialog_reads(shop, make_product):
    """Pin the two HTTP response shapes the Manage Stock dialog consumes.

    The dialog renders `result.batches.length` after either save. `/inventory/counts`
    returns a `StockValue` with no `batches` field, so a client that treats the two
    responses as interchangeable crashes after a successful count (it did). Only an
    HTTP test can catch that, because both services return valid Python objects.
    """
    product = make_product()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "manager@shopflow.dev", "password": DEV_PASSWORD},
        )
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}

        opening = await client.post(
            "/api/v1/inventory/opening",
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "product_id": str(product.id),
                "quantity": "12",
                "reason": "Shape check opening",
            },
        )
        assert opening.status_code == 201, opening.text()
        opened = opening.json()
        assert opened["batches"] == []  # a non-medicine carries no batches
        assert Decimal(opened["quantity_on_hand"]) == Decimal("12")

        count = await client.post(
            "/api/v1/inventory/counts",
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "product_id": str(product.id),
                "counted_quantity": "11",
                "reason": "Shape check count",
            },
        )
        assert count.status_code == 200, count.text()
        counted = count.json()
        assert "batches" not in counted, (
            "counts returns StockValue; the client must not assume batches"
        )
        assert Decimal(counted["quantity_on_hand"]) == Decimal("11")
        assert Decimal(counted["ledger_quantity"]) == Decimal("11")


def test_count_correction_posts_delta_and_audits_before_after(shop, manager, make_product):
    product = make_product()
    with SessionLocal() as db:
        seed_opening(db, product)
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(product_id=product.id, quantity=Decimal("30"), reason="Start"),
            str(uuid.uuid4()),
        )
    with SessionLocal() as db:
        result = correct_stock_count(
            db,
            manager,
            CountCorrectionWrite(
                product_id=product.id,
                counted_quantity=Decimal("27"),
                reason="Physical count found 3 missing",
            ),
            str(uuid.uuid4()),
        )
        assert result.quantity_on_hand == Decimal("27")
        assert result.ledger_quantity == Decimal("27")
        audit = db.scalar(
            select(AuditLog).where(
                AuditLog.entity_id == product.id, AuditLog.action == "stock.count"
            )
        )
        assert Decimal(audit.after["before"]) == Decimal("30")
        assert Decimal(audit.after["counted"]) == Decimal("27")
        assert Decimal(audit.after["delta"]) == Decimal("-3")
        assert audit.actor_user_id == manager.user_id


def test_count_correction_can_raise_stock_to_the_counted_value(shop, manager, make_product):
    product = make_product()
    with SessionLocal() as db:
        seed_opening(db, product)
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(product_id=product.id, quantity=Decimal("5"), reason="Start"),
            str(uuid.uuid4()),
        )
    with SessionLocal() as db:
        result = correct_stock_count(
            db,
            manager,
            CountCorrectionWrite(
                product_id=product.id, counted_quantity=Decimal("8"), reason="Found extra"
            ),
            str(uuid.uuid4()),
        )
        assert result.quantity_on_hand == Decimal("8")
        assert _ledger(db, product.id) == Decimal("8")


def test_count_correction_rejects_untracked_product(shop, manager, make_product):
    product = make_product(tracked=False)
    with SessionLocal() as db, pytest.raises(ValidationError, match="Untracked"):
        correct_stock_count(
            db,
            manager,
            CountCorrectionWrite(
                product_id=product.id, counted_quantity=Decimal("1"), reason="Nope"
            ),
            str(uuid.uuid4()),
        )


# ---------------------------------------------------------------------------
# Bulk import
# ---------------------------------------------------------------------------


def _xlsx(rows: list[list[str]], headers: list[str] | None = None) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    sheet = wb.active
    sheet.append(headers or list(opening_import.TEMPLATE_COLUMNS))
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def test_template_is_a_valid_xlsx_with_instructions():
    raw = opening_import.build_template()
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(raw))
    assert "Opening Stock" in wb.sheetnames
    assert "Instructions" in wb.sheetnames
    header = [c.value for c in wb["Opening Stock"][1]]
    assert header[:3] == ["sku", "quantity", "unit"]


def test_preview_classifies_valid_invalid_duplicate_and_conflict(
    shop, manager, make_product, make_medicine
):
    grocery = make_product(unit="kg")
    medicine = make_medicine()
    with SessionLocal() as db:
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(
                product_id=medicine.id,
                batches=[
                    OpeningBatchLine(
                        batch_number="PRE-EXISTING", expiry_date=FUTURE, quantity=Decimal("5")
                    )
                ],
                reason="Seed a batch",
            ),
            str(uuid.uuid4()),
        )

    headers = ["sku", "quantity", "unit", "batch_number", "expiry_date"]
    rows = [
        [grocery.sku, "250", "gram", "", ""],
        [grocery.sku, "500", "gram", "", ""],
        ["DOES-NOT-EXIST", "3", "piece", "", ""],
        [medicine.sku, "5", "piece", "PRE-EXISTING", "2031-01-01"],
    ]
    with SessionLocal() as db:
        preview = opening_import.preview_import(db, manager, "opening.xlsx", _xlsx(rows, headers))
    assert [row.status for row in preview.rows] == ["valid", "duplicate", "invalid", "conflict"]
    assert preview.can_commit is False
    assert preview.rows[0].base_unit == "kg"
    assert preview.rows[0].base_quantity == Decimal("0.250")


def test_preview_can_commit_only_when_clean(shop, manager, make_product):
    product = make_product()
    rows = [[product.sku, "12", "piece", "", ""]]
    headers = ["sku", "quantity", "unit", "batch_number", "expiry_date"]
    with SessionLocal() as db:
        preview = opening_import.preview_import(db, manager, "clean.xlsx", _xlsx(rows, headers))
    assert preview.can_commit is True
    assert preview.valid_count == 1


def test_commit_posts_every_row_and_is_idempotent(shop, manager, make_product):
    first = make_product()
    second = make_product(unit="kg")
    rows = [
        OpeningImportRow(row=2, sku=first.sku, quantity=Decimal("15"), input_unit="piece"),
        OpeningImportRow(row=3, sku=second.sku, quantity=Decimal("2.5"), input_unit="kg"),
    ]
    key = str(uuid.uuid4())
    with SessionLocal() as db:
        report = opening_import.commit_import(
            db, manager, OpeningImportCommit(filename="bulk.xlsx", rows=rows), key
        )
        assert report.posted == 2
        assert report.errors == 0
        assert _ledger(db, first.id) == Decimal("15")
        assert _ledger(db, second.id) == Decimal("2.5")
    with SessionLocal() as db:
        replay = opening_import.commit_import(
            db, manager, OpeningImportCommit(filename="bulk.xlsx", rows=rows), key
        )
        assert replay.posted == 2
        assert _ledger(db, first.id) == Decimal("15")


def test_commit_rejects_whole_file_when_one_row_is_bad(shop, manager, make_product):
    good = make_product()
    rows = [
        OpeningImportRow(row=2, sku=good.sku, quantity=Decimal("15")),
        OpeningImportRow(row=3, sku="NO-SUCH-SKU", quantity=Decimal("1")),
    ]
    with SessionLocal() as db, pytest.raises(ValidationError, match="Import rejected"):
        opening_import.commit_import(
            db, manager, OpeningImportCommit(filename="mixed.xlsx", rows=rows), str(uuid.uuid4())
        )
    with SessionLocal() as db:
        assert _ledger(db, good.id) == Decimal("0")


def test_commit_refuses_product_that_already_has_stock(shop, manager, make_product):
    """A second opening for the same product is a conflict, not a sum.

    Opening inventory is a go-live event; correcting an existing count belongs
    in a stock count, which records before/after in the audit trail.
    """
    product = make_product()
    with SessionLocal() as db:
        seed_opening(db, product)
        post_opening_stock(
            db,
            manager,
            OpeningStockWrite(product_id=product.id, quantity=Decimal("10"), reason="Go-live"),
            str(uuid.uuid4()),
        )
    rows = [OpeningImportRow(row=2, sku=product.sku, quantity=Decimal("4"))]
    with SessionLocal() as db, pytest.raises(ValidationError, match="Import rejected"):
        opening_import.commit_import(
            db, manager, OpeningImportCommit(filename="again.xlsx", rows=rows), str(uuid.uuid4())
        )
    with SessionLocal() as db:
        preview = opening_import.preview_import(
            db, manager, "again.xlsx", _xlsx([[product.sku, "4", "piece", "", ""]])
        )
    assert preview.rows[0].status == "conflict"
    assert preview.can_commit is False


def test_import_converts_pack_and_carton_units(shop, manager, make_product):
    """A pack of 12 and a carton of 144 convert through the product's own units."""
    product = make_product(unit="piece", extra_units=(("pack", "12"), ("carton", "144")))
    headers = ["sku", "quantity", "unit", "batch_number", "expiry_date"]
    rows = [[product.sku, "2", "carton", "", ""]]
    with SessionLocal() as db:
        preview = opening_import.preview_import(db, manager, "pack.xlsx", _xlsx(rows, headers))
        assert preview.rows[0].status == "valid"
        assert preview.rows[0].base_quantity == Decimal("288")
        report = opening_import.commit_import(
            db,
            manager,
            OpeningImportCommit(
                filename="pack.xlsx",
                rows=[
                    OpeningImportRow(
                        row=2, sku=product.sku, quantity=Decimal("2"), input_unit="carton"
                    )
                ],
            ),
            str(uuid.uuid4()),
        )
        assert report.posted == 1
        assert _ledger(db, product.id) == Decimal("288")


def test_import_rejects_unknown_unit_for_that_product(shop, manager, make_product):
    product = make_product(unit="piece")
    headers = ["sku", "quantity", "unit", "batch_number", "expiry_date"]
    rows = [[product.sku, "2", "carton", "", ""]]
    with SessionLocal() as db:
        preview = opening_import.preview_import(db, manager, "bad.xlsx", _xlsx(rows, headers))
    assert preview.rows[0].status == "invalid"
    assert "cannot be converted" in preview.rows[0].errors[0].message


def test_commit_rejects_medicine_row_without_batch(shop, manager, make_medicine):
    product = make_medicine()
    rows = [OpeningImportRow(row=2, sku=product.sku, quantity=Decimal("5"))]
    with SessionLocal() as db, pytest.raises(ValidationError, match="Import rejected"):
        opening_import.commit_import(
            db, manager, OpeningImportCommit(filename="med.xlsx", rows=rows), str(uuid.uuid4())
        )


# ---------------------------------------------------------------------------
# Catalog search — brand / generic / strength / manufacturer
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_catalog_search_endpoint_matches_pharmacy_attributes(shop, make_medicine):
    """The real endpoint (not a copy of its query) finds brand/generic/strength/maker.

    Called over HTTP so a regression in ``list_products`` cannot hide behind a
    duplicate WHERE clause in the test — which is exactly how the Phase 4C
    unindexed-search defect slipped past the earlier version of this test.
    """
    product = make_medicine()
    token = uuid.uuid4().hex[:8]
    with SessionLocal() as db:
        db.add(
            MedicineDetail(
                product_id=product.id,
                brand_name=f"Brand{token}",
                generic_name=f"Generic{token}",
                strength=f"Strength{token}",
                manufacturer=f"Maker{token}",
                dosage_form="tablet",
            )
        )
        db.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "manager@shopflow.dev", "password": DEV_PASSWORD},
        )
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}
        for term in (f"Brand{token}", f"Generic{token}", f"Strength{token}", f"Maker{token}"):
            response = await client.get(
                "/api/v1/catalog/products", headers=headers, params={"q": term, "limit": 200}
            )
            assert response.status_code == 200, response.text
            ids = [row["id"] for row in response.json()["items"]]
            assert str(product.id) in ids, f"search missed {term}"
            # The row carries the pharmacy identity the catalog displays.
            row = next(r for r in response.json()["items"] if r["id"] == str(product.id))
            assert row["generic_name"] == f"Generic{token}"
            assert row["manufacturer"] == f"Maker{token}"

        # Wildcards in user input are literals, never SQL patterns: an
        # unescaped "%" would otherwise match the whole catalog.
        every = await client.get(
            "/api/v1/catalog/products", headers=headers, params={"q": "%%", "limit": 200}
        )
        assert every.status_code == 200
        assert every.json()["total"] < 200, "user-supplied % must not match everything"


def test_medicine_search_uses_the_trigram_index(shop):
    """The search predicate must be indexable.

    ``lower(col) LIKE`` cannot use an index built on the bare column, so this
    asserts the planner actually picks a trigram index for a leading-wildcard
    ILIKE — the exact shape the API now emits. It is the check that caught the
    Phase 4C regression where every keystroke sequentially scanned 21.7k rows.
    """
    with SessionLocal() as db:
        db.execute(text("SET LOCAL enable_seqscan = off"))
        plan = db.execute(
            text("EXPLAIN SELECT id FROM medicine_details WHERE generic_name ILIKE :term"),
            {"term": "%Paracetamol%"},
        )
        text_plan = "\n".join(row[0] for row in plan)
        assert "trgm" in text_plan, text_plan


# ---------------------------------------------------------------------------
# API surface + RBAC
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_cashier_cannot_post_opening_stock_or_import(shop, make_product):
    product = make_product()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "cashier1@shopflow.dev", "password": DEV_PASSWORD},
        )
        headers = {
            "Authorization": "Bearer " + login.json()["access_token"],
            "Idempotency-Key": str(uuid.uuid4()),
        }
        for path, body in [
            (
                "/api/v1/inventory/opening",
                {"product_id": str(product.id), "quantity": "5", "reason": "Not allowed"},
            ),
            (
                "/api/v1/inventory/counts",
                {"product_id": str(product.id), "counted_quantity": "5", "reason": "Denied"},
            ),
        ]:
            response = await client.post(path, headers=headers, json=body)
            assert response.status_code == 403, response.text
        template = await client.get("/api/v1/inventory/opening/template", headers=headers)
        assert template.status_code == 403


@pytest.mark.anyio
async def test_manager_can_post_opening_stock_over_http(shop, make_product):
    product = make_product()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "manager@shopflow.dev", "password": DEV_PASSWORD},
        )
        headers = {
            "Authorization": "Bearer " + login.json()["access_token"],
            "Idempotency-Key": str(uuid.uuid4()),
        }
        response = await client.post(
            "/api/v1/inventory/opening",
            headers=headers,
            json={
                "product_id": str(product.id),
                "quantity": "18",
                "unit_cost": "40.00",
                "reason": "API opening",
            },
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert Decimal(body["quantity_on_hand"]) == Decimal("18")
        assert body["movement_type"] == "opening"


@pytest.mark.anyio
async def test_template_download_returns_xlsx(shop):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "manager@shopflow.dev", "password": DEV_PASSWORD},
        )
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}
        response = await client.get("/api/v1/inventory/opening/template", headers=headers)
        assert response.status_code == 200
        assert response.content[:2] == b"PK"  # XLSX is a zip container
        assert "spreadsheetml" in response.headers["content-type"]


@pytest.mark.anyio
async def test_shop_identity_endpoint_returns_real_name(shop):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "cashier1@shopflow.dev", "password": DEV_PASSWORD},
        )
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}
        response = await client.get("/api/v1/shop", headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["name_en"] == shop.name_en
        assert body["slug"] == shop.slug
