"""Phase 4C: opening inventory + quick stock management + bulk Excel import.

The opening-stock endpoint is a *separate, audited operation* from purchasing:
it posts ``opening`` stock movements and lots/batches, but never touches
suppliers, purchases, supplier debt, payments, revenue or invoices. That is
enforced in ``app.services.opening_stock``, which only depends on the canonical
``post_stock`` helper and the ``AuditLog`` table.

All quantities here are in the product's **base unit** (piece for discrete
goods, kg for weighed goods). The UI converts packs/cartons/grams to base units
before calling the API; the server revalidates precision through
``base_quantity`` and never trusts a client-supplied ``stock_on_hand``.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.common import ORMModel

# Quantities mirror the DB column: 12 digits, 3 decimals (0.001 kg resolution).
BaseQuantity = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=3)]
# Per-unit purchase cost; 14 digits, 2 decimals (BDT poisha).
UnitCost = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class OpeningBatchLine(Input):
    """One medicine batch being introduced as opening stock.

    ``quantity`` is in the product's base unit. ``unit_cost`` is the **actual
    purchase cost per base unit** supplied by the owner — never inferred from
    MRP. ``batch_number`` + ``expiry_date`` identify the batch; a second line
    with the same pair is a conflicting duplicate and is rejected.
    """

    batch_number: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    expiry_date: date
    manufacture_date: date | None = None
    quantity: BaseQuantity
    unit_cost: UnitCost | None = None

    @model_validator(mode="after")
    def _dates_consistent(self) -> OpeningBatchLine:
        if self.manufacture_date and self.manufacture_date > self.expiry_date:
            raise ValueError("manufacture_date must be on or before expiry_date")
        return self


class OpeningStockWrite(Input):
    """Post opening inventory for one product.

    A product is either a plain tracked product (``quantity`` at product level)
    or a medicine (one or more ``batches``, whose quantities sum to the product
    total). Untracked loose items can never receive opening stock.
    """

    product_id: UUID
    quantity: BaseQuantity | None = None
    unit_cost: UnitCost | None = None
    batches: list[OpeningBatchLine] = Field(default_factory=list, max_length=200)
    reason: Annotated[str, StringConstraints(min_length=3, max_length=500)]

    @model_validator(mode="after")
    def _shape_consistent(self) -> OpeningStockWrite:
        if self.batches and self.quantity is not None:
            raise ValueError("Provide either quantity or batches, not both")
        if not self.batches and self.quantity is None:
            raise ValueError("Provide either quantity or at least one batch")
        if self.batches and self.unit_cost is not None:
            raise ValueError("Set unit_cost on each batch, not on the whole product")
        return self


class OpeningStockResult(ORMModel):
    """Result mirrors ``StockValue`` plus the audit reference and the batches
    that were created or topped up, so the UI can show what changed."""

    product_id: UUID
    quantity_on_hand: Decimal
    held_quantity: Decimal
    available: Decimal
    ledger_quantity: Decimal
    value: Decimal
    unvalued_quantity: Decimal
    low_stock_threshold: Decimal
    reference_id: UUID
    movement_type: Literal["opening"] = "opening"
    batches: list[OpeningBatchResult] = []


class OpeningBatchResult(BaseModel):
    batch_id: UUID
    batch_number: str
    expiry_date: date
    quantity: Decimal


# --- Bulk Excel import --------------------------------------------------------


class OpeningImportRow(Input):
    """A normalized opening-stock row parsed from the uploaded spreadsheet.

    ``sku`` is matched **exactly** against the catalog. ``quantity`` is in the
    product's base unit; for weighed products ``input_unit`` says how the value
    was entered (kg/gram) so the parser can convert to kg before validation.
    """

    row: int = Field(ge=1)
    sku: str = Field(min_length=1, max_length=64)
    # Strictly positive: an opening row can never subtract stock.
    quantity: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
    input_unit: str | None = Field(default=None, max_length=64)
    batch_number: str | None = Field(default=None, max_length=64)
    expiry_date: date | None = None
    manufacture_date: date | None = None
    unit_cost: Annotated[Decimal | None, Field(ge=0, max_digits=14, decimal_places=2)] = None
    note: str | None = Field(default=None, max_length=500)


class OpeningImportRowError(BaseModel):
    row: int
    field: str | None = None
    message: str


class OpeningImportPreviewRow(BaseModel):
    """One parsed row with its classification.

    ``status`` is one of:
    * ``valid``    — will post a new opening balance
    * ``invalid``  — fails validation (shown with errors, never posted)
    * ``duplicate``— the same SKU appears more than once in the file
    * ``conflict`` — posting it would collide with live stock (e.g. an
                     opening row for a medicine with existing batches that the
                     row does not account for, or a batch whose number/expiry
                     already exists with different data)
    """

    row: int
    status: Literal["valid", "invalid", "duplicate", "conflict"]
    sku: str | None = None
    product_name: str | None = None
    product_name_bn: str | None = None
    base_unit: str | None = None
    base_quantity: Decimal | None = None
    errors: list[OpeningImportRowError] = []
    data: OpeningImportRow | None = None


class OpeningImportPreview(BaseModel):
    filename: str
    total_rows: int
    valid_count: int
    invalid_count: int
    duplicate_count: int
    conflict_count: int
    rows: list[OpeningImportPreviewRow]
    # Commit is allowed only for a completely clean preview.
    can_commit: bool


class OpeningImportCommit(Input):
    """Confirmed rows from a clean preview.

    The server re-validates every row against the live catalog at commit time —
    the preview is advisory. Any row that is no longer valid aborts the whole
    commit so a bulk import is never partially applied.
    """

    filename: str = Field(min_length=1, max_length=255)
    rows: list[OpeningImportRow] = Field(min_length=1, max_length=5000)


class OpeningImportResultRow(BaseModel):
    row: int
    sku: str
    status: Literal["posted", "error"]
    detail: str | None = None
    product_id: UUID | None = None
    movement_reference: UUID | None = None


class OpeningImportReport(BaseModel):
    filename: str
    requested: int
    posted: int
    errors: int
    results: list[OpeningImportResultRow]


# --- Stock count / damage (reuse StockChange but expose a dedicated shape) ----


class CountCorrectionWrite(Input):
    """Reconcile physical stock to a counted value.

    ``counted_quantity`` is the **absolute** physical quantity found on the
    shelf, not a delta. The service posts the difference as an ``adjustment``
    movement and records before/after in the audit trail.
    """

    product_id: UUID
    batch_id: UUID | None = None
    counted_quantity: Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=3)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=500)]


class ConflictReport(BaseModel):
    """Raw conflict envelope shared by import preview/commit errors."""

    code: Literal["import_conflict"] = "import_conflict"
    message: str
    row: int | None = None
