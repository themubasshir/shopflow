"""Shop identity for the app shell (Phase 4C).

The sidebar used to hardcode a "Demo data · v0.1" label, which leaked the demo
seed into a real deployment. The shell now renders the shop's actual configured
identity from this endpoint, so production shows the shop's own name instead.

Read-only and available to every signed-in user: the shop's own name is not
sensitive, and both cashiers and owners need it in the header/sidebar.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.api.deps import Principal, get_principal
from app.core.errors import NotFoundError
from app.db.session import get_db
from app.models import Shop
from app.schemas.shop import ShopOut

router = APIRouter(tags=["shop"])


@router.get("/shop", response_model=ShopOut)
def current_shop(
    principal: Principal = Depends(get_principal), db: Session = Depends(get_db)
) -> ShopOut:
    shop = db.scalar(
        select(Shop)
        .options(selectinload(Shop.counters))
        .where(Shop.id == principal.shop_id, Shop.is_active.is_(True))
    )
    if shop is None:
        raise NotFoundError("Shop not found")
    return ShopOut.model_validate(shop)
