"""0010_ledger as a migration: the frozen engine, the backfill of events that were finalized
before the ledger existed, the downgrade and what it refuses."""

import ast
import asyncio
import json
import uuid
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy.exc import DBAPIError

from migrations.frozen import dong_v1
from tests.conftest import SERVER_DIR, DbEnv, admin_query, alembic_config
from tests.events_helpers import FixedClock, World, make_world
from tests.expenses_helpers import add, lump
from tests.expenses_helpers import remove as remove_expense
from tests.groups_helpers import Users
from tests.ledger_helpers import (
    BALANCES,
    FINALIZE,
    SNAPSHOT,
    balances,
    broken,
    entries,
    journal,
    standard,
)
from tests.test_migrations import _schema

VECTORS = json.loads(
    (Path(__file__).resolve().parents[2] / "contract" / "test-vectors" / "dong.json").read_text()
)["vectors"]
BEFORE = "0009_expense_receipts"


@pytest.mark.parametrize("vector", VECTORS, ids=[v["name"] for v in VECTORS])
def test_the_frozen_engine_passes_the_vectors(vector: dict) -> None:
    data = vector["input"]
    result = dong_v1.compute(
        dong_v1.DongInput(
            attendances=[
                dong_v1.Attendance(
                    uuid.UUID(a["person_id"]),
                    a["weight_permille"],
                    uuid.UUID(a["bearer_person_id"]),
                )
                for a in data["attendances"]
            ],
            guests=[
                dong_v1.Guest(
                    uuid.UUID(g["guest_id"]),
                    g["weight_permille"],
                    g["mode"],
                    None if g["sponsor_person_id"] is None else uuid.UUID(g["sponsor_person_id"]),
                )
                for g in data["guests"]
            ],
            payments=[
                dong_v1.Payment(uuid.UUID(p["person_id"]), p["amount"]) for p in data["payments"]
            ],
        )
    )
    assert {
        "total": result.total,
        "attendance_shares": {str(s.person_id): s.share for s in result.attendance_shares},
        "guest_shares": {str(s.guest_id): s.share for s in result.guest_shares},
        "persons": {
            str(p.person_id): {
                "paid": p.paid,
                "charged": p.charged,
                "guest_held": p.guest_held,
                "net": p.net,
            }
            for p in result.persons
        },
        "guest_dues": [
            {
                "guest_id": str(d.guest_id),
                "creditor_person_id": str(d.creditor_person_id),
                "amount": d.amount,
            }
            for d in result.guest_dues
        ],
    } == vector["expected"]


def test_no_migration_imports_the_application_engine() -> None:
    """A later change of app.ledger must never alter what a migration replays."""
    files = [
        *(SERVER_DIR / "migrations" / "frozen").glob("*.py"),
        SERVER_DIR / "migrations" / "versions" / "0010_ledger.py",
    ]
    assert len(files) == 3
    for path in files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            assert not any(n == "app" or n.startswith("app.") for n in names), path


@pytest.fixture
async def world(make_api) -> World:
    return await make_world(Users(await make_api(clock=FixedClock())))


async def _migrate(db_env: DbEnv, direction: str, revision: str) -> None:
    run = command.upgrade if direction == "up" else command.downgrade
    await asyncio.to_thread(run, alembic_config(db_env.owner_url), revision)


async def _finalize_before_the_ledger(db_env: DbEnv, event_id: str) -> None:
    """As server 0.3.0 does it: the snapshot and the status."""
    await admin_query(db_env.admin_url, SNAPSHOT, e=event_id)
    await admin_query(db_env.admin_url, FINALIZE, e=event_id)


@pytest.mark.usefixtures("no_receipts")
async def test_the_upgrade_posts_the_events_that_are_finalized_already(
    db_env: DbEnv, world: World
) -> None:
    std = await standard(world)
    dropped = await add(world.alice, world, std.event, lump(world, {"alice": 77}))
    assert (await remove_expense(world.alice, world, std.event, dropped)).status_code == 204
    # A second event of group A: Bob pays and later leaves.
    left = await world.event(world.alice, ("alice", "bob"))
    await add(world.bob, world, left, lump(world, {"bob": 300}))
    empty = await world.event(world.alice)
    open_event = await world.event(world.alice)
    await add(world.alice, world, open_event)
    # Group B.
    eve = World(**(world.__dict__ | {"group": world.other}))
    other = await eve.event(world.eve, ("eve",))
    await eve.guest(world.eve, other)
    await add(world.eve, eve, other, lump(world, {"eve": 100}))
    try:
        await _migrate(db_env, "down", BEFORE)
        for event in (std.event, left, empty, other):
            await _finalize_before_the_ledger(db_env, event["id"])
        # Bob leaves after the finalize, which 0.3.0 allows; the balance stays his.
        await admin_query(
            db_env.admin_url,
            "UPDATE group_people SET left_at = now() WHERE id = :p OR guardian_person_id = :p",
            p=world.pid["bob"],
        )
    finally:
        # As the owner, so that forced row-level security applies to the backfill.
        await _migrate(db_env, "up", "head")

    assert await broken(db_env) == []
    assert await entries(db_env, std.event["id"]) == ["event"]
    assert await entries(db_env, left["id"]) == ["event"]
    assert await entries(db_env, other["id"]) == ["event"]
    assert await entries(db_env, empty["id"]) == []
    assert await entries(db_env, open_event["id"]) == []
    # The standard event, and 150 each of the second: Bob paid 300.
    expected = BALANCES | {"alice": BALANCES["alice"] - 150, "bob": BALANCES["bob"] + 150}
    # Group B: Eve paid 100, 50 her own share and 50 the guest's due, which she holds, so
    # her balance is 0.
    assert await balances(db_env, world) == expected
    assert await admin_query(
        db_env.admin_url,
        "SELECT d.group_id::text, d.creditor_person_id::text, d.amount, d.received_at "
        "FROM event_guest_dues d ORDER BY d.amount",
    ) == sorted(
        [
            (world.other["id"], world.pid["eve"], 50, None),
            (world.group["id"], world.pid["alice"], 500, None),
        ],
        key=lambda row: row[2],
    )
    # Nobody acted, and every line stays in the group of its event.
    assert await admin_query(
        db_env.admin_url,
        "SELECT count(*) FILTER (WHERE t.actor_person_id IS NOT NULL), "
        "count(*) FILTER (WHERE t.group_id <> e.group_id), "
        "count(*) FILTER (WHERE l.group_id <> t.group_id) "
        "FROM ledger_entries t JOIN events e ON e.id = t.event_id "
        "JOIN ledger_lines l ON l.entry_id = t.id",
    ) == [(0, 0, 0)]

    # With a ledger there is no way down, and the attempt changes nothing.
    before, schema = await journal(db_env), await asyncio.to_thread(_schema, db_env.admin_url)
    for target in (BEFORE, "0008_expenses", "base"):
        with pytest.raises(DBAPIError) as excinfo:
            await _migrate(db_env, "down", target)
        assert "cannot downgrade 0010_ledger: the ledger is not empty" in str(excinfo.value)
    assert await journal(db_env) == before
    assert await asyncio.to_thread(_schema, db_env.admin_url) == schema
    # The head: the refusal also rolls back the downgrade of the later, empty migrations.
    assert await admin_query(db_env.admin_url, "SELECT version_num FROM alembic_version") == [
        ("0019_billing",)
    ]


@pytest.mark.usefixtures("no_receipts")
def test_ledger_migration_downgrade_then_upgrade(db_env: DbEnv) -> None:
    cfg = alembic_config(db_env.owner_url)
    url = db_env.admin_url
    # Everything up to 0009 built again: what the downgrade of 0010 has to restore. Without
    # events, so that the upgrade posts nothing and the ledger stays empty.
    command.downgrade(cfg, "0003_profile")
    command.upgrade(cfg, BEFORE)
    before = _schema(url)
    command.upgrade(cfg, "0010_ledger")
    after = _schema(url)
    for part in before:
        assert (after[part] != before[part]) is (part != "column_grants"), part
    for _ in range(2):
        command.downgrade(cfg, BEFORE)
        assert _schema(url) == before
        command.upgrade(cfg, "0010_ledger")
        assert _schema(url) == after
    command.upgrade(cfg, "head")
