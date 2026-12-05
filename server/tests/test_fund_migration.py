"""0011_fund as a migration: an upgrade over a ledger that has data, what the downgrade
refuses, and that it restores 0010 exactly."""

import asyncio

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.conftest import DbEnv, admin_query, alembic_config
from tests.events_helpers import FixedClock, World, make_world
from tests.expenses_helpers import Sm, tenant
from tests.fund_helpers import deposit, fund_state, run, set_custodian
from tests.groups_helpers import Users
from tests.ledger_helpers import (
    BALANCES,
    REOPEN,
    balances,
    broken,
    entries,
    finalize_standard,
    journal,
    new_id,
    owner_session,
    standard,
)
from tests.test_migrations import _schema

BEFORE = "0010_ledger"
REFUSAL = "cannot downgrade 0011_fund: the fund is in use"


@pytest.fixture
async def world(make_api) -> World:
    return await make_world(Users(await make_api(clock=FixedClock())))


async def _migrate(db_env: DbEnv, direction: str, revision: str) -> None:
    run_ = command.upgrade if direction == "up" else command.downgrade
    await asyncio.to_thread(run_, alembic_config(db_env.owner_url), revision)


@pytest.mark.usefixtures("no_receipts")
async def test_an_upgrade_keeps_the_ledger_and_covers_from_then_on(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    std = await standard(world)
    async with tenant(world, app_sessionmaker, "alice") as s:
        await finalize_standard(s, world, std)
    try:
        # A ledger without a fund goes down and up again.
        await _migrate(db_env, "down", BEFORE)
        # The writers of 0010 work on their own.
        await run(world, app_sessionmaker, "alice", REOPEN, {"e": std.event["id"]})
        async with tenant(world, app_sessionmaker, "alice") as s:
            await finalize_standard(s, world, std)
        before = await journal(db_env)
    finally:
        await _migrate(db_env, "up", "head")
    assert await journal(db_env) == before
    assert await balances(db_env, world) == BALANCES
    await set_custodian(world, "carol")
    await deposit(world, app_sessionmaker, "bob", 1500)
    await run(world, app_sessionmaker, "alice", REOPEN, {"e": std.event["id"]})
    assert await entries(db_env, std.event["id"]) == [
        "event", "event", "event_reversal", "event_reversal",
    ]  # fmt: skip
    assert await balances(db_env, world) == {"bob": 1500}
    assert await broken(db_env) == []


async def _a_pending_transfer(db_env: DbEnv, world: World, sm: Sm) -> None:
    await set_custodian(world, "carol")
    await deposit(world, sm, "bob", 5)


async def _an_offer(db_env: DbEnv, world: World, sm: Sm) -> None:
    await admin_query(
        db_env.admin_url,
        "INSERT INTO fund_custodian_offers (group_id, offered_person_id) VALUES (:g, :p)",
        g=world.group["id"],
        p=world.pid["bob"],
    )


async def _a_cover(db_env: DbEnv, world: World, sm: Sm) -> None:
    entry = new_id()
    async with owner_session(db_env) as s:
        await s.execute(
            text("INSERT INTO ledger_entries (id, group_id, kind) VALUES (:i, :g, 'cover')"),
            {"i": entry, "g": world.group["id"]},
        )
        for account, amount in (("deposit", 1), ("member", -1)):
            await s.execute(
                text(
                    "INSERT INTO ledger_lines (entry_id, group_id, account, person_id, amount) "
                    "VALUES (:i, :g, :a, :p, :n)"
                ),
                {
                    "i": entry,
                    "g": world.group["id"],
                    "a": account,
                    "p": world.pid["bob"],
                    "n": amount,
                },
            )


@pytest.mark.usefixtures("no_receipts")
@pytest.mark.parametrize("make", [_a_pending_transfer, _an_offer, _a_cover])
async def test_the_downgrade_is_refused_while_the_fund_is_in_use(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, make
) -> None:
    await make(db_env, world, app_sessionmaker)
    data, schema = await fund_state(db_env), await asyncio.to_thread(_schema, db_env.admin_url)
    for target in (BEFORE, "base"):
        with pytest.raises(DBAPIError) as excinfo:
            await _migrate(db_env, "down", target)
        assert REFUSAL in str(excinfo.value)
        assert "Nothing was changed" in str(excinfo.value)
    assert await fund_state(db_env) == data
    assert await asyncio.to_thread(_schema, db_env.admin_url) == schema
    assert await admin_query(db_env.admin_url, "SELECT version_num FROM alembic_version") == [
        ("0019_billing",)
    ]


@pytest.mark.usefixtures("no_receipts")
def test_fund_migration_downgrade_then_upgrade(db_env: DbEnv) -> None:
    cfg = alembic_config(db_env.owner_url)
    url = db_env.admin_url
    # Everything up to 0010 built again: what the downgrade of 0011 has to restore.
    command.downgrade(cfg, "0003_profile")
    command.upgrade(cfg, BEFORE)
    before = _schema(url)
    command.upgrade(cfg, "0011_fund")
    after = _schema(url)
    for part in before:
        assert after[part] != before[part], part
    for _ in range(2):
        command.downgrade(cfg, BEFORE)
        assert _schema(url) == before
        command.upgrade(cfg, "0011_fund")
        assert _schema(url) == after
    command.upgrade(cfg, "head")
