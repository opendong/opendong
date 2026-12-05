"""0007_events_hardening (ADR-0006, test item 16), as the non-owner app role.

The superuser is used only to prepare data and to read the catalogue: it bypasses RLS.
"""

import asyncio
import uuid
from contextlib import asynccontextmanager

import httpx
import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import make_engine, tenant_session, user_session
from app.errors import CHECK_VIOLATIONS
from app.events import service as event_service
from tests.conftest import DbEnv, admin_query, alembic_config
from tests.events_helpers import TODAY, FixedClock, World, day, make_world
from tests.groups_helpers import Users, error

Sm = async_sessionmaker[AsyncSession]
BEFORE = "0006_event_bearer_visibility"


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
async def world(make_api, clock: FixedClock) -> World:
    return await make_world(Users(await make_api(clock=clock)))


def _tenant(world: World, sm: Sm, name: str, group: dict | None = None):
    group_id = uuid.UUID((group or world.group)["id"])
    return tenant_session(uuid.UUID(getattr(world, name).id), group_id, sessionmaker=sm)


def violated(excinfo: pytest.ExceptionInfo[DBAPIError]) -> str | None:
    return excinfo.value.orig.__cause__.constraint_name


async def _open_events(db_env: DbEnv, group: dict) -> int:
    ((count,),) = await admin_query(
        db_env.admin_url, "SELECT open_events FROM groups WHERE id = :g", g=group["id"]
    )
    return count


async def _rows(db_env: DbEnv, event: dict) -> list:
    return [
        await admin_query(db_env.admin_url, sql, e=event["id"])
        for sql in (
            "SELECT t::text FROM events t WHERE id = :e",
            "SELECT t::text FROM event_attendees t WHERE event_id = :e ORDER BY id",
            "SELECT t::text FROM event_guests t WHERE event_id = :e ORDER BY id",
        )
    ]


# ---------------------------------------------------------------- a. the open-events counter
async def test_the_app_updates_only_two_columns_of_groups(db_env: DbEnv) -> None:
    rows = await admin_query(
        db_env.admin_url,
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'groups' "
        "AND has_column_privilege('opendong_app', 'public.groups', column_name, 'UPDATE') "
        "ORDER BY 1",
    )
    assert rows == [("custodian_person_id",), ("name",)]
    assert await admin_query(
        db_env.admin_url,
        "SELECT has_table_privilege('opendong_app', 'public.groups', 'UPDATE'), "
        "has_table_privilege('opendong_app', 'public.groups', 'SELECT'), "
        "has_table_privilege('opendong_app', 'public.groups', 'INSERT')",
    ) == [(False, True, False)]


@pytest.mark.parametrize(
    "assignment",
    [
        "open_events = 0",
        "open_events = open_events",
        "name = 'x', open_events = 0",
        "currency = 'IRT'",
        "created_by_user_id = created_by_user_id",
        "created_at = now()",
        "id = id",
    ],
)
async def test_the_app_cannot_write_the_counter(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, assignment: str
) -> None:
    await world.event(world.alice)
    with pytest.raises(DBAPIError, match="permission denied for table groups"):
        async with _tenant(world, app_sessionmaker, "alice") as s:
            await s.execute(text(f"UPDATE groups SET {assignment}"))  # noqa: S608
    assert await _open_events(db_env, world.group) == 1


@pytest.mark.parametrize("strength", ["NO KEY UPDATE", "UPDATE", "SHARE", "KEY SHARE"])
async def test_the_group_row_can_still_be_locked(
    world: World, app_sessionmaker: Sm, strength: str
) -> None:
    async with _tenant(world, app_sessionmaker, "carol") as s:
        locked = await s.execute(text(f"SELECT id FROM groups FOR {strength}"))  # noqa: S608
        assert locked.scalars().all() == [uuid.UUID(world.group["id"])]
    async with _tenant(world, app_sessionmaker, "eve") as s:
        locked = await s.execute(text(f"SELECT id FROM groups FOR {strength}"))  # noqa: S608
        assert locked.all() == []


async def test_name_and_custodian_are_still_writable(world: World, app_sessionmaker: Sm) -> None:
    async with _tenant(world, app_sessionmaker, "alice") as s:
        updated = await s.execute(
            text("UPDATE groups SET name = 'N', custodian_person_id = :p"),
            {"p": world.pid["bob"]},
        )
        assert updated.rowcount == 1
    # The route that clears the custodian when that member leaves.
    assert (await world.bob.leave(world.group)).status_code == 204


async def test_the_counter_follows_writes_below_the_service(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    async with _tenant(world, app_sessionmaker, "carol") as s:
        await s.execute(
            text(
                "INSERT INTO events (group_id, name, start_date, organizer_person_id) "
                "VALUES (:g, 'x', DATE '2026-01-01', :p)"
            ),
            {"g": world.group["id"], "p": world.pid["carol"]},
        )
    assert await _open_events(db_env, world.group) == 1
    assert await _open_events(db_env, world.other) == 0
    async with _tenant(world, app_sessionmaker, "carol") as s:
        await s.execute(text("UPDATE events SET status = 'cancelled'"))
    assert await _open_events(db_env, world.group) == 0


@pytest.mark.usefixtures("no_receipts")
async def test_the_upgrade_recomputes_every_counter(db_env: DbEnv, world: World) -> None:
    await world.event(world.alice, status="draft")
    await world.event(world.alice)
    await world.event(world.alice, status="cancelled")
    await world.event(world.alice, status="finalized")
    cfg = alembic_config(db_env.owner_url)
    try:
        await asyncio.to_thread(command.downgrade, cfg, BEFORE)
        await admin_query(db_env.admin_url, "UPDATE groups SET open_events = 77")
    finally:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    assert await _open_events(db_env, world.group) == 2
    assert await _open_events(db_env, world.other) == 0


# ---------------------------------------------------------------- b. the organizer
async def test_current_person_id(world: World, app_sessionmaker: Sm) -> None:
    query = text("SELECT app_current_person_id()")
    for name in ("alice", "bob", "carol", "dan"):
        async with _tenant(world, app_sessionmaker, name) as s:
            assert str((await s.execute(query)).scalar_one()) == world.pid[name]
    async with _tenant(world, app_sessionmaker, "eve", world.other) as s:
        assert str((await s.execute(query)).scalar_one()) == world.pid["eve"]
    for name, group in (("eve", world.group), ("alice", world.other)):
        async with _tenant(world, app_sessionmaker, name, group) as s:
            assert (await s.execute(query)).scalar_one() is None
    alice = uuid.UUID(world.alice.id)
    for settings in ({}, {"app.group_id": ""}, {"app.user_id": "", "app.group_id": ""}):
        async with user_session(alice, sessionmaker=app_sessionmaker) as s:
            for key, value in settings.items():
                await s.execute(text("SELECT set_config(:k, :v, true)"), {"k": key, "v": value})
            assert (await s.execute(query)).scalar_one() is None
    assert (await world.carol.leave(world.group)).status_code == 204
    async with _tenant(world, app_sessionmaker, "carol") as s:
        assert (await s.execute(query)).scalar_one() is None


@pytest.mark.parametrize(
    ("caller", "forged"),
    [("carol", "alice"), ("carol", "bob"), ("alice", "carol"), ("dan", "alice")],
)
async def test_nobody_creates_an_event_in_another_name(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, caller: str, forged: str
) -> None:
    insert = text(
        "INSERT INTO events (group_id, name, start_date, organizer_person_id) "
        "VALUES (:g, 'x', DATE '2026-01-01', :p)"
    )
    with pytest.raises(DBAPIError, match="row-level security"):
        async with _tenant(world, app_sessionmaker, caller) as s:
            await s.execute(insert, {"g": world.group["id"], "p": world.pid[forged]})
    assert await admin_query(db_env.admin_url, "SELECT count(*) FROM events") == [(0,)]
    assert await _open_events(db_env, world.group) == 0


async def test_a_dependent_organizes_nothing_on_insert(world: World, app_sessionmaker: Sm) -> None:
    with pytest.raises(DBAPIError) as excinfo:
        async with _tenant(world, app_sessionmaker, "bob") as s:
            await s.execute(
                text(
                    "INSERT INTO events (group_id, name, start_date, organizer_person_id) "
                    "VALUES (:g, 'x', DATE '2026-01-01', :p)"
                ),
                {"g": world.group["id"], "p": world.pid["child"]},
            )
    assert violated(excinfo) == "opendong_organizer"


@pytest.mark.parametrize("status", ["draft", "scheduled"])
@pytest.mark.parametrize("target", ["bob", "dan", "child", "eve", "unknown"])
async def test_a_new_organizer_must_be_an_attending_member(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, status: str, target: str
) -> None:
    # Bob and Dan are members who do not attend; the child attends but has no account.
    event = await world.event(world.alice, ("carol", "child"), status=status)
    before = await _rows(db_env, event)
    with pytest.raises(DBAPIError) as excinfo:
        async with _tenant(world, app_sessionmaker, "alice") as s:
            await s.execute(
                text("UPDATE events SET organizer_person_id = :p"), {"p": world.pid[target]}
            )
    assert violated(excinfo) == "opendong_organizer"
    assert await _rows(db_env, event) == before


async def test_a_transfer_to_an_attending_member_works(world: World, app_sessionmaker: Sm) -> None:
    event = await world.event(world.alice, ("carol",))
    # The old organizer neither attends nor bears anyone: the new row passes the UPDATE policy
    # through the statement's snapshot.
    async with _tenant(world, app_sessionmaker, "alice") as s:
        updated = await s.execute(
            text("UPDATE events SET organizer_person_id = :p"), {"p": world.pid["carol"]}
        )
        assert updated.rowcount == 1
    assert (await world.carol.get(world.url(event))).status_code == 200
    assert (await world.alice.get(world.url(event))).status_code == 404
    # The organizer need not attend afterwards, and an unchanged one is not checked again.
    r = await world.carol.call("PUT", world.url(event, "/attendees"), {"attendees": []})
    assert r.status_code == 200, r.text
    r = await world.carol.patch(world.url(event), {"name": "Still mine"})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("status", ["draft", "scheduled"])
async def test_the_release_function_still_hands_over(world: World, status: str) -> None:
    event = await world.event(world.bob, ("bob", "carol", "dan"), status=status)
    assert (await world.bob.leave(world.group)).status_code == 204
    r = await world.carol.get(world.url(event))
    assert r.status_code == 200, r.text
    assert (r.json()["organizer_person_id"], r.json()["status"]) == (world.pid["carol"], status)


# ---------------------------------------------------------------- c. finalize
async def _tehran_today(db_env: DbEnv, offset: int = 0) -> str:
    ((value,),) = await admin_query(
        db_env.admin_url,
        "SELECT ((clock_timestamp() AT TIME ZONE 'Asia/Tehran')::date + CAST(:o AS integer))::text",
        o=offset,
    )
    return value


async def _finalize_by_sql(world: World, sm: Sm, bearers: dict[str, str] | None = None) -> None:
    """Write the snapshot (``bearers`` overrides who bears whom) and finalize, as Alice."""
    async with _tenant(world, sm, "alice") as s:
        await s.execute(
            text(
                "UPDATE event_attendees SET weight_permille_snapshot = 1000, "
                "bearer_person_id_snapshot = person_id"
            )
        )
        for person, bearer in (bearers or {}).items():
            await s.execute(
                text(
                    "UPDATE event_attendees SET bearer_person_id_snapshot = :b WHERE person_id = :p"
                ),
                {"p": world.pid[person], "b": world.pid[bearer]},
            )
        await s.execute(text("UPDATE events SET status = 'finalized', finalized_at = now()"))


async def _refused(
    db_env: DbEnv,
    world: World,
    sm: Sm,
    event: dict,
    constraint: str,
    bearers: dict[str, str] | None = None,
) -> None:
    before = await _rows(db_env, event)
    with pytest.raises(DBAPIError) as excinfo:
        await _finalize_by_sql(world, sm, bearers)
    assert violated(excinfo) == constraint
    assert await _rows(db_env, event) == before


async def test_finalize_needs_an_attendance(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    # Also first: the date is wrong too.
    event = await world.event(world.alice, (), start_date=await _tehran_today(db_env, 30))
    await _refused(db_env, world, app_sessionmaker, event, "opendong_finalize_attendees")


@pytest.mark.parametrize("bearer", ["child", "carol", "dan"])
async def test_finalize_needs_eligible_snapshot_bearers(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, bearer: str
) -> None:
    """A dependent, a member borne by someone else, and a member who has left."""
    event = await world.event(world.alice, ("alice",))
    # Also before the sponsor and the date: both are wrong too.
    await world.guest(world.alice, event)
    await admin_query(
        db_env.admin_url,
        "UPDATE event_guests SET mode = 'sponsor', sponsor_person_id = :p",
        p=world.pid["dan"],
    )
    if bearer == "carol":
        r = await world.carol.person(
            world.group, world.pid["carol"], bearer_person_id=world.pid["bob"]
        )
        assert r.status_code == 200, r.text
    if bearer == "dan":
        await admin_query(
            db_env.admin_url,
            "UPDATE group_people SET left_at = now() WHERE id = :p",
            p=world.pid["dan"],
        )
    await admin_query(
        db_env.admin_url,
        "UPDATE events SET start_date = CAST(CAST(:d AS text) AS date)",
        d=await _tehran_today(db_env, 30),
    )
    await _refused(
        db_env, world, app_sessionmaker, event, "opendong_finalize_bearer", {"alice": bearer}
    )


@pytest.mark.parametrize("sponsor", ["bob", "carol", "child"])
async def test_finalize_needs_attending_eligible_sponsors(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, sponsor: str
) -> None:
    """Not attending; attending but borne by someone else; attending but a dependent."""
    event = await world.event(
        world.alice, ("alice", "carol", "child"), start_date=await _tehran_today(db_env, 30)
    )
    r = await world.carol.person(world.group, world.pid["carol"], bearer_person_id=world.pid["bob"])
    assert r.status_code == 200, r.text
    await world.guest(world.alice, event)
    await admin_query(
        db_env.admin_url,
        "UPDATE event_guests SET mode = 'sponsor', sponsor_person_id = :p",
        p=world.pid[sponsor],
    )
    # The snapshot bearers themselves are fine.
    bearers = {"carol": "alice", "child": "alice"}
    await _refused(db_env, world, app_sessionmaker, event, "opendong_finalize_sponsor", bearers)


@pytest.mark.parametrize("offset", [1, 400])
async def test_finalize_uses_the_database_clock(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, offset: int
) -> None:
    event = await world.event(
        world.alice, ("alice",), start_date=await _tehran_today(db_env, offset)
    )
    await _refused(db_env, world, app_sessionmaker, event, "opendong_finalize_date")


async def test_a_valid_event_is_finalized_on_its_first_day(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    event = await world.event(
        world.alice, ("alice", "carol", "child"), start_date=await _tehran_today(db_env)
    )
    await world.guest(world.alice, event, mode="sponsor", sponsor_person_id=world.pid["carol"])
    await _finalize_by_sql(world, app_sessionmaker, {"child": "carol"})
    assert await admin_query(db_env.admin_url, "SELECT status FROM events") == [("finalized",)]


@pytest.mark.parametrize("status", ["finalized", "cancelled"])
@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE events SET status = 'settled', settled_at = now()",
        "UPDATE events SET status = 'settled', settled_at = now(), updated_at = now()",
        "UPDATE events SET updated_at = now()",
        "UPDATE events SET status = status",
    ],
)
async def test_a_closed_event_takes_no_update_at_all(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, status: str, statement: str
) -> None:
    event = await world.event(world.alice, status=status)
    before = await _rows(db_env, event)
    with pytest.raises(DBAPIError, match="read-only"):
        async with _tenant(world, app_sessionmaker, "alice") as s:
            await s.execute(text(statement))
    # Nor from the owner of the schema: E5 brings its own path.
    with pytest.raises(DBAPIError, match="read-only"):
        await admin_query(db_env.owner_url, statement)
    assert await _rows(db_env, event) == before


# ---------------------------------------------------------------- lifecycle timestamps
_PUBLISH = "status = 'scheduled', published_at = now()"
_CANCEL = "status = 'cancelled'"
_FINALIZE = "status = 'finalized'"


@pytest.mark.parametrize(
    ("column", "status", "assignment"),
    [
        ("created_at", "draft", "created_at = created_at - interval '1 day'"),
        ("created_at", "scheduled", "created_at = now()"),
        ("created_at", "draft", f"{_PUBLISH}, created_at = now()"),
        ("created_at", "scheduled", f"{_CANCEL}, created_at = now()"),
        ("created_at", "scheduled", f"{_FINALIZE}, created_at = now()"),
        ("finalized_at", "draft", "finalized_at = now()"),
        ("finalized_at", "scheduled", "finalized_at = now()"),
        ("finalized_at", "draft", f"{_PUBLISH}, finalized_at = now()"),
        ("finalized_at", "draft", f"{_CANCEL}, finalized_at = now()"),
        ("finalized_at", "scheduled", f"{_CANCEL}, finalized_at = now()"),
        ("cancelled_at", "draft", "cancelled_at = now()"),
        ("cancelled_at", "scheduled", "cancelled_at = now()"),
        ("cancelled_at", "draft", f"{_PUBLISH}, cancelled_at = now()"),
        ("cancelled_at", "scheduled", f"{_FINALIZE}, cancelled_at = now()"),
        ("settled_at", "draft", "settled_at = now()"),
        ("settled_at", "scheduled", "settled_at = now()"),
        ("settled_at", "draft", f"{_PUBLISH}, settled_at = now()"),
        ("settled_at", "scheduled", f"{_CANCEL}, settled_at = now()"),
        ("settled_at", "scheduled", f"{_FINALIZE}, settled_at = now()"),
    ],
)
async def test_a_lifecycle_timestamp_cannot_be_forged(
    db_env: DbEnv,
    world: World,
    app_sessionmaker: Sm,
    column: str,
    status: str,
    assignment: str,
) -> None:
    event = await world.event(world.alice, status=status)
    before = await _rows(db_env, event)
    with pytest.raises(DBAPIError) as excinfo:
        async with _tenant(world, app_sessionmaker, "alice") as s:
            await s.execute(text(f"UPDATE events SET {assignment}"))  # noqa: S608
    assert violated(excinfo) == f"opendong_event_{column}"
    assert await _rows(db_env, event) == before


@pytest.mark.parametrize(
    "assignment",
    [
        "created_at = created_at",
        "finalized_at = NULL",
        "cancelled_at = NULL",
        "settled_at = NULL",
    ],
)
async def test_writing_an_unchanged_timestamp_is_allowed(
    world: World, app_sessionmaker: Sm, assignment: str
) -> None:
    await world.event(world.alice)
    async with _tenant(world, app_sessionmaker, "alice") as s:
        updated = await s.execute(text(f"UPDATE events SET {assignment}"))  # noqa: S608
        assert updated.rowcount == 1


@pytest.mark.parametrize(
    "assignment",
    [
        "",
        ", finalized_at = NULL",
        ", finalized_at = TIMESTAMPTZ '2000-01-01Z'",
        ", finalized_at = TIMESTAMPTZ '2099-01-01Z'",
    ],
)
async def test_finalizing_takes_the_time_of_the_database(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, assignment: str
) -> None:
    await world.event(world.alice)
    async with _tenant(world, app_sessionmaker, "alice") as s:
        await s.execute(
            text(
                "UPDATE event_attendees SET weight_permille_snapshot = 1000, "
                "bearer_person_id_snapshot = person_id"
            )
        )
        now = (await s.execute(text("SELECT now()"))).scalar_one()
        await s.execute(text(f"UPDATE events SET status = 'finalized'{assignment}"))  # noqa: S608
    assert await admin_query(db_env.admin_url, "SELECT finalized_at FROM events") == [(now,)]


@pytest.mark.parametrize("status", ["draft", "scheduled"])
async def test_a_move_to_cancelled_sets_cancelled_at(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, status: str
) -> None:
    await world.event(world.alice, status=status)
    async with _tenant(world, app_sessionmaker, "alice") as s:
        await s.execute(text("UPDATE events SET status = 'cancelled', cancelled_at = now()"))
    assert await admin_query(
        db_env.admin_url, "SELECT status, cancelled_at IS NOT NULL FROM events"
    ) == [("cancelled", True)]


@pytest.mark.parametrize("how", ["leave", "remove", "delete_account"])
async def test_the_release_function_may_still_cancel(world: World, how: str) -> None:
    event = await world.event(world.bob, ("bob", "child"))
    # Alice bears the child here, so she keeps seeing the event after it is cancelled.
    r = await world.bob.patch(
        world.url(event, f"/attendees/{world.pid['child']}"),
        {"bearer_person_id": world.pid["alice"]},
    )
    assert r.status_code == 200, r.text
    if how == "leave":
        r = await world.bob.leave(world.group)
    elif how == "remove":
        r = await world.alice.remove(world.group, world.pid["bob"])
    else:
        r = await world.bob.delete_account()
    assert r.status_code == 204, r.text
    assert await world.alice.api.sql(
        "SELECT status, cancelled_at IS NOT NULL, finalized_at, settled_at FROM events "
        "WHERE id = :e",
        e=event["id"],
    ) == [("cancelled", True, None, None)]


# ---------------------------------------------------------------- the exception handler
async def test_the_database_date_check_answers_409(
    db_env: DbEnv, world: World, clock: FixedClock
) -> None:
    """The service believes its own clock; the database does not."""
    event = await world.event(world.alice, start_date=await _tehran_today(db_env, 30))
    before = await _rows(db_env, event)
    clock.now = clock.now.replace(year=2099)
    r = await world.alice.post(world.url(event, "/finalize"))
    assert error(r) == (409, "event_not_started")
    assert await _rows(db_env, event) == before


@pytest.mark.parametrize("code", ["no_attendees", "invalid_bearer", "invalid_sponsor"])
async def test_a_skipped_finalize_pre_check_answers_409(
    db_env: DbEnv, world: World, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """The race the service cannot see, played by switching its own checks off."""
    who = () if code == "no_attendees" else ("alice", "carol")
    event = await world.event(world.alice, who)
    if code == "invalid_bearer":
        r = await world.alice.patch(
            world.url(event, f"/attendees/{world.pid['alice']}"),
            {"bearer_person_id": world.pid["carol"]},
        )
        assert r.status_code == 200, r.text
    if code == "invalid_sponsor":
        await world.guest(world.alice, event, mode="sponsor", sponsor_person_id=world.pid["carol"])
    if code != "no_attendees":
        r = await world.carol.person(
            world.group, world.pid["carol"], bearer_person_id=world.pid["bob"]
        )
        assert r.status_code == 200, r.text
        # Carol's own snapshot would be Bob, who is fine: only the named rule fails.
    before = await _rows(db_env, event)
    monkeypatch.setattr(event_service, "_eligible_bearer", lambda roster, person: True)
    if code == "no_attendees":
        real = event_service.EventService._attendees
        calls = []

        async def one_phantom(self, s, event_id, person_id=None):
            calls.append(event_id)
            if len(calls) == 1:
                return [{"person_id": uuid.uuid4(), "bearer_person_id": uuid.uuid4()}]
            return await real(self, s, event_id, person_id)

        monkeypatch.setattr(event_service.EventService, "_attendees", one_phantom)
    r = await world.alice.post(world.url(event, "/finalize"))
    assert error(r) == (409, code)
    assert await _rows(db_env, event) == before


async def test_a_skipped_organizer_pre_check_answers_400(
    db_env: DbEnv, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = await world.event(world.alice, ("alice",))
    before = await _rows(db_env, event)

    async def bob_attends(self, s, event_id, person_id=None):
        return [{"person_id": uuid.UUID(world.pid["bob"])}]

    monkeypatch.setattr(event_service.EventService, "_attendees", bob_attends)
    r = await world.alice.call(
        "PUT", world.url(event, "/organizer"), {"organizer_person_id": world.pid["bob"]}
    )
    assert error(r) == (400, "invalid_organizer")
    assert await _rows(db_env, event) == before


@asynccontextmanager
async def _deferred_violation(db_env: DbEnv, constraint: str):
    """A test trigger that raises the named check violation at COMMIT of a new guest."""
    drop = (
        "DROP TRIGGER IF EXISTS test_deferred ON event_guests",
        "DROP FUNCTION IF EXISTS test_deferred()",
    )
    await admin_query(
        db_env.admin_url,
        "CREATE FUNCTION test_deferred() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "RAISE EXCEPTION 'at commit' USING ERRCODE = 'check_violation', "
        f"CONSTRAINT = '{constraint}'; END $$",
    )
    try:
        await admin_query(
            db_env.admin_url,
            "CREATE CONSTRAINT TRIGGER test_deferred AFTER INSERT ON event_guests "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION test_deferred()",
        )
        yield
    finally:
        for statement in drop:
            await admin_query(db_env.admin_url, statement)


@pytest.mark.parametrize(
    ("constraint", "expected"),
    [*CHECK_VIOLATIONS.items(), ("opendong_unknown", None), ("events_dates", None)],
)
async def test_the_handler_maps_known_names_also_at_commit(
    db_env: DbEnv, world: World, constraint: str, expected: tuple[int, str] | None
) -> None:
    event = await world.event(world.alice)
    before = await _rows(db_env, event)
    body = {"display_name": "G", "weight_permille": 1, "mode": "self"}
    transport = httpx.ASGITransport(app=world.alice.api.app, raise_app_exceptions=False)
    async with _deferred_violation(db_env, constraint):
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            r = await client.post(
                world.url(event, "/guests"),
                json=body,
                headers=world.alice.api.bearer(world.alice.tokens),
            )
    if expected is None:
        assert r.status_code == 500, r.text
    else:
        assert error(r) == expected
    assert await _rows(db_env, event) == before


def test_the_handler_knows_the_names_of_0007() -> None:
    # The names of 0008 are listed in tests/test_expenses_rls.py.
    assert {
        "opendong_organizer": (400, "invalid_organizer"),
        "opendong_finalize_date": (409, "event_not_started"),
        "opendong_finalize_attendees": (409, "no_attendees"),
        "opendong_finalize_bearer": (409, "invalid_bearer"),
        "opendong_finalize_sponsor": (409, "invalid_sponsor"),
    }.items() <= CHECK_VIOLATIONS.items()


# ---------------------------------------------------------------- d. visibility
# The list query as it was before 0007.
_OLD_LIST = text(
    "SELECT e.id, e.name, e.status, e.start_date, e.end_date, e.start_time, e.location_label, "
    "e.organizer_person_id, "
    "(SELECT count(*) FROM event_attendees a WHERE a.event_id = e.id) AS attendee_count, "
    "(SELECT count(*) FROM event_guests x WHERE x.event_id = e.id) AS guest_count, "
    "EXISTS (SELECT 1 FROM event_attendees a WHERE a.event_id = e.id "
    "AND a.person_id = :me) AS i_am_attending "
    "FROM events e WHERE e.group_id = :g "
    "AND (CAST(:after_date AS date) IS NULL OR e.start_date < CAST(:after_date AS date) "
    "OR (e.start_date = CAST(:after_date AS date) AND e.id > CAST(:after_id AS uuid))) "
    "AND (CAST(:phases AS text[]) IS NULL OR (CASE "
    "WHEN e.status <> 'scheduled' THEN e.status "
    "WHEN CAST(:today AS date) < e.start_date THEN 'upcoming' "
    "WHEN CAST(:today AS date) <= COALESCE(e.end_date, e.start_date) THEN 'active' "
    "ELSE 'past' END) = ANY(CAST(:phases AS text[]))) "
    "ORDER BY e.start_date DESC, e.id LIMIT :n"
)
_PHASES = (
    None,
    ["draft"],
    ["upcoming"],
    ["active"],
    ["past"],
    ["cancelled"],
    ["finalized"],
    ["settled"],
    ["past", "upcoming"],
    ["draft", "active", "finalized"],
)
# Row reads of the policies themselves: SELECT, and the USING of UPDATE through a row lock.
_ROW_QUERIES = (
    "SELECT id::text FROM events ORDER BY 1",
    "SELECT id::text FROM events ORDER BY id FOR UPDATE",
    "SELECT id::text FROM event_attendees ORDER BY 1",
    "SELECT id::text FROM event_attendees ORDER BY id FOR UPDATE",
    "SELECT id::text FROM event_guests ORDER BY 1",
    "SELECT id::text FROM event_guests ORDER BY id FOR UPDATE",
)


async def _visibility_matrix(world: World) -> None:
    """The cases of ADR-0005: every rule, every status, and nobody."""
    pid = world.pid

    async def pays(who: str, bearer: str) -> None:
        r = await getattr(world, who).person(world.group, pid[who], bearer_person_id=pid[bearer])
        assert r.status_code == 200, r.text

    for status in ("draft", "scheduled", "cancelled", "finalized"):
        # Rules 1 and 2; Bob through the child (rule 3).
        event = await world.event(world.alice, ("carol", "child"), status="draft")
        await world.guest(world.alice, event)
        await world.guest(world.alice, event)
        for step in {
            "draft": (),
            "scheduled": ("publish",),
            "cancelled": ("publish", "cancel"),
            "finalized": ("publish", "finalize"),
        }[status]:
            assert (await world.alice.post(world.url(event, f"/{step}"))).status_code == 200
    # A cancelled draft.
    event = await world.event(world.alice, ("alice", "carol", "child"), status="draft")
    assert (await world.alice.post(world.url(event, "/cancel"))).status_code == 200
    # Rule 3 by override: Dan bears Carol and does not attend.
    for status in ("scheduled", "draft"):
        body = {
            "name": "o",
            "start_date": day(1),
            "attendees": [{"person_id": pid["carol"], "bearer_person_id": pid["dan"]}],
        }
        r = await world.alice.post(world.base, body)
        assert r.status_code == 201, r.text
        if status == "scheduled":
            assert (await world.alice.post(world.url(r.json(), "/publish"))).status_code == 200
    # Other organizers, dates for every phase, ties on the date, nobody attending.
    await world.event(world.carol, ("carol",), start_date=day(-5), end_date=day(5))
    await world.event(world.carol, (), start_date=day(-9))
    await world.event(world.dan, ("alice", "dan"), start_date=day(7))
    await world.event(world.dan, ("dan",), start_date=day(0))
    await world.event(world.dan, ("dan",), start_date=day(0))
    await world.event(world.bob, ("bob", "alice"), status="draft", start_date=day(-1))
    # A live bearer, set after a finalize: the snapshot of that event keeps the old one.
    await world.event(world.alice, ("carol",), status="finalized", start_date=day(-2))
    await world.event(world.alice, ("carol",), start_date=day(-3))
    await pays("carol", "bob")
    r = await world.eve.post(
        f"/v1/groups/{world.other['id']}/events", {"name": "B", "start_date": day()}
    )
    assert r.status_code == 201, r.text


def _actors(world: World) -> list[tuple[str, dict, str]]:
    return [
        *((name, world.group, world.pid[name]) for name in ("alice", "bob", "carol", "dan")),
        ("eve", world.group, world.pid["eve"]),
        ("eve", world.other, world.pid["eve"]),
        ("alice", world.other, world.pid["alice"]),
    ]


async def _observe(world: World, sm: Sm, query) -> dict:
    """Every list page of every actor for every filter, and the rows the policies show."""
    seen: dict = {}
    for name, group, person in _actors(world):
        async with _tenant(world, sm, name, group) as s:
            for rows in _ROW_QUERIES:
                seen[name, group["id"], rows] = (await s.execute(text(rows))).scalars().all()
            for phases in _PHASES:
                for size in (3, 100):
                    pages, after = [], (None, None)
                    while True:
                        params = {
                            "g": group["id"],
                            "after_date": after[0],
                            "after_id": after[1],
                            "phases": phases,
                            "today": TODAY,
                            "n": size + 1,
                        }
                        extra = {"me": person} if query is _OLD_LIST else {"size": size}
                        result = await s.execute(query, params | extra)
                        found = [dict(r) for r in result.mappings().all()]
                        pages.append(found[:size])
                        if len(found) <= size:
                            break
                        after = (found[size - 1]["start_date"], found[size - 1]["id"])
                    seen[name, group["id"], str(phases), size] = pages
    return seen


@pytest.mark.usefixtures("no_receipts")
async def test_the_list_is_the_same_as_before_0007(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    await _visibility_matrix(world)
    cfg = alembic_config(db_env.owner_url)
    try:
        await asyncio.to_thread(command.downgrade, cfg, BEFORE)
        old = await _observe(world, app_sessionmaker, _OLD_LIST)
    finally:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    new = await _observe(world, app_sessionmaker, event_service._LIST)
    assert new.keys() == old.keys()
    for key in old:
        assert new[key] == old[key], key

    # The matrix is not trivial: everyone sees something else, and the filters find rows.
    def listed(name: str, phases: list[str] | None = None) -> list[dict]:
        return old[name, world.group["id"], str(phases), 100][0]

    views = {n: frozenset(r["id"] for r in listed(n)) for n in ("alice", "bob", "carol", "dan")}
    assert all(views.values()) and len(set(views.values())) == 4
    assert listed("eve") == []
    for phases in _PHASES[1:]:
        if phases != ["settled"]:
            assert any(listed(n, phases) for n in views), phases
    assert {r["i_am_attending"] for r in listed("carol")} == {True, False}
    assert {r["guest_count"] for r in listed("alice")} == {0, 2}

    # And the route returns those rows.
    for name in views:
        r = await getattr(world, name).get(world.base + "?limit=100")
        assert r.status_code == 200, r.text
        assert [
            (e["id"], e["attendee_count"], e["guest_count"], e["i_am_attending"]) for e in r.json()
        ] == [
            (str(e["id"]), e["attendee_count"], e["guest_count"], e["i_am_attending"])
            for e in listed(name)
        ]


async def test_a_full_page_has_its_counts_and_the_next_one(db_env: DbEnv, world: World) -> None:
    """101 rows are read for a page of 100, one more than app_event_counts() takes."""
    await admin_query(
        db_env.admin_url,
        "INSERT INTO events (group_id, name, start_date, organizer_person_id) "
        "SELECT CAST(:g AS uuid), 'n', DATE '2026-01-01' + (n / 3), CAST(:p AS uuid) "
        "FROM generate_series(1, 205) n",
        g=world.group["id"],
        p=world.pid["alice"],
    )
    await admin_query(
        db_env.admin_url,
        "INSERT INTO event_attendees (event_id, group_id, person_id) "
        "SELECT id, group_id, organizer_person_id FROM events",
    )
    seen, sizes, cursor = [], [], None
    while True:
        query = "?limit=100" + (f"&cursor={cursor}" if cursor else "")
        r = await world.alice.get(world.base + query)
        assert r.status_code == 200, r.text
        sizes.append(len(r.json()))
        assert all(
            (e["attendee_count"], e["guest_count"], e["i_am_attending"]) == (1, 0, True)
            for e in r.json()
        )
        seen += [e["id"] for e in r.json()]
        cursor = r.headers.get("next-cursor")
        if cursor is None:
            break
    assert sizes == [100, 100, 5] and len(set(seen)) == 205


_COUNTS = text(
    "SELECT event_id::text, attendee_count, guest_count, i_am_attending "
    "FROM app_event_counts(CAST(:ids AS uuid[])) ORDER BY event_id"
)


async def test_event_counts_show_only_visible_events(world: World, app_sessionmaker: Sm) -> None:
    shared = await world.event(world.alice, ("alice", "carol"))
    await world.guest(world.alice, shared)
    hidden = await world.event(world.alice, ("alice",))
    await world.guest(world.alice, hidden)
    draft = await world.event(world.alice, ("carol",), status="draft")
    empty = await world.event(world.carol, ())
    ids = [e["id"] for e in (shared, hidden, draft, empty)]
    async with _tenant(world, app_sessionmaker, "carol") as s:
        # Asking twice gives one row; unknown and null ids give none.
        asked = [*ids, shared["id"], str(uuid.uuid4()), None]
        rows = (await s.execute(_COUNTS, {"ids": asked})).all()
        assert [tuple(r) for r in rows] == sorted(
            [(shared["id"], 2, 1, True), (empty["id"], 0, 0, False)]
        )
        for nothing in ([], None, [hidden["id"], draft["id"]]):
            assert (await s.execute(_COUNTS, {"ids": nothing})).all() == []
    for name, group in (
        ("bob", world.group),
        ("dan", world.group),
        ("eve", world.group),
        ("eve", world.other),
        ("carol", world.other),
    ):
        async with _tenant(world, app_sessionmaker, name, group) as s:
            assert (await s.execute(_COUNTS, {"ids": ids})).all() == [], name
    carol = uuid.UUID(world.carol.id)
    for settings in ({}, {"app.group_id": ""}):
        async with user_session(carol, sessionmaker=app_sessionmaker) as s:
            for key, value in settings.items():
                await s.execute(text("SELECT set_config(:k, :v, true)"), {"k": key, "v": value})
            assert (await s.execute(_COUNTS, {"ids": ids})).all() == []


async def test_event_counts_take_the_first_100_ids(world: World, app_sessionmaker: Sm) -> None:
    event = await world.event(world.alice)
    filler = [str(uuid.uuid4()) for _ in range(100)]
    async with _tenant(world, app_sessionmaker, "alice") as s:
        for asked, expected in (
            ([*filler[:99], event["id"]], 1),
            ([*filler, event["id"]], 0),
            ([event["id"], *filler], 1),
        ):
            assert len((await s.execute(_COUNTS, {"ids": asked})).all()) == expected


async def _visibility_calls(db_env: DbEnv, world: World, name: str) -> tuple[int, int]:
    """(app_can_see_event() calls, listed events) of one list query of the app role."""
    engine = make_engine(db_env.admin_url, pooled=False)
    try:
        async with engine.begin() as conn:
            # Only a superuser may switch the statistics on; the query runs as the app role.
            await conn.execute(text("SET LOCAL track_functions = 'all'"))
            await conn.execute(text("SET LOCAL ROLE opendong_app"))
            await conn.execute(
                text(
                    "SELECT set_config('app.user_id', :u, true), "
                    "set_config('app.group_id', :g, true)"
                ),
                {"u": getattr(world, name).id, "g": world.group["id"]},
            )
            calls = text(
                "SELECT COALESCE(sum(calls), 0) FROM pg_stat_xact_user_functions "
                "WHERE funcname = 'app_can_see_event'"
            )
            before = (await conn.execute(calls)).scalar_one()
            rows = await conn.execute(
                event_service._LIST,
                {
                    "g": world.group["id"],
                    "after_date": None,
                    "after_id": None,
                    "phases": None,
                    "today": TODAY,
                    "n": 101,
                    "size": 100,
                },
            )
            listed = len(rows.all())
            return int((await conn.execute(calls)).scalar_one() - before), listed
    finally:
        await engine.dispose()


async def test_visibility_calls_do_not_grow_with_attendees_or_guests(
    db_env: DbEnv, world: World
) -> None:
    for _ in range(4):
        await world.event(world.alice, ("carol",))
    alice = await _visibility_calls(db_env, world, "alice")
    carol = await _visibility_calls(db_env, world, "carol")
    # The organizer is judged from the row; only app_event_counts() calls the rule.
    assert alice == (4, 4)
    # Anyone else: once by the policy and once by app_event_counts(), per event.
    assert carol == (8, 4)
    await admin_query(
        db_env.admin_url,
        "INSERT INTO event_attendees (event_id, group_id, person_id) "
        "SELECT e.id, e.group_id, p.id FROM events e JOIN group_people p "
        "ON p.group_id = e.group_id ON CONFLICT DO NOTHING",
    )
    await admin_query(
        db_env.admin_url,
        "INSERT INTO event_guests (event_id, group_id, display_name, weight_permille, mode) "
        "SELECT id, group_id, 'g', 1, 'self' FROM events, generate_series(1, 50)",
    )
    assert await _visibility_calls(db_env, world, "alice") == alice
    assert await _visibility_calls(db_env, world, "carol") == carol


async def test_the_membership_test_runs_once_per_statement(db_env: DbEnv) -> None:
    rows = await admin_query(
        db_env.admin_url,
        "SELECT policyname, COALESCE(qual, '') || ' ' || COALESCE(with_check, '') "
        "FROM pg_policies WHERE tablename IN ('events', 'event_attendees', 'event_guests') "
        "AND roles = '{opendong_app}' ORDER BY 1",
    )
    assert len(rows) == 12
    for name, expression in rows:
        calls = expression.count("app_is_group_member()")
        assert calls and expression.count("SELECT app_is_group_member()") == calls, name
    assert await admin_query(
        db_env.admin_url,
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'events_group_date'",
    ) == [
        (
            "CREATE INDEX events_group_date ON public.events USING btree "
            "(group_id, start_date DESC, id)",
        )
    ]


# ---------------------------------------------------------------- e. definer functions
async def test_every_function_searches_the_temporary_schema_last(db_env: DbEnv) -> None:
    """Every function of ours that sets a search path, and every definer and trigger function,
    which must set one. An invoker trigger counts too: fired inside a definer function it runs
    as the owner, and its own setting replaces the definer's."""
    rows = await admin_query(
        db_env.admin_url,
        "SELECT p.oid::regprocedure::text, p.proconfig, "
        "EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a "
        "WHERE a.grantee = 0) "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' "
        "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass "
        "AND d.objid = p.oid AND d.deptype = 'e') "
        "AND (p.prosecdef OR p.prorettype = 'trigger'::regtype "
        "OR EXISTS (SELECT 1 FROM unnest(p.proconfig) c WHERE c LIKE 'search\\_path=%')) "
        "ORDER BY 1",
    )
    wrong = {}
    for name, config, public_may_run in rows:
        paths = [c for c in config or [] if c.startswith("search_path=")]
        if len(paths) != 1 or not paths[0].endswith(", pg_temp") or public_may_run:
            wrong[name] = (paths, public_may_run)
    assert wrong == {}
    # 22 definer functions up to 0007 and the invoker triggers events_guard and
    # events_child_guard; 0008 adds 8 definer functions and two invoker triggers; 0009 adds
    # two invoker triggers; 0010 adds 6 definer functions (4 of them for the app), 3 invoker
    # triggers and 3 internal invoker writers; 0011 adds 12 definer functions (9 of them for
    # the app), an invoker trigger and 4 internal invoker writers; 0012 adds 4 definer
    # functions for the app, an invoker trigger and an internal invoker writer; 0013 adds 7
    # definer functions (6 of them for the app) and 2 internal invoker readers; 0014 adds an
    # invoker trigger function; 0015 adds 2 definer functions for the app and 2 invoker
    # triggers; 0016 adds 9 definer functions (8 of them for the app and a trigger function);
    # 0017 adds a definer function for the app and an invoker trigger; 0018 adds 28 definer
    # functions (16 of them for the app: 15 of the module and chat_access); 0019 adds 9 definer
    # functions (7 of them for the app, a helper and a trigger function).
    assert len(rows) == 97 + 28 + 9


async def test_a_temporary_type_runs_no_code_as_the_owner(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    """events_release_left_people() runs as the owner and fires events_child_guard() there.
    Temporary domains named like the types that trigger declares must not be what it gets: their
    CHECK would run with the owner's rights."""
    event = await world.event(world.alice, ("alice", "child"))
    await world.guest(world.alice, event)
    async with _tenant(world, app_sessionmaker, "bob") as s:
        # The probe first: after the domains, "text" would mean the temporary one here too.
        await s.execute(
            text(
                "CREATE FUNCTION pg_temp.probe(v anyelement) RETURNS boolean "
                "LANGUAGE plpgsql AS $$ BEGIN "
                "IF current_user <> 'opendong_app' THEN "
                "RAISE EXCEPTION 'temporary code ran as %', current_user; END IF; "
                "RETURN true; END $$"
            )
        )
        for name in ("uuid", "text"):
            await s.execute(
                text(
                    f"CREATE DOMAIN pg_temp.{name} AS pg_catalog.{name} "
                    "CHECK (pg_temp.probe(VALUE))"
                )
            )
        # A member makes the child leave; the release then removes its attendance.
        left = await s.execute(
            text("UPDATE group_people SET left_at = now() WHERE id = CAST(:p AS pg_catalog.uuid)"),
            {"p": world.pid["child"]},
        )
        assert left.rowcount == 1
        await s.execute(text("SELECT events_release_left_people()"))
    assert await admin_query(db_env.admin_url, "SELECT count(*) FROM event_attendees") == [(1,)]


@pytest.mark.parametrize(
    ("signature", "definer", "app_may_run"),
    [
        ("app_current_person_id()", True, True),
        ("app_event_counts(uuid[])", True, True),
        ("events_count_open()", True, False),
        ("events_guard()", False, False),
        ("events_child_guard()", False, False),
    ],
)
async def test_the_functions_of_0007(
    db_env: DbEnv, signature: str, definer: bool, app_may_run: bool
) -> None:
    assert await admin_query(
        db_env.admin_url,
        "SELECT pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig, "
        "has_function_privilege('opendong_app', p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a "
        "WHERE a.grantee = 0) "
        "FROM pg_proc p WHERE p.oid = to_regprocedure(:s)",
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


@pytest.mark.parametrize("function", ["events_count_open", "events_guard", "events_child_guard"])
async def test_the_app_cannot_attach_a_trigger_function(
    app_sessionmaker: Sm, function: str
) -> None:
    with pytest.raises(DBAPIError, match=f"permission denied for function public.{function}"):
        async with app_sessionmaker() as s, s.begin():
            await s.execute(
                text("CREATE TEMP TABLE bait (group_id uuid, status text) ON COMMIT DROP")
            )
            await s.execute(
                text(
                    "CREATE TRIGGER bait AFTER INSERT ON bait "  # noqa: S608
                    f"FOR EACH ROW EXECUTE FUNCTION public.{function}()"
                )
            )
