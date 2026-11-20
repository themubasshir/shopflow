"""Atomic checkout: reserve the request, lock inventory and loyalty, then post the sale."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import Integer, cast, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.api.deps import Principal, assert_counter_allowed
from app.core.errors import ConflictError, InsufficientStockError, NotFoundError, ValidationError
from app.models import (
    AuditLog,
    Counter,
    CustomerLedgerEntry,
    Invoice,
    InvoiceBatchAllocation,
    InvoiceCounter,
    InvoiceItem,
    Payment,
    Product,
    ProductUnit,
)
from app.schemas.sales import InvoiceCreate, InvoiceCreateOut, InvoiceItemOut, PaymentOut
from app.services.catalog import default_category
from app.services.customers import get_customer
from app.services.idempotency import fingerprint, reserve_request
from app.services.loyalty_accounts import (
    award_qualified_points,
    lock_account,
    record_redemption,
    redemption_discount,
    rule_snapshot,
)
from app.services.receipts import capture_receipt_identity
from app.services.receivables import OverpaymentError, check_credit_limit
from app.services.stock import (
    WEIGHT_INPUT_UNITS,
    WEIGHT_UNITS,
    allows_fractional_quantity,
    lock_products,
    plan_sale,
    post_stock,
)

MONEY_Q = Decimal("0.01")
_KG_Q = Decimal("0.001")
_MEASURE = {"kg": "kg", "gram": "g", "litre": "L", "ml": "mL"}
_MEASURE_BN = {"kg": "কেজি", "gram": "গ্রাম", "litre": "লিটার", "ml": "মিলিলিটার"}


def _measure(base_unit: str) -> str:
    """Short display symbol for a weighed base unit ("kg" ⇒ "kg")."""
    return _MEASURE.get((base_unit or "").lower(), base_unit or "")


def _measure_bn(base_unit: str) -> str:
    return _MEASURE_BN.get((base_unit or "").lower(), _measure(base_unit))


def request_fingerprint(body: InvoiceCreate) -> str:
    payload = body.model_dump(mode="json")
    # Phase 2A/2B requests had neither field. Preserve their original hashes.
    if not body.allow_due:
        payload.pop("allow_due")
    if not body.redeem_points:
        payload.pop("redeem_points")
    # Phase 4B fields were absent too: a cart with no override and no custom
    # line must hash exactly as it did before these fields existed.
    if not body.custom_items:
        payload.pop("custom_items")
    for line in payload.get("items", []):
        if line.get("price_override") is None:
            line.pop("price_override", None)
    return fingerprint(payload)


def _price_items(
    db: Session, principal: Principal, body: InvoiceCreate
) -> tuple[list[tuple[Product, Decimal, InvoiceItem]], Decimal, Decimal, Decimal]:
    shop_id = principal.shop_id
    # Defence in depth: the public entry point checks these before reserving,
    # but this function must also refuse if called directly.
    if any(line.price_override is not None for line in body.items):
        principal.require_write("sales:price_override")
    if body.custom_items:
        principal.require_write("sales:custom_item")

    product_ids = sorted({line.product_id for line in body.items})
    products = lock_products(db, shop_id, product_ids)
    for pid in product_ids:
        if pid not in products:
            raise NotFoundError("Product not found", details={"product_id": str(pid)})
        if not products[pid].is_active:
            raise ValidationError("Product is not sellable", details={"product_id": str(pid)})

    # Merging is keyed by unit *and* override so two lines of the same product
    # sold at different agreed prices stay distinct, auditable lines.
    merged = defaultdict(lambda: (Decimal(0), Decimal(0)))
    for line in body.items:
        key = (line.product_id, line.product_unit_id, line.price_override)
        quantity, discount = merged[key]
        merged[key] = (quantity + line.quantity, discount + line.line_discount)

    items = []
    requested = defaultdict(Decimal)
    subtotal = line_discounts = eligible_total = Decimal("0.00")
    for (pid, unit_id, override), (quantity, discount) in merged.items():
        product = products[pid]
        unit = next((u for u in product.units if (u.id == unit_id if unit_id else u.is_base)), None)
        if unit is None:
            raise ValidationError(
                "Product has no matching selling unit", details={"product_id": str(pid)}
            )
        base_qty = (quantity * unit.conversion_factor).quantize(Decimal("0.001"))
        if base_qty <= 0:
            raise ValidationError("Quantity is below the supported stock precision")
        if not allows_fractional_quantity(
            product.unit
        ) and base_qty != base_qty.to_integral_value():
            raise ValidationError(
                "Fractional quantity is not allowed for this unit", details={"product_id": str(pid)}
            )
        if product.is_stock_tracked:
            requested[pid] += base_qty

        weighed = product.unit in WEIGHT_UNITS
        unit_price = unit.selling_price if override is None else override.quantize(MONEY_Q)
        raw_total = quantity * unit_price
        line_total = raw_total.quantize(MONEY_Q)
        if discount > min(raw_total, line_total):
            raise ValidationError(
                "Line discount exceeds line total", details={"product_id": str(pid)}
            )
        net = line_total - discount
        eligible = (
            net
            if product.loyalty_eligible and product.category.loyalty_eligible
            else Decimal("0.00")
        )
        subtotal += line_total
        line_discounts += discount
        eligible_total += eligible
        items.append(
            (
                product,
                base_qty,
                InvoiceItem(
                    product_id=pid,
                    product_unit_id=unit.id,
                    description=product.name_en,
                    receipt_details={
                        "name_bn": product.name_bn,
                        "unit_en": unit.name,
                        "unit_bn": unit.name_bn,
                        "position": len(items),
                        "base_quantity": str(base_qty),
                        "base_unit": product.unit,
                        "tracked": product.is_stock_tracked,
                        # A weighed line prints as "2.500 kg x 60.00/kg", so
                        # the recorded measure and price basis travel with it.
                        **(
                            {
                                "measure_en": _measure(product.unit),
                                "measure_bn": _measure_bn(product.unit),
                                "price_basis_en": _measure(product.unit),
                                "price_basis_bn": _measure_bn(product.unit),
                                "weighed": True,
                            }
                            if weighed
                            else {}
                        ),
                        **(
                            {
                                "price_override": str(unit_price),
                                "catalogue_price": str(unit.selling_price),
                            }
                            if override is not None
                            else {}
                        ),
                    },
                    quantity=quantity,
                    unit_price=unit_price,
                    line_discount=discount,
                    tax_rate=product.tax_rate,
                    line_total=net,
                    loyalty_eligible_amount=eligible,
                ),
            )
        )

    # Custom weighed lines are priced in the same (product, base_qty, item)
    # shape; the fourth element is the pre-discount gross that feeds subtotal.
    for product, base_qty, custom_line, gross in _custom_weighed_items(
        db, principal, body, start=len(items)
    ):
        items.append((product, base_qty, custom_line))
        subtotal += gross
        line_discounts += custom_line.line_discount
        eligible_total += custom_line.loyalty_eligible_amount

    for pid, base_qty in requested.items():
        available = products[pid].stock_on_hand - products[pid].held_quantity
        if not products[pid].is_medicine and available < base_qty:
            raise InsufficientStockError(
                "Insufficient stock",
                details={
                    "product_id": str(pid),
                    "requested": str(base_qty),
                    "available": str(available),
                },
            )
    return items, subtotal, line_discounts, eligible_total


def _custom_weighed_items(
    db: Session, principal: Principal, body: InvoiceCreate, *, start: int
) -> list[tuple[Product, Decimal, InvoiceItem, Decimal]]:
    """Price loose weighed items that have no catalog entry.

    Each row becomes (or reuses) an untracked product so the invoice line keeps a
    real ``product_id`` — returns, reconciliation and receipt snapshots all rely
    on it — while posting no stock movement, so billing can never create
    physical inventory or drive it negative.
    """
    if not body.custom_items:
        return []
    category = default_category(db, principal.shop_id, is_medicine=False)
    priced = []
    for offset, line in enumerate(body.custom_items):
        factor = WEIGHT_INPUT_UNITS[line.weight_unit][1]
        base_qty = (line.weight * factor).quantize(_KG_Q)
        if base_qty <= 0:
            raise ValidationError("Weight is below the supported precision")
        price = line.price_per_kg.quantize(MONEY_Q)
        raw_total = (base_qty * price).quantize(MONEY_Q)
        if line.line_discount > raw_total:
            raise ValidationError("Line discount exceeds line total")
        product, unit = _loose_product(db, principal, category, line.name_en, line.name_bn, price)
        net = raw_total - line.line_discount
        priced.append(
            (
                product,
                base_qty,
                InvoiceItem(
                    product_id=product.id,
                    product_unit_id=unit.id,
                    description=product.name_en,
                    receipt_details={
                        "name_bn": product.name_bn,
                        "unit_en": _measure(product.unit),
                        "unit_bn": _measure_bn(product.unit),
                        "position": start + offset,
                        "base_quantity": str(base_qty),
                        "base_unit": product.unit,
                        "tracked": False,
                        "custom_item": True,
                        "weighed": True,
                        "measure_en": _measure(product.unit),
                        "measure_bn": _measure_bn(product.unit),
                        "price_basis_en": _measure(product.unit),
                        "price_basis_bn": _measure_bn(product.unit),
                        "entered_weight": str(line.weight),
                        "entered_unit": line.weight_unit,
                    },
                    quantity=base_qty,
                    unit_price=price,
                    line_discount=line.line_discount,
                    tax_rate=product.tax_rate,
                    line_total=net,
                    loyalty_eligible_amount=net if product.loyalty_eligible else Decimal("0.00"),
                ),
                # Pre-discount gross so the caller accumulates subtotal the same
                # way it does for catalogue lines.
                raw_total,
            )
        )
    return priced


def _loose_product(
    db: Session,
    principal: Principal,
    category,
    name_en: str,
    name_bn: str | None,
    price: Decimal,
) -> tuple[Product, ProductUnit]:
    """Find or create the untracked catalog row backing a loose weighed item.

    Repeat sales of the same name reuse one row (so the catalog does not grow
    per sale) and refresh its per-kg price, since a loose item's price is what
    the cashier just agreed at the scale. Curated products are never touched
    here — they keep the strict catalog:write path.
    """
    product = db.scalar(
        select(Product)
        .options(selectinload(Product.units))
        .where(
            Product.shop_id == principal.shop_id,
            Product.is_stock_tracked.is_(False),
            func.lower(Product.name_en) == name_en.strip().lower(),
        )
        .order_by(Product.created_at)
        .limit(1)
    )
    if product is not None:
        unit = next((u for u in product.units if u.is_base), None)
        if unit is not None and unit.selling_price != price:
            db.add(
                AuditLog(
                    shop_id=principal.shop_id,
                    actor_user_id=principal.user_id,
                    action="product.loose_reprice",
                    entity_type="product",
                    entity_id=product.id,
                    before={"price_per_kg": str(unit.selling_price)},
                    after={"price_per_kg": str(price)},
                )
            )
            unit.selling_price = price
        product.is_active = True
        if name_bn:
            product.name_bn = name_bn
        db.flush()
        return product, unit

    product = Product(
        shop_id=principal.shop_id,
        category_id=category.id,
        sku=f"LOOSE-{uuid4().hex[:10].upper()}",
        name_en=name_en.strip(),
        name_bn=(name_bn or name_en).strip(),
        unit="kg",
        is_medicine=False,
        is_active=True,
        is_stock_tracked=False,
        loyalty_eligible=category.loyalty_eligible,
        low_stock_threshold=Decimal("0"),
        stock_on_hand=Decimal("0"),
        held_quantity=Decimal("0"),
    )
    db.add(product)
    db.flush()
    unit = ProductUnit(
        product_id=product.id,
        name="kg",
        name_bn="কেজি",
        conversion_factor=Decimal("1"),
        selling_price=price,
        is_base=True,
    )
    db.add(unit)
    db.flush()
    db.add(
        AuditLog(
            shop_id=principal.shop_id,
            actor_user_id=principal.user_id,
            action="product.loose_create",
            entity_type="product",
            entity_id=product.id,
            after={"name_en": product.name_en, "price_per_kg": str(price), "sku": product.sku},
        )
    )
    return product, unit


def _audit_weighed_lines(
    db: Session,
    principal: Principal,
    invoice: Invoice,
    items: list[tuple[Product, Decimal, InvoiceItem]],
) -> None:
    """Record every price override and custom weighed line on the invoice.

    These are the two ways a bill can depart from catalogue pricing, so each is
    written to the audit trail with the original and applied price. Stock
    movement is deliberately absent for untracked lines: no movement is created,
    so nothing here can mask an inventory change.
    """
    overrides = []
    custom = []
    for product, base_qty, item in items:
        details = item.receipt_details or {}
        if "price_override" in details:
            overrides.append(
                {
                    "invoice_item_id": str(item.id),
                    "product_id": str(product.id),
                    "catalogue_price": details["catalogue_price"],
                    "applied_price": details["price_override"],
                    "quantity": str(item.quantity),
                }
            )
        if details.get("custom_item"):
            custom.append(
                {
                    "invoice_item_id": str(item.id),
                    "product_id": str(product.id),
                    "name": product.name_en,
                    "weight_kg": str(base_qty),
                    "entered_weight": details.get("entered_weight"),
                    "entered_unit": details.get("entered_unit"),
                    "price_per_kg": str(item.unit_price),
                    "line_total": str(item.line_total),
                }
            )
    if overrides:
        db.add(
            AuditLog(
                shop_id=principal.shop_id,
                actor_user_id=principal.user_id,
                action="invoice.price_override",
                entity_type="invoice",
                entity_id=invoice.id,
                after={"lines": overrides},
            )
        )
    if custom:
        db.add(
            AuditLog(
                shop_id=principal.shop_id,
                actor_user_id=principal.user_id,
                action="invoice.custom_item",
                entity_type="invoice",
                entity_id=invoice.id,
                after={"lines": custom},
            )
        )


def _next_invoice_number(db: Session, shop_id: UUID, finalized_at: datetime) -> str:
    date_key = finalized_at.strftime("%y%m%d")
    prefix = f"INV-{date_key}-"
    advance = (
        update(InvoiceCounter)
        .where(InvoiceCounter.shop_id == shop_id, InvoiceCounter.counter_date == date_key)
        .values(last_seq=InvoiceCounter.last_seq + 1)
        .returning(InvoiceCounter.last_seq)
    )
    seq = db.scalar(advance)
    if seq is None:
        starting_seq = db.scalar(
            select(
                func.coalesce(
                    func.max(cast(func.substr(Invoice.invoice_number, len(prefix) + 1), Integer)), 0
                )
            ).where(Invoice.shop_id == shop_id, Invoice.invoice_number.op("~")(f"^{prefix}[0-9]+$"))
        )
        db.execute(
            insert(InvoiceCounter)
            .values(shop_id=shop_id, counter_date=date_key, last_seq=starting_seq)
            .on_conflict_do_nothing(index_elements=["shop_id", "counter_date"])
        )
        seq = db.scalar(advance)
    return f"{prefix}{seq:04d}"


def _payment_amounts(body: InvoiceCreate, total: Decimal) -> list[Decimal]:
    if len(body.payments) == 1 and body.payments[0].amount is None:
        return [total]
    if any(payment.amount is None for payment in body.payments):
        raise ValidationError("Split payments require explicit amounts")
    amounts = [payment.amount for payment in body.payments]
    paid = sum(amounts, Decimal("0.00"))
    if paid > total:
        raise OverpaymentError("Payments cannot exceed the invoice total")
    if paid < total and not body.allow_due:
        raise ValidationError(
            "Payments must exactly equal the invoice total",
            details={"total": str(total), "payments": str(paid)},
        )
    return amounts


def finalize_invoice(
    db: Session, principal: Principal, body: InvoiceCreate, idempotency_key: str
) -> InvoiceCreateOut:
    principal.require_write("sales:write")
    assert_counter_allowed(principal, body.counter_id)
    if body.redeem_points:
        principal.require_write("loyalty:write")
    # Fail fast on the two Phase 4B grants before reserving the request: a
    # denied cashier must not consume an idempotency key.
    if any(line.price_override is not None for line in body.items):
        principal.require_write("sales:price_override")
    if body.custom_items:
        principal.require_write("sales:custom_item")
    try:
        result = _finalize_invoice(db, principal, body, idempotency_key)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError("Invoice could not be created (conflict)") from exc
    except Exception:
        db.rollback()
        raise
    return result


def _finalize_invoice(
    db: Session, principal: Principal, body: InvoiceCreate, key: str
) -> InvoiceCreateOut:
    shop_id = principal.shop_id
    record = reserve_request(db, shop_id, key, request_fingerprint(body))
    if record.response_body is not None:
        return InvoiceCreateOut.model_validate({**record.response_body, "idempotent_replay": True})

    counter = db.scalar(
        select(Counter).where(
            Counter.id == body.counter_id, Counter.shop_id == shop_id, Counter.is_active.is_(True)
        )
    )
    if counter is None:
        raise NotFoundError("Counter not found", details={"counter_id": str(body.counter_id)})
    customer = None
    if body.customer_id is not None:
        customer = get_customer(db, shop_id, body.customer_id, lock=True)
        if not customer.is_active:
            raise NotFoundError("Active customer not found")

    items, subtotal, line_discounts, eligible = _price_items(db, principal, body)
    finalized_at = datetime.now(UTC)
    allocations = plan_sale(db, shop_id, items, finalized_at)
    for (_, _, item), portions in zip(items, allocations, strict=True):
        if portions:
            if len(portions) == 1:
                item.batch_id = portions[0][0].id
            item.receipt_details = {
                **item.receipt_details,
                "batch_allocations": [
                    {
                        "batch_number": batch.batch_number,
                        "expiry_date": batch.expiry_date.isoformat(),
                        "quantity": str(quantity),
                    }
                    for batch, quantity in portions
                ],
            }
    manual_discount = body.discount_total.quantize(MONEY_Q)
    discount_total = line_discounts + manual_discount
    before_loyalty = subtotal - discount_total
    if before_loyalty <= 0:
        raise ValidationError("Invoice total before loyalty must be positive")
    # Apply invoice-level discounts to eligible spend first, as in Phase 2A.
    eligible = max(eligible - manual_discount, Decimal("0.00"))

    account = lock_account(db, customer, create=True) if customer else None
    discount = redemption_discount(account, body.redeem_points, eligible)
    total = before_loyalty - discount
    amounts = _payment_amounts(body, total)
    paid = sum(amounts, Decimal("0.00"))
    due = total - paid
    if due:
        if customer is None or not customer.phone:
            raise ValidationError(
                "A registered customer with a mobile number is required for credit sales"
            )
        check_credit_limit(db, customer, due)

    invoice = Invoice(
        shop_id=shop_id,
        counter_id=counter.id,
        customer_id=body.customer_id,
        invoice_number=_next_invoice_number(db, shop_id, finalized_at),
        status="finalized",
        subtotal=subtotal,
        discount_total=discount_total,
        loyalty_discount=discount,
        tax_total=Decimal("0.00"),
        total=total,
        paid_total=paid,
        due_total=due,
        receipt_identity=capture_receipt_identity(db, principal, counter, customer),
        loyalty_points_earned=0,
        loyalty_points_redeemed=body.redeem_points,
        loyalty_rule_snapshot=rule_snapshot(db, shop_id) if account else None,
        loyalty_earn_base=eligible - discount if account else None,
        idempotency_key=key,
        created_by=principal.user_id,
        finalized_at=finalized_at,
        items=[item for _, _, item in items],
        payments=[
            Payment(
                method=p.method,
                amount=amount,
                reference=p.reference,
                received_by=principal.user_id,
                paid_at=finalized_at,
            )
            for p, amount in zip(body.payments, amounts, strict=True)
            if amount
        ],
    )
    db.add(invoice)
    db.flush()
    for (product, base_qty, item), portions in zip(items, allocations, strict=True):
        # Untracked loose items carry no inventory, so they post no movement —
        # the invoice line stays the single auditable record of the sale.
        if not product.is_stock_tracked:
            continue
        for batch, quantity in portions or [(None, base_qty)]:
            post_stock(
                db,
                principal,
                product,
                -quantity,
                movement_type="sale",
                reference_type="invoice",
                reference_id=invoice.id,
                batch=batch,
                counter_id=counter.id,
                invoice_item_id=item.id,
            )
            if batch:
                db.add(
                    InvoiceBatchAllocation(
                        invoice_item_id=item.id,
                        batch_id=batch.id,
                        quantity=quantity,
                        batch_number=batch.batch_number,
                        expiry_date=batch.expiry_date,
                    )
                )
    if account and body.redeem_points:
        record_redemption(db, account, invoice, principal.user_id)
    points = award_qualified_points(db, account, invoice, principal.user_id)
    invoice.receipt_points_balance = account.points_balance if account else None
    if due:
        db.add(CustomerLedgerEntry(customer_id=customer.id, invoice_id=invoice.id, amount=due))
    _audit_weighed_lines(db, principal, invoice, items)
    db.add(
        AuditLog(
            shop_id=shop_id,
            actor_user_id=principal.user_id,
            action="invoice.finalize",
            entity_type="invoice",
            entity_id=invoice.id,
            after={"invoice_number": invoice.invoice_number, "total": str(total), "due": str(due)},
        )
    )
    result = InvoiceCreateOut(
        id=invoice.id,
        invoice_number=invoice.invoice_number,
        status=invoice.status,
        counter_code=counter.code,
        customer_name=customer.name if customer else None,
        subtotal=subtotal,
        discount_total=discount_total,
        loyalty_discount=discount,
        tax_total=invoice.tax_total,
        total=total,
        paid_total=paid,
        due_total=due,
        loyalty_points_earned=points,
        loyalty_points_redeemed=body.redeem_points,
        loyalty_points_balance=account.points_balance if account else None,
        finalized_at=finalized_at,
        items=[InvoiceItemOut.model_validate(item) for item in invoice.items],
        payments=[PaymentOut.model_validate(payment) for payment in invoice.payments],
    )
    record.response_status = 201
    record.response_body = result.model_dump(mode="json")
    return result
