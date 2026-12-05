"""0009_expense_receipts below the service (ADR-0006), as the non-owner application role."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.db import make_engine, user_session
from app.errors import CHECK_VIOLATIONS
from app.storage.outbox import enqueue
from tests import test_event_covers as covers
from tests import test_transfer_receipts as transfers
from tests.conftest import DbEnv, admin_query, alembic_config
from tests.events_helpers import FixedClock, World, make_world
from tests.expenses_helpers import (
    DELETE_RECEIPT,
    INSERT_RECEIPT,
    NEXT_VERSION,
    SOFT_DELETE,
    TOUCH,
    Sm,
    add,
    attach,
    changed,
    constraint,
    drop_receipt,
    itemised,
    keys,
    lump,
    object_keys,
    outcome,
    put,
    queued,
    raw_create,
    receipt_values,
    remove,
    run,
    stored,
    tenant,
    two_sessions,
    until_blocked,
    violations,
)
from tests.groups_helpers import Users
from tests.test_migrations import _schema

ACTION_RULE = "opendong_expense_receipt_action"


@pytest.fixture
async def world(make_api) -> World:
    return await make_world(Users(await make_api(clock=FixedClock())))


@pytest.fixture
async def event(world: World) -> dict:
    """Alice organizes (and is an admin); Bob and Carol attend."""
    return await world.event(world.alice, ("alice", "bob", "carol"))


async def _with_receipts(world: World, event: dict, count: int, body: dict | None = None) -> dict:
    expense = await add(world.alice, world, event, body)
    for _ in range(count):
        expense = await attach(world.alice, world, event, expense)
    return expense


async def _revisions(db_env: DbEnv, expense: dict) -> list[tuple]:
    return await admin_query(
        db_env.admin_url,
        "SELECT version, action, snapshot -> 'receipts' FROM expense_revisions "
        "WHERE expense_id = :x ORDER BY version",
        x=expense["id"],
    )


async def _modes(s, *modes: str) -> None:
    for mode in modes:
        await s.execute(text(f"SET CONSTRAINTS ALL {mode}"))


async def _next(s, world: World, event: dict, expense: dict, action: str) -> None:
    assert await run(s, NEXT_VERSION, keys(world, event, expense) | {"a": action}) == 1


async def _insert(s, world: World, event: dict, expense: dict, **fields: object) -> dict:
    values = receipt_values(world, **fields)
    assert await run(s, INSERT_RECEIPT, keys(world, event, expense) | values) == 1
    return values


async def _delete(s, world: World, event: dict, expense: dict, receipt_id: str) -> None:
    assert await run(s, DELETE_RECEIPT, keys(world, event, expense) | {"r": receipt_id}) == 1


def test_the_action_rule_has_no_api_error_and_the_limit_is_409() -> None:
    assert ACTION_RULE not in CHECK_VIOLATIONS
    assert CHECK_VIOLATIONS["opendong_expense_limit"] == (409, "limit_reached")


# ---------------------------------------------------------------- one receipt per action
@pytest.mark.parametrize("modes", [(), ("IMMEDIATE", "DEFERRED")], ids=["deferred", "toggled"])
@pytest.mark.parametrize(
    ("action", "inserts", "deletes", "ok"),
    [
        ("receipt_added", 1, 0, True),
        ("receipt_added", 0, 0, False),
        ("receipt_added", 2, 0, False),
        ("receipt_removed", 0, 1, True),
        ("receipt_removed", 0, 0, False),
        ("receipt_removed", 0, 2, False),
        ("updated", 0, 0, True),
    ],
)
async def test_each_receipt_action_changes_exactly_one_receipt(
    db_env: DbEnv,
    world: World,
    event: dict,
    app_sessionmaker: Sm,
    action: str,
    inserts: int,
    deletes: int,
    ok: bool,
    modes: tuple[str, ...],
) -> None:
    expense = await _with_receipts(world, event, 2)
    ids = [r["id"] for r in expense["receipts"]]
    before = await stored(db_env)

    async def write() -> None:
        async with tenant(world, app_sessionmaker, "alice") as s:
            await _modes(s, *modes)
            await _next(s, world, event, expense, action)
            for _ in range(inserts):
                await _insert(s, world, event, expense)
            for receipt_id in ids[:deletes]:
                await _delete(s, world, event, expense, receipt_id)

    result = await outcome(write())
    if ok:
        assert result is None
        version, recorded, receipts = (await _revisions(db_env, expense))[-1]
        assert (version, recorded) == (4, action)
        assert len(receipts) == 2 + inserts - deletes
    else:
        assert result == ACTION_RULE
        assert await stored(db_env) == before
        assert await queued(db_env) == []


@pytest.mark.parametrize("action", ["receipt_added", "receipt_removed"])
async def test_a_second_change_after_an_early_check_is_counted(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm, action: str
) -> None:
    """The first check passes and writes the revision of this version. The next one compares
    with the version before, so the second receipt is the second one of this version."""
    expense = await _with_receipts(world, event, 2)
    ids = [r["id"] for r in expense["receipts"]]
    before = await stored(db_env)
    with pytest.raises(DBAPIError) as excinfo:
        async with tenant(world, app_sessionmaker, "alice") as s:
            await _next(s, world, event, expense, action)
            if action == "receipt_added":
                await _insert(s, world, event, expense)
            else:
                await _delete(s, world, event, expense, ids[0])
            await _modes(s, "IMMEDIATE", "DEFERRED")
            if action == "receipt_added":
                await _insert(s, world, event, expense)
            else:
                await _delete(s, world, event, expense, ids[1])
    assert constraint(excinfo) == ACTION_RULE
    assert await stored(db_env) == before


async def test_immediate_checks_are_only_stricter(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm
) -> None:
    """Immediate from the start, the new version is judged before its receipt is there."""
    expense = await _with_receipts(world, event, 1)
    with pytest.raises(DBAPIError) as excinfo:
        async with tenant(world, app_sessionmaker, "alice") as s:
            await _modes(s, "IMMEDIATE")
            await _next(s, world, event, expense, "receipt_added")
    assert constraint(excinfo) == ACTION_RULE


@pytest.mark.parametrize("modes", [(), ("IMMEDIATE", "DEFERRED")], ids=["deferred", "toggled"])
@pytest.mark.parametrize("deleted", [0, 1, 2])
async def test_a_deleted_expense_has_no_receipts(
    db_env: DbEnv,
    world: World,
    event: dict,
    app_sessionmaker: Sm,
    deleted: int,
    modes: tuple[str, ...],
) -> None:
    expense = await _with_receipts(world, event, 2)
    before = await stored(db_env)
    objects = await object_keys(db_env)

    async def write() -> None:
        async with tenant(world, app_sessionmaker, "alice") as s:
            await _modes(s, *modes)
            assert await run(s, SOFT_DELETE, keys(world, event, expense)) == 1
            for receipt in expense["receipts"][:deleted]:
                await _delete(s, world, event, expense, receipt["id"])

    result = await outcome(write())
    if deleted == 2:
        assert result is None
        assert await queued(db_env) == objects
        assert (await _revisions(db_env, expense))[-1][1:] == ("deleted", [])
    else:
        assert result == ACTION_RULE
        assert await stored(db_env) == before
        assert await queued(db_env) == []


async def test_a_new_expense_takes_no_receipt(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm
) -> None:
    with pytest.raises(DBAPIError, match="adds no receipt"):
        async with tenant(world, app_sessionmaker, "alice") as s:
            created = await raw_create(s, world, event)
            await _insert(s, world, event, created)
    assert await stored(db_env) == [[], [], [], [], []]


@pytest.mark.parametrize(
    ("action", "operation", "message"),
    [
        ("updated", "insert", "adds no receipt"),
        ("updated", "delete", "removes no receipt"),
        ("receipt_added", "delete", "removes no receipt"),
        ("receipt_removed", "insert", "adds no receipt"),
        ("deleted", "insert", "adds no receipt"),
    ],
)
async def test_another_action_does_not_change_the_receipts(
    db_env: DbEnv,
    world: World,
    event: dict,
    app_sessionmaker: Sm,
    action: str,
    operation: str,
    message: str,
) -> None:
    expense = await _with_receipts(world, event, 1)
    before = await stored(db_env)
    with pytest.raises(DBAPIError, match=message):
        async with tenant(world, app_sessionmaker, "alice") as s:
            if action == "deleted":
                await run(s, SOFT_DELETE, keys(world, event, expense))
            else:
                await _next(s, world, event, expense, action)
            if operation == "insert":
                await _insert(s, world, event, expense)
            else:
                await _delete(s, world, event, expense, expense["receipts"][0]["id"])
    assert await stored(db_env) == before


@pytest.mark.parametrize("action", ["receipt_added", "receipt_removed"])
async def test_a_receipt_version_changes_no_payer_and_no_line(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm, action: str
) -> None:
    expense = await _with_receipts(world, event, 1, itemised(world))
    for statement in (
        "DELETE FROM expense_lines WHERE expense_id = :x",
        "DELETE FROM expense_payers WHERE expense_id = :x",
    ):
        with pytest.raises(DBAPIError, match="touches no such row"):
            async with tenant(world, app_sessionmaker, "alice") as s:
                await _next(s, world, event, expense, action)
                await run(s, statement, keys(world, event, expense))


@pytest.mark.parametrize("operation", ["insert", "delete"])
async def test_a_receipt_changes_only_with_its_expense(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm, operation: str
) -> None:
    expense = await _with_receipts(world, event, 1)
    sibling = await add(world.alice, world, event)
    before = await stored(db_env)
    for parent in (None, sibling):  # no write at all, or a write of another expense
        with pytest.raises(DBAPIError, match="only together with its expense"):
            async with tenant(world, app_sessionmaker, "alice") as s:
                if parent is not None:
                    await _next(s, world, event, parent, "receipt_added")
                if operation == "insert":
                    await _insert(s, world, event, expense)
                else:
                    await _delete(s, world, event, expense, expense["receipts"][0]["id"])
    assert await stored(db_env) == before


@pytest.mark.parametrize("attempt", [False, True], ids=["alone", "after_writing_the_expense"])
async def test_a_viewer_cannot_change_a_receipt(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm, attempt: bool
) -> None:
    expense = await _with_receipts(world, event, 1)
    before = await stored(db_env)
    k = keys(world, event, expense)
    for statement, params in (
        (INSERT_RECEIPT, k | receipt_values(world, "carol")),
        (DELETE_RECEIPT, k | {"r": expense["receipts"][0]["id"]}),
    ):
        with pytest.raises(DBAPIError, match="only together with its expense"):
            async with tenant(world, app_sessionmaker, "carol") as s:
                if attempt:
                    assert await run(s, NEXT_VERSION, k | {"a": "receipt_added"}) == 0
                await run(s, statement, params)
    assert await stored(db_env) == before and await queued(db_env) == []


async def test_a_named_payer_changes_receipts_in_sql(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm
) -> None:
    expense = await add(world.alice, world, event, lump(world, {"bob": 7}))
    async with tenant(world, app_sessionmaker, "bob") as s:
        await _next(s, world, event, expense, "receipt_added")
        values = await _insert(s, world, event, expense, uploader="bob")
    async with tenant(world, app_sessionmaker, "bob") as s:
        await _next(s, world, event, expense, "receipt_removed")
        await _delete(s, world, event, expense, values["r"])
    assert await queued(db_env) == [values["key"]]


async def test_the_uploader_is_the_caller(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm
) -> None:
    expense = await add(world.alice, world, event)
    with pytest.raises(DBAPIError, match="row-level security"):
        async with tenant(world, app_sessionmaker, "alice") as s:
            await _next(s, world, event, expense, "receipt_added")
            await _insert(s, world, event, expense, uploader="bob")


async def test_created_at_is_the_time_of_the_database(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm
) -> None:
    expense = await add(world.alice, world, event)
    values = receipt_values(world)
    async with tenant(world, app_sessionmaker, "alice") as s:
        await _next(s, world, event, expense, "receipt_added")
        await s.execute(
            text(
                INSERT_RECEIPT.replace("person_id)", "person_id, created_at)").replace(
                    ":me)", ":me, '2000-01-01')"
                )
            ),
            keys(world, event, expense) | values,
        )
    ((created,),) = await admin_query(db_env.admin_url, "SELECT created_at FROM expense_receipts")
    assert abs(datetime.now(UTC) - created) < timedelta(minutes=5)
    assert await admin_query(
        db_env.admin_url,
        "SELECT r.at = c.created_at FROM expense_revisions r, expense_receipts c "
        "WHERE r.version = 2",
    ) == [(True,)]


# ---------------------------------------------------------------- limit, columns, line
@pytest.mark.parametrize("modes", [(), ("IMMEDIATE", "DEFERRED")], ids=["deferred", "toggled"])
async def test_the_database_refuses_a_sixth_receipt(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm, modes: tuple[str, ...]
) -> None:
    expense = await _with_receipts(world, event, 5)
    before = await stored(db_env)
    with pytest.raises(DBAPIError) as excinfo:
        async with tenant(world, app_sessionmaker, "alice") as s:
            await _modes(s, *modes)
            await _next(s, world, event, expense, "receipt_added")
            await _insert(s, world, event, expense)
    assert constraint(excinfo) == "opendong_expense_limit"
    assert await stored(db_env) == before


async def test_two_raw_writers_add_no_sixth_receipt(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm
) -> None:
    expense = await _with_receipts(world, event, 4)
    for _ in range(3):
        async with two_sessions(world, app_sessionmaker, "alice", "alice") as (first, second):
            await _next(first, world, event, expense, "receipt_added")
            await _insert(first, world, event, expense)

            async def other(s=second) -> None:
                await _next(s, world, event, expense, "receipt_added")
                await _insert(s, world, event, expense)
                await s.commit()

            task = asyncio.create_task(outcome(other()))
            await until_blocked(db_env, task)
            await first.commit()
            assert await task == "opendong_expense_limit"
        assert len(await object_keys(db_env)) == 5
        assert await violations(db_env) == []
        ((receipt_id,),) = await admin_query(
            db_env.admin_url, "SELECT id::text FROM expense_receipts ORDER BY id LIMIT 1"
        )
        async with tenant(world, app_sessionmaker, "alice") as s:
            await _next(s, world, event, expense, "receipt_removed")
            await _delete(s, world, event, expense, receipt_id)


@pytest.mark.parametrize(
    "fields",
    [
        {"key": "avatars/11111111-1111-4111-8111-111111111111.jpg"},
        {"key": "receipts/x.jpg"},
        {"key": "receipts/11111111-1111-4111-8111-111111111111.png"},
        {"key": "receipts/11111111-1111-4111-8111-111111111111.jpg\n"},
        {"key": "x/receipts/11111111-1111-4111-8111-111111111111.jpg"},
        {"key": "receipts/../avatars/11111111-1111-4111-8111-111111111111.jpg"},
        {"key": "receipts/AAAAAAAA-1111-4111-8111-111111111111.jpg"},
        {"size": 0},
        {"size": 5 * 1024 * 1024 + 1},
        {"width": 0},
        {"width": 2049},
        {"height": 0},
        {"height": 2049},
    ],
)
async def test_the_columns_are_checked(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm, fields: dict
) -> None:
    expense = await add(world.alice, world, event)
    with pytest.raises(DBAPIError, match="check constraint"):
        async with tenant(world, app_sessionmaker, "alice") as s:
            await _next(s, world, event, expense, "receipt_added")
            await _insert(s, world, event, expense, **fields)


async def test_a_key_belongs_to_one_receipt(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm
) -> None:
    await _with_receipts(world, event, 1)
    (used,) = await object_keys(db_env)
    expense = await add(world.alice, world, event)
    with pytest.raises(DBAPIError, match="expense_receipts_object"):
        async with tenant(world, app_sessionmaker, "alice") as s:
            await _next(s, world, event, expense, "receipt_added")
            await _insert(s, world, event, expense, key=used)


async def test_the_line_is_one_of_the_expense_and_only_its_removal_changes_it(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm
) -> None:
    expense = await add(world.alice, world, event, itemised(world))
    other = await add(world.alice, world, event, itemised(world))
    line_id = expense["lines"][1]["id"]
    with pytest.raises(DBAPIError, match="expense_receipts_line"):
        async with tenant(world, app_sessionmaker, "alice") as s:
            await _next(s, world, event, expense, "receipt_added")
            await _insert(s, world, event, expense, line=other["lines"][0]["id"])
    async with tenant(world, app_sessionmaker, "alice") as s:
        await _next(s, world, event, expense, "receipt_added")
        values = await _insert(s, world, event, expense, line=line_id)
    with pytest.raises(DBAPIError, match="permission denied"):
        async with tenant(world, app_sessionmaker, "alice") as s:
            await run(s, TOUCH, keys(world, event, expense))
            await run(
                s,
                "UPDATE expense_receipts SET line_id = NULL WHERE event_id = :e",
                {"e": event["id"]},
            )
    # The line goes with an update: the foreign key empties line_id and nothing else.
    columns = "SELECT group_id, event_id, expense_id, object_key, created_at FROM expense_receipts"
    kept = await admin_query(db_env.admin_url, columns)
    async with tenant(world, app_sessionmaker, "alice") as s:
        await run(s, TOUCH, keys(world, event, expense))
        await run(s, "DELETE FROM expense_lines WHERE id = :l", {"l": line_id})
        await run(
            s,
            "INSERT INTO expense_lines (id, group_id, event_id, expense_id, position, name, "
            "amount) VALUES (gen_random_uuid(), :g, :e, :x, 2, 'new', 300)",
            keys(world, event, expense),
        )
    assert await admin_query(db_env.admin_url, columns) == kept
    assert await admin_query(db_env.admin_url, "SELECT line_id FROM expense_receipts") == [(None,)]
    assert (await _revisions(db_env, expense))[-1][2] == [{"id": values["r"], "line_id": None}]
    assert await queued(db_env) == []


# ---------------------------------------------------------------- row-level security, grants
async def test_who_cannot_see_the_event_sees_and_changes_no_receipt(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm
) -> None:
    private = await world.event(world.alice, ("alice",))
    expense = await _with_receipts(world, private, 1)
    before = await stored(db_env)
    count = "SELECT count(*) FROM expense_receipts"
    async with tenant(world, app_sessionmaker, "alice") as s:
        assert (await s.execute(text(count))).scalar_one() == 1
    sessions = [
        tenant(world, app_sessionmaker, "bob"),  # does not attend
        tenant(world, app_sessionmaker, "dan"),  # an admin who does not attend
        tenant(world, app_sessionmaker, "eve"),  # no member, the group id forged
        tenant(world, app_sessionmaker, "eve", world.other),  # of the other group
        user_session(uuid.UUID(world.alice.id), sessionmaker=app_sessionmaker),  # no group
        app_sessionmaker.begin(),  # nothing set
    ]
    for session in sessions:
        async with session as s:
            assert (await s.execute(text(count))).scalar_one() == 0
            assert (await s.execute(text("DELETE FROM expense_receipts"))).rowcount == 0
    for name in ("bob", "eve"):
        with pytest.raises(DBAPIError):
            async with tenant(world, app_sessionmaker, name) as s:
                await _insert(s, world, private, expense, uploader=name)
    assert await stored(db_env) == before and await queued(db_env) == []


async def test_the_grants_and_policies_of_the_receipts(db_env: DbEnv) -> None:
    assert await admin_query(
        db_env.admin_url,
        "SELECT pg_get_userbyid(relowner), relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE relname = 'expense_receipts'",
    ) == [("opendong_owner", True, True)]
    privileges = await admin_query(
        db_env.admin_url,
        "SELECT p, has_table_privilege('opendong_app', 'expense_receipts', p), "
        "has_any_column_privilege('opendong_app', 'expense_receipts', "
        "CASE WHEN p IN ('DELETE', 'TRUNCATE', 'TRIGGER') THEN 'SELECT' ELSE p END) "
        "FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', "
        "'TRIGGER']) p",
    )
    assert {p for p, table, _ in privileges if table} == {"SELECT", "INSERT", "DELETE"}
    assert not any(column for p, _, column in privileges if p in ("UPDATE", "REFERENCES"))
    assert await admin_query(
        db_env.admin_url,
        "SELECT policyname, cmd, roles::text FROM pg_policies "
        "WHERE tablename = 'expense_receipts' ORDER BY 1",
    ) == [
        ("expense_receipts_delete", "DELETE", "{opendong_app}"),
        ("expense_receipts_insert", "INSERT", "{opendong_app}"),
        ("expense_receipts_owner", "ALL", "{opendong_owner}"),
        ("expense_receipts_select", "SELECT", "{opendong_app}"),
    ]


@pytest.mark.parametrize(
    ("signature", "definer", "app_may_run"),
    [
        ("expense_receipts_stamp()", False, False),
        ("expense_receipts_queue_object()", False, False),
        ("expense_commit()", True, False),
        ("expense_children_guard()", False, False),
        ("app_expense_list_extras(uuid)", True, True),
        ("object_delete_pending(integer)", True, True),
    ],
)
async def test_the_functions_of_the_receipts(
    db_env: DbEnv, signature: str, definer: bool, app_may_run: bool
) -> None:
    assert await admin_query(
        db_env.admin_url,
        "SELECT pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig, "
        "has_function_privilege('opendong_app', p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a "
        "WHERE a.grantee = 0) FROM pg_proc p WHERE p.oid = to_regprocedure(:s)",
        s=signature,
    ) == [
        (
            "opendong_owner",
            definer,
            ["search_path=pg_catalog, public, pg_temp"],
            app_may_run,
            False,
        )
    ]


@pytest.mark.parametrize("function", ["expense_receipts_stamp", "expense_receipts_queue_object"])
async def test_the_app_cannot_attach_the_new_trigger_functions(
    app_sessionmaker: Sm, function: str
) -> None:
    with pytest.raises(DBAPIError, match=f"permission denied for function public.{function}"):
        async with app_sessionmaker() as s, s.begin():
            await s.execute(text("CREATE TEMP TABLE bait (object_key text) ON COMMIT DROP"))
            await s.execute(
                text(
                    "CREATE TRIGGER bait AFTER DELETE ON bait "  # noqa: S608
                    f"FOR EACH ROW EXECUTE FUNCTION public.{function}()"
                )
            )


async def test_the_list_counts_receipts_for_viewers_only(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm
) -> None:
    private = await world.event(world.alice, ("alice",))
    await _with_receipts(world, private, 3)
    query = text("SELECT receipt_count FROM app_expense_list_extras(:e)")
    for name, expected in (("alice", [3]), ("bob", []), ("eve", [])):
        async with tenant(world, app_sessionmaker, name) as s:
            assert (await s.execute(query, {"e": private["id"]})).scalars().all() == expected


# ---------------------------------------------------------------- the queue trigger and outbox
async def test_a_deleted_row_queues_its_object_in_the_same_transaction(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm
) -> None:
    expense = await _with_receipts(world, event, 1)
    (key,) = await object_keys(db_env)

    class Abort(Exception):
        pass

    # Already queued (a mistaken entry): the trigger does not fail on it.
    for entry_before in (False, True):
        if entry_before:
            async with app_sessionmaker() as s, s.begin():
                await enqueue(s, key)
        with pytest.raises(Abort):
            async with tenant(world, app_sessionmaker, "alice") as s:
                await _next(s, world, event, expense, "receipt_removed")
                await _delete(s, world, event, expense, expense["receipts"][0]["id"])
                raise Abort
        assert await queued(db_env) == ([key] if entry_before else [])
    async with tenant(world, app_sessionmaker, "alice") as s:
        await _next(s, world, event, expense, "receipt_removed")
        await _delete(s, world, event, expense, expense["receipts"][0]["id"])
    assert await queued(db_env) == [key]


async def test_the_app_role_still_only_inserts_into_the_outbox(db_env: DbEnv) -> None:
    privileges = await admin_query(
        db_env.admin_url,
        "SELECT p FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', "
        "'REFERENCES', 'TRIGGER']) p "
        "WHERE has_table_privilege('opendong_app', 'pending_object_deletes', p)",
    )
    assert privileges == [("INSERT",)]
    assert (
        await admin_query(
            db_env.admin_url,
            "SELECT 1 FROM pg_attribute WHERE attrelid = 'pending_object_deletes'::regclass "
            "AND attacl IS NOT NULL",
        )
        == []
    )
    assert await admin_query(
        db_env.admin_url,
        "SELECT policyname, cmd, roles::text, qual, with_check FROM pg_policies "
        "WHERE tablename = 'pending_object_deletes' ORDER BY 1",
    ) == [
        ("pending_object_deletes_app", "INSERT", "{opendong_app}", None, "true"),
        ("pending_object_deletes_owner", "ALL", "{opendong_owner}", "true", "true"),
    ]


async def _downgrade(db_env: DbEnv) -> None:
    # In a thread: Alembic runs an event loop of its own.
    config = alembic_config(db_env.owner_url)
    await asyncio.to_thread(command.downgrade, config, "0008_expenses")


async def _database(db_env: DbEnv) -> tuple:
    version = await admin_query(db_env.admin_url, "SELECT version_num FROM alembic_version")
    return version, await asyncio.to_thread(_schema, db_env.admin_url)


@pytest.mark.usefixtures("no_receipts")
async def test_the_downgrade_is_refused_while_there_is_a_receipt(
    db_env: DbEnv, world: World, event: dict
) -> None:
    expense = await _with_receipts(world, event, 1)
    data, database = await stored(db_env), await _database(db_env)
    objects = dict(world.alice.api.store.objects)
    with pytest.raises(DBAPIError) as excinfo:
        await _downgrade(db_env)
    message = str(excinfo.value.orig)
    assert "cannot downgrade 0009_expense_receipts: expense_receipts is not empty" in message
    assert "Nothing was changed" in message
    # The head: the refusal also rolls back the downgrade of the later, empty migrations.
    assert database[0] == [("0019_billing",)]
    assert await _database(db_env) == database
    assert await stored(db_env) == data and await queued(db_env) == []
    assert world.alice.api.store.objects == objects
    await attach(world.alice, world, event, expense)  # everything still works


@pytest.mark.usefixtures("no_receipts")
async def test_an_empty_receipt_table_is_downgraded_and_nothing_gets_stuck(
    db_env: DbEnv, world: World, event: dict
) -> None:
    """The receipts are gone the ordinary ways: removed, or deleted with their expense. The
    history still lists them, but no latest revision of a live expense does."""
    kept = await _with_receipts(world, event, 2)
    for receipt in list(kept["receipts"]):
        r = await drop_receipt(world.alice, world, event, kept, receipt["id"])
        assert r.status_code == 200, r.text
        kept = r.json()
    gone = await _with_receipts(world, event, 1)
    assert (await remove(world.alice, world, event, gone)).status_code == 204
    latest_lists_receipts = (
        "SELECT count(*) FROM expenses x JOIN expense_revisions r ON r.event_id = x.event_id "
        "AND r.expense_id = x.id AND r.version = x.version "
        "WHERE x.deleted_at IS NULL AND r.snapshot -> 'receipts' <> '[]'::jsonb"
    )
    assert await admin_query(db_env.admin_url, latest_lists_receipts) == [(0,)]
    engine = world.alice.api.app.state.engine
    try:
        await _downgrade(db_env)
        assert await admin_query(
            db_env.admin_url, "SELECT to_regclass('public.expense_receipts') IS NULL"
        ) == [(True,)]
        assert await queued(db_env) == []
    finally:
        await asyncio.to_thread(command.upgrade, alembic_config(db_env.owner_url), "head")
        await engine.dispose()  # its connections planned against the dropped table
    r = await put(world.alice, world, event, kept, changed(kept, title="after"))
    assert r.status_code == 200, r.text
    await attach(world.alice, world, event, r.json())
    assert await violations(db_env) == []


# Every column that points to a stored object; pending_object_deletes.key is the queue itself.
STORED_KEYS = {
    ("users", "avatar_key"),
    ("expense_receipts", "object_key"),
    ("transfer_receipts", "object_key"),
    ("event_covers", "object_key"),
}
# Matches the name pattern but names no stored object: the uuid of an event or a transfer.
NOT_STORED_KEYS = {("push_outbox", "object_id")}


async def test_these_are_all_the_columns_that_store_an_object_key(db_env: DbEnv) -> None:
    """A new column that names a stored object must join object_delete_pending and the test
    below."""
    rows = await admin_query(
        db_env.admin_url,
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' "
        "AND column_name ~ '(^|_)(key|keys|url|path|object|file)($|_)'",
    )
    queue = {("pending_object_deletes", "key")}
    assert set(rows) == STORED_KEYS | queue | NOT_STORED_KEYS


async def _referenced_keys(db_env: DbEnv, world: World, event: dict) -> dict:
    """One live key per column of STORED_KEYS."""
    await _with_receipts(world, event, 1)
    avatar = f"avatars/{uuid.uuid4()}.jpg"
    await admin_query(
        db_env.admin_url, "UPDATE users SET avatar_key = :k WHERE id = :u", k=avatar, u=world.bob.id
    )
    await world.alice.api.store.put(avatar, b"x", "image/jpeg")
    paid = await transfers.payment(world.bob, world)
    await transfers.attach(world.bob, world, paid)
    await covers.set_cover(world.alice, world, event)
    result = {}
    for table, column in sorted(STORED_KEYS):
        ((key,),) = await admin_query(
            db_env.admin_url,
            f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL",  # noqa: S608
        )
        result[table, column] = key
    return result


@pytest.mark.parametrize("who", ["no_user", "stranger"])
@pytest.mark.parametrize("column", sorted(STORED_KEYS), ids=".".join)
async def test_a_queued_live_key_never_reaches_the_worker(
    db_env: DbEnv,
    world: World,
    event: dict,
    app_sessionmaker: Sm,
    column: tuple[str, str],
    who: str,
) -> None:
    """The app role can queue any key. object_delete_pending drops the entry of a live one."""
    key = (await _referenced_keys(db_env, world, event))[column]
    objects = dict(world.alice.api.store.objects)
    dead = f"receipts/{uuid.uuid4()}.jpg"
    session = (
        app_sessionmaker.begin()
        if who == "no_user"
        else user_session(uuid.UUID(world.eve.id), sessionmaker=app_sessionmaker)
    )
    async with session as s:
        await enqueue(s, key)
        await enqueue(s, dead)
    async with app_sessionmaker() as s, s.begin():
        pending = await s.execute(text("SELECT object_delete_pending(100)"))
        assert pending.scalars().all() == [dead]
    assert await queued(db_env) == [dead]
    async with app_sessionmaker() as s, s.begin():
        await enqueue(s, key)
    assert await world.alice.api.app.state.expenses.deletes.sweep_once() == 1
    assert world.alice.api.store.objects == objects
    assert await queued(db_env) == []


@pytest.mark.parametrize("column", sorted(STORED_KEYS), ids=".".join)
async def test_a_live_key_queued_while_the_function_runs_is_not_returned(
    db_env: DbEnv, world: World, event: dict, app_sessionmaker: Sm, column: tuple[str, str]
) -> None:
    """The entry is committed between the two statements of the function: after the DELETE
    took its snapshot (it waits here for a row lock) and before the SELECT takes one."""
    live = await _referenced_keys(db_env, world, event)
    late = live[column]
    first = next(key for other, key in live.items() if other != column)
    queue = world.alice.api.app.state.expenses.deletes
    await queue.add(first)

    async def pending() -> list[str]:
        async with app_sessionmaker() as s, s.begin():
            return (await s.execute(text("SELECT object_delete_pending(100)"))).scalars().all()

    engine = make_engine(db_env.admin_url, pooled=False)
    try:
        async with engine.connect() as blocker:
            await blocker.execute(text("SELECT 1 FROM pending_object_deletes FOR UPDATE"))
            task = asyncio.create_task(pending())
            await until_blocked(db_env, task)
            await queue.add(late)
            await blocker.rollback()
        assert await task == []
    finally:
        await engine.dispose()
    assert await queued(db_env) == [late]  # the next run drops it
    assert await pending() == [] and await queued(db_env) == []
