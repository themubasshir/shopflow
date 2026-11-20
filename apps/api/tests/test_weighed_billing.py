"""Phase 4B: weight-based grocery billing.

Covers the weighed-sale matrix end to end against the isolated ``shopflow_test``
database: kg/gram totals and precision, permission-gated price overrides and
custom (loose) items, exact stock deduction, insufficient stock, no negative
inventory from billing, returns parity, and the weighed receipt shape.

Every fixture product is deactivated afterwards; loose items created at the
till are untracked product rows, so they are also deactivated to keep the
catalog clean for other modules.
"""

from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal

import pytest
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import func, select

from app.api.deps import Principal
from app.core.errors import (
    InsufficientStockError,
    PermissionDeniedError,
    ValidationError,
)
from app.db.session import SessionLocal
from app.models import (
    AuditLog,
    Category,
    Counter,
    Product,
    ProductUnit,
    Role,
    Shop,
    StockMovement,
    User,
)
from app.schemas.sales import (
    CustomItemCreate,
    InvoiceCreate,
    InvoiceItemCreate,
    PaymentCreate,
)
from app.services.billing import finalize_invoice
from app.services.receipts import get_invoice_receipt
from fixtures import post_opening_stock


@pytest.fixture(scope="module")
def shop() -> Shop:
    with SessionLocal() as db:
        return db.execute(select(Shop).order_by(Shop.created_at)).scalars().first()


@pytest.fixture(scope="module")
def manager_principal(shop) -> Principal:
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


@pytest.fixture(scope="module")
def cashier_principal(shop) -> Principal:
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == "cashier1@shopflow.dev")).scalar_one()
        role = db.get(Role, user.role_id)
        return Principal(
            user_id=user.id,
            shop_id=user.shop_id,
            email=user.email,
            name=user.name,
            role_code=role.code,
            permissions=frozenset(role.permissions or []),
        )


@pytest.fixture(scope="module")
def counter(shop) -> Counter:
    with SessionLocal() as db:
        return (
            db.execute(select(Counter).where(Counter.shop_id == shop.id).order_by(Counter.sort_order))
            .scalars()
            .first()
        )


@pytest.fixture()
def make_weighed(shop):
    """Factory: a weighed product with a base kg unit; deactivated afterwards."""
    created: list[uuid.UUID] = []

    def _make(*, price: str = "60.00", stock: str = "10", unit: str = "kg"):
        with SessionLocal() as db:
            cat = db.execute(
                select(Category).where(Category.shop_id == shop.id, Category.slug == "grocery")
            ).scalar_one()
            p = Product(
                shop_id=shop.id,
                category_id=cat.id,
                sku=f"W-{uuid.uuid4().hex[:8]}",
                name_en="Weighed Grocery",
                name_bn="ওজনের মুদি",
                unit=unit,
                is_active=True,
                stock_on_hand=Decimal(stock),
                low_stock_threshold=Decimal(0),
            )
            db.add(p)
            db.flush()
            u = ProductUnit(
                product_id=p.id,
                name=unit,
                name_bn="কেজি",
                conversion_factor=Decimal(1),
                selling_price=Decimal(price),
                is_base=True,
            )
            db.add(u)
            db.flush()
            post_opening_stock(db, p)
            db.commit()
            created.append(p.id)
            return p, u

    yield _make

    with SessionLocal() as db:
        for pid in created:
            prod = db.get(Product, pid)
            if prod is not None:
                prod.is_active = False
        db.commit()


@contextmanager
def _session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _key() -> str:
    return "test-" + uuid.uuid4().hex[:16]


def _create(principal, body, key=None):
    with _session() as db:
        return finalize_invoice(db, principal, body, key or _key())


def _body(counter_id, *, items=(), custom=(), payments=None, discount="0"):
    return InvoiceCreate(
        counter_id=counter_id,
        items=list(items),
        custom_items=list(custom),
        discount_total=Decimal(discount),
        payments=payments if payments is not None else [PaymentCreate(method="cash")],
    )


def _item(product, unit, qty="1", discount="0", override=None):
    return InvoiceItemCreate(
        product_id=product.id,
        product_unit_id=unit.id,
        quantity=Decimal(qty),
        line_discount=Decimal(discount),
        price_override=Decimal(override) if override is not None else None,
    )


def _loose(name, weight, price, unit="kg"):
    return CustomItemCreate(
        name_en=name,
        weight=Decimal(weight),
        weight_unit=unit,
        price_per_kg=Decimal(price),
    )


def _stock(pid) -> Decimal:
    with _session() as db:
        return db.get(Product, pid).stock_on_hand


def _sales_count(pid) -> int:
    with _session() as db:
        return db.scalar(
            select(func.count(StockMovement.id)).where(
                StockMovement.product_id == pid, StockMovement.movement_type == "sale"
            )
        )


def _audit(action: str, entity_id) -> list[AuditLog]:
    with _session() as db:
        return (
            db.execute(
                select(AuditLog).where(
                    AuditLog.action == action, AuditLog.entity_id == entity_id
                )
            )
            .scalars()
            .all()
        )


# --------------------------------------------------------------- kg / gram


def test_kg_total_and_stock_deduction(manager_principal, counter, make_weighed):
    """2.500 kg at ৳60/kg = ৳150.00 and stock drops by exactly 2.500."""
    p, u = make_weighed(price="60.00", stock="10")
    out = _create(manager_principal, _body(counter.id, items=[_item(p, u, "2.500")]))
    assert out.total == Decimal("150.00")
    assert out.items[0].line_total == Decimal("150.00")
    assert out.items[0].quantity == Decimal("2.500")
    assert out.items[0].unit_price == Decimal("60.00")
    assert _stock(p.id) == Decimal("7.500")


def test_sub_kg_gram_precision(manager_principal, counter, make_weighed):
    """A 0.250 kg line (250 g) is billed at 250/1000 of the per-kg price."""
    p, u = make_weighed(price="60.00", stock="5")
    out = _create(manager_principal, _body(counter.id, items=[_item(p, u, "0.250")]))
    # 0.250 kg x 60.00/kg = 15.00
    assert out.total == Decimal("15.00")
    assert _stock(p.id) == Decimal("4.750")


def test_750g_line_total(manager_principal, counter, make_weighed):
    """0.750 kg (750 g) x 60/kg = 45.00, stock falls by 0.750."""
    p, u = make_weighed(price="60.00", stock="2")
    out = _create(manager_principal, _body(counter.id, items=[_item(p, u, "0.750")]))
    assert out.total == Decimal("45.00")
    assert _stock(p.id) == Decimal("1.250")


def test_weight_never_rounded_whole(manager_principal, counter, make_weighed):
    """A fractional weight is stored to 3 dp — never snapped to a whole kg."""
    p, u = make_weighed(price="100.00", stock="10")
    out = _create(manager_principal, _body(counter.id, items=[_item(p, u, "1.333")]))
    assert out.items[0].quantity == Decimal("1.333")
    # 1.333 x 100 = 133.30
    assert out.items[0].line_total == Decimal("133.30")
    assert _stock(p.id) == Decimal("8.667")


def test_weight_precision_fourth_decimal_rejected():
    """The schema bounds weight to 3 decimal places."""
    with pytest.raises(PydanticValidationError):
        CustomItemCreate(
            name_en="X", weight=Decimal("1.0001"), price_per_kg=Decimal("10")
        )


def test_negative_weight_rejected():
    """A non-positive weight cannot be billed."""
    with pytest.raises(PydanticValidationError):
        CustomItemCreate(name_en="X", weight=Decimal("-1"), price_per_kg=Decimal("10"))


def test_discrete_unit_regression(manager_principal, counter, make_weighed):
    """Discrete units still reject fractional qty — weighed change is additive."""
    p, u = make_weighed(price="50.00", stock="10", unit="strip")
    with pytest.raises(ValidationError, match="Fractional"):
        _create(
            manager_principal,
            _body(counter.id, items=[_item(p, u, "1.5")]),
        )


# ------------------------------------------------------------ stock limits


def test_insufficient_weight_stock(manager_principal, counter, make_weighed):
    """Asking for more kg than on hand is refused; stock stays put."""
    p, u = make_weighed(price="60.00", stock="2")
    with pytest.raises(InsufficientStockError) as exc:
        _create(manager_principal, _body(counter.id, items=[_item(p, u, "5")]))
    assert exc.value.details["available"] == "2.000"
    assert _stock(p.id) == Decimal("2")


def test_concurrent_last_kg(manager_principal, cashier_principal, counter, make_weighed):
    """Two counters racing for the last 0.5 kg: exactly one invoice wins."""
    # Cashier needs the new grants to reach the stock check; give a copy.
    privileged = replace(
        cashier_principal,
        permissions=cashier_principal.permissions | {"sales:price_override", "sales:custom_item"},
    )
    p, u = make_weighed(price="60.00", stock="0.500")
    results: dict[str, object] = {}
    barrier = threading.Barrier(2)

    def attempt(name, principal):
        db = SessionLocal()
        try:
            barrier.wait(timeout=10)
            results[name] = finalize_invoice(
                db, principal, _body(counter.id, items=[_item(p, u, "0.500")]), _key()
            )
        except InsufficientStockError as exc:
            results[name] = exc
        finally:
            db.close()

    threads = [
        threading.Thread(target=attempt, args=("a", manager_principal)),
        threading.Thread(target=attempt, args=("b", privileged)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
        assert not t.is_alive(), "concurrent weighed billing deadlocked"

    wins = [r for r in results.values() if not isinstance(r, Exception)]
    losses = [r for r in results.values() if isinstance(r, InsufficientStockError)]
    assert len(wins) == 1, results
    assert len(losses) == 1, results
    assert _stock(p.id) == Decimal("0.000")


# ------------------------------------------------------- price override


def test_price_override_authorised(manager_principal, counter, make_weighed):
    """A manager's per-kg override reprices the line and is audited."""
    p, u = make_weighed(price="60.00", stock="10")
    out = _create(
        manager_principal,
        _body(counter.id, items=[_item(p, u, "2", override="55.00")]),
    )
    # 2 kg at the agreed 55.00/kg, not the catalogue 60.00.
    assert out.items[0].unit_price == Decimal("55.00")
    assert out.items[0].line_total == Decimal("110.00")
    assert out.total == Decimal("110.00")
    logs = _audit("invoice.price_override", out.id)
    assert logs, "price override must be audited"
    line = logs[0].after["lines"][0]
    assert line["catalogue_price"] == "60.00"
    assert line["applied_price"] == "55.00"


def test_price_override_denied_for_cashier(cashier_principal, counter, make_weighed):
    """A cashier lacks sales:price_override, so the request fails 403."""
    p, u = make_weighed(price="60.00", stock="10")
    with pytest.raises(HTTPException) as exc:
        _create(cashier_principal, _body(counter.id, items=[_item(p, u, "1", override="50")]))
    assert exc.value.status_code == 403
    assert _stock(p.id) == Decimal("10")  # nothing was sold


# ------------------------------------------------------------ custom items


def test_custom_item_creates_untracked_product(manager_principal, counter):
    """A loose weighed line becomes an untracked product; no stock movement."""
    out = _create(
        manager_principal,
        _body(counter.id, custom=[_loose("Green Chilli", "0.250", "240.00")]),
    )
    assert out.total == Decimal("60.00")
    assert out.items[0].quantity == Decimal("0.250")
    assert out.items[0].unit_price == Decimal("240.00")
    with _session() as db:
        product = db.get(Product, out.items[0].product_id)
        assert product.is_stock_tracked is False
        assert product.unit == "kg"
        assert product.is_medicine is False
        # The sale posted NO stock movement for the untracked row.
        assert (
            db.scalar(
                select(func.count(StockMovement.id)).where(
                    StockMovement.product_id == product.id,
                    StockMovement.movement_type == "sale",
                )
            )
            == 0
        )
        assert product.stock_on_hand == Decimal("0")
    assert _audit("invoice.custom_item", out.id)
    # Cleanup: deactivate the loose product so it leaves the catalog clean.
    with _session() as db:
        db.get(Product, out.items[0].product_id).is_active = False
        db.commit()


def test_custom_item_gram_input(manager_principal, counter):
    """A loose item entered in grams is stored as the equivalent kg."""
    out = _create(
        manager_principal,
        _body(counter.id, custom=[_loose("Garlic", "500", "300.00", unit="gram")]),
    )
    # 500 g = 0.500 kg x 300/kg = 150.00
    assert out.items[0].quantity == Decimal("0.500")
    assert out.total == Decimal("150.00")
    with _session() as db:
        db.get(Product, out.items[0].product_id).is_active = False
        db.commit()


def test_custom_item_reused_and_repriced(manager_principal, counter):
    """A second sale of the same loose name reuses the row and refreshes price."""
    first = _create(
        manager_principal, _body(counter.id, custom=[_loose("Coriander", "0.100", "120.00")])
    )
    second = _create(
        manager_principal, _body(counter.id, custom=[_loose("Coriander", "0.200", "150.00")])
    )
    assert first.items[0].product_id == second.items[0].product_id
    with _session() as db:
        product = db.get(Product, first.items[0].product_id)
        assert product.units[0].selling_price == Decimal("150.00")
        product.is_active = False
        db.commit()
    assert _audit("product.loose_reprice", first.items[0].product_id)


def test_custom_item_denied_for_cashier(cashier_principal, counter):
    """A cashier cannot sell a loose item without sales:custom_item."""
    with pytest.raises(HTTPException) as exc:
        _create(cashier_principal, _body(counter.id, custom=[_loose("X", "1", "10")]))
    assert exc.value.status_code == 403


def test_custom_item_never_tracks_inventory(manager_principal, counter):
    """Selling a loose item must not touch physical inventory anywhere."""
    out = _create(
        manager_principal,
        _body(counter.id, custom=[_loose("Lemon", "0.400", "200.00")]),
    )
    with _session() as db:
        product = db.get(Product, out.items[0].product_id)
        # No movement of any kind was posted for the untracked row.
        assert (
            db.scalar(
                select(func.count(StockMovement.id)).where(
                    StockMovement.product_id == product.id
                )
            )
            == 0
        )
        product.is_active = False
        db.commit()


def test_at_least_one_item_required(counter):
    """An invoice with neither catalog nor custom lines is rejected."""
    with pytest.raises(PydanticValidationError):
        _body(counter.id)


# ---------------------------------------------------------------- receipt


def test_weighed_receipt_shape(manager_principal, counter, make_weighed):
    """The saved receipt carries the measured weight and price basis."""
    p, u = make_weighed(price="60.00", stock="10")
    out = _create(manager_principal, _body(counter.id, items=[_item(p, u, "2.500")]))
    with _session() as db:
        receipt = get_invoice_receipt(db, manager_principal, out.id)
    line = receipt.items[0]
    assert line.weighed is True
    assert line.quantity == Decimal("2.500")
    assert line.unit_price == Decimal("60.00")
    assert line.measure_en == "kg"
    assert line.price_basis_en == "kg"
    assert line.line_total == Decimal("150.00")


def test_custom_item_receipt_flagged(manager_principal, counter):
    """A loose line reads back as custom + weighed on the receipt."""
    out = _create(
        manager_principal, _body(counter.id, custom=[_loose("Spinach", "0.300", "80.00")])
    )
    with _session() as db:
        receipt = get_invoice_receipt(db, manager_principal, out.id)
        line = receipt.items[0]
        assert line.custom_item is True
        assert line.weighed is True
        assert line.measure_en == "kg"
        assert line.quantity == Decimal("0.300")
        db.get(Product, out.items[0].product_id).is_active = False
        db.commit()


# ----------------------------------------------------------------- returns


def _return_body(rows, method="cash"):
    from app.schemas.returns import ReturnWrite

    return ReturnWrite.model_validate(
        {"lines": rows, "refund_method": method, "reason": "Customer returned goods"}
    )


def _select(sale, qty, disposition=None, verified=False, index=0):
    return {
        "invoice_item_id": sale.items[index].id,
        "quantity": qty,
        "batch_id": None,
        "disposition": disposition,
        "verified": verified,
    }


def test_weighed_partial_return_restores_exact_kg(manager_principal, counter, make_weighed):
    """Returning 1.500 of a 2.500 kg sale refunds 90.00 and restocks 1.500 kg."""
    from app.services.customer_returns import create_return

    p, u = make_weighed(price="60.00", stock="10")
    sale = _create(manager_principal, _body(counter.id, items=[_item(p, u, "2.500")]))
    with _session() as db:
        row = create_return(
            db,
            manager_principal,
            sale.id,
            _return_body([_select(sale, "1.500", disposition="sellable", verified=True)]),
            _key(),
        )
        assert row.amount == Decimal("90.00")
        assert row.refund_amount == Decimal("90.00")
    # Stock went 10 -> 7.500 on sale, then +1.500 on the verified sellable return.
    assert _stock(p.id) == Decimal("9.000")


def test_weighed_return_over_sold_rejected(manager_principal, counter, make_weighed):
    """Returning more than was sold is refused; nothing is restocked."""
    from app.services.customer_returns import create_return
    from app.core.errors import ConflictError

    p, u = make_weighed(price="60.00", stock="10")
    sale = _create(manager_principal, _body(counter.id, items=[_item(p, u, "1.000")]))
    with _session() as db, pytest.raises(ConflictError):
        create_return(
            db,
            manager_principal,
            sale.id,
            _return_body([_select(sale, "2.000", disposition="sellable", verified=True)]),
            _key(),
        )
    assert _stock(p.id) == Decimal("9.000")


def test_custom_item_return_posts_no_stock(manager_principal, counter):
    """A loose line can be returned for refund without touching inventory."""
    from app.services.customer_returns import create_return

    sale = _create(
        manager_principal, _body(counter.id, custom=[_loose("Curry Leaf", "0.200", "150.00")])
    )
    pid = sale.items[0].product_id
    with _session() as db:
        row = create_return(
            db,
            manager_principal,
            sale.id,
            _return_body([_select(sale, "0.200", disposition="damaged")]),
            _key(),
        )
        # 0.200 kg x 150/kg = 30.00 refunded, no stock movement for the row.
        assert row.amount == Decimal("30.00")
        assert (
            db.scalar(
                select(func.count(StockMovement.id)).where(StockMovement.product_id == pid)
            )
            == 0
        )
        db.get(Product, pid).is_active = False
        db.commit()
