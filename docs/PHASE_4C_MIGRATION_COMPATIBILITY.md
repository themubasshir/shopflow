# Phase 4C — Migration compatibility and performance

Revision: **`b4f7c2d9e6a1`** (`opening_stock_and_medicine_search`)
Parent: `c7d1e4f2a9b3` — single Alembic head.

Verified on a production-shaped restore (21,893 products, 21,722
`medicine_details`, 3 roles, 75 invoices) on a disposable PostgreSQL 17 cluster.
Production runs PostgreSQL 14.24; the migration avoids all PG15+ syntax.

---

## 1. Compatibility summary

| Property | Status |
|---|---|
| Additive only | Yes — no column added, dropped, retyped or re-constrained |
| Data-destructive | No |
| Table rewrite | No |
| Requires exclusive lock | No — `SHARE` lock for the index build only |
| Requires backfill | No |
| Reversible | Yes, except the deliberate grant revoke |
| PG14-compatible SQL | Yes |
| Single head | Yes |

The migration does exactly three things:

1. Corrects a role-grant defect from `c7d1e4f2a9b3` (§4).
2. Creates five trigram indexes.
3. Creates one composite btree index.

---

## 2. Measured timing

Two clean runs on the production-shaped copy:

| Run | Downgrade | Upgrade |
|---|---|---|
| 1 | 1.08 s | 1.27 s |
| 2 | 0.97 s | 1.29 s |

`data_preserved: true` on both. Row counts identical before and after:

```
rows:        products 21893, medicine_details 21722, stock_movements 318,
             roles 3, users 4, invoices 75
rows_after:  products 21893, medicine_details 21722, stock_movements 318,
             roles 3, users 4, invoices 75
```

No downtime is required. The index build holds a `SHARE` lock (reads allowed,
writes blocked) for roughly a second at this catalog size.

---

## 3. Indexes

### Created

| Index | Size |
|---|---|
| `ix_medicine_details_brand_name_trgm` | 865 KB |
| `ix_medicine_details_generic_name_trgm` | 1.21 MB |
| `ix_medicine_details_manufacturer_trgm` | 1.15 MB |
| `ix_medicine_details_strength_trgm` | 376 KB |
| `ix_products_barcode_trgm` | 48 KB |
| `ix_products_shop_id_is_active_name_en` | 760 KB |

Total added: ≈ 4.4 MB.

### Dropped on downgrade

All six, cleanly. The pre-existing `ix_mstaging_*_trgm` and
`ix_products_{name_en,name_bn,sku}_trgm` indexes from `a1b2c3d4e5f6` are
untouched in both directions.

`pg_trgm` is created with `CREATE EXTENSION IF NOT EXISTS` so the migration is
self-sufficient in a scratch database and a no-op where the extension already
exists.

---

## 4. The role-grant correction

`c7d1e4f2a9b3` intended to grant `sales:price_override` and `sales:custom_item`
to the system owner and manager roles, but its predicate was
`code IN ('owner', 'manager')` with no `is_system` check. A shop with a custom
role using either code received two billing privileges by accident.

- `c7d1e4f2a9b3` is fixed for fresh installs.
- `b4f7c2d9e6a1` revokes those two permissions from **non-system** roles only.

Verified after upgrade:

```
grant manager (is_system=True): ['sales:custom_item', 'sales:price_override']
grant owner   (is_system=True): ['sales:custom_item', 'sales:price_override']
granted to non-system roles: 0
```

### That verification was initially vacuous

`granted to non-system roles: 0` proves nothing on its own, because neither
catalog contains a single non-system role (the prod-shaped copy: 3 roles; the
larger seeded copy: 1,970 — all `is_system`). The revoke had nothing to act on,
and a broken revoke would have reported the same zero. This is the same class of
defect found in the reconciliation opening-scope check (§2a of the
reconciliation report).

The revoke was therefore proven by **seeding the vulnerable case**: a role
literally coded `owner` with `is_system = false` on a shop that does not already
define one, plus a non-system `manager`, an unrelated non-system role, and a
system `owner` — all holding both 4B permissions — on a downgraded database,
then upgrading.

| Role | Before upgrade | After upgrade |
|---|---|---|
| non-system `owner` | `catalog:read`, `sales:custom_item`, `sales:price_override` | **`catalog:read`** |
| non-system `manager` | `catalog:read`, `sales:custom_item`, `sales:price_override` | **`catalog:read`** |
| non-system `stockroom` | `catalog:read`, `sales:custom_item`, `sales:price_override` | unchanged |
| system `owner` | `catalog:read`, `sales:custom_item`, `sales:price_override` | unchanged |

So the revoke removes exactly the two grants from exactly the non-system roles
with a privileged code, leaves other permissions intact, and does not touch
system roles or non-privileged custom roles.

`scripts/reconcile_4c.py` now prints the revoke population size and states
explicitly when a database cannot demonstrate it, so the zero can no longer be
read as a pass on an empty set.

`tests/test_opening_migration.py` pins the behaviour permanently. It seeds two
throwaway shops — one carrying a non-system `owner`, `manager` and an unrelated
`stockroom`; the other carrying a system `owner` — gives all four the 4B
permissions, calls the migration's revoke directly, and asserts:

- the non-system `owner` and `manager` lose both grants;
- the system `owner` keeps them;
- the unrelated `stockroom` role is byte-identical before and after;
- `catalog:read` survives on the stripped roles;
- a role holding *only* the two grants ends with `[]`, never `NULL` (a NULL
  permissions array would break every permission check on that role);
- a second run is a no-op.

Neutering the revoke (`WHERE false`) makes two of those tests fail, so they are a
guard rather than a decoration.

### Deliberately not reversed

Downgrade does **not** re-grant. A symmetric rollback would restore an
unintended privilege to make the diff look tidy, which is the worse failure. An
owner who genuinely wants a non-system role to hold either permission can
re-grant it through the role editor; that decision should be explicit.

This is the only asymmetry between `upgrade()` and `downgrade()`, and it is
documented in the migration's own docstring.

---

## 5. Search performance

The migration exists to make `GET /catalog/products?q=` fast across the pharmacy
attributes. Before it, only name/sku/alias/barcode were searched, and the query
used `lower(col).like(...)` — unusable by the trigram indexes because the
`lower()` wrapper must be computed per row.

Measured on the production-shaped copy, best of five runs per term:

| Term | Before (seq scan) | After (trgm) | Speed-up |
|---|---|---|---|
| `Paracetamol` | 14.36 ms | 0.38 ms | 38× |
| `Square` | 13.68 ms | 0.81 ms | 17× |
| `500 mg` | 13.14 ms | 1.75 ms | 8× |
| `Beximco` | 13.54 ms | 0.64 ms | 21× |

`plan_after: {"Paracetamol": true}` — the planner picks the trigram index. Before
the migration the same plan check reports `false`.

`test_medicine_search_uses_the_trigram_index` pins this by asserting the
`EXPLAIN` output contains `trgm`.

### Note on the timing variance

Absolute milliseconds vary between runs and machines (the pre-migration numbers
have been observed between 13 ms and 45 ms depending on cache state). The
*ratio* is the meaningful number, and the plan assertion is the durable check:
a query that uses the index stays fast as the catalog grows, while a sequential
scan grows linearly.

---

## 6. A related defect found and fixed during rehearsal

Loading the production-shaped catalog exposed an unrelated **quadratic**
performance defect in the reconciliation report
(`app/services/reconciliation.py`), which the returns browser suite exercises.

The `lots` CTE joined `stock_lots` to the shop's products and was declared
`NOT MATERIALIZED`. Because the valuation checks reference it from a subquery
evaluated **per product**, PostgreSQL re-ran that join for every one of the
22,525 scoped products — an estimated cost of 35,860,751.

| Variant | Time |
|---|---|
| As written (`NOT MATERIALIZED`) | **345 s** (timed out at 200 s in a control run) |
| `lots` MATERIALIZED | **0.31 s** |

Fix: declare `lots AS MATERIALIZED`, with a comment explaining why. `moves`
deliberately stays inline — it is referenced by subqueries that each want a
handful of rows, and the planner pushes those predicates down efficiently
(materialising it *worsens* the query to 2.63 s).

This was invisible on a small test database and only appeared at production
cardinality. A regression test
(`test_reconciliation_does_not_rescan_the_product_join_per_row`) asserts the
plan contains `CTE Scan on lots`, so the inline form cannot return unnoticed.

---

## 7. Deployment and rollback

### Deploy

```bash
pg_dump -Fc -h <host> -U <user> <db> > pre-4c.dump        # 1. backup

cd apps/api                                                # 2. migrate
DATABASE_URL=postgresql+psycopg://<user>:<pw>@<host>:5432/<db> \
  python -m alembic upgrade head

psql -c "select version_num from alembic_version"          # 3. expect b4f7c2d9e6a1
psql -c "\di ix_medicine_details_*_trgm"                   #     expect 4 indexes

# 4. deploy API, then web
# 5. verify
curl -H "Authorization: Bearer <token>" https://<host>/api/v1/shop
```

No seed re-run. No backfill. Existing stock, batches, invoices and suppliers are
untouched.

### Roll back

```bash
cd apps/api
DATABASE_URL=postgresql+psycopg://<user>:<pw>@<host>:5432/<db> \
  python -m alembic downgrade c7d1e4f2a9b3
```

Drops the six indexes, keeps the grant revoke. Opening movements and batches
written by Phase 4C remain valid — they are ordinary ledger rows — but the app
must be redeployed at the parent commit, because Phase 4C endpoints and columns
are absent.

Restoring `pre-4c.dump` is the last resort. Do not hand-edit `stock_movements`;
the append-only trigger will reject it, by design.

---

## 8. Reproduction

```bash
cd apps/api
DATABASE_URL=postgresql+psycopg://shopflow_super@127.0.0.1:55432/shopflow_test \
  PYTHONPATH=. python ../../scripts/rehearse_4c_migration.py
```

The harness refuses to run against `shopflow_dev`, `shopflow_prod` or `postgres`.
