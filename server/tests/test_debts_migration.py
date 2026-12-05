"""0012_debts_payments as a migration: an upgrade over a fund that has data, what the
downgrade refuses, and that it restores 0011 exactly."""

import asyncio

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.conftest import DbEnv, admin_query, alembic_config
from tests.debts_helpers import debt, money_state, pay, payment_request
from tests.events_helpers import FixedClock, World, make_world
from tests.expenses_helpers import Sm, tenant
from tests.fund_helpers import (
    CONFIRM,
    CREATE,
    create,
    decide,
    deposit,
    fund_state,
    refused,
    set_custodian,
)
from tests.groups_helpers import Users
from tests.ledger_helpers import (
    balances,
    broken,
    finalize_standard,
    new_id,
    owner_session,
    standard,
)
from tests.test_migrations import _schema

BEFORE = "0011_fund"
HEAD = "0012_debts_payments"
REFUSAL = "cannot downgrade 0012_debts_payments: debts or payments exist"


@pytest.fixture
async def world(make_api) -> World:
    return await make_world(Users(await make_api(clock=FixedClock())))


async def _migrate(db_env: DbEnv, direction: str, revision: str) -> None:
    run_ = command.upgrade if direction == "up" else command.downgrade
    await asyncio.to_thread(run_, alembic_config(db_env.owner_url), revision)


@pytest.mark.usefixtures("no_receipts")
async def test_an_upgrade_keeps_the_fund_and_adds_debts_and_payments(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    sm = app_sessionmaker
    await set_custodian(world, "carol")
    # Through the API, which needs the schema of the head: before the downgrade.
    std = await standard(world)
    try:
        await _migrate(db_env, "down", BEFORE)
        # Data written by the functions of 0011, which know no payment.
        await deposit(world, sm, "bob", 500)
        async with tenant(world, sm, "alice") as s:
            await finalize_standard(s, world, std)
        waiting = await create(world, sm, "bob", "deposit", "bob", 100)
        params = payment_request(world, "bob", "alice", 5)
        await refused(world, sm, "bob", CREATE, params, "opendong_transfer_party")
        before = await fund_state(db_env)
    finally:
        await _migrate(db_env, "up", "head")
    assert await fund_state(db_env) == before
    await decide(world, sm, "carol", CONFIRM, waiting)
    assert (await balances(db_env, world))["bob"] == -900
    payment = await pay(world, sm, "bob", "bob", "alice", 900)
    await decide(world, sm, "alice", CONFIRM, payment)
    await debt(world, sm, "dan", "dan", "bob", 10)
    held = await balances(db_env, world)
    assert (held["bob"], held["dan"]) == (10, -10)
    assert await broken(db_env) == []


async def _a_pending_debt(db_env: DbEnv, world: World, sm: Sm) -> None:
    await debt(world, sm, "alice", "bob", "alice", 5)


async def _an_accepted_debt(db_env: DbEnv, world: World, sm: Sm) -> None:
    await debt(world, sm, "bob", "bob", "alice", 5)


async def _a_pending_payment(db_env: DbEnv, world: World, sm: Sm) -> None:
    await pay(world, sm, "bob", "bob", "alice", 5)


async def _entry(db_env: DbEnv, world: World, kind: str) -> None:
    """An entry of the kind without its debt or transfer, as only the owner can write it."""
    entry = new_id()
    async with owner_session(db_env) as s:
        await s.execute(
            text("INSERT INTO ledger_entries (id, group_id, kind) VALUES (:i, :g, :k)"),
            {"i": entry, "g": world.group["id"], "k": kind},
        )
        for name, amount in (("bob", 1), ("alice", -1)):
            await s.execute(
                text(
                    "INSERT INTO ledger_lines (entry_id, group_id, account, person_id, amount) "
                    "VALUES (:i, :g, 'member', :p, :n)"
                ),
                {"i": entry, "g": world.group["id"], "p": world.pid[name], "n": amount},
            )


async def _a_debt_entry(db_env: DbEnv, world: World, sm: Sm) -> None:
    await _entry(db_env, world, "debt")


async def _a_payment_entry(db_env: DbEnv, world: World, sm: Sm) -> None:
    await _entry(db_env, world, "payment")


@pytest.mark.usefixtures("no_receipts")
@pytest.mark.parametrize(
    "make",
    [_a_pending_debt, _an_accepted_debt, _a_pending_payment, _a_debt_entry, _a_payment_entry],
)
async def test_the_downgrade_is_refused_while_there_are_debts_or_payments(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, make
) -> None:
    await make(db_env, world, app_sessionmaker)
    data, schema = await money_state(db_env), await asyncio.to_thread(_schema, db_env.admin_url)
    for target in (BEFORE, "base"):
        with pytest.raises(DBAPIError) as excinfo:
            await _migrate(db_env, "down", target)
        assert REFUSAL in str(excinfo.value)
        assert "Nothing was changed" in str(excinfo.value)
    assert await money_state(db_env) == data
    assert await asyncio.to_thread(_schema, db_env.admin_url) == schema
    # The newest revision: the refusal also rolls back the downgrade of the later migrations.
    assert await admin_query(db_env.admin_url, "SELECT version_num FROM alembic_version") == [
        ("0019_billing",)
    ]


@pytest.mark.usefixtures("no_receipts")
def test_debts_migration_downgrade_then_upgrade(db_env: DbEnv) -> None:
    cfg = alembic_config(db_env.owner_url)
    url = db_env.admin_url
    # Everything up to 0011 built again: what the downgrade of 0012 has to restore.
    command.downgrade(cfg, "0003_profile")
    command.upgrade(cfg, BEFORE)
    before = _schema(url)
    command.upgrade(cfg, HEAD)
    after = _schema(url)
    for part in ("functions", "policies", "table_grants", "indexes", "triggers", "constraints"):
        assert after[part] != before[part], part
    assert after["column_grants"] == before["column_grants"]
    for _ in range(2):
        command.downgrade(cfg, BEFORE)
        assert _schema(url) == before
        command.upgrade(cfg, HEAD)
        assert _schema(url) == after
    command.upgrade(cfg, "head")
