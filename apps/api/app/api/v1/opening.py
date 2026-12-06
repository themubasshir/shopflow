"""Phase 4C: opening inventory, stock counts and bulk opening import.

Writes require ``catalog:write`` — the same gate the rest of inventory
management uses, so a cashier cannot post opening stock. The gate is a
dependency rather than an in-handler check so an unauthorised caller gets 403
before FastAPI validates the body; a cashier should never learn which fields a
modal accepts.

Opening stock is a distinct endpoint from ``/inventory/adjustments`` because it
carries batch/cost provenance and is never a purchasing event.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, File, Header, HTTPException, Response, UploadFile
from sqlalchemy.orm import Session

from app.api.deps import Principal, get_authenticated_principal
from app.db.session import get_db
from app.schemas.opening_stock import (
    CountCorrectionWrite,
    OpeningImportCommit,
    OpeningImportPreview,
    OpeningImportReport,
    OpeningStockResult,
    OpeningStockWrite,
)
from app.schemas.purchasing import StockValue
from app.services import opening_import, opening_stock
from app.services.opening_import import OpeningImportError

router = APIRouter(prefix="/inventory", tags=["inventory"])
Db = Annotated[Session, Depends(get_db)]
Caller = Annotated[Principal, Depends(get_authenticated_principal)]
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=120)]

_XLSX_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _writer(principal: Caller) -> Principal:
    """Authorise a stock write before the request body is parsed."""
    principal.require_write("catalog:write")
    return principal


Writer = Annotated[Principal, Depends(_writer)]


@router.post("/opening", response_model=OpeningStockResult, status_code=201)
def post_opening(
    body: OpeningStockWrite, db: Db, principal: Writer, key: Key
) -> OpeningStockResult:
    return opening_stock.post_opening_stock(db, principal, body, key)


@router.post("/counts", response_model=StockValue)
def post_count(body: CountCorrectionWrite, db: Db, principal: Writer, key: Key) -> StockValue:
    return opening_stock.correct_stock_count(db, principal, body, key)


@router.get("/opening/template")
def download_template(principal: Writer) -> Response:
    return Response(
        content=opening_import.build_template(),
        media_type=_XLSX_MEDIA,
        headers={"Content-Disposition": 'attachment; filename="shopflow-opening-stock.xlsx"'},
    )


@router.post("/opening/imports/preview", response_model=OpeningImportPreview)
async def preview_import(
    principal: Writer, db: Db, file: UploadFile = File(...)
) -> OpeningImportPreview:
    raw = await file.read()
    try:
        return opening_import.preview_import(db, principal, file.filename or "", raw)
    except OpeningImportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/opening/imports/commit", response_model=OpeningImportReport)
def commit_import(
    body: OpeningImportCommit, db: Db, principal: Writer, key: Key
) -> OpeningImportReport:
    return opening_import.commit_import(db, principal, body, key)
