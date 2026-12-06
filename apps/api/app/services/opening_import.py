"""Phase 4C: bulk opening-stock import from XLSX/CSV.

The flow mirrors the catalog importer: a **preview** classifies every row, then
a separate **commit** re-validates against the live catalog and posts through
the canonical opening-stock path. Two guarantees the shop asked for are enforced
by construction rather than by convention:

* **Exact SKU matching.** ``products.sku`` has a per-shop unique constraint, so
  an exact match is unambiguous. A near-miss is an invalid row, never a guess.
* **No silent partial failures.** The whole file is one transaction. If a single
  row fails validation at commit time the request is rejected and nothing is
  posted — the operator fixes the sheet and retries. The preview's
  ``can_commit`` flag is only true when every row is ``valid``.

Sizes are bounded (2 MB / 5,000 rows) so a malformed upload cannot pin a worker.
"""

from __future__ import annotations

import io
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import Principal
from app.core.errors import ValidationError
from app.models import MedicineBatch, Product, ProductUnit, StockLot, StockMovement
from app.schemas.opening_stock import (
    OpeningImportCommit,
    OpeningImportPreview,
    OpeningImportPreviewRow,
    OpeningImportReport,
    OpeningImportResultRow,
    OpeningImportRow,
    OpeningImportRowError,
    OpeningStockWrite,
)
from app.services.idempotency import fingerprint, reserve_request
from app.services.opening_stock import _apply_opening
from app.services.purchasing import audit
from app.services.stock import (
    base_quantity,
    inventory_access,
    lock_products,
    shop_date,
)

MAX_IMPORT_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_IMPORT_ROWS = 5000

# Column order in the template and the only headers we read.
TEMPLATE_COLUMNS: tuple[str, ...] = (
    "sku",
    "quantity",
    "unit",
    "batch_number",
    "expiry_date",
    "manufacture_date",
    "unit_cost",
    "note",
)

TEMPLATE_EXAMPLE_ROWS: tuple[tuple[str, ...], ...] = (
    ("SKU-GROCERY-001", "24", "piece", "", "", "", "180.00", "Shelf count"),
    ("SKU-WEIGHED-001", "12.5", "kg", "", "", "", "95.00", "Loose rice"),
    ("SKU-MEDICINE-001", "20", "piece", "B-2026-01", "2027-06-30", "2025-01-15", "12.50", ""),
)


class OpeningImportError(Exception):
    """Raised for structural problems with the uploaded file (not row data)."""


# ---------------------------------------------------------------------------
# Template
# ---------------------------------------------------------------------------


def build_template() -> bytes:
    """Return a ready-to-fill .xlsx with headers, examples and a help sheet."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    sheet = wb.active
    sheet.title = "Opening Stock"
    bold = Font(bold=True)
    fill = PatternFill("solid", fgColor="DDEBF7")
    for col, header in enumerate(TEMPLATE_COLUMNS, start=1):
        cell = sheet.cell(row=1, column=col, value=header)
        cell.font = bold
        cell.fill = fill
    for r, example in enumerate(TEMPLATE_EXAMPLE_ROWS, start=2):
        for c, value in enumerate(example, start=1):
            sheet.cell(row=r, column=c, value=value)
    widths = {"A": 22, "B": 12, "C": 10, "D": 18, "E": 14, "F": 18, "G": 12, "H": 30}
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = "A2"

    help_sheet = wb.create_sheet("Instructions")
    lines = [
        "ShopFlow opening stock import",
        "",
        "Fill one row per product you already hold at the start of using ShopFlow.",
        "Delete the example rows before uploading.",
        "",
        "sku              Exact product SKU. Must already exist in the catalog.",
        "quantity         Amount on hand, in the unit named in the next column.",
        "unit             piece / pack / carton / kg / gram. Leave blank to use the",
        "                 product's own base unit.",
        "batch_number     Medicines only. Use the manufacturer's batch number.",
        "expiry_date      Medicines only, format YYYY-MM-DD.",
        "manufacture_date Optional, format YYYY-MM-DD.",
        "unit_cost        Actual purchase cost per base unit in BDT. Leave blank if",
        "                 unknown (stock is then reported as unvalued).",
        "note             Optional free text stored on the movement.",
        "",
        "Weighed products: 250 grams can be entered as quantity=250 unit=gram,",
        "or quantity=0.250 unit=kg. Both become 0.250 kg.",
        "",
        "The preview must be completely clean before the import can be confirmed.",
        "Nothing is saved until you confirm, and a failed row cancels the whole file.",
    ]
    for r, line in enumerate(lines, start=1):
        help_sheet.cell(row=r, column=1, value=line)
    help_sheet.column_dimensions["A"].width = 100

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _norm(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _read_rows(filename: str, raw: bytes) -> list[tuple[int, dict[str, str]]]:
    if not raw:
        raise OpeningImportError("Uploaded file is empty")
    if len(raw) > MAX_IMPORT_BYTES:
        raise OpeningImportError("File exceeds the 2 MB limit")
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext == "csv":
        rows = _read_csv(raw)
    elif ext in {"xlsx", "xlsm"}:
        rows = _read_xlsx(raw)
    else:
        raise OpeningImportError("Only .csv and .xlsx files are supported")
    if len(rows) > MAX_IMPORT_ROWS:
        raise OpeningImportError(f"Too many rows (limit {MAX_IMPORT_ROWS})")
    if not rows:
        raise OpeningImportError("The file has no data rows")
    return rows


def _read_csv(raw: bytes) -> list[tuple[int, dict[str, str]]]:
    import csv

    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise OpeningImportError("CSV has no header row")
    headers = [(h or "").strip().lower() for h in reader.fieldnames]
    rows = []
    for i, record in enumerate(reader, start=2):
        if not any((v or "").strip() for v in record.values()):
            continue
        rows.append(
            (
                i,
                {headers[j]: (record.get(reader.fieldnames[j]) or "") for j in range(len(headers))},
            )
        )
    return rows


def _read_xlsx(raw: bytes) -> list[tuple[int, dict[str, str]]]:
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except InvalidFileException as exc:
        raise OpeningImportError("Not a valid XLSX file") from exc
    except Exception as exc:  # surface a friendly parse message
        raise OpeningImportError(f"Could not read XLSX: {exc}") from exc

    sheet = workbook.worksheets[0]
    iterator = sheet.iter_rows(values_only=True)
    try:
        header_row = next(iterator)
    except StopIteration as exc:
        raise OpeningImportError("XLSX is empty") from exc
    headers = [_norm(cell).lower() for cell in header_row]
    rows = []
    for i, record in enumerate(iterator, start=2):
        if record is None or not any(cell not in (None, "") for cell in record):
            continue
        rows.append(
            (
                i,
                {headers[j]: _norm(record[j]) for j in range(min(len(headers), len(record)))},
            )
        )
    return rows


def _decimal(value: str, *, row: int, field: str) -> Decimal:
    try:
        return Decimal(value.replace(",", "").strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ValidationError(f"Row {row}: {field} '{value}' is not a number") from exc


def _date(value: str, *, row: int, field: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValidationError(f"Row {row}: {field} must be YYYY-MM-DD") from exc


def _parse_row(row: int, mapping: dict[str, str]) -> OpeningImportRow:
    def get(*keys: str) -> str:
        for key in keys:
            value = mapping.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        return ""

    sku = get("sku", "product_sku")
    if not sku:
        raise ValidationError(f"Row {row}: sku is required")
    raw_qty = get("quantity", "qty")
    if not raw_qty:
        raise ValidationError(f"Row {row}: quantity is required")

    unit_cost = get("unit_cost", "cost")
    expiry = get("expiry_date", "expiry")
    manufacture = get("manufacture_date", "manufactured", "mfg_date")
    return OpeningImportRow(
        row=row,
        sku=sku,
        quantity=_decimal(raw_qty, row=row, field="quantity"),
        input_unit=get("unit") or None,
        batch_number=get("batch_number", "batch") or None,
        expiry_date=_date(expiry, row=row, field="expiry_date") if expiry else None,
        manufacture_date=(
            _date(manufacture, row=row, field="manufacture_date") if manufacture else None
        ),
        unit_cost=_decimal(unit_cost, row=row, field="unit_cost") if unit_cost else None,
        note=get("note", "reason") or None,
    )


# ---------------------------------------------------------------------------
# Validation shared by preview and commit
# ---------------------------------------------------------------------------


def _unit_factors(db: Session, product_ids: list[UUID]) -> dict[UUID, dict[str, Decimal]]:
    """Map each product's configured unit names to their base-unit factor.

    Covers the metric aliases (gram/ml) as well as packs, cartons, strips and
    anything else the owner defined on the product — a 12-piece pack entered as
    "1 carton" converts through the factor stored on ``product_units``, not a
    guess made by the importer.
    """
    factors: dict[UUID, dict[str, Decimal]] = defaultdict(dict)
    if not product_ids:
        return factors
    for unit in db.scalars(select(ProductUnit).where(ProductUnit.product_id.in_(product_ids))):
        factors[unit.product_id][(unit.name or "").strip().lower()] = unit.conversion_factor
    return factors


def _convert(
    product: Product, row: OpeningImportRow, factors: dict[str, Decimal] | None = None
) -> Decimal:
    """Convert the entered amount into the product's base unit."""
    entered = (row.input_unit or "").strip().lower()
    base = (product.unit or "").strip().lower()
    factors = factors or {}
    if entered in {"", base}:
        factor = Decimal(1)
    elif (base, entered) in {("kg", "gram"), ("litre", "ml")}:
        factor = Decimal("0.001")
    elif (base, entered) in {("gram", "kg"), ("ml", "litre")}:
        factor = Decimal(1000)
    elif entered in factors:
        # A configured unit (pack, carton, strip…) with its own factor.
        factor = factors[entered]
    else:
        raise ValidationError(
            f"unit '{row.input_unit}' cannot be converted to this product's base unit "
            f"'{product.unit}'"
        )
    return base_quantity(product, row.quantity, factor)


def _has_purchase_history(db: Session, product_id: UUID) -> bool:
    return (
        db.scalar(
            select(StockLot.id).where(
                StockLot.product_id == product_id, StockLot.purchase_item_id.is_not(None)
            )
        )
        is not None
    )


def _validate(
    db: Session,
    principal: Principal,
    row: OpeningImportRow,
    product: Product | None,
    factors: dict[str, Decimal] | None = None,
    today: date | None = None,
) -> list[OpeningImportRowError]:
    """Return the row's validation errors (empty = valid)."""
    errors: list[OpeningImportRowError] = []
    if product is None:
        errors.append(
            OpeningImportRowError(row=row.row, field="sku", message="No product with this SKU")
        )
        return errors
    if not product.is_stock_tracked:
        errors.append(
            OpeningImportRowError(
                row=row.row,
                field="sku",
                message="Untracked loose product cannot hold opening stock",
            )
        )
    if not product.is_active:
        errors.append(
            OpeningImportRowError(row=row.row, field="sku", message="Product is inactive")
        )
    if _has_purchase_history(db, product.id):
        errors.append(
            OpeningImportRowError(
                row=row.row,
                field="sku",
                message="Product already has purchase receipts — use a stock count instead",
            )
        )

    try:
        _convert(product, row, factors)
    except ValidationError as exc:
        errors.append(OpeningImportRowError(row=row.row, field="quantity", message=exc.message))

    if product.is_medicine:
        if not row.batch_number:
            errors.append(
                OpeningImportRowError(
                    row=row.row, field="batch_number", message="A medicine needs a batch number"
                )
            )
        if row.expiry_date is None:
            errors.append(
                OpeningImportRowError(
                    row=row.row, field="expiry_date", message="A medicine needs an expiry date"
                )
            )
        elif today is not None and row.expiry_date <= today:
            errors.append(
                OpeningImportRowError(
                    row=row.row,
                    field="expiry_date",
                    message="Batch has already expired; opening stock cannot include it",
                )
            )
    elif row.batch_number or row.expiry_date or row.manufacture_date:
        errors.append(
            OpeningImportRowError(
                row=row.row,
                field="batch_number",
                message="Only medicines may specify batch details",
            )
        )
    if row.manufacture_date and row.expiry_date and row.manufacture_date > row.expiry_date:
        errors.append(
            OpeningImportRowError(
                row=row.row,
                field="manufacture_date",
                message="manufacture_date must be on or before expiry_date",
            )
        )
    return errors


def _batch_conflict(db: Session, product: Product, row: OpeningImportRow) -> str | None:
    """A short human message when the row's batch contradicts existing stock.

    Comparison is trimmed and case-insensitive, matching how the posting
    service looks a batch up — otherwise the preview could say "clean" and the
    commit would then reject the row.
    """
    if not product.is_medicine or not row.batch_number or row.expiry_date is None:
        return None

    existing = db.scalar(
        select(MedicineBatch)
        .where(
            MedicineBatch.shop_id == product.shop_id,
            MedicineBatch.product_id == product.id,
            func.upper(func.btrim(MedicineBatch.batch_number)) == row.batch_number.strip().upper(),
        )
        .order_by(MedicineBatch.id)
    )
    if existing is None:
        return None
    if existing.expiry_date != row.expiry_date:
        return (
            f"Batch {row.batch_number} already exists with expiry "
            f"{existing.expiry_date.isoformat()}"
        )
    if (
        row.manufacture_date
        and existing.manufacture_date
        and existing.manufacture_date != row.manufacture_date
    ):
        return f"Batch {row.batch_number} already exists with a different manufacture date"
    if existing.quarantined or not existing.is_active:
        return f"Batch {row.batch_number} is quarantined or inactive; resolve it first"
    return None


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


def preview_import(
    db: Session, principal: Principal, filename: str, raw: bytes
) -> OpeningImportPreview:
    inventory_access(principal, write=True)
    parsed = _read_rows(filename, raw)

    skus = list({mapping.get("sku", "").strip() for _, mapping in parsed if mapping.get("sku")})
    products = {
        p.sku: p
        for p in db.scalars(
            select(Product).where(Product.shop_id == principal.shop_id, Product.sku.in_(skus))
        )
    }
    factors = _unit_factors(db, [p.id for p in products.values()])
    today = shop_date(db, principal.shop_id)

    seen: set[str] = set()
    rows: list[OpeningImportPreviewRow] = []
    counts = {"valid": 0, "invalid": 0, "duplicate": 0, "conflict": 0}

    for row_no, mapping in parsed:
        try:
            data = _parse_row(row_no, mapping)
        except ValidationError as exc:
            counts["invalid"] += 1
            rows.append(
                OpeningImportPreviewRow(
                    row=row_no,
                    status="invalid",
                    sku=mapping.get("sku") or None,
                    errors=[OpeningImportRowError(row=row_no, message=exc.message)],
                )
            )
            continue

        key = data.sku.strip().upper()
        product = products.get(data.sku) or products.get(key)
        product_factors = factors.get(product.id, {}) if product else {}
        errors = _validate(db, principal, data, product, product_factors, today)

        if key in seen:
            counts["duplicate"] += 1
            rows.append(
                OpeningImportPreviewRow(
                    row=row_no,
                    status="duplicate",
                    sku=data.sku,
                    product_name=product.name_en if product else None,
                    product_name_bn=product.name_bn if product else None,
                    errors=[
                        OpeningImportRowError(
                            row=row_no,
                            field="sku",
                            message="SKU listed more than once in this file",
                        ),
                        *errors,
                    ],
                    data=data,
                )
            )
            continue
        seen.add(key)

        if errors:
            counts["invalid"] += 1
            rows.append(
                OpeningImportPreviewRow(
                    row=row_no,
                    status="invalid",
                    sku=data.sku,
                    product_name=product.name_en if product else None,
                    product_name_bn=product.name_bn if product else None,
                    base_unit=product.unit if product else None,
                    errors=errors,
                    data=data,
                )
            )
            continue

        conflict = _opening_conflict(db, product, data) if product is not None else None
        if conflict:
            counts["conflict"] += 1
            rows.append(
                OpeningImportPreviewRow(
                    row=row_no,
                    status="conflict",
                    sku=data.sku,
                    product_name=product.name_en,
                    product_name_bn=product.name_bn,
                    base_unit=product.unit,
                    base_quantity=_convert(product, data, product_factors),
                    errors=[OpeningImportRowError(row=row_no, field="sku", message=conflict)],
                    data=data,
                )
            )
            continue

        counts["valid"] += 1
        rows.append(
            OpeningImportPreviewRow(
                row=row_no,
                status="valid",
                sku=data.sku,
                product_name=product.name_en,
                product_name_bn=product.name_bn,
                base_unit=product.unit,
                base_quantity=_convert(product, data, product_factors),
                data=data,
            )
        )

    return OpeningImportPreview(
        filename=filename,
        total_rows=len(rows),
        valid_count=counts["valid"],
        invalid_count=counts["invalid"],
        duplicate_count=counts["duplicate"],
        conflict_count=counts["conflict"],
        rows=rows,
        can_commit=counts["valid"] == len(rows) and len(rows) > 0,
    )


# ---------------------------------------------------------------------------
# Commit
# ---------------------------------------------------------------------------


def _opening_conflict(db: Session, product: Product, row: OpeningImportRow) -> str | None:
    """Why this row is no longer an opening balance, if it isn't.

    Opening stock is a one-time go-live operation. A product that already holds
    stock (or has ledger history) must be corrected with a stock count — posting
    a second "opening" would hide a real discrepancy inside a go-live record.
    """
    if product.stock_on_hand > 0 or product.held_quantity > 0:
        return "Product already holds stock — use a stock count to correct it"
    if (
        db.scalar(select(StockMovement.id).where(StockMovement.product_id == product.id).limit(1))
        is not None
    ):
        return "Product already has stock history — use a stock count instead"
    return _batch_conflict(db, product, row)


def _body_for(
    product: Product, row: OpeningImportRow, factors: dict[str, Decimal] | None = None
) -> OpeningStockWrite:
    """Turn an import row into the canonical opening-stock request."""
    base = _convert(product, row, factors)
    note = (row.note or f"Bulk opening import row {row.row}").strip()
    if product.is_medicine:
        return OpeningStockWrite(
            product_id=product.id,
            batches=[
                {
                    "batch_number": row.batch_number or "",
                    "expiry_date": row.expiry_date,
                    "manufacture_date": row.manufacture_date,
                    "quantity": base,
                    "unit_cost": row.unit_cost,
                }
            ],
            reason=note,
        )
    return OpeningStockWrite(
        product_id=product.id,
        quantity=base,
        unit_cost=row.unit_cost,
        reason=note,
    )


def commit_import(
    db: Session, principal: Principal, body: OpeningImportCommit, key: str
) -> OpeningImportReport:
    """Post every row in one transaction. Any failure rejects the whole file."""
    inventory_access(principal, write=True)

    try:
        record = reserve_request(
            db,
            principal.shop_id,
            key,
            fingerprint({"action": "opening.import", "body": body.model_dump(mode="json")}),
        )
        if record.response_body is not None:
            report = OpeningImportReport.model_validate(record.response_body)
            db.commit()
            return report

        skus = sorted({row.sku for row in body.rows})
        products = {
            p.sku: p
            for p in db.scalars(
                select(Product).where(Product.shop_id == principal.shop_id, Product.sku.in_(skus))
            )
        }
        # Load unit factors before locking so the conversion never re-queries
        # under the row locks taken below.
        factors = _unit_factors(db, [p.id for p in products.values()])
        today = shop_date(db, principal.shop_id)

        # Validate the entire file before posting anything.
        failures: list[OpeningImportResultRow] = []
        planned: list[tuple[OpeningImportRow, Product]] = []
        seen: set[str] = set()
        for row in body.rows:
            product = products.get(row.sku)
            sku_key = row.sku.strip().upper()
            product_factors = factors.get(product.id, {}) if product else {}
            errors = _validate(db, principal, row, product, product_factors, today)
            if sku_key in seen:
                errors.append(
                    OpeningImportRowError(
                        row=row.row, field="sku", message="SKU listed more than once"
                    )
                )
            seen.add(sku_key)
            if product is not None and not errors:
                conflict = _opening_conflict(db, product, row)
                if conflict:
                    errors.append(OpeningImportRowError(row=row.row, field="sku", message=conflict))
            if errors or product is None:
                failures.append(
                    OpeningImportResultRow(
                        row=row.row,
                        sku=row.sku,
                        status="error",
                        detail="; ".join(e.message for e in errors) or "Unknown product",
                    )
                )
            else:
                planned.append((row, product))

        if failures:
            raise ValidationError(
                "Import rejected: fix the listed rows and upload again. Nothing was saved.",
                details={"errors": [f.model_dump() for f in failures]},
            )

        # One product-level lock pass in ID order keeps lock ordering consistent
        # with every other stock writer, so a concurrent import and sale can
        # never deadlock; `_apply_opening` then finds its product already locked.
        lock_products(db, principal.shop_id, [product.id for _, product in planned])

        results: list[OpeningImportResultRow] = []
        for row, product in planned:
            row_factors = factors.get(product.id, {})
            product_id, reference = _apply_opening(
                db, principal, _body_for(product, row, row_factors)
            )
            results.append(
                OpeningImportResultRow(
                    row=row.row,
                    sku=row.sku,
                    status="posted",
                    product_id=product_id,
                    movement_reference=reference,
                )
            )

        audit(
            db,
            principal,
            "stock.opening.import",
            "shop",
            principal.shop_id,
            filename=body.filename,
            rows=len(results),
            skus=[row.sku for row, _ in planned],
        )
        db.flush()
        report = OpeningImportReport(
            filename=body.filename,
            requested=len(body.rows),
            posted=len(results),
            errors=0,
            results=results,
        )
        record.response_body = report.model_dump(mode="json")
        db.commit()
        return report
    except Exception:
        db.rollback()
        raise
