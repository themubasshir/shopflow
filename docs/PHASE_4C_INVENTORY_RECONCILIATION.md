# Phase 4C — Inventory reconciliation

Database: `shopflow_test`, a restore of the `shopflow_dev` snapshot taken
immediately before Phase 4C (`b4f7c2d9e6a1` applied). This is the
production-shaped copy: 21,893 products, 21,722 `medicine_details`, 75 finalized
invoices, 3 roles.

Every number below is produced by `scripts/reconcile_4c.py` against that
database. Nothing here is estimated.

---

## 1. Headline

| Check | Result |
|---|---|
| Products whose projection disagrees with the ledger | **1** (pre-existing, §5) |
| …of which are *unexpected* (i.e. not the known legacy row) | **0** |
| Products in the opening-scoped population | **169** |
| Unexpected mismatches within that population | **0** |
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
opening-scoped products: 169
unexpected mismatches among opening-scoped products: 0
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
non-system roles with a privileged code (revoke population): 0
NOTE: no non-system owner/manager role exists, so this database cannot
demonstrate the 4B revoke; it is proven separately by seeding such a role
(see the migration report).
mismatch detail:
    ('DELGUARD-1', 0.000, 1.000, 2026-11-20 17:06:42)  (pre-existing, known)
RESULT: ok
```

---

## 2. Why `projection != ledger` has to be the primary check

`products.stock_on_hand` is a denormalized projection of `stock_movements`. If
the two disagree, every downstream number — margin, shrinkage, reorder point —
is wrong, and the disagreement is invisible unless something compares them.

`stock_movements` is append-only (enforced by
`shopflow_reject_ledger_mutation`), so the *ledger* cannot drift. Only the
projection can. The check is therefore: for every tracked product,
`stock_on_hand` must equal `coalesce(SUM(quantity), 0)` — the `coalesce` matters,
because a product holding stock with *no* ledger rows at all is drift too, and an
inner join would miss it. The one legacy exception is reported rather than
repaired, because repairing a projection outside a count operation is exactly
what this phase forbids.

---

## 2a. How these checks were themselves validated

A green reconciliation report is only worth the negative case it can produce, so
both directions were exercised on the restored copy:

| Scenario | Expected | Observed |
|---|---|---|
| Clean restore | ok | `RESULT: ok`, exit 0 |
| Projection of a product **with no ledger rows** bumped by 5 | fail | `RESULT: FAILED`, exit 1 |
| Projection of a product **inside the opening population** bumped by 2 | fail | `RESULT: FAILED`, exit 1 |
| Both reverted | ok | `RESULT: ok`, exit 0 |

### A vacuous check that this found

The first version scoped the phase-specific check to
`stock_movements.reference_type = 'opening'`. On the pre-4C catalog that matches
**zero** rows: of the 175 pre-existing `opening` movements, 174 carry a NULL
`reference_type` and one carries `'test'`. Phase 4C introduced the `'opening'`
reference value; it did not exist before. The report therefore printed
"0 mismatches among opening-movement products" against an empty population — a
check that could never fail.

Two fixes, both visible above:

1. The population is scoped by `movement_type = 'opening' OR
   reference_type = 'opening'`, which covers both the legacy NULL rows and every
   row this phase writes (4C sets both).
2. The population size is printed. It is **169 products**, not 0, and a
   `NOTE: no opening-scoped products` line fires if it ever falls to zero, so a
   silently-empty check cannot masquerade as a pass again.

The legacy row `DELGUARD-1` is *inside* that population (its movement is
`opening`), which is why the phase check excludes known-preexisting SKUs
explicitly and reports them separately.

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
sku:          DELGUARD-1
projection:   0.000
ledger:       1.000
movement:     movement_type='opening', reference_type='test',
              quantity=1.000, created 2026-11-20 17:06:42
```

This row predates Phase 4C. Evidence:

- It is present in the `shopflow_dev` dump taken before the Phase 4C migration
  was applied, and it survived the restore verbatim.
- Its `reference_type` is `'test'`, not `'opening'`. Phase 4C writes
  `reference_type='opening'` on every movement it creates, and never `'test'`.
- The product and its movement were created in the same instant
  (2026-11-20 17:06:42), roughly two weeks before this phase's work — the
  signature of a test fixture that wrote a product and an opening balance
  together.
- The SKU is `DELGUARD-1`; no Phase 4C code, test or script references
  `DELGUARD`. It is a fixture for exercising delete/ledger guards.
- It is inside the opening-scoped population (`movement_type='opening'`), which
  is why the checker excludes known SKUs by name and lists them separately
  rather than letting them fail the phase check.
- No Phase 4C code path can produce a projection of 0 from a ledger of 1: the
  opening and count services both read the product under `lock_products` and
  write the projection in the same transaction as the movement.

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

## 7. A test-isolation defect found during this work — fixed in the release gate

Worth recording because it nearly caused a false report.

`tests/test_medex.py` and `tests/test_medex_bulk.py` used to purge fixtures with
`DELETE FROM products WHERE sku LIKE 'MED-%'`. In a database seeded from the
production catalog, **21,714 of 21,893 products match that pattern** — the MedEx
import names its SKUs `MED-<slug>-<id>`. Running the medex module therefore
deleted almost the entire imported catalog from `shopflow_test`, and the purge's
`DELETE FROM medicine_batches` tripped the append-only ledger trigger as soon as
any of those products had stock history. It also ran a bare
`DELETE FROM medicine_catalog_staging`, which removed all 21,714 staging rows.

Two consequences were observed:

1. The purge could not succeed against a catalog that has stock (the trigger
   fires), which produced 23 errors on a reused test database.
2. It silently narrowed the database to ~179 products, which is why one early
   reconciliation pass read 585 products instead of 21,893.

This was a pre-existing test-isolation problem, not a Phase 4C defect. **It has
since been fixed** as a release blocker, because a test suite that destroys a
production-shaped database is not something to carry into a deploy.

### The fix

The tests no longer identify fixtures by shape. Everything they create lives
under a run-scoped `MedicineCatalogSource` (`code = test-medex-<random>`), and
cleanup deletes exactly that source id plus the products its staging rows
link to via `MedicineCatalogStaging.linked_product_id` — an explicit foreign
key, not a name pattern. `promote_batch` gained an optional `source=` argument
so the bulk importer can be pointed at a test source without touching the real
one.

`tests/medex_isolation.py` holds the helpers, and two guarantees they carry:

* `guard_disposable()` refuses to run destructive cleanup unless
  `current_database()` is exactly `shopflow_test` — fail closed.
* `purge_source()` refuses to delete a product that has stock movements, rather
  than tripping the append-only trigger.

`tests/test_medex_cleanup_isolation.py` pins the behaviour with five tests:
unrelated `MED-…` products survive a purge, unrelated staging rows survive,
owned rows *are* removed, a product with ledger history is refused, and the
database guard rejects `shopflow_prod`/`postgres`.

### Verification

On a fresh restore of the production-shaped catalog (21,893 products, 21,714
`MED-` products, 21,714 staging rows, 21,722 medicine details), the three MedEx
modules were run **twice**:

| After | products | MED- | staging | medicine details | leaked rows |
|---|---|---|---|---|---|
| fresh restore | 21,893 | 21,714 | 21,714 | 21,722 | — |
| run 1 (28 passed) | 21,893 | 21,714 | 21,714 | 21,722 | 0 |
| run 2 (28 passed) | 21,893 | 21,714 | 21,714 | 21,722 | 0 |

The old implementation was confirmed destructive by running its exact
statements inside a rolled-back transaction: `DELETE FROM
medicine_catalog_staging` removed **21,714** rows, and the four product deletes
took the catalog from 21,893 products to **179**.

A related real defect surfaced only *because* the catalog was no longer wiped:
`find_match_candidates` loads at most 5,000 medicines from a shop before
comparing identity keys, so on a 21k catalog a newly created product can fall
outside that window and never be offered as a candidate. That is a matching
behaviour question, out of scope here; the affected test now runs against its
own empty shop, and the 5,000-row cap is recorded as a follow-up below.

### Follow-up still open

`find_match_candidates`'s 5,000-row scan window predates the 21k catalog. On a
real import it can miss genuine candidates for medicines that sort late. A
follow-up phase should push the comparison into SQL (`medicine_key` components
as indexed columns, or a trigram prefilter) rather than widening the Python
scan.

---

## 8. How to reproduce

`scripts/reconcile_4c.py` is tracked, so these numbers can be regenerated from
any database in the same shape. It refuses `shopflow_dev`, `shopflow_prod` and
`postgres` by name.

```bash
# 1. Start a disposable cluster (any port), then restore a pre-4C backup.
createdb -h 127.0.0.1 -p 55432 -U <superuser> -O <app_user> shopflow_test
pg_restore -h 127.0.0.1 -p 55432 -U <superuser> -d shopflow_test \
  --no-owner --no-privileges pre-4c.dump

# 2. Apply the migration.
cd apps/api
DATABASE_URL=postgresql+psycopg://<app_user>@127.0.0.1:55432/shopflow_test \
  python -m alembic upgrade head

# 3. Reconcile (from the repo root).
DATABASE_URL=postgresql+psycopg://<app_user>@127.0.0.1:55432/shopflow_test \
  python scripts/reconcile_4c.py
```

Exit code is 0 only when every invariant holds. The single known pre-existing
row is listed as `(pre-existing, known)` and does not fail the run; any *other*
projection mismatch does.

The migration rehearsal in `scripts/rehearse_4c_migration.py` follows the same
`DATABASE_URL` convention and the same refusal list.
