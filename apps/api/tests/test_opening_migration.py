"""Migration-level tests for the Phase 4C grant revoke.

The rehearsal databases contain no non-system role with a privileged code, so
the reconciliation report's "granted to non-system roles: 0" is necessarily a
zero over an empty set — it cannot distinguish a working revoke from a missing
one. This test seeds the vulnerable case instead.

Everything happens inside one transaction that is rolled back, so the test leaves
no shops, roles or grants behind in a shared database. (An earlier version
committed its fixtures and had to clean up afterwards; when cleanup missed a run
it planted a non-system role holding the 4B grants, which the reconciliation
checker then — correctly — flagged as a real defect.)

``upgrade()``'s revoke is invoked directly rather than through ``alembic
upgrade``, so the test does not depend on the database's current revision and
cannot leave it downgraded if it fails.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from app.db.session import SessionLocal
from app.models import Role, Shop

GRANTS = ("sales:price_override", "sales:custom_item")

# (shop_index, code, is_system): the two vulnerable shapes plus two controls.
# Codes are unique per shop, so the system 'owner' control gets its own shop.
CASES = (
    (0, "owner", False),
    (0, "manager", False),
    (0, "stockroom", False),
    (1, "owner", True),
)


def _revoke(db) -> None:
    """Run the migration's revoke body against the given session's connection."""
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "b4f7c2d9e6a1_opening_stock_and_medicine_search.py"
    )
    spec = importlib.util.spec_from_file_location("_phase4c_migration", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load migration from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    context = MigrationContext.configure(db.connection())
    with Operations.context(context):
        module._revoke_misdirected_grants()


@pytest.fixture()
def seeded():
    """Seed the cases in an open transaction; roll everything back afterwards.

    Yields a function returning the current {(code, is_system): [permissions]}
    snapshot, plus the number of seeded shops.
    """
    db = SessionLocal()
    shops = []
    for _ in range(2):
        shop = Shop(
            id=uuid.uuid4(),
            name_en="Revoke test shop",
            name_bn="Revoke test shop",
            slug=f"revoke-test-{uuid.uuid4().hex[:12]}",
        )
        db.add(shop)
        shops.append(shop)
    db.flush()

    for index, code, is_system in CASES:
        db.add(
            Role(
                id=uuid.uuid4(),
                shop_id=shops[index].id,
                code=code,
                name_en=f"Revoke test {code}",
                name_bn=f"Revoke test {code}",
                permissions=[*GRANTS, "catalog:read"],
                is_system=is_system,
            )
        )
    db.flush()

    shop_ids = [s.id for s in shops]

    def snapshot() -> dict[tuple[str, bool], list[str]]:
        db.expire_all()
        return {
            (r.code, r.is_system): sorted(r.permissions or [])
            for r in db.scalars(select(Role).where(Role.shop_id.in_(shop_ids)))
        }

    try:
        yield db, snapshot, len(shop_ids)
    finally:
        db.rollback()
        # Precise check: the *seeded* ids must be gone. Asserting "no
        # revoke-test shop exists" would fail on unrelated residue from an
        # earlier version of this test rather than on a real leak.
        with SessionLocal() as check:
            leaked = check.scalar(select(Shop.id).where(Shop.id.in_(shop_ids)).limit(1))
        db.close()
        if leaked is not None:
            raise AssertionError(f"seeded shop {leaked} survived rollback — the test is committing")


def _has(perms: list[str]) -> bool:
    return any(g in perms for g in GRANTS)


def test_revoke_strips_grants_only_from_non_system_privileged_roles(seeded):
    db, snapshot, _ = seeded
    before = snapshot()

    # Precondition: the vulnerable state really was created.
    for key in (("owner", False), ("manager", False)):
        assert _has(before[key]), f"{key} must start holding the grants"

    _revoke(db)
    after = snapshot()

    assert not _has(after[("owner", False)]), "non-system owner must lose the grants"
    assert not _has(after[("manager", False)]), "non-system manager must lose the grants"
    assert _has(after[("owner", True)]), "system owner must keep the grants"
    assert after[("stockroom", False)] == before[("stockroom", False)], (
        "a non-privileged custom role must be untouched"
    )
    # Only the two named grants come off; everything else survives.
    assert "catalog:read" in after[("owner", False)]
    assert "catalog:read" in after[("manager", False)]


def test_revoke_is_idempotent(seeded):
    db, snapshot, _ = seeded
    _revoke(db)
    first = snapshot()
    _revoke(db)
    assert snapshot() == first


def test_revoke_leaves_an_empty_array_not_null(seeded):
    """A role holding only the two grants ends with `[]`, never NULL.

    A NULL ``permissions`` array would break every permission check on that role.
    """
    db, _, _ = seeded
    role = db.scalar(select(Role).where(Role.code == "manager", Role.is_system.is_(False)))
    assert role is not None
    role.permissions = list(GRANTS)
    db.flush()

    _revoke(db)
    db.expire_all()

    refreshed = db.get(Role, role.id)
    assert refreshed is not None
    assert refreshed.permissions == []
    assert refreshed.permissions is not None
