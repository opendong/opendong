"""The cover image of an event and the card fields of the event list (ADR-0005, migration 0017):
the API, who may do what, the database below the service and the object outbox. Alice is the
creator and an admin, Dan the second admin, Bob and Carol plain members."""

import asyncio
import io
import tarfile
import uuid
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from alembic import command
from PIL import Image
from sqlalchemy import event as sql_events
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.me.upload import MAX_BODY_BYTES
from app.storage import backup
from tests.conftest import DbEnv, admin_query, alembic_config
from tests.events_helpers import FixedClock, World, make_world
from tests.expenses_helpers import Sm, add, jpeg, lump, queued, remove, tenant
from tests.groups_helpers import UNKNOWN, User, Users, error
from tests.test_migrations import _schema
from tests.test_profile_avatar import SECRET_TEXT, png_with_metadata

NOT_FOUND = (404, "not_found")
NOT_MANAGER = (403, "not_admin")
NOT_EDITABLE = (409, "not_editable")
NOTHING = {
    "cover_url": None,
    "expense_total": 0,
    "weight_total_permille": 0,
    "attendee_preview": [],
    "my_net": None,
}
INSERT = (
    "INSERT INTO event_covers (event_id, group_id, object_key, byte_size, width, height, "
    "uploaded_by_person_id) VALUES (:e, :g, :key, 10, 1, 1, :me)"
)


@pytest.fixture
async def world(make_api) -> World:
    return await make_world(Users(await make_api(clock=FixedClock())))


def store(world: World):
    return world.alice.api.store


async def upload(
    user: User, world: World, event: dict | str, data: bytes | None = None, group: str | None = None
) -> httpx.Response:
    event_id = event if isinstance(event, str) else event["id"]
    return await user.api.client.put(
        f"/v1/groups/{group or world.group['id']}/events/{event_id}/cover",
        files={"file": ("photo.jpg", jpeg() if data is None else data, "image/jpeg")},
        headers=user.api.bearer(user.tokens),
    )


async def set_cover(user: User, world: World, event: dict) -> dict:
    r = await upload(user, world, event)
    assert r.status_code == 200, r.text
    return r.json()


async def drop(user: User, world: World, event: dict) -> httpx.Response:
    return await user.delete(world.url(event, "/cover"))


async def cover_keys(db_env: DbEnv) -> list[str]:
    rows = await admin_query(db_env.admin_url, "SELECT object_key FROM event_covers ORDER BY 1")
    return [key for (key,) in rows]


async def listed(user: User, world: World, event: dict) -> dict:
    r = await user.get(world.base)
    assert r.status_code == 200, r.text
    return next(e for e in r.json() if e["id"] == event["id"])


async def got(user: User, world: World, event: dict) -> dict:
    r = await user.get(world.url(event))
    assert r.status_code == 200, r.text
    return r.json()


def card(body: dict) -> dict:
    return {name: body[name] for name in NOTHING}


def key_of(link: str) -> str:
    return urlsplit(link).path.lstrip("/")


async def sweep(world: World) -> int:
    return await world.alice.api.app.state.event_covers.deletes.sweep_once()


# ---------------------------------------------------------------- the API
async def test_set_replace_and_remove(db_env: DbEnv, world: World) -> None:
    event = await world.event(world.alice, ("alice", "carol"))
    assert event["cover_url"] is None

    first = await set_cover(world.alice, world, event)
    (old,) = await cover_keys(db_env)
    assert old.startswith("event-covers/") and old.endswith(".jpg")
    assert list(store(world).objects) == [old]
    assert key_of(first["cover_url"]) == old
    assert parse_qs(urlsplit(first["cover_url"]).query) == {"expires": ["300"]}
    assert "object_key" not in first and "cover_object_key" not in first
    assert first["updated_at"] == event["updated_at"]
    # Every attendee sees it, in the list and in the detail.
    assert key_of((await listed(world.carol, world, event))["cover_url"]) == old
    assert key_of((await got(world.carol, world, event))["cover_url"]) == old

    second = await set_cover(world.alice, world, event)
    (new,) = await cover_keys(db_env)
    assert new != old and key_of(second["cover_url"]) == new
    assert list(store(world).objects) == [new] and await queued(db_env) == []

    r = await drop(world.alice, world, event)
    assert r.status_code == 200 and r.json()["cover_url"] is None
    assert await cover_keys(db_env) == [] and store(world).objects == {}
    assert await queued(db_env) == []
    # Also without a cover.
    r = await drop(world.alice, world, event)
    assert r.status_code == 200 and r.json()["cover_url"] is None


@pytest.mark.parametrize("action", ["replace", "remove"])
async def test_a_failed_delete_stays_in_the_outbox(
    db_env: DbEnv, world: World, action: str
) -> None:
    event = await world.event(world.alice)
    await set_cover(world.alice, world, event)
    (old,) = await cover_keys(db_env)

    async def fail(key: str) -> None:
        raise ConnectionError("store down")

    real, store(world).delete = store(world).delete, fail
    if action == "replace":
        await set_cover(world.alice, world, event)
    else:
        assert (await drop(world.alice, world, event)).status_code == 200
    assert await queued(db_env) == [old] and old in store(world).objects
    store(world).delete = real
    assert await sweep(world) == 1
    assert old not in store(world).objects and await queued(db_env) == []


async def test_a_deleted_draft_queues_its_cover(db_env: DbEnv, world: World) -> None:
    event = await world.event(world.alice, status="draft")
    await set_cover(world.alice, world, event)
    (key,) = await cover_keys(db_env)
    assert (await world.alice.delete(world.url(event))).status_code == 204
    assert await cover_keys(db_env) == [] and await queued(db_env) == [key]
    assert await sweep(world) == 1 and store(world).objects == {}


@pytest.mark.parametrize("path", ["leave", "removal", "account"])
async def test_a_draft_that_goes_with_its_organizer_queues_its_cover(
    db_env: DbEnv, world: World, path: str
) -> None:
    """events_release_left_people() deletes the draft: the foreign key cascades to the cover."""
    event = await world.event(world.bob, ("bob",), status="draft")
    await set_cover(world.bob, world, event)
    (key,) = await cover_keys(db_env)
    if path == "leave":
        r = await world.bob.leave(world.group)
    elif path == "removal":
        r = await world.alice.remove(world.group, world.pid["bob"])
    else:
        r = await world.bob.delete_account()
    assert r.status_code in (200, 204), r.text
    assert await admin_query(db_env.admin_url, "SELECT count(*) FROM events") == [(0,)]
    assert await cover_keys(db_env) == [] and await queued(db_env) == [key]
    assert await sweep(world) == 1 and store(world).objects == {}


async def test_the_organizer_and_an_admin_who_sees_the_event_manage_it(world: World) -> None:
    event = await world.event(world.bob, ("bob", "carol", "dan"))
    assert event["capabilities"]["can_edit_cover"] is True
    assert event["capabilities"]["can_remove_cover"] is True
    await set_cover(world.bob, world, event)
    await set_cover(world.dan, world, event)  # an attending admin
    assert (await drop(world.dan, world, event)).status_code == 200

    seen = await got(world.carol, world, event)  # attends, manages nothing
    assert seen["capabilities"]["can_edit_cover"] is False
    assert seen["capabilities"]["can_remove_cover"] is False
    assert error(await upload(world.carol, world, event)) == NOT_MANAGER
    assert error(await drop(world.carol, world, event)) == NOT_MANAGER


async def test_who_does_not_see_the_event_gets_404(db_env: DbEnv, world: World) -> None:
    event = await world.event(world.bob, ("bob",))
    await set_cover(world.bob, world, event)
    before = await cover_keys(db_env)
    # An admin who does not attend, and a user of another group, also through their own group.
    for user, group in (
        (world.dan, None),
        (world.alice, None),
        (world.eve, None),
        (world.eve, world.other["id"]),
    ):
        assert error(await upload(user, world, event, group=group)) == NOT_FOUND
        path = f"/v1/groups/{group or world.group['id']}/events/{event['id']}/cover"
        assert error(await user.delete(path)) == NOT_FOUND
    assert error(await upload(world.bob, world, UNKNOWN)) == NOT_FOUND
    assert await cover_keys(db_env) == before and len(store(world).objects) == 1


@pytest.mark.parametrize("status", ["draft", "scheduled", "finalized", "cancelled"])
async def test_every_status_but_cancelled_takes_a_cover(world: World, status: str) -> None:
    event = await world.event(world.alice, status=status)
    allowed = status != "cancelled"
    assert event["capabilities"]["can_edit_cover"] is allowed
    assert event["capabilities"]["can_remove_cover"] is True
    r = await upload(world.alice, world, event)
    if allowed:
        assert r.status_code == 200, r.text
    else:
        assert error(r) == NOT_EDITABLE
        assert store(world).objects == {}
    # Also without a cover.
    assert (await drop(world.alice, world, event)).status_code == 200


async def test_the_cover_of_a_cancelled_event_can_only_be_removed(
    db_env: DbEnv, world: World
) -> None:
    event = await world.event(world.alice, ("alice", "carol"))
    await set_cover(world.alice, world, event)
    before = await cover_keys(db_env)
    r = await world.alice.post(world.url(event, "/cancel"))
    assert r.status_code == 200 and r.json()["cover_url"] is not None

    assert error(await upload(world.alice, world, event)) == NOT_EDITABLE
    assert error(await drop(world.carol, world, event)) == NOT_MANAGER
    assert error(await drop(world.eve, world, event)) == NOT_FOUND
    assert await cover_keys(db_env) == before == list(store(world).objects)

    r = await drop(world.alice, world, event)
    assert r.status_code == 200 and r.json()["cover_url"] is None
    assert await cover_keys(db_env) == [] and store(world).objects == {}
    assert await queued(db_env) == []


async def test_the_stored_image_has_no_metadata(world: World) -> None:
    event = await world.event(world.alice)
    r = await upload(world.alice, world, event, png_with_metadata((3000, 1500)))
    assert r.status_code == 200, r.text
    ((data, content_type),) = store(world).objects.values()
    image = Image.open(io.BytesIO(data))
    assert (content_type, image.format, image.size) == ("image/jpeg", "JPEG", (2048, 1024))
    assert dict(image.getexif()) == {} and SECRET_TEXT.encode() not in data


@pytest.mark.parametrize(
    ("data", "answer"),
    [
        (b"not an image" * 100, (400, "unsupported_image")),
        (b"\xff" * (MAX_BODY_BYTES + 1), (413, "too_large")),
    ],
    ids=["text", "body_limit"],
)
async def test_a_refused_upload_keeps_the_old_cover(
    db_env: DbEnv, world: World, data: bytes, answer: tuple[int, str]
) -> None:
    event = await world.event(world.alice)
    await set_cover(world.alice, world, event)
    before = await cover_keys(db_env)
    assert error(await upload(world.alice, world, event, data)) == answer
    assert await cover_keys(db_env) == before == list(store(world).objects)


async def test_every_refusal_comes_before_the_body_is_read(world: World, monkeypatch) -> None:
    event = await world.event(world.alice, ("alice", "carol"))
    cancelled = await world.event(world.alice, status="cancelled")

    async def read(request):
        raise AssertionError("the body was read")

    monkeypatch.setattr("app.events.routes.read_upload", read)
    assert error(await upload(world.carol, world, event)) == NOT_MANAGER
    assert error(await upload(world.eve, world, event)) == NOT_FOUND
    assert error(await upload(world.alice, world, cancelled)) == NOT_EDITABLE


async def test_uploads_share_the_limit_of_receipts_and_removal_has_none(world: World) -> None:
    event = await world.event(world.alice)
    for _ in range(30):
        await set_cover(world.alice, world, event)
    r = await upload(world.alice, world, event)
    assert error(r) == (429, "rate_limited")
    assert (await drop(world.alice, world, event)).status_code == 200


async def test_the_backup_holds_the_covers(db_env: DbEnv, world: World) -> None:
    """The backup lists the whole bucket, so the new prefix needs nothing of its own."""
    event = await world.event(world.alice)
    await set_cover(world.alice, world, event)
    (key,) = await cover_keys(db_env)
    objects = {k: data for k, (data, _) in store(world).objects.items()}

    class FakeBucket:
        def get_paginator(self, operation):
            return self

        def paginate(self, *, Bucket):
            modified = datetime(2026, 1, 1, tzinfo=UTC)
            yield {"Contents": [{"Key": k, "LastModified": modified} for k in objects]}

        def get_object(self, *, Bucket, Key):
            return {"Body": io.BytesIO(objects[Key])}

    out = io.BytesIO()
    assert backup.write_backup(FakeBucket(), "bucket", out) == backup.Counts(written=1)
    with tarfile.open(fileobj=io.BytesIO(out.getvalue()), mode="r:") as archive:
        assert archive.getnames() == [key]


# ---------------------------------------------------------------- the card fields
async def test_the_sums_and_the_preview(world: World) -> None:
    event = await world.event(world.alice, None)  # everyone: four members and the child
    assert card(event) == NOTHING | {
        "weight_total_permille": 4500,
        "attendee_preview": event["attendee_preview"],
    }
    await world.guest(world.alice, event, weight_permille=250)
    kept = await add(world.alice, world, event, lump(world, {"alice": 1000}))
    gone = await add(world.alice, world, event, lump(world, {"bob": 400}))
    assert (await remove(world.alice, world, event, gone)).status_code == 204
    assert kept["amount"] == 1000

    detail = await got(world.carol, world, event)
    summary = await listed(world.carol, world, event)
    for body in (detail, summary):
        assert (body["expense_total"], body["weight_total_permille"], body["my_net"]) == (
            1000,
            4750,
            None,
        )
        assert [(p["person_id"], p["display_name"]) for p in body["attendee_preview"]] == [
            (a["person_id"], a["display_name"]) for a in detail["attendees"][:4]
        ]
        assert all(p["avatar_url"] is None for p in body["attendee_preview"])


async def test_the_preview_has_photos_and_dependents(world: World) -> None:
    r = await world.alice.api.client.put(
        "/v1/me/avatar",
        files={"file": ("a.jpg", jpeg(), "image/jpeg")},
        headers=world.alice.api.bearer(world.alice.tokens),
    )
    assert r.status_code == 200, r.text
    event = await world.event(world.alice, ("alice", "child"))
    summary = await listed(world.alice, world, event)
    preview = {p["person_id"]: p for p in summary["attendee_preview"]}
    assert key_of(preview[world.pid["alice"]]["avatar_url"]).startswith("avatars/")
    assert preview[world.pid["child"]] == {
        "person_id": world.pid["child"],
        "display_name": "Kid",
        "avatar_url": None,
    }


async def test_weights_are_frozen_by_finalize(world: World) -> None:
    event = await world.event(world.alice, ("alice", "carol"), status="finalized")
    r = await world.alice.person(world.group, world.pid["carol"], weight_permille=100)
    assert r.status_code == 200, r.text
    assert (await listed(world.alice, world, event))["weight_total_permille"] == 2000


async def test_my_net_is_the_stored_result_of_the_caller(world: World) -> None:
    # Bob attends and pays; Carol attends; the child is borne by Bob. Dan pays nothing for
    # themselves: Alice bears their share.
    event = await world.event(world.alice, None)
    r = await world.alice.call(
        "PUT",
        world.url(event, "/attendees"),
        {
            "attendees": [
                {"person_id": world.pid["alice"]},
                {"person_id": world.pid["bob"]},
                {"person_id": world.pid["carol"]},
                {"person_id": world.pid["dan"], "bearer_person_id": world.pid["alice"]},
            ]
        },
    )
    assert r.status_code == 200, r.text
    await add(world.alice, world, event, lump(world, {"bob": 4000}))
    assert (await listed(world.bob, world, event))["my_net"] is None  # still scheduled
    r = await world.alice.post(world.url(event, "/finalize"))
    assert r.status_code == 200, r.text
    assert r.json()["my_net"] == -2000

    dong = (await world.alice.get(world.url(event, "/dong"))).json()
    nets = {b["person_id"]: b["net"] for b in dong["bearers"]}
    for user, name, expected in (
        (world.alice, "alice", -2000),
        (world.bob, "bob", 3000),
        (world.carol, "carol", -1000),
    ):
        assert nets[world.pid[name]] == expected
        assert (await listed(user, world, event))["my_net"] == expected
        assert (await got(user, world, event))["my_net"] == expected
    # Dan is an attending admin who takes no part: someone else bears the share.
    assert world.pid["dan"] not in nets
    assert (await got(world.dan, world, event))["my_net"] is None

    r = await world.alice.post(world.url(event, "/reopen"))
    assert r.status_code == 200 and r.json()["my_net"] is None


async def test_a_bearer_with_a_zero_share_has_a_net_of_zero(world: World) -> None:
    event = await world.event(world.alice, ("alice", "carol"), status="finalized")
    assert (await listed(world.carol, world, event))["my_net"] == 0


async def test_a_page_takes_the_same_number_of_statements(world: World) -> None:
    """No statement per event."""
    await world.event(world.alice)
    # The engine of the application under test.
    engine = world.alice.api.app.state.engine.sync_engine
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        seen.append(statement)

    async def count() -> int:
        seen.clear()
        sql_events.listen(engine, "before_cursor_execute", record)
        try:
            assert (await world.alice.get(world.base)).status_code == 200
        finally:
            sql_events.remove(engine, "before_cursor_execute", record)
        return len(seen)

    one = await count()
    for _ in range(4):
        await set_cover(world.alice, world, await world.event(world.alice, ("alice", "carol")))
    assert await count() == one > 0


# ---------------------------------------------------------------- below the service
def values(world: World, event: dict, who: str, **fields: object) -> dict:
    return {
        "e": event["id"],
        "g": world.group["id"],
        "key": f"event-covers/{uuid.uuid4()}.jpg",
        "me": world.pid[who],
    } | fields


async def refused(world: World, sm: Sm, who: str, params: dict) -> str:
    with pytest.raises(DBAPIError) as excinfo:
        async with tenant(world, sm, who) as s:
            await s.execute(text(INSERT), params)
    return str(excinfo.value.orig)


async def test_the_policies_let_only_a_manager_write(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    event = await world.event(world.bob, ("bob", "carol"))
    for who in ("carol", "alice", "eve"):  # attends; admin who does not attend; other group
        message = await refused(world, app_sessionmaker, who, values(world, event, who))
        assert "row-level security" in message
    # Not in the name of somebody else.
    forged = values(world, event, "carol")
    assert "row-level security" in await refused(world, app_sessionmaker, "bob", forged)
    await set_cover(world.bob, world, event)
    before = await cover_keys(db_env)
    for who in ("carol", "alice", "eve"):
        async with tenant(world, app_sessionmaker, who) as s:
            assert (await s.execute(text("DELETE FROM event_covers"))).rowcount == 0
            seen = (await s.execute(text("SELECT count(*) FROM event_covers"))).scalar_one()
            assert seen == (1 if who == "carol" else 0)
            cards = text("SELECT count(*) FROM app_event_cards(CAST(:ids AS uuid[]))")
            rows = (await s.execute(cards, {"ids": [event["id"]]})).scalar_one()
            assert rows == (1 if who == "carol" else 0)
    assert await cover_keys(db_env) == before

    r = await world.bob.post(world.url(event, "/cancel"))
    assert r.status_code == 200, r.text
    # Cancelled: the manager may delete the row, but not insert one.
    async with tenant(world, app_sessionmaker, "carol") as s:
        assert (await s.execute(text("DELETE FROM event_covers"))).rowcount == 0
    async with tenant(world, app_sessionmaker, "bob") as s:
        assert (await s.execute(text("DELETE FROM event_covers"))).rowcount == 1
    message = await refused(world, app_sessionmaker, "bob", values(world, event, "bob"))
    assert "row-level security" in message
    assert await cover_keys(db_env) == [] and await queued(db_env) == before


async def test_the_key_has_its_own_form_and_is_unique(world: World, app_sessionmaker: Sm) -> None:
    first = await world.event(world.alice)
    second = await world.event(world.alice)
    others = [f"{prefix}/{uuid.uuid4()}.jpg" for prefix in ("avatars", "receipts")]
    for key in (*others, "event-covers/x.jpg"):
        params = values(world, first, "alice", key=key)
        assert "check constraint" in await refused(world, app_sessionmaker, "alice", params)
    taken = values(world, first, "alice")
    async with tenant(world, app_sessionmaker, "alice") as s:
        await s.execute(text(INSERT), taken)
    again = values(world, second, "alice", key=taken["key"])
    assert "event_covers_object" in await refused(world, app_sessionmaker, "alice", again)


async def test_the_grants_of_the_application(db_env: DbEnv) -> None:
    ((rls, forced, select, insert, update, delete),) = await admin_query(
        db_env.admin_url,
        "SELECT relrowsecurity, relforcerowsecurity, "
        "has_table_privilege('opendong_app', oid, 'SELECT'), "
        "has_table_privilege('opendong_app', oid, 'INSERT'), "
        "has_any_column_privilege('opendong_app', oid, 'UPDATE'), "
        "has_table_privilege('opendong_app', oid, 'DELETE') "
        "FROM pg_class WHERE oid = 'public.event_covers'::regclass",
    )
    # INSERT is granted by column, without created_at.
    assert (rls, forced, select, insert, update, delete) == (True, True, True, False, False, True)


@pytest.mark.parametrize(
    ("signature", "definer", "app_may_run"),
    [("event_covers_queue_object()", False, False), ("app_event_cards(uuid[])", True, True)],
)
async def test_the_functions_of_0017(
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
        ("opendong_owner", definer, ["search_path=pg_catalog, public, pg_temp"], app_may_run, False)
    ]


# ---------------------------------------------------------------- the migration
async def test_the_downgrade_refuses_while_a_cover_exists(db_env: DbEnv, world: World) -> None:
    await set_cover(world.alice, world, await world.event(world.alice))
    schema = await asyncio.to_thread(_schema, db_env.admin_url)
    keys = await cover_keys(db_env)
    with pytest.raises(DBAPIError) as excinfo:
        await asyncio.to_thread(command.downgrade, alembic_config(db_env.owner_url), "0016_push")
    assert "cannot downgrade 0017_event_cover" in str(excinfo.value)
    assert await asyncio.to_thread(_schema, db_env.admin_url) == schema
    assert await cover_keys(db_env) == keys
    assert await admin_query(db_env.admin_url, "SELECT version_num FROM alembic_version") == [
        ("0019_billing",)
    ]


@pytest.mark.usefixtures("no_receipts")
def test_event_cover_downgrade_then_upgrade(db_env: DbEnv) -> None:
    cfg = alembic_config(db_env.owner_url)
    url = db_env.admin_url
    # Everything up to 0016 built again: what the downgrade of 0017 has to restore.
    command.downgrade(cfg, "0003_profile")
    command.upgrade(cfg, "0016_push")
    before = _schema(url)
    command.upgrade(cfg, "0017_event_cover")
    after = _schema(url)
    for part in before:
        assert after[part] != before[part], part
    for _ in range(2):
        command.downgrade(cfg, "0016_push")
        assert _schema(url) == before
        command.upgrade(cfg, "0017_event_cover")
        assert _schema(url) == after
    command.upgrade(cfg, "head")
