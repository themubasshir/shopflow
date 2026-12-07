# Phase 4C — Migration compatibility and performance

Revision: **`b4f7c2d9e6a1`** (`opening_stock_and_medicine_search`)
Parent: `c7d1e4f2a9b3` — single Alembic head.

Verified on a production-shaped restore (21,893 products, 21,722
`medicine_details`, 3 roles, 75 invoices) on a disposable PostgreSQL 17 cluster,
**and re-verified on a real PostgreSQL 14.24 server** — the same version
production runs. The PG14 run walked the documented chain
`b4f7c2d9e6a1` → `c7d1e4f2a9b3` → `e5a7b8c9d0e1` and back up, fingerprinting
counts *and* content checksums at every stop (§6a).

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
| PG14-compatible SQL | Yes — executed on PostgreSQL 14.24, see §6a |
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

## 6a. PostgreSQL 14.24 verification

The rehearsal cluster was PostgreSQL 17; production is 14.24. "The SQL avoids
PG15+ syntax" was an inspection claim, not evidence, so the chain was re-run on
an actual 14.24 server.

Setup: the official EDB 14.24 Windows binaries were installed into
`.local/pg14/`, a throwaway cluster initialised on port 55433, and the
production-shaped dump loaded into it. Because PG14's `pg_restore` cannot read a
PG17 archive (format 1.16), the dump was staged in PG17 and re-emitted as plain
SQL, with the one PG17-only session GUC (`SET transaction_timeout = 0`) removed.
Everything else loaded cleanly with `ON_ERROR_STOP=1`.

`scripts/verify_migration_chain.py` then walked the chain and compared a
fingerprint at every stop. The fingerprint is per-table row counts **plus** an
`md5` over the ordered contents of the columns that matter — so a column that
was dropped and recreated with a default would show up, which counts alone would
miss.

```text
server:   PostgreSQL 14.24, compiled by Visual C++ build 1944, 64-bit
start revision: b4f7c2d9e6a1

after downgrade -> e5a7b8c9d0e1: revision=e5a7b8c9d0e1
  counts preserved:   True
  contents preserved: True
after upgrade -> c7d1e4f2a9b3: revision=c7d1e4f2a9b3
  counts preserved:   True
  contents preserved: True
after upgrade -> b4f7c2d9e6a1: revision=b4f7c2d9e6a1
  counts preserved:   True
  contents preserved: True

head grant state restored: True
4C indexes present: 6 of 6
pg_trgm installed: True
counts_identical: True
contents_identical: True
```

Counts held at every stop: products 21,893 · medicine_details 21,722 ·
product_units 21,894 · roles 3 · invoices 75 · invoice_items 143 · payments 77 ·
stock_movements 318 · medicine_batches 6 · suppliers 1.

Two subtleties the script handles explicitly:

* **Role grants are tracked separately.** The 4B downgrade legitimately strips
  the two 4B grants at the intermediate stop, so a per-stop permission
  comparison would fail on by-design behaviour. The check that matters is that
  the head grant state is restored exactly on the way back up — it is, and the
  intermediate divergence is reported as information rather than as a failure.
* **Indexes are checked at head**, both that all six exist and that `pg_trgm`
  is installed — a chain that "succeeds" while silently skipping an index would
  otherwise pass.

The disposable PG14 cluster was torn down afterwards. No production system was
contacted at any point.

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

Timing rehearsal (PG17 cluster):

```bash
cd apps/api
DATABASE_URL=postgresql+psycopg://shopflow_super@127.0.0.1:55432/shopflow_test \
  PYTHONPATH=. python ../../scripts/rehearse_4c_migration.py
```

Chain + data-preservation check, on any server (this is what §6a ran on PG14):

```bash
cd apps/api
DATABASE_URL=postgresql+psycopg://shopflow_super@127.0.0.1:55433/shopflow_pg14 \
  PYTHONPATH=. python ../../scripts/verify_migration_chain.py
```

It exits non-zero unless every stop preserves counts *and* contents, the head
grant state is restored, all six indexes exist, and `pg_trgm` is installed.

Both harnesses refuse `shopflow_dev`, `shopflow_prod` and `postgres` by name.
