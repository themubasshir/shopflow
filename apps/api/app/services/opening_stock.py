"""Phase 4C: opening inventory and quick stock management.

Everything here funnels through :func:`app.services.stock.post_stock` — the same
locked-projection + append-only-ledger path that purchases, sales and
adjustments use. Nothing in this module writes ``products.stock_on_hand``
directly, which is what keeps opening stock reconcilable: the reconciliation
report compares the projection against ``SUM(stock_movements.quantity)`` and the
two agree because both are produced by one function.

What opening stock deliberately does **not** do
-----------------------------------------------
Opening inventory is not a purchase. It posts ``movement_type='opening'``
movements and creates ``StockLot`` / ``MedicineBatch`` rows for provenance, but:

* no ``Supplier`` row is created or referenced,
* no ``Purchase`` / ``PurchaseItem`` row is created,
* no ``SupplierLedger`` entry is written, so no supplier debt appears,
* no ``Payment`` is recorded,
* no ``Invoice`` is created, so opening stock never counts as revenue.

Units
-----
Quantities arrive in the product's base unit. ``base_quantity`` enforces the
column's 3-decimal precision and rejects fractions for discrete units, so a
"2.5 tablets" opening can never be booked. Weighed goods (kg) accept up to
0.001 kg; the import parser converts grams → kg before this point.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import Principal
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.models import MedicineBatch, Product, StockLot, StockMovement
from app.schemas.opening_stock import (
    CountCorrectionWrite,
    OpeningBatchLine,
    OpeningBatchResult,
    OpeningStockResult,
    OpeningStockWrite,
)
from app.schemas.purchasing import StockValue
from app.services.idempotency import fingerprint, reserve_request
from app.services.inventory import stock_value
from app.services.purchasing import audit
from app.services.stock import (
    MAX_MONEY,
    MONEY,
    ZERO,
    base_quantity,
    find_batch,
    inventory_access,
    lock_products,
    post_stock,
    shop_date,
)


def _opening_lot(
    db: Session,
    product: Product,
    quantity: Decimal,
    *,
    batch: MedicineBatch | None,
    unit_cost: Decimal | None,
) -> StockLot:
    """Create the provenance lot for a positive stock movement.

    ``cost_amount`` stays NULL when no per-unit cost is known — the valuation
    report then classifies the stock as *unvalued* rather than inventing a
    cost. That matches how the opening-balance migration treats legacy stock.
    """
    cost = (unit_cost * quantity).quantize(MONEY) if unit_cost is not None else None
    if cost is not None and cost > MAX_MONEY:
        raise ValidationError("Opening stock value exceeds the supported limit")
    lot = StockLot(
        product_id=product.id,
        batch_id=batch.id if batch else None,
        quantity_received=quantity,
        quantity_remaining=quantity,
        cost_amount=cost,
    )
    db.add(lot)
    db.flush()
    return lot


def _medicine_batch(
    db: Session,
    principal: Principal,
    product: Product,
    line: OpeningBatchLine,
    today: date,
) -> MedicineBatch:
    """Find or create the batch for one opening line, rejecting conflicts.

    An existing batch for the same product/number is reused **only** when its
    recorded facts agree with the incoming line. A different expiry,
    manufacture date or cost for the same batch number is a data-quality problem
    the owner must resolve, not something opening stock should silently merge.
    """
    if line.expiry_date <= today:
        raise ValidationError(
            "Opening stock cannot include an already-expired batch",
            details={"batch_number": line.batch_number},
        )
    number = line.batch_number.strip()
    candidates = db.scalars(
        select(MedicineBatch)
        .where(
            MedicineBatch.shop_id == principal.shop_id,
            MedicineBatch.product_id == product.id,
            func.upper(func.btrim(MedicineBatch.batch_number)) == number.upper(),
        )
        .order_by(MedicineBatch.id)
        .with_for_update(key_share=True)
    ).all()
    if len(candidates) > 1:
        raise ConflictError(
            "More than one batch shares this number and product; reconcile them first",
            details={"batch_number": number},
        )
    if candidates:
        batch = candidates[0]
        conflicts = []
        if batch.expiry_date != line.expiry_date:
            conflicts.append("expiry_date")
        if (
            line.manufacture_date
            and batch.manufacture_date
            and batch.manufacture_date != line.manufacture_date
        ):
            conflicts.append("manufacture_date")
        if conflicts:
            raise ConflictError(
                "Batch already exists with conflicting details",
                details={"batch_number": number, "fields": conflicts},
            )
        if batch.quarantined or not batch.is_active:
            raise ConflictError(
                "Release or resolve the existing batch before adding opening stock",
                details={"batch_number": number},
            )
        if line.unit_cost is not None:
            cost = line.unit_cost.quantize(MONEY)
            if batch.purchase_cost is not None and batch.purchase_cost != cost:
                raise ConflictError(
                    "Batch already exists with a different recorded cost",
                    details={"batch_number": number},
                )
            batch.purchase_cost = cost
        if line.manufacture_date and batch.manufacture_date is None:
            batch.manufacture_date = line.manufacture_date
        return batch

    batch = MedicineBatch(
        shop_id=principal.shop_id,
        product_id=product.id,
        supplier_id=None,
        batch_number=number,
        expiry_date=line.expiry_date,
        manufacture_date=line.manufacture_date,
        purchase_cost=line.unit_cost.quantize(MONEY) if line.unit_cost is not None else None,
        quantity_on_hand=ZERO,
        quantity_received=ZERO,
    )
    db.add(batch)
    db.flush()
    return batch


def _validate_batch_identities(lines: list[OpeningBatchLine]) -> None:
    """Reject two lines for the same (batch_number, expiry).

    That would book a double opening for one physical batch — the exact
    conflict the import preview advertises.
    """
    seen: dict[tuple[str, date], int] = {}
    for line in lines:
        identity = (line.batch_number.strip().upper(), line.expiry_date)
        if identity in seen:
            raise ConflictError(
                "Duplicate batch in the opening request",
                details={"batch_number": line.batch_number, "line": seen[identity]},
            )
        seen[identity] = len(seen) + 1


def post_opening_stock(
    db: Session, principal: Principal, body: OpeningStockWrite, key: str
) -> OpeningStockResult:
    """Post an audited opening balance for one product.

    Idempotent on ``key``: a retry with the same key returns the original
    result, a retry with a different body under the same key is a conflict.
    """
    inventory_access(principal, write=True)

    try:
        record = reserve_request(
            db,
            principal.shop_id,
            key,
            fingerprint({"action": "opening", "body": body.model_dump(mode="json")}),
        )
        if record.response_body is not None:
            result = OpeningStockResult.model_validate(record.response_body)
            db.commit()
            return result

        product_id, reference = _apply_opening(db, principal, body)
        db.flush()
        value = stock_value(db, principal.shop_id, product_id)
        result = OpeningStockResult(
            **value.model_dump(),
            reference_id=reference,
            batches=_opening_batches(db, principal.shop_id, product_id, reference),
        )
        record.response_body = result.model_dump(mode="json")
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


def _apply_opening(db: Session, principal: Principal, body: OpeningStockWrite) -> tuple[UUID, UUID]:
    """Validate and post the movement(s). Returns (product_id, reference)."""
    product = lock_products(db, principal.shop_id, [body.product_id]).get(body.product_id)
    if product is None:
        raise NotFoundError("Product not found")
    if not product.is_active:
        raise ValidationError("Cannot post opening stock for an inactive product")
    if not product.is_stock_tracked:
        raise ValidationError(
            "Untracked loose products never hold stock; opening stock is not allowed"
        )

    reference = uuid.uuid4()
    today = shop_date(db, principal.shop_id)
    total = ZERO
    batch_ids: list[str] = []

    if product.is_medicine:
        if not body.batches:
            raise ValidationError(
                "A medicine needs at least one batch line for opening stock",
                details={"product_id": str(product.id)},
            )
        _validate_batch_identities(body.batches)
        for line in body.batches:
            qty = base_quantity(product, line.quantity, 1)
            batch = _medicine_batch(db, principal, product, line, today)
            lot = _opening_lot(db, product, qty, batch=batch, unit_cost=line.unit_cost)
            post_stock(
                db,
                principal,
                product,
                qty,
                movement_type="opening",
                reference_type="opening",
                reference_id=reference,
                batch=batch,
                lot=lot,
                note=body.reason,
            )
            batch.quantity_received += qty
            total += qty
            batch_ids.append(str(batch.id))
    else:
        if body.batches:
            raise ValidationError(
                "Only a medicine product can carry batches",
                details={"product_id": str(product.id)},
            )
        if body.quantity is None:
            raise ValidationError("quantity is required for a non-medicine product")
        qty = base_quantity(product, body.quantity, 1)
        lot = _opening_lot(db, product, qty, batch=None, unit_cost=body.unit_cost)
        post_stock(
            db,
            principal,
            product,
            qty,
            movement_type="opening",
            reference_type="opening",
            reference_id=reference,
            lot=lot,
            note=body.reason,
        )
        total = qty

    audit(
        db,
        principal,
        "stock.opening",
        "product",
        product.id,
        reference_id=str(reference),
        quantity=str(total),
        reason=body.reason,
        medicine_batches=batch_ids or None,
    )
    return product.id, reference


def _opening_batches(
    db: Session, shop_id: UUID, product_id: UUID, reference: UUID
) -> list[OpeningBatchResult]:
    """Batches touched by this opening movement, for the API response."""
    rows = db.execute(
        select(MedicineBatch, func.sum(StockMovement.quantity))
        .join(StockMovement, StockMovement.batch_id == MedicineBatch.id)
        .where(
            MedicineBatch.shop_id == shop_id,
            MedicineBatch.product_id == product_id,
            StockMovement.reference_type == "opening",
            StockMovement.reference_id == reference,
        )
        .group_by(MedicineBatch.id)
        .order_by(MedicineBatch.expiry_date, MedicineBatch.batch_number)
    ).all()
    return [
        OpeningBatchResult(
            batch_id=batch.id,
            batch_number=batch.batch_number,
            expiry_date=batch.expiry_date,
            quantity=qty,
        )
        for batch, qty in rows
    ]


# ---------------------------------------------------------------------------
# Stock count correction — absolute physical count → adjustment movement
# ---------------------------------------------------------------------------


def correct_stock_count(
    db: Session, principal: Principal, body: CountCorrectionWrite, key: str
) -> StockValue:
    """Reconcile a product/batch to an absolute counted quantity.

    Posts an ``adjustment`` movement for the delta (positive or negative) so the
    ledger keeps its full history and the projection lands on the count. A count
    that matches the projection posts nothing but is still audited. Negative
    physical stock is impossible: the counted value is non-negative and the
    delta is applied to a locked row.
    """
    inventory_access(principal, write=True)

    try:
        record = reserve_request(
            db,
            principal.shop_id,
            key,
            fingerprint({"action": "stock.count", "body": body.model_dump(mode="json")}),
        )
        if record.response_body is not None:
            result = StockValue.model_validate(record.response_body)
            db.commit()
            return result

        product = lock_products(db, principal.shop_id, [body.product_id]).get(body.product_id)
        if product is None:
            raise NotFoundError("Product not found")
        if not product.is_stock_tracked:
            raise ValidationError("Untracked loose products keep no countable stock")
        batch = find_batch(db, principal.shop_id, body.batch_id) if body.batch_id else None
        if product.is_medicine != bool(batch) or (batch and batch.product_id != product.id):
            raise ValidationError("A matching batch is required for medicine stock counts")

        counted = base_quantity(product, body.counted_quantity, 1)
        physical = batch.quantity_on_hand if batch else product.stock_on_hand
        reserved = batch.held_quantity if batch else product.held_quantity
        if counted < reserved:
            raise ValidationError(
                "Counted quantity is below the quantity held for pending returns",
                details={"held": str(reserved)},
            )
        delta = counted - physical
        reference = uuid.uuid4()
        if delta != ZERO:
            post_stock(
                db,
                principal,
                product,
                delta,
                movement_type="adjustment",
                reference_type="stock_count",
                reference_id=reference,
                batch=batch,
                note=body.reason,
            )

        audit(
            db,
            principal,
            "stock.count",
            "product",
            product.id,
            batch_id=str(batch.id) if batch else None,
            reason=body.reason,
            before=str(physical),
            counted=str(counted),
            delta=str(delta),
            movement_reference=str(reference),
        )
        db.flush()
        result = stock_value(db, principal.shop_id, product.id)
        record.response_body = result.model_dump(mode="json")
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise
