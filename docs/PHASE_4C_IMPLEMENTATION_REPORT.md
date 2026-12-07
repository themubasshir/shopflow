# Phase 4C — Opening inventory, quick stock management, and medicine-aware catalog search

Status: **implemented and verified; committed locally, not pushed, not deployed.**
Branch `main`, parent commit `067d8b3` (Phase 4B).

---

## 1. What this phase delivers

A shop that has finished setting up its catalog — often with thousands of
imported medicines that carry no stock — needed two things it did not have:

1. A way to record what is physically on the shelf **today**, once, without
   pretending a purchase happened.
2. A way to find a medicine by what the customer says at the counter
   ("Square paracetamol 500") instead of only by its SKU.

Phase 4C adds both, plus the batch handling that makes opening stock correct for
medicines and the unit handling that makes it correct for groceries.

### The operations

| Operation | Endpoint | Writes | Posts to ledger |
|---|---|---|---|
| Opening balance, one product | `POST /inventory/opening` | stock, lot, medicine batch (first use only) | `opening` |
| Physical count correction | `POST /inventory/counts` | stock | `adjustment` |
| Bulk opening import — preview | `POST /inventory/opening/imports/preview` | nothing | none |
| Bulk opening import — commit | `POST /inventory/opening/imports/commit` | stock, lots, batches | `opening` |
| Template download | `GET /inventory/opening/template` | nothing | none |
| Shop identity | `GET /shop` | nothing | none |

Opening stock is **not** a purchase. It posts no supplier debt, no payment, no
invoice, no revenue and no accounts-payable row. That separation is the point of
the whole feature, and it is asserted directly: after four full browser runs the
harness re-counts `purchases`, `supplier_ledger`, `payments`, `invoices` and
`suppliers` and requires the deltas to be zero.

---

## 2. Stock is only ever written through the ledger

`products.stock_on_hand` is a projection. The ledger (`stock_movements`) is the
truth. Nothing in Phase 4C assigns a stock value from request input.

Every write goes through `post_stock(...)` — the same canonical service the
purchasing, billing, returns and adjustment paths already use. Phase 4C adds one
new `movement_type` (`opening`) and one new `reference_type` (`opening`), and
reuses `adjustment` for count corrections.

Consequences that fall out of that:

- The append-only ledger trigger (`shopflow_reject_ledger_mutation`) still
  rejects any `UPDATE`/`DELETE` on `stock_movements`. Opening stock is recorded
  by adding rows, never by editing the projection.
- Negative physical and negative saleable stock remain impossible, because the
  guard lives in `post_stock`, not in the caller.
- Lock ordering is consistent: opening stock takes `lock_products` on a single
  product; the bulk import takes **one** `lock_products` pass across all product
  ids, sorted by id, before posting anything. Two concurrent imports cannot
  deadlock against each other or against a checkout.

### Medicine batches

A medicine's opening stock is posted per batch. Each line carries
`batch_number`, `expiry_date`, `manufacture_date`, `quantity` and `unit_cost`.

- `unit_cost` is the actual per-unit purchase cost for that batch. It is never
  inferred from MRP, and a missing cost makes the lot **unvalued** (`unit_cost`
  NULL on the `StockLot`) rather than zero. Valuing stock at zero because nobody
  typed a cost is how a shop silently loses money on paper.
- `MedicineBatch.quantity_received` is incremented alongside the ledger row so
  the batch view stays consistent with `post_stock`.
- `supplier_id` is NULL. Opening stock has no supplier because no supplier sold
  it to you. A later purchase against the same batch number is a separate row
  with a real supplier.
- Duplicate batch identities inside one request are rejected
  (`_validate_batch_identities`), and a batch that already exists for the
  product with a conflicting expiry is a conflict, not a silent merge.
- FEFO ordering is untouched: it reads `expiry_date` off `medicine_batches` and
  the new rows are ordinary batches.

### Grocery and weighted stock

- Discrete products are integers. A fractional quantity for a `piece`-based
  product is rejected by `allows_fractional_quantity` inside the billing
  service; opening stock goes through the same helper, so a `.xlsx` containing
  `12.5 piece` fails validation instead of creating a fraction of a bottle.
- Weighted products are kilograms to three decimals. `250 g` → `0.250 kg`.
  Grams are converted through the product's own `product_units.conversion_factor`
  map (`_unit_factors`, with metric aliases for `gram`/`ml`), not a hardcoded
  table — so a shop that defines `carton = 12 piece` can import in cartons and
  get the right base quantity.
- Untracked loose products never acquire stock. This is enforced in the service
  (`_apply_opening` rejects `not product.is_stock_tracked`) and in the UI (the
  Manage Stock button and the Actions menu entry are hidden when
  `is_stock_tracked === false`). A loose scoop of rice that is priced per sale
  has no inventory to count.

---

## 3. Bulk import

The import exists because typing 800 opening quantities into a dialog is not
work anyone does twice.

### Template

`GET /inventory/opening/template` returns a generated `.xlsx` with:

- one sheet named `Opening Stock`, headers in the exact order the parser reads
  (`sku`, `quantity`, `unit`, `batch_number`, `expiry_date`, `manufacture_date`,
  `unit_cost`, `note`),
- three example rows (a discrete grocery item, a weighted item in kg, a medicine
  with a batch and both dates),
- a second help sheet explaining units and the medicine rules.

CSV is accepted too — same columns, same parser.

### Preview, then commit

`preview` parses, validates and classifies **without writing**. Each row comes
back in exactly one bucket:

- **valid** — will be posted
- **invalid** — with a field and a message (unknown SKU, bad decimal, bad date,
  fractional discrete quantity, missing batch for a medicine, …)
- **duplicate** — the same SKU appears twice in the file
- **conflict** — the product already holds stock, already has ledger history,
  already has purchase history, or the batch already exists with a different
  expiry

`commit` re-validates the **entire file** and refuses to write anything unless
every row is clean. There is no partial commit and no "14 rows failed, 786
succeeded" state. The report says which rows blocked it and why; the operator
fixes the file and re-uploads.

That refusal is deliberate: a half-applied opening balance is worse than no
opening balance, because the shop cannot tell which half landed.

### Conflict rule

A product that already has stock or any ledger history is a **conflict** for
bulk import, not an overwrite. Second openings do not exist — corrections after
go-live belong in a stock count, which produces a dated `adjustment` movement
and an audit trail that says "we counted and we were wrong," rather than a
silent re-baseline.

### Idempotency and limits

- `commit` requires an `Idempotency-Key`. Replaying the same key returns the
  original report; the same key with a different file is a conflict.
- `MAX_IMPORT_BYTES = 2 MB`, `MAX_IMPORT_ROWS = 5000`. Oversized uploads are
  rejected before parsing.
- The commit path pre-loads unit factors for every product in the file, validates
  the whole set, then takes one lock pass in id order, then posts. Nothing is
  written until every row is known-good.

---

## 4. Catalog search

### The defect

`list_products` searched with `func.lower(column).like(...)`. Wrapping the column
in `lower()` makes the trigram index on that column unusable — the planner has to
compute `lower()` per row, so it falls back to a sequential scan. On a
21,722-medicine catalog that measured 27–45 ms per keystroke, and it did not
search brand, generic, strength or manufacturer at all.

### The fix

Every searchable column now uses `.icontains(term, autoescape=True)`, which emits
`ILIKE '%term%'` with the wildcards escaped. `ILIKE` matches the `gin_trgm_ops`
indexes directly.

Search covers, in one query:

- `products.name_en`, `name_bn`, `sku`, `barcode`
- `products.search_aliases` (as a correlated `unnest(...)` `EXISTS`)
- `medicine_details.brand_name`, `generic_name`, `strength`, `manufacturer`

Measured after the migration on the production-shaped rehearsal copy:

| Term | Before | After |
|---|---|---|
| `Paracetamol` | 27–45 ms (seq scan) | 0.14 ms (trgm index) |
| `Square` | 27–45 ms | 0.12 ms |
| `500 mg` | 27–45 ms | 0.08 ms |
| `Beximco` | 27–45 ms | 0.08 ms |

A test (`test_medicine_search_uses_the_trigram_index`) asserts the `EXPLAIN`
output contains `trgm`, so a future refactor that reintroduces `lower()` fails
the suite rather than quietly costing 40 ms per keystroke.

Pagination is unchanged in shape but now benefits from
`ix_products_shop_id_is_active_name_en`, which lets the planner filter by
`(shop_id, is_active)` and read `name_en` in order without a sort.

The catalog never loads the whole table into the browser. The list endpoint is
paginated, `ProductOut` carries only the seven pharmacy fields the row displays,
and the billing search is the same paginated endpoint.

---

## 5. Authorization

| Action | owner | manager | cashier |
|---|---|---|---|
| Opening stock | ✓ | ✓ | 403 |
| Count correction | ✓ | ✓ | 403 |
| Import preview / commit | ✓ | ✓ | 403 |
| Template download | ✓ | ✓ | 403 |
| Read catalog | ✓ | ✓ | ✓ |

Authorization is a FastAPI **dependency** (`_writer` → `require_write("catalog:write")`),
so a cashier gets 403 before the request body is even validated. That ordering is
tested: `test_cashier_cannot_post_opening_stock_or_import` posts a deliberately
malformed body and still expects 403, not 422.

Every write validates that the product belongs to the caller's shop
(`lock_products(db, principal.shop_id, ...)`), so a product id from another shop
is a 404, not a cross-tenant write.

No client-supplied value is trusted: product identity, shop identity, actor and
timestamps all come from the session and the database.

### Phase 4B grant defect, corrected

`c7d1e4f2a9b3` intended to grant `sales:price_override` and `sales:custom_item`
to the **system** owner and manager roles. Its predicate was
`code IN ('owner', 'manager')` with no `is_system` check, so a shop that had
defined a custom role using one of those codes got two billing privileges it
should not have.

Both halves are fixed:

- `c7d1e4f2a9b3` now reads `code IN ('owner', 'manager') AND is_system`, so fresh
  installs are correct.
- The Phase 4C migration runs a corrective revoke for databases that already
  applied the buggy version, removing those two permissions from non-system
  roles only.

The revoke is **not** reversed on downgrade — re-granting an unintended privilege
to make a rollback symmetric would reintroduce the defect. Verified on the
rehearsal database: the only holders of either permission are `owner` and
`manager`, both `is_system`.

---

## 6. Branding fix

The sidebar showed "Demo data · v0.1" in production because the badge was
unconditional and the version was hardcoded.

- `AppShell`, `Sidebar` and `Header` now take the shop from `GET /shop`.
- The sidebar shows the shop's configured name, localized (`name_en` / `name_bn`).
- The demo badge appears only when `shop.is_demo` is true.
- The version comes from `APP_VERSION`, read from `package.json` via
  `src/lib/app-version.ts`.
- No string "Ahona Pharmacy" is hardcoded anywhere; the identity is whatever the
  shop configured in Settings.

EN/BN message parity is preserved: **1041 keys each**, no diffs.

---

## 7. The API base defect found during verification

Worth recording because it silently invalidated an earlier verification run.

The web app's five `API_BASE` constants were `NEXT_PUBLIC_API_URL`-based. Next.js
inlines `NEXT_PUBLIC_*` at **build** time, so a build made against `.env.local`
(`:8001`) always talked to `:8001` regardless of what the harness set at runtime.
The browser suite therefore wrote to `shopflow_dev` while asserting against
`shopflow_test`, and the reconcile step failed on a product it could not find.

`src/lib/api-base.ts` now exports `apiBase()`, which reads `SHOPFLOW_API_URL`
first (non-prefixed, so Next.js leaves it for the server at runtime), then
`NEXT_PUBLIC_API_URL`, then `http://localhost:8001/api/v1`. All five constants
were replaced. The verify harnesses pass `SHOPFLOW_API_URL` alongside
`NEXT_PUBLIC_API_URL`, and the built output was confirmed to contain the runtime
read.

---

## 8. Migration

Revision `b4f7c2d9e6a1`, `down_revision = c7d1e4f2a9b3`. Single head.

Additive and reversible:

- 5 trigram indexes: `medicine_details.{brand_name, generic_name, manufacturer,
  strength}`, `products.barcode`
- 1 composite index: `products (shop_id, is_active, name_en)`
- 1 data correction: the Phase 4B grant revoke (not reversed on downgrade)

No column added, dropped, retyped or re-constrained. No table rewritten. On the
production-shaped rehearsal copy (21,893 products, 21,722 medicine details, 3
roles, 75 invoices):

| Direction | Duration | Data |
|---|---|---|
| downgrade | 1.08 s | preserved |
| upgrade | 1.27 s | preserved |

Indexes are built with plain `CREATE INDEX` so they run inside Alembic's
transaction and stay compatible with PostgreSQL 14 (production runs 14.24). The
lock is a `SHARE` lock for the duration of the build — sub-second at this catalog
size. For a materially larger catalog, run the upgrade in a maintenance window.

See `docs/PHASE_4C_MIGRATION_COMPATIBILITY.md` for the full rehearsal output,
grants check and index sizes.

---

## 9. Verification

### Backend

`tests/test_opening_stock.py` — **31 tests**, covering:
- opening stock posts an `opening` movement and updates the projection
- no purchase, payment, invoice or supplier-debt row is created
- idempotent replay returns the same result; same key + different body conflicts
- untracked product rejected; inactive product rejected; foreign-shop product 404
- medicine without batches rejected; duplicate batch identities rejected;
  conflicting expiry rejected
- batch `quantity_received`, `unit_cost` NULL → unvalued lot
- count correction posts an `adjustment` and lands the absolute value
- import preview classifies valid/invalid/duplicate/conflict
- import commit refuses an unclean file and writes nothing
- import commit is idempotent
- template downloads as `.xlsx`
- cashier 403 on all five writes
- catalog search matches brand, generic, strength, manufacturer, SKU, barcode
- search plan uses the trigram index (`EXPLAIN` contains `trgm`)
- `/inventory/counts` returns `StockValue` with **no** `batches` key;
  `/inventory/opening` returns `OpeningStockResult` **with** `batches`
- `/shop` returns the configured identity

`tests/test_opening_migration.py` — **3 tests**, pinning the Phase 4B grant
revoke, which no existing dataset can demonstrate because none contains a
non-system role at all:

- a non-system role literally coded `owner` or `manager` loses
  `sales:price_override` and `sales:custom_item`
- a system `owner` and an unrelated non-system role keep them
- `catalog:read` survives the revoke; a role holding only the two grants ends
  with `[]`, not `NULL`
- the revoke is idempotent

The tests run inside a transaction that is rolled back, so they leave nothing in
a shared database, and they load the migration by file path (`alembic/versions`
is not an importable package). Neutering the revoke makes 2 of the 3 fail.

Full suite: **296 passed** on the production-shaped restore.

The MedEx test modules no longer purge by SKU pattern. They were the one
destructive hazard in this suite: `DELETE FROM products WHERE sku LIKE 'MED-%'`
matches 21,714 of the 21,893 imported products, and a bare
`DELETE FROM medicine_catalog_staging` removed every staging row. Fixtures are
now owned by a run-scoped source and cleaned by owner id, so the suite runs
twice against a production-shaped catalog without changing a single imported
row. Details and the before/after counts are in
`docs/PHASE_4C_INVENTORY_RECONCILIATION.md` §7; the regression tests are
`tests/test_medex_cleanup_isolation.py` (5 tests).

### Browser

`apps/web/tests/opening-e2e.mjs` (335 lines) runs four combinations — en/bn ×
1280 px/375 px — and covers:

1. opening stock for a grocery product
2. count correction against the posted balance
3. medicine opening with a batch, then a batch-aware count
4. bulk import: template download, preview, commit
5. an unclean file is refused at commit
6. cashier gets 403 on the API and never sees the Manage Stock button
7. the sidebar shows the real shop identity, not the demo badge
8. no horizontal overflow at 375 px

All four combinations pass. The suite found three real UI defects, all fixed:

- the count save crashed reading `batches` off a `StockValue` (the two endpoints
  return different shapes; the dialog now branches on mode)
- the mobile `Header` widened the layout to 499 px at a 375 px viewport
  (`min-w-0` / `shrink-0` / `truncate`)
- the import `<input type="file">` widened the page to 432 px (the preview table
  now scrolls inside its own `overflow-auto` box with `min-w-[32rem]`)

Registration check after the four runs: `ledger == projection`, batches intact,
and `purchases` / `supplier_ledger` / `payments` / `invoices` / `suppliers`
counts unchanged — opening stock created no purchasing side-effects.

### Pre-existing suites

All five pre-existing browser suites were re-run against the Phase 4C build. Two
needed updating for reasons unrelated to 4C:

- `receipt-e2e.mjs` clicked a `unit="kg"` fixture product and expected it in the
  cart. Phase 4B made that product *weighed*, so the click opens the weight
  keypad. The suite now enters a weight and confirms. (Phase 4B behaviour was
  correct; the test encoded the old interaction.)
- `products-e2e.mjs` matched a streamed pre-render node that is never visible.
  Scoped to `ul > li:visible`.

`opening-e2e.mjs` also had its fixture SKUs renamed from `OP-`/`MED-`/`IMP-` to
the `P4C-` namespace. `MED-%` is claimed by the MedEx test purge, which deletes
matching batches and trips the append-only ledger trigger against the movements
the suite creates. See §11.

Results:

| Suite | Result |
|---|---|
| `opening-e2e.mjs` | 4/4 combinations pass |
| `products-e2e.mjs` | 4/4 pass |
| `purchasing-e2e.mjs` | 2/2 pass, FEFO checkout correct |
| `receipt-e2e.mjs` | 4 viewport workflows, exact 80 mm PDFs, Bengali font embedded, deterministic reprint |
| `returns-e2e.mjs` | 2/2 pass, refunds and supplier credit reconcile |
| `printing-e2e.mjs` | queue + agent, ESC/POS bit-identical to PDF |

### Verification scripts

Two harnesses are tracked so the claims in these reports can be re-derived rather
than trusted:

| Script | Purpose |
|---|---|
| `scripts/rehearse_4c_migration.py` | timed downgrade → upgrade on a prod-shaped copy; index sizes; search timings before/after; grant check |
| `scripts/reconcile_4c.py` | ledger-vs-projection, negative stock, untracked stock, batch drift, purchasing side-effects, and the 4B grant state |
| `scripts/verify_opening.py` | boots API + web, runs `opening-e2e.mjs`, then re-checks the database for side-effects |

Both refuse `shopflow_dev`, `shopflow_prod` and `postgres` by name and read
`DATABASE_URL`.

### A production-scale defect found by running at production scale

The returns suite passed on `shopflow_dev` but hung on the production-shaped
rehearsal copy. The cause was not Phase 4C: the reconciliation report
(`app/services/reconciliation.py`) declared its `lots` CTE `NOT MATERIALIZED`,
and the valuation checks reference that CTE from a subquery evaluated **per
product**. PostgreSQL therefore re-ran a `stock_lots ⋈ products` join for each of
22,525 products — an estimated cost of 35.8 million.

| Variant | Time |
|---|---|
| As written | **345 s** |
| `lots` MATERIALIZED | **0.31 s** |

Fixed by materialising that one CTE, with a comment recording why `moves` stays
inline (materialising it too is *worse*: 2.63 s). The regression test asserts the
plan contains `CTE Scan on lots`, so a future edit that inlines it again fails
the suite. The plan assertion is deliberate — wall-clock assertions are flaky,
plan shape is not.

This is the class of defect that only appears at real cardinality, which is what
the prod-shaped rehearsal database exists to catch.

### Frontend static checks

`npm run typecheck`, `npm run lint` (`--max-warnings=0`) and `npm run build` are
all clean.

---

## 10. Contracts

`packages/contracts/api.generated.ts` regenerated from the running app:
**+639 / −3**, adding `OpeningStockWrite`, `OpeningStockResult`, `OpeningImportPreview`,
`OpeningImportReport`, `ShopOut` and the pharmacy fields on `ProductOut`. The
shared row schema is named `OpeningImportRow-Output` by the generator.

---

## 11. Reconciliation

See `docs/PHASE_4C_INVENTORY_RECONCILIATION.md`. Headline: on the
production-shaped rehearsal copy, **zero** unexpected projection mismatches in
the opening-scoped population (169 products), zero negative physical/saleable
balances, zero untracked products holding stock, and zero medicines whose batch
sum disagrees with the projection.

One pre-existing row, `DELGUARD-1`, is in that population: an `opening` movement
with `reference_type='test'` dated 2026-11-20, created in the same instant as its
product, whose projection reads 0 against a ledger of 1. It is a leftover
delete-guard fixture from before this phase, no Phase 4C code path can create
that shape, and the checker lists it as `(pre-existing, known)` rather than
letting it fail the run. It is reported, not fixed — correcting a projection row
outside a count operation is exactly what this phase forbids.

The reconciliation checker was itself validated with injected corruption: a
mismatch on an ordinary product and a mismatch on a product inside the opening
population both fail it (exit 1), and reverting both returns it to green. That
negative control also caught a first version whose opening-scope predicate was
vacuously empty; see §2a of the reconciliation report.

---

## 12. Deployment

Prerequisites: PostgreSQL 14+, `pg_trgm` (already installed by `a1b2c3d4e5f6`),
API and web built from the same commit.

```bash
# 1. Back up first. This migration is additive, but a backup is the rollback.
pg_dump -Fc -h <host> -U <user> <db> > pre-4c.dump

# 2. Apply the migration.
cd apps/api
DATABASE_URL=postgresql+psycopg://<user>:<pw>@<host>:5432/<db> \
  python -m alembic upgrade head

# 3. Confirm the head and the indexes.
psql -c "select version_num from alembic_version"          # b4f7c2d9e6a1
psql -c "\di ix_medicine_details_*_trgm"

# 4. Deploy the API, then the web build.
# 5. Confirm the branding fix and the shop identity.
curl -H "Authorization: Bearer <token>" https://<host>/api/v1/shop
```

No seed re-run is required. No data backfill is required. Existing stock,
batches, invoices and suppliers are untouched.

Expected downtime: none beyond the reload. The index build holds a `SHARE` lock
for roughly a second at 21.7k medicines.

### Rollback

```bash
cd apps/api
DATABASE_URL=postgresql+psycopg://<user>:<pw>@<host>:5432/<db> \
  python -m alembic downgrade c7d1e4f2a9b3
```

Drops the 6 indexes. **Keeps** the grant revoke, deliberately — see §5. Opening
stock movements and batches written by 4C remain in place and remain valid; they
are ordinary ledger rows. Redeploy the parent commit's API and web build.

If a rollback must also restore data, restore `pre-4c.dump`. Do not hand-edit
`stock_movements`.

---

## 13. Known limitations

- `unit_cost` on an opening batch is optional. Omitting it makes the lot
  unvalued, which is correct but means margin reports exclude that stock until a
  real purchase supplies a cost.
- The import never creates products. It matches existing SKUs exactly and refuses
  unknown ones. Creating products from a stock file would bypass catalog
  validation (pricing, units, categories), so it is out of scope by design.
- A count correction cannot target a specific batch. It adjusts the product's
  total; batch-level corrections go through the existing
  `/inventory/adjustments` path, which already handles damage, disposal and
  supplier returns per batch.
- The import report is returned to the caller and audit-logged; there is no
  separate persisted import-history table. This matches the existing catalog
  import behaviour.
- `newIdempotencyKey()` still returns a `bill-<uuid>` string for all write
  dialogs. Cosmetic only — the server treats it as an opaque key.
