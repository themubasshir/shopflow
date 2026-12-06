"""Verify the Phase 4C opening-stock workflows in a browser and reconcile the ledger.

Boots a real API and a production build of the web app against the isolated
``shopflow_test`` database, drives ``tests/opening-e2e.mjs`` in both locales at
desktop and mobile widths, then asserts the database agrees with what the UI
reported:

* every product's ``stock_on_hand`` equals ``SUM(stock_movements.quantity)``,
* the opening movements carry ``movement_type='opening'`` and a reference,
* the medicine batch holds the counted quantity,
* opening stock created **no** purchase, supplier debt, payment or invoice.

Fixtures created by the run are deactivated at teardown so the shared test
catalogue stays clean for the other suites.

Usage:
  cd apps/api; $env:PYTHONPATH='.'; python ../../scripts/verify_opening.py
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session
from verify_receipts import API, ROOT, WEB, port, stop, test_engine, wait_ready

from app.models import (
    Invoice,
    MedicineBatch,
    Payment,
    Product,
    Purchase,
    StockLot,
    StockMovement,
    Supplier,
    SupplierLedger,
)


def counts(db: Session) -> dict[str, int]:
    """Row counts for the tables opening stock must never touch."""
    return {
        name: db.scalar(select(func.count()).select_from(model)) or 0
        for name, model in (
            ("purchases", Purchase),
            ("supplier_ledger", SupplierLedger),
            ("payments", Payment),
            ("invoices", Invoice),
            ("suppliers", Supplier),
        )
    }


def reconcile(db: Session, proofs: list[dict], before: dict[str, int]) -> list[Product]:
    """Assert the ledger and the absence of purchasing side-effects."""
    touched: list[Product] = []
    for proof in proofs:
        product = db.get(Product, UUID(proof["product"]))
        medicine = db.get(Product, UUID(proof["medicine"]))
        touched.extend([product, medicine])

        ledger = db.scalar(
            select(func.sum(StockMovement.quantity)).where(StockMovement.product_id == product.id)
        )
        openings = db.scalars(
            select(StockMovement).where(
                StockMovement.product_id == product.id,
                StockMovement.movement_type == "opening",
            )
        ).all()
        assert product.stock_on_hand == ledger, (
            f"{proof['sku']}: projection {product.stock_on_hand} != ledger {ledger}"
        )
        assert Decimal(product.stock_on_hand) == Decimal("21")
        assert len(openings) == 1 and openings[0].reference_id == UUID(proof["opening_reference"])
        assert openings[0].quantity == Decimal("24")

        # The count correction is an adjustment, never a second opening.
        adjustments = db.scalars(
            select(StockMovement).where(
                StockMovement.product_id == product.id,
                StockMovement.movement_type == "adjustment",
            )
        ).all()
        assert len(adjustments) == 1 and adjustments[0].quantity == Decimal("-3")

        # Opening stock creates a provenance lot so valuation can report it.
        lot = db.scalar(select(StockLot).where(StockLot.product_id == product.id))
        assert lot is not None and lot.purchase_item_id is None
        assert Decimal(lot.cost_amount) == Decimal("360.00")  # 24 * 15

        # Medicine: batch total matches the product projection and the count.
        batch = db.scalar(
            select(MedicineBatch).where(
                MedicineBatch.product_id == medicine.id,
                MedicineBatch.batch_number == proof["batch"],
            )
        )
        assert batch is not None, f"missing batch {proof['batch']}"
        assert batch.supplier_id is None, "opening stock must not invent a supplier"
        assert batch.quantity_on_hand == medicine.stock_on_hand == Decimal("9")
        assert str(batch.expiry_date) == "2028-06-30"

        # Bulk-imported rows landed through the same service.
        for sku in proof["bulkSkus"]:
            row = db.scalar(select(Product).where(Product.sku == sku))
            assert row is not None, f"bulk row {sku} was not applied"
            touched.append(row)
            bulk_ledger = db.scalar(
                select(func.sum(StockMovement.quantity)).where(StockMovement.product_id == row.id)
            )
            assert row.stock_on_hand == bulk_ledger > 0

    after = counts(db)
    assert after == before, f"opening stock must not create purchases: {before} -> {after}"
    print(
        f"reconciled {len(proofs)} runs: ledger == projection, batches intact, "
        f"no purchase/debt/payment/invoice rows created ({after})",
        flush=True,
    )
    return touched


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--screenshots", type=Path, default=ROOT / ".local" / "opening-evidence"
    )
    args = parser.parse_args()
    engine, url = test_engine()
    if not (WEB / ".next" / "BUILD_ID").exists():
        raise SystemExit("Run npm run build in apps/web before browser verification.")

    with Session(engine) as db, ExitStack() as stack:
        before = counts(db)
        api_port, web_port = port(), port()
        while web_port == api_port:
            web_port = port()
        api_url = f"http://127.0.0.1:{api_port}"
        origin = f"http://127.0.0.1:{web_port}"
        env = dict(
            os.environ,
            DATABASE_URL=url,
            ENVIRONMENT="test",
            DEMO_MODE="false",
            # The web build bakes its API address in at build time, so the
            # running server is pointed at the throwaway API explicitly.
            SHOPFLOW_API_URL=api_url + "/api/v1",
            NEXT_PUBLIC_API_URL=api_url + "/api/v1",
            SHOPFLOW_WEB_ORIGIN=origin,
            NEXT_TELEMETRY_DISABLED="1",
            PYTHONPATH=str(API),
        )
        scratch = ROOT / ".local"
        scratch.mkdir(exist_ok=True)
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=scratch)))
        results_file = tmp / "results.json"

        def start(name, command, cwd, ready):
            logfile = scratch / f"opening-{name}.log"
            stream = stack.enter_context(logfile.open("w", encoding="utf-8"))
            child = subprocess.Popen(
                command, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT
            )
            stack.callback(stop, child)
            wait_ready(ready, child, logfile)

        start(
            "api",
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(api_port),
            ],
            API,
            api_url + "/api/v1/health",
        )
        start(
            "web",
            [
                "node",
                "node_modules/next/dist/bin/next",
                "start",
                "--hostname",
                "127.0.0.1",
                "--port",
                str(web_port),
            ],
            WEB,
            origin + "/en/login",
        )

        def run_e2e() -> None:
            subprocess.run(
                [
                    "node",
                    "tests/opening-e2e.mjs",
                    origin,
                    str(results_file),
                    str(args.screenshots.resolve()),
                ],
                cwd=WEB,
                # The suite talks to the API directly for its own assertions, so it
                # must inherit the harness env — without it, NEXT_PUBLIC_API_URL
                # falls back to :8001 and the checks hit a different database.
                env=env,
                check=True,
            )

        run_e2e()

        proofs = json.loads(results_file.read_text(encoding="utf-8"))
        db.expire_all()
        touched = reconcile(db, proofs, before)

        def restore() -> None:
            db.expire_all()
            for product in touched:
                fresh = db.get(Product, product.id)
                if fresh is not None:
                    fresh.is_active = False
            db.commit()

        restore()


if __name__ == "__main__":
    main()
