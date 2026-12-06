# Phase 4C — Inventory reconciliation

Database: `shopflow_test`, a restore of the `shopflow_dev` snapshot taken
immediately before Phase 4C (`b4f7c2d9e6a1` applied). This is the
production-shaped copy: 21,893 products, 21,722 `medicine_details`, 75 finalized
invoices, 3 roles.

Every number below is produced by
`.local/reconcile_report.py` against that database. Nothing here is estimated.

---

## 1. Headline

| Check | Result |
|---|---|
| Products whose projection disagrees with the ledger | **1** (pre-existing, §5) |
| …among products that carry a Phase 4C opening movement | **0** |
| Negative physical stock | **0** |
| Negative saleable stock (`stock_on_hand − held`) | **0** |
| Untracked products holding stock | **0** |
| Medicines whose batch sum disagrees with the projection | **0** |
| Non-system roles holding `sales:price_override` / `sales:custom_item` | **0** |

Raw output:

```
database: shopflow_test
revision: b4f7c2d9e6a1
products: 21893
stock_movements: 318 rows (175 opening)
opening quantity posted: 2467.000
projection != ledger: 1
mismatches among opening-movement products: 0
negative physical/saleable: 0
untracked products holding stock: 0
medicines whose batches != projection: 0
purchases: 0
supplier_ledger: 0
payments: 77
invoices: 75
grant manager (is_system=True): ['sales:custom_item', 'sales:price_override']
grant owner (is_system=True): ['sales:custom_item', 'sales:price_override']
granted to non-system roles: 0
```

---

## 2. Why `projection != ledger` has to be the primary check

`products.stock_on_hand` is a denormalized projection of `stock_movements`. If
the two disagree, every downstream number — margin, shrinkage, reorder point —
is wrong, and the disagreement is invisible unless something compares them.

`stock_movements` is append-only (enforced by
`shopflow_reject_ledger_mutation`), so the *ledger* cannot drift. Only the
projection can. The check is therefore: for every tracked product with a ledger
history, `stock_on_hand` must equal `SUM(quantity)`. The one exception is
reported below rather than repaired, because repairing a projection outside a
count operation is exactly what this phase forbids.

---

## 3. Opening stock produced no purchasing side-effects

The requirement was that opening inventory posts no purchase, no supplier debt,
no payment, no invoice and no revenue. On the fresh restore (before any browser
run) the four supplier-side tables are empty or unchanged:

| Table | Rows |
|---|---|
| `purchases` | 0 |
| `supplier_ledger` | 0 |
| `payments` | 77 (all from the 75 pre-existing invoices) |
| `invoices` | 75 (pre-existing) |

The browser harness re-checks this after four full opening-stock runs by
recounting the same tables and requiring the deltas to be zero. It passed:

```
reconciled 4 runs: ledger == projection, batches intact,
no purchase/debt/payment/invoice rows created
({'purchases': 29, 'supplier_ledger': 37, 'payments': 140,
  'invoices': 161, 'suppliers': 23})
```

Those counts are the database's totals at the *end* of the run — the harness
asserts they are unchanged by the opening operations themselves, which is why
the run reports zero new rows from opening stock.

---

## 4. Batch and lot integrity

For every medicine with stock, the sum of its `medicine_batches.quantity_on_hand`
must equal `products.stock_on_hand`. Result: **0** disagreements across 21,722
medicine details.

Opening stock creates one `StockLot` per batch line and increments
`MedicineBatch.quantity_received` alongside the ledger row, so the three
representations (product projection, batch rows, lots) stay consistent by
construction. A lot whose `unit_cost` is NULL is unvalued and shows up in
valuation checks as unvalued inventory rather than a fabricated zero cost.

---

## 5. The one pre-existing mismatch

```
sku:        DELGUARD-1
projection: 0.000
ledger:     1.000
movement:   opening, reference_type='test', created 2025-11-20 17:06:42
```

This row predates Phase 4C. Evidence:

- It is present in the `shopflow_dev` dump taken before the Phase 4C migration
  was applied, and it survived the restore verbatim.
- Its `reference_type` is `'test'`, not `'opening'`. Phase 4C writes
  `reference_type='opening'` on every movement it creates.
- No Phase 4C code path can produce a projection of 0 from a ledger of 1: the
  opening and count services both read the product under `lock_products` and
  write the projection in the same transaction as the movement.
- The product's `created_at` (2025-11-20) is well before this phase.
- No current test or script references `DELGUARD`.

It is reported, not fixed. Correcting a stale projection by hand is precisely
the operation this phase makes impossible through the API; if this product
matters to the shop, the correct remedy is a stock count, which produces a dated
`adjustment` movement and an audit record that says "we counted and the system
was wrong."

---

## 6. The Phase 4B grant defect

Before the corrective revoke, `c7d1e4f2a9b3` granted
`sales:price_override` and `sales:custom_item` to any role with code `owner` or
`manager`, regardless of `is_system`. After the Phase 4C migration:

```
grant manager (is_system=True): ['sales:custom_item', 'sales:price_override']
grant owner   (is_system=True): ['sales:custom_item', 'sales:price_override']
granted to non-system roles: 0
```

Only the two system roles hold either permission. The rehearsal harness
independently reports `non_system_privileged_roles: 0` and
`roles_with_4b_grants: 2`.

---

## 7. A pre-existing test-isolation defect found during this work

Worth recording because it nearly caused a false report.

`tests/test_medex.py` and `tests/test_medex_bulk.py` purge fixtures with
`DELETE FROM products WHERE sku LIKE 'MED-%'`. In a database seeded from the
production catalog, **21,714 of 21,893 products match that pattern** — the MedEx
import names its SKUs `MED-<slug>-<id>`. Running the medex module therefore
deletes almost the entire imported catalog from `shopflow_test`, and the purge's
`DELETE FROM medicine_batches` trips the append-only ledger trigger as soon as
any of those products has stock history.

Two consequences:

1. The purge cannot succeed against a catalog that has stock (the trigger
   fires), which is what produced the 23 errors seen on a reused test database.
2. It silently narrows the database to ~179 products, which is why the first
   reconciliation pass read 585 products instead of 21,893.

This is a **pre-existing test-isolation problem**, not a Phase 4C defect, and it
is out of scope for this phase. Phase 4C's own e2e fixtures originally collided
with it by using `MED-` prefixes; those were renamed to the `P4C-` namespace, and
with that change the full suite passes on a database that already contains e2e
residue (verified: `288 passed` against a DB carrying a completed opening-suite
run).

Recommendation for a follow-up phase: give the medex purge a SKU prefix that the
importer actually owns (`MED-IMP-` or an `import_run_id` foreign key), rather
than a prefix broad enough to match the production catalog.

---

## 8. How to reproduce

```bash
# 1. Restore the pre-4C snapshot into a disposable database.
createdb -h 127.0.0.1 -p 55432 -U shopflow_super -O shopflow_app shopflow_test
pg_restore -h 127.0.0.1 -p 55432 -U shopflow_super -d shopflow_test \
  --no-owner --no-privileges .local/rehearsal/shopflow_dev-pre-4c.dump

# 2. Apply the migration.
cd apps/api
DATABASE_URL=postgresql+psycopg://shopflow_super@127.0.0.1:55432/shopflow_test \
  python -m alembic upgrade head

# 3. Reconcile.
python ../../.local/reconcile_report.py shopflow_test
```
