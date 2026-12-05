"""The receipt photo of a transfer (ADR-0007, migration 0015): the API, who may do what, the
database below the service and the object outbox. Carol holds the fund unless a test says
otherwise: a member who is not an admin."""

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager

import httpx
import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.db import user_session
from app.errors import CHECK_VIOLATIONS
from tests.conftest import DbEnv, admin_query, alembic_config
from tests.events_helpers import FixedClock, World, make_world
from tests.expenses_helpers import (
    Sm,
    jpeg,
    outcome,
    queued,
    tenant,
    two_sessions,
    until_blocked,
)
from tests.fund_helpers import CANCEL, CONFIRM, REJECT, create, run, set_custodian
from tests.groups_helpers import UNKNOWN, User, Users, error
from tests.ledger_helpers import bind, new_id
from tests.test_fund_db import _leave
from tests.test_migrations import _schema

NOT_FOUND = (404, "not_found")
ADD = "SELECT ledger_add_transfer_receipt(:r, :t, :key, :size, :width, :height)"
REMOVE = "SELECT ledger_remove_transfer_receipt(:t, :r)"
PARTY = "opendong_transfer_receipt_party"
CLOSED = "opendong_transfer_receipt_closed"
LIMIT = "opendong_transfer_receipt_limit"
UPLOADER = "opendong_transfer_receipt_uploader"
NOT_PENDING = "opendong_transfer_not_pending"
UNSEEN = "opendong_ledger_not_found"
# operationId -> method; test_ledger_api.py counts these as covered.
RECEIPT_ROUTES = {
    "transferReceiptGet": "GET",
    "transferReceiptCreate": "POST",
    "transferReceiptDelete": "DELETE",
}


@pytest.fixture
async def world(make_api) -> World:
    world = await make_world(Users(await make_api(clock=FixedClock())))
    await set_custodian(world, "carol")
    return world


def url(world: World, suffix: str, group: str | None = None) -> str:
    return f"/v1/groups/{group or world.group['id']}/transfers{suffix}"


async def made(user: User, world: World, kind: str, **fields: str) -> dict:
    """A transfer; ``fields`` name the sides (``frm``, ``to``) by member name."""
    body = {"id": new_id(), "kind": kind, "amount": 100}
    for key, side in (("frm", "from_person_id"), ("to", "to_person_id")):
        if key in fields:
            body[side] = world.pid[fields[key]]
    r = await user.post(url(world, ""), body)
    assert r.status_code == 201, r.text
    return r.json()


async def payment(user: User, world: World) -> dict:
    """Bob pays Alice; pending when Bob records it, confirmed at once when Alice does."""
    return await made(user, world, "payment", frm="bob", to="alice")


async def upload(
    user: User, world: World, transfer: dict | str, data: bytes | None = None, group=None
) -> httpx.Response:
    transfer_id = transfer if isinstance(transfer, str) else transfer["id"]
    return await user.api.client.post(
        url(world, f"/{transfer_id}/receipt", group),
        files={"file": ("photo.jpg", jpeg() if data is None else data, "image/jpeg")},
        headers=user.api.bearer(user.tokens),
    )


async def attach(user: User, world: World, transfer: dict) -> dict:
    r = await upload(user, world, transfer)
    assert r.status_code == 201, r.text
    return r.json()


async def read(user: User, world: World, transfer: dict, group=None) -> httpx.Response:
    return await user.get(url(world, f"/{transfer['id']}/receipt", group))


async def drop(
    user: User, world: World, transfer: dict, receipt_id: str, group=None
) -> httpx.Response:
    return await user.delete(url(world, f"/{transfer['id']}/receipt/{receipt_id}", group))


async def listed(user: User, world: World, transfer: dict) -> dict | None:
    r = await user.get(url(world, ""))
    assert r.status_code == 200, r.text
    return next((t for t in r.json() if t["id"] == transfer["id"]), None)


def flags(transfer: dict) -> tuple[bool, bool, bool]:
    """(has a receipt, can add, can remove)."""
    return (
        transfer["receipt_id"] is not None,
        transfer["can_add_receipt"],
        transfer["can_remove_receipt"],
    )


async def keys_stored(db_env: DbEnv) -> list[str]:
    rows = await admin_query(db_env.admin_url, "SELECT object_key FROM transfer_receipts")
    return [key for (key,) in rows]


def store(world: World):
    return world.alice.api.store


def values(transfer: dict | str, **fields: object) -> dict:
    return {
        "r": str(uuid.uuid4()),
        "t": transfer if isinstance(transfer, str) else transfer["id"],
        "key": f"transfer-receipts/{uuid.uuid4()}.jpg",
        "size": 10,
        "width": 1,
        "height": 1,
    } | fields


async def refused(world: World, sm: Sm, who: str, statement: str, params: dict, name: str) -> None:
    assert await outcome(run(world, sm, who, statement, params)) == name


# ---------------------------------------------------------------- the API
async def test_add_read_and_remove(db_env: DbEnv, world: World) -> None:
    transfer = await payment(world.bob, world)
    assert flags(transfer) == (False, True, False)
    assert error(await read(world.bob, world, transfer)) == NOT_FOUND

    after = await attach(world.bob, world, transfer)
    assert flags(after) == (True, False, True)
    assert after["status"] == "pending"
    (key,) = await keys_stored(db_env)
    assert key.startswith("transfer-receipts/") and key.endswith(".jpg")
    assert list(store(world).objects) == [key]
    # The receiver sees it and can neither add another nor remove this one.
    assert flags(await listed(world.alice, world, transfer)) == (True, False, False)
    got = await read(world.alice, world, transfer)
    assert got.status_code == 200, got.text
    receipt = got.json()
    assert receipt["id"] == after["receipt_id"]
    assert receipt["uploaded_by_person_id"] == world.pid["bob"]
    assert (receipt["width"], receipt["height"]) == (40, 30)
    assert key in receipt["url"] and "object_key" not in receipt

    r = await drop(world.bob, world, transfer, receipt["id"])
    assert r.status_code == 200, r.text
    assert flags(r.json()) == (False, True, False)
    assert await keys_stored(db_env) == [] and store(world).objects == {}
    assert await queued(db_env) == []
    # A retry of the removal.
    assert error(await drop(world.bob, world, transfer, receipt["id"])) == NOT_FOUND


@pytest.mark.parametrize(
    ("kind", "fields", "creator", "adder"),
    [
        ("payment", {"frm": "bob", "to": "alice"}, "bob", "alice"),  # pending, the receiver
        ("payment", {"frm": "bob", "to": "alice"}, "alice", "bob"),  # confirmed at once
        ("deposit", {"frm": "bob"}, "bob", "carol"),  # the custodian
        ("deposit", {"frm": "bob"}, "carol", "bob"),  # confirmed at once
    ],
)
async def test_each_side_adds_while_pending_or_confirmed(
    world: World, kind: str, fields: dict, creator: str, adder: str
) -> None:
    transfer = await made(getattr(world, creator), world, kind, **fields)
    after = await attach(getattr(world, adder), world, transfer)
    assert after["receipt_id"] is not None
    assert after["can_remove_receipt"] is (after["status"] == "pending")


async def _refund(world: World) -> dict:
    """Bob's whole deposit back: pending until Bob confirms."""
    return await made(world.carol, world, "refund", to="bob")


async def test_a_refund_takes_a_receipt(world: World) -> None:
    await made(world.carol, world, "deposit", frm="bob")
    refund = await _refund(world)
    assert flags(await attach(world.carol, world, refund)) == (True, False, True)
    assert (await read(world.bob, world, refund)).status_code == 200


async def test_a_decided_transfer_keeps_its_receipt(db_env: DbEnv, world: World) -> None:
    transfer = await payment(world.bob, world)
    receipt_id = (await attach(world.bob, world, transfer))["receipt_id"]
    r = await world.alice.post(url(world, f"/{transfer['id']}/confirm"))
    assert flags(r.json()) == (True, False, False)
    assert error(await drop(world.bob, world, transfer, receipt_id)) == (409, "not_pending")
    assert error(await drop(world.alice, world, transfer, receipt_id)) == (
        403,
        "not_receipt_uploader",
    )
    assert len(await keys_stored(db_env)) == 1 == len(store(world).objects)


@pytest.mark.parametrize(("who", "action"), [("alice", "reject"), ("bob", "cancel")])
async def test_a_closed_transfer_takes_none(
    db_env: DbEnv, world: World, who: str, action: str
) -> None:
    transfer = await payment(world.bob, world)
    r = await getattr(world, who).post(url(world, f"/{transfer['id']}/{action}"))
    assert r.status_code == 200, r.text
    assert flags(r.json()) == (False, False, False)
    assert error(await upload(world.bob, world, transfer)) == (409, "not_editable")
    assert store(world).objects == {} and await keys_stored(db_env) == []


async def test_one_receipt_per_transfer(db_env: DbEnv, world: World) -> None:
    transfer = await payment(world.bob, world)
    await attach(world.bob, world, transfer)
    for user in (world.bob, world.alice):
        assert error(await upload(user, world, transfer)) == (409, "limit_reached")
    assert len(await keys_stored(db_env)) == 1 == len(store(world).objects)


async def test_only_the_uploader_removes(db_env: DbEnv, world: World) -> None:
    transfer = await payment(world.bob, world)
    receipt_id = (await attach(world.bob, world, transfer))["receipt_id"]
    assert error(await drop(world.alice, world, transfer, receipt_id)) == (
        403,
        "not_receipt_uploader",
    )
    assert error(await drop(world.bob, world, transfer, UNKNOWN)) == NOT_FOUND
    # The receipt of another transfer under this one's path.
    other = await payment(world.bob, world)
    assert error(await drop(world.bob, world, other, receipt_id)) == NOT_FOUND
    assert len(await keys_stored(db_env)) == 1


_TOO_LARGE = b"\xff" * (5 * 1024 * 1024 + 1)


@pytest.mark.parametrize(
    ("data", "expected"),
    [(b"not an image", (400, "unsupported_image")), (_TOO_LARGE, (413, "too_large"))],
    ids=["not_an_image", "too_large"],
)
async def test_a_bad_file_stores_nothing(
    db_env: DbEnv, world: World, data: bytes, expected: tuple
) -> None:
    transfer = await payment(world.bob, world)
    assert error(await upload(world.bob, world, transfer, data)) == expected
    assert store(world).objects == {} and await keys_stored(db_env) == []


async def test_uploads_are_limited_per_user(world: World) -> None:
    transfer = await payment(world.bob, world)
    await attach(world.bob, world, transfer)
    for _ in range(29):
        assert error(await upload(world.bob, world, transfer)) == (409, "limit_reached")
    r = await upload(world.bob, world, transfer)
    assert r.status_code == 429, r.text
    # Removing is never refused by the limit.
    receipt_id = (await listed(world.bob, world, transfer))["receipt_id"]
    assert (await drop(world.bob, world, transfer, receipt_id)).status_code == 200


async def test_nothing_of_the_object_is_logged(
    db_env: DbEnv, world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    transfer = await payment(world.bob, world)
    receipt_id = (await attach(world.bob, world, transfer))["receipt_id"]
    (key,) = await keys_stored(db_env)
    await read(world.bob, world, transfer)
    await drop(world.bob, world, transfer, receipt_id)
    messages = "\n".join(r.getMessage() for r in caplog.records if r.name != "httpx")
    assert key not in messages and "transfer-receipts" not in messages


# ---------------------------------------------------------------- IDOR
async def _call(user: User, operation: str, world: World, transfer: dict, receipt: str, group=None):
    if operation == "transferReceiptGet":
        return await read(user, world, transfer, group)
    if operation == "transferReceiptCreate":
        return await upload(user, world, transfer, group=group)
    return await drop(user, world, transfer, receipt, group)


async def _everything(db_env: DbEnv, world: World) -> tuple:
    return (
        await admin_query(db_env.admin_url, "SELECT t::text FROM transfer_receipts t ORDER BY 1"),
        sorted(store(world).objects),
        await queued(db_env),
    )


@pytest.fixture
async def private(world: World) -> tuple[dict, str]:
    """Bob's pending payment to Carol with his receipt. Alice and Dan are admins and no side."""
    transfer = await made(world.bob, world, "payment", frm="bob", to="carol")
    return transfer, (await attach(world.bob, world, transfer))["receipt_id"]


@pytest.mark.parametrize("operation", RECEIPT_ROUTES)
async def test_idor_another_group_gets_404(
    db_env: DbEnv, world: World, private: tuple, operation: str
) -> None:
    before = await _everything(db_env, world)
    for user, group in (
        (world.eve, world.group["id"]),  # an outsider
        (world.eve, world.other["id"]),  # her own group, our transfer id
        (world.bob, world.other["id"]),  # a side, under a group they are not in
        (world.bob, UNKNOWN),
    ):
        r = await _call(user, operation, world, *private, group=group)
        assert (r.status_code, r.content) == (404, b'{"error":"not_found"}')
    assert await _everything(db_env, world) == before


@pytest.mark.parametrize("who", ["alice", "dan"])
@pytest.mark.parametrize("operation", RECEIPT_ROUTES)
async def test_idor_an_admin_who_is_no_side_gets_404(
    db_env: DbEnv, world: World, private: tuple, operation: str, who: str
) -> None:
    before = await _everything(db_env, world)
    r = await _call(getattr(world, who), operation, world, *private)
    assert (r.status_code, r.content) == (404, b'{"error":"not_found"}')
    assert await _everything(db_env, world) == before


async def test_the_custodian_does_not_see_the_receipt_of_a_payment(world: World) -> None:
    transfer = await payment(world.bob, world)
    receipt_id = (await attach(world.bob, world, transfer))["receipt_id"]
    for operation in RECEIPT_ROUTES:
        r = await _call(world.carol, operation, world, transfer, receipt_id)
        assert error(r) == NOT_FOUND


@pytest.mark.parametrize("operation", RECEIPT_ROUTES)
async def test_idor_a_member_who_left_gets_404(
    db_env: DbEnv, world: World, private: tuple, operation: str
) -> None:
    await _leave(db_env, world, "bob", "left")
    before = await _everything(db_env, world)
    r = await _call(world.bob, operation, world, *private)
    assert error(r) == NOT_FOUND
    assert await _everything(db_env, world) == before


@pytest.mark.parametrize("operation", RECEIPT_ROUTES)
async def test_a_receipt_needs_a_token(world: World, private: tuple, operation: str) -> None:
    transfer, receipt_id = private
    suffix = f"/{receipt_id}" if operation == "transferReceiptDelete" else ""
    r = await world.bob.api.client.request(
        RECEIPT_ROUTES[operation], url(world, f"/{transfer['id']}/receipt{suffix}")
    )
    assert error(r) == (401, "unauthenticated")


async def _hand_the_fund_to_dan(world: World) -> None:
    """After one deposit of Bob: it is paid back, so the empty fund can be given to Dan."""
    refund = await _refund(world)
    r = await world.bob.post(url(world, f"/{refund['id']}/confirm"))
    assert r.status_code == 200, r.text
    await set_custodian(world, "dan")


async def test_a_new_custodian_does_not_see_the_photos_of_the_one_before(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    """A deposit and a refund of Bob recorded under Carol, then Dan holds the fund. Dan reads
    both transfers and learns nothing of their photos; Bob and Carol still see them."""
    deposit = await made(world.carol, world, "deposit", frm="bob")
    await attach(world.carol, world, deposit)
    refund = await _refund(world)
    await attach(world.carol, world, refund)
    r = await world.bob.post(url(world, f"/{refund['id']}/confirm"))
    assert r.status_code == 200, r.text
    await set_custodian(world, "dan")
    before = await _everything(db_env, world)
    for transfer in (deposit, refund):
        for side in (world.bob, world.carol):
            assert flags(await listed(side, world, transfer)) == (True, False, False)
            got = await read(side, world, transfer)
            assert got.status_code == 200 and got.json()["url"]
        receipt_id = got.json()["id"]
        assert flags(await listed(world.dan, world, transfer)) == (False, False, False)
        r = await read(world.dan, world, transfer)
        assert (r.status_code, r.content) == (404, b'{"error":"not_found"}')
        assert error(await drop(world.dan, world, transfer, receipt_id)) == NOT_FOUND
        assert error(await upload(world.dan, world, transfer)) == (403, "not_transfer_side")
        remove = {"t": transfer["id"], "r": receipt_id}
        await refused(world, app_sessionmaker, "dan", REMOVE, remove, UNSEEN)
        await refused(world, app_sessionmaker, "dan", ADD, values(transfer), PARTY)
    query = text("SELECT transfer_id::text FROM transfer_receipts ORDER BY 1")
    both = sorted([deposit["id"], refund["id"]])
    for name, expected in (("bob", both), ("carol", both), ("dan", [])):
        async with tenant(world, app_sessionmaker, name) as s:
            assert (await s.execute(query)).scalars().all() == expected, name
    assert await _everything(db_env, world) == before


async def test_former_and_current_custodian(world: World) -> None:
    """Recorded under Carol, then Dan holds the fund. Carol stays a side; Dan is none."""
    transfer = await made(world.carol, world, "deposit", frm="bob")
    await attach(world.bob, world, transfer)
    await _hand_the_fund_to_dan(world)
    assert error(await read(world.dan, world, transfer)) == NOT_FOUND
    assert (await read(world.carol, world, transfer)).status_code == 200
    assert flags(await listed(world.dan, world, transfer)) == (False, False, False)
    assert error(await upload(world.dan, world, transfer)) == (403, "not_transfer_side")
    # Without a receipt: the former custodian still adds, the current one does not.
    other = await made(world.bob, world, "deposit", frm="bob")
    assert error(await upload(world.carol, world, other)) == NOT_FOUND  # recorded under Dan
    assert error(await read(world.carol, world, other)) == NOT_FOUND


async def test_the_former_custodian_adds_to_their_own_record(world: World) -> None:
    transfer = await made(world.carol, world, "deposit", frm="bob")
    await _hand_the_fund_to_dan(world)
    assert flags(await listed(world.dan, world, transfer)) == (False, False, False)
    assert error(await upload(world.dan, world, transfer)) == (403, "not_transfer_side")
    assert flags(await attach(world.carol, world, transfer)) == (True, False, False)


# ---------------------------------------------------------------- below the service
async def test_the_writers_judge_again(db_env: DbEnv, world: World, app_sessionmaker: Sm) -> None:
    sm = app_sessionmaker
    transfer = await payment(world.bob, world)
    other = await create(world, sm, "bob", "deposit", "bob", 5)
    for who in ("alice", "dan"):  # no side of Bob's deposit
        await refused(world, sm, who, ADD, values(other), UNSEEN)
    first = values(transfer)
    await refused(world, sm, "dan", ADD, first, UNSEEN)
    await refused(world, sm, "carol", ADD, first, UNSEEN)
    await run(world, sm, "bob", ADD, first)
    remove = {"t": transfer["id"], "r": first["r"]}
    await refused(world, sm, "alice", ADD, values(transfer), LIMIT)
    await refused(world, sm, "alice", REMOVE, remove, UPLOADER)
    await refused(world, sm, "dan", REMOVE, remove, UNSEEN)
    await refused(world, sm, "bob", REMOVE, {"t": other, "r": first["r"]}, UNSEEN)
    await run(world, sm, "alice", CONFIRM, {"id": transfer["id"]})
    await refused(world, sm, "bob", REMOVE, remove, NOT_PENDING)
    await run(world, sm, "bob", CANCEL, {"id": other})
    await refused(world, sm, "bob", ADD, values(other), CLOSED)
    assert await keys_stored(db_env) == [first["key"]]
    for name in (PARTY, CLOSED, LIMIT, UPLOADER):
        assert name in CHECK_VIOLATIONS


async def test_a_current_custodian_is_no_side_below_the_service(
    world: World, app_sessionmaker: Sm
) -> None:
    transfer = await made(world.carol, world, "deposit", frm="bob")
    await _hand_the_fund_to_dan(world)
    await refused(world, app_sessionmaker, "dan", ADD, values(transfer), PARTY)


async def test_the_app_role_writes_the_table_by_no_other_way(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    transfer = await payment(world.bob, world)
    await attach(world.bob, world, transfer)
    for statement in (
        "INSERT INTO transfer_receipts SELECT * FROM transfer_receipts",
        "UPDATE transfer_receipts SET width = 2",
        "DELETE FROM transfer_receipts",
    ):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with tenant(world, app_sessionmaker, "bob") as s:
                await s.execute(text(statement))
    privileges = await admin_query(
        db_env.admin_url,
        "SELECT p, has_table_privilege('opendong_app', 'transfer_receipts', p) FROM unnest("
        "ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']) p",
    )
    assert {p for p, granted in privileges if granted} == {"SELECT"}
    assert await admin_query(
        db_env.admin_url,
        "SELECT count(*) FROM pg_attribute WHERE attrelid = 'transfer_receipts'::regclass "
        "AND attacl IS NOT NULL",
    ) == [(0,)]
    assert await admin_query(
        db_env.admin_url,
        "SELECT pg_get_userbyid(relowner), relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE oid = 'transfer_receipts'::regclass",
    ) == [("opendong_owner", True, True)]


async def test_row_level_security_follows_the_transfer(world: World, app_sessionmaker: Sm) -> None:
    pay = await payment(world.bob, world)
    await attach(world.bob, world, pay)
    fund = await made(world.carol, world, "deposit", frm="alice")
    await attach(world.carol, world, fund)
    query = text("SELECT transfer_id::text FROM transfer_receipts ORDER BY 1")
    for name, expected in (
        ("alice", sorted([pay["id"], fund["id"]])),
        ("bob", [pay["id"]]),
        ("carol", [fund["id"]]),
        ("dan", []),
        ("eve", []),
    ):
        async with tenant(world, app_sessionmaker, name) as s:
            assert (await s.execute(query)).scalars().all() == expected, name
    async with tenant(world, app_sessionmaker, "eve", world.other) as s:
        assert (await s.execute(query)).scalars().all() == []
    # Empty session settings, and a user without a group.
    async with app_sessionmaker() as s, s.begin():
        assert (await s.execute(query)).scalars().all() == []
        for setting in ("app.user_id", "app.group_id"):
            await s.execute(text("SELECT set_config(:n, '', true)"), {"n": setting})
        assert (await s.execute(query)).scalars().all() == []
    async with user_session(uuid.UUID(world.alice.id), sessionmaker=app_sessionmaker) as s:
        assert (await s.execute(query)).scalars().all() == []


@pytest.mark.parametrize(
    ("field", "value", "name"),
    [
        ("key", f"receipts/{uuid.uuid4()}.jpg", "transfer_receipts_object_key_check"),
        ("key", f"avatars/{uuid.uuid4()}.jpg", "transfer_receipts_object_key_check"),
        ("key", "transfer-receipts/x.jpg", "transfer_receipts_object_key_check"),
        ("size", 0, "transfer_receipts_byte_size_check"),
        ("size", 5242881, "transfer_receipts_byte_size_check"),
        ("width", 2049, "transfer_receipts_width_check"),
        ("height", 0, "transfer_receipts_height_check"),
    ],
)
async def test_the_columns_are_checked(
    world: World, app_sessionmaker: Sm, field: str, value: object, name: str
) -> None:
    transfer = await payment(world.bob, world)
    await refused(world, app_sessionmaker, "bob", ADD, values(transfer, **{field: value}), name)


async def test_a_key_belongs_to_one_receipt(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    await attach(world.bob, world, await payment(world.bob, world))
    (used,) = await keys_stored(db_env)
    other = await payment(world.bob, world)
    with pytest.raises(DBAPIError, match="transfer_receipts_object"):
        await run(world, app_sessionmaker, "bob", ADD, values(other, key=used))


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "SERIALIZABLE"])
@pytest.mark.parametrize("statement", [ADD, REMOVE])
async def test_the_writers_need_read_committed(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, statement: str, isolation: str
) -> None:
    transfer = await payment(world.bob, world)
    params = values(transfer)
    if statement == REMOVE:
        await run(world, app_sessionmaker, "bob", ADD, params)
    before = await keys_stored(db_env)
    with pytest.raises(DBAPIError) as excinfo:
        async with app_sessionmaker() as s, s.begin():
            await s.execute(text(f"SET TRANSACTION ISOLATION LEVEL {isolation}"))
            await bind(s, world.bob, world.group["id"])
            await s.execute(text(statement), params)
    assert "needs the read committed isolation level" in str(excinfo.value.orig)
    assert await keys_stored(db_env) == before


# ---------------------------------------------------------------- two sessions
@pytest.mark.parametrize(
    ("who", "decision"), [("alice", CONFIRM), ("alice", REJECT), ("bob", CANCEL)]
)
@pytest.mark.parametrize("first", ["decision", "remove"])
async def test_a_removal_beside_a_decision(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, who: str, decision: str, first: str
) -> None:
    transfer = await payment(world.bob, world)
    receipt_id = (await attach(world.bob, world, transfer))["receipt_id"]
    writes = {
        "decision": (who, decision, {"id": transfer["id"]}),
        "remove": ("bob", REMOVE, {"t": transfer["id"], "r": receipt_id}),
    }
    one_write = writes.pop(first)
    ((_, two_write),) = writes.items()
    async with two_sessions(world, app_sessionmaker, one_write[0], two_write[0]) as (one, two):
        await one.execute(text(one_write[1]), one_write[2])

        async def write() -> None:
            await two.execute(text(two_write[1]), two_write[2])
            await two.commit()

        waiting = asyncio.create_task(outcome(write()))
        await until_blocked(db_env, waiting)
        await one.commit()
        got = await waiting
    # A decision first: the photo is part of the record. A removal first: it is gone.
    assert got == (NOT_PENDING if first == "decision" else None)
    assert len(await keys_stored(db_env)) == (1 if first == "decision" else 0)


@pytest.mark.parametrize("first", ["decision", "add"])
async def test_an_add_beside_a_cancel(
    db_env: DbEnv, world: World, app_sessionmaker: Sm, first: str
) -> None:
    transfer = await payment(world.bob, world)
    writes = {
        "decision": ("bob", CANCEL, {"id": transfer["id"]}),
        "add": ("alice", ADD, values(transfer)),
    }
    one_write = writes.pop(first)
    ((_, two_write),) = writes.items()
    async with two_sessions(world, app_sessionmaker, one_write[0], two_write[0]) as (one, two):
        await one.execute(text(one_write[1]), one_write[2])

        async def write() -> None:
            await two.execute(text(two_write[1]), two_write[2])
            await two.commit()

        waiting = asyncio.create_task(outcome(write()))
        await until_blocked(db_env, waiting)
        await one.commit()
        got = await waiting
    assert got == (CLOSED if first == "decision" else None)
    assert len(await keys_stored(db_env)) == (0 if first == "decision" else 1)


async def test_two_adds_store_one_receipt(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    transfer = await payment(world.bob, world)
    async with two_sessions(world, app_sessionmaker, "bob", "alice") as (one, two):
        await one.execute(text(ADD), values(transfer))

        async def write() -> None:
            await two.execute(text(ADD), values(transfer))
            await two.commit()

        waiting = asyncio.create_task(outcome(write()))
        await until_blocked(db_env, waiting)
        await one.commit()
        assert await waiting == LIMIT
    assert len(await keys_stored(db_env)) == 1


# ---------------------------------------------------------------- the object outbox
async def test_a_deleted_row_queues_its_object_and_a_live_key_is_kept(
    db_env: DbEnv, world: World, app_sessionmaker: Sm
) -> None:
    transfer = await payment(world.bob, world)
    params = values(transfer)
    await run(world, app_sessionmaker, "bob", ADD, params)
    pending = text("SELECT object_delete_pending(100)")
    async with app_sessionmaker() as s, s.begin():
        # A mistaken or hostile entry for a live key.
        await s.execute(
            text("INSERT INTO pending_object_deletes (key) VALUES (:k)"), {"k": params["key"]}
        )
    async with app_sessionmaker() as s, s.begin():
        assert (await s.execute(pending)).scalars().all() == []
    assert await queued(db_env) == []
    await run(world, app_sessionmaker, "bob", REMOVE, {"t": transfer["id"], "r": params["r"]})
    assert await queued(db_env) == [params["key"]]
    async with app_sessionmaker() as s, s.begin():
        assert (await s.execute(pending)).scalars().all() == [params["key"]]


def _cancel_while_decoding(world: World, transfer: dict) -> None:
    decoder = world.bob.api.app.state.transfer_receipts.decoder
    decode = decoder.run

    async def decode_then_cancel(process, data):
        image = await decode(process, data)
        r = await world.bob.post(url(world, f"/{transfer['id']}/cancel"))
        assert r.status_code == 200, r.text
        return image

    decoder.run = decode_then_cancel


async def test_the_second_check_stores_nothing(db_env: DbEnv, world: World) -> None:
    transfer = await payment(world.bob, world)
    _cancel_while_decoding(world, transfer)
    assert error(await upload(world.bob, world, transfer)) == (409, "not_editable")
    assert store(world).objects == {} and await keys_stored(db_env) == []
    assert await queued(db_env) == []


async def test_an_upload_the_database_refuses_is_queued(db_env: DbEnv, world: World) -> None:
    """Cancelled between the second check and the write: the database refuses, and the sweeper
    removes the object."""
    transfer = await payment(world.bob, world)
    _cancel_while_decoding(world, transfer)

    async def no_second_check(s, keys, transfer_id) -> None:
        return None

    service = world.bob.api.app.state.transfer_receipts
    check = service._target

    async def check_once(s, keys, transfer_id) -> None:
        service._target = no_second_check
        await check(s, keys, transfer_id)

    service._target = check_once
    assert error(await upload(world.bob, world, transfer)) == (409, "not_editable")
    assert await keys_stored(db_env) == []
    assert await queued(db_env) == list(store(world).objects) != []
    assert await service.deletes.sweep_once() == 1
    assert store(world).objects == {}


@pytest.mark.parametrize("committed", [True, False], ids=["committed", "not_committed"])
async def test_an_object_stays_when_the_commit_and_the_queueing_fail(
    db_env: DbEnv, world: World, committed: bool
) -> None:
    transfer = await payment(world.bob, world)
    service = world.bob.api.app.state.transfer_receipts
    real = service._me
    calls = []

    @asynccontextmanager
    async def commit_fails(member):
        calls.append(None)
        write = len(calls) == 2  # the first is the check before the body
        async with real(member) as context:
            yield context
            if write and not committed:
                raise ConnectionError("database connection lost")  # rolls back
        if write:
            raise ConnectionError("database connection lost")

    async def cannot_queue(key: str) -> None:
        raise ConnectionError("database down")

    service._me = commit_fails
    service.deletes.add = cannot_queue
    with pytest.raises(ConnectionError, match="connection lost"):
        await upload(world.bob, world, transfer)
    assert len(store(world).objects) == 1
    assert await keys_stored(db_env) == (list(store(world).objects) if committed else [])


# ---------------------------------------------------------------- the migration
@pytest.mark.parametrize(
    ("signature", "definer", "app_may_run"),
    [
        ("transfer_receipts_stamp()", False, False),
        ("transfer_receipts_queue_object()", False, False),
        ("ledger_add_transfer_receipt(uuid, uuid, text, integer, integer, integer)", True, True),
        ("ledger_remove_transfer_receipt(uuid, uuid)", True, True),
        ("object_delete_pending(integer)", True, True),
    ],
)
async def test_the_functions_of_0015(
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


async def test_the_downgrade_refuses_while_a_receipt_exists(db_env: DbEnv, world: World) -> None:
    await attach(world.bob, world, await payment(world.bob, world))
    schema = await asyncio.to_thread(_schema, db_env.admin_url)
    rows = await keys_stored(db_env)
    with pytest.raises(DBAPIError) as excinfo:
        await asyncio.to_thread(
            command.downgrade, alembic_config(db_env.owner_url), "0014_people_hardening"
        )
    assert "cannot downgrade 0015_transfer_receipts" in str(excinfo.value)
    assert await asyncio.to_thread(_schema, db_env.admin_url) == schema
    assert await keys_stored(db_env) == rows
    assert await admin_query(db_env.admin_url, "SELECT version_num FROM alembic_version") == [
        ("0019_billing",)
    ]


def _pending_function(url_: str) -> list[tuple]:
    return asyncio.run(
        admin_query(
            url_,
            "SELECT prosrc, proconfig, proacl::text FROM pg_proc "
            "WHERE proname = 'object_delete_pending'",
        )
    )


@pytest.mark.usefixtures("no_receipts")
def test_transfer_receipts_downgrade_then_upgrade(db_env: DbEnv) -> None:
    cfg = alembic_config(db_env.owner_url)
    url_ = db_env.admin_url
    # Everything up to 0014 built again: what the downgrade of 0015 has to restore.
    command.downgrade(cfg, "0003_profile")
    command.upgrade(cfg, "0014_people_hardening")
    before, function = _schema(url_), _pending_function(url_)
    command.upgrade(cfg, "0015_transfer_receipts")
    after, new = _schema(url_), _pending_function(url_)
    for part in ("functions", "triggers", "policies", "table_grants", "indexes"):
        assert after[part] != before[part], part
    assert after["column_grants"] == before["column_grants"]
    assert new[0][0] != function[0][0] and new[0][1:] == function[0][1:]
    for _ in range(2):
        command.downgrade(cfg, "0014_people_hardening")
        assert _schema(url_) == before and _pending_function(url_) == function
        command.upgrade(cfg, "0015_transfer_receipts")
        assert _schema(url_) == after and _pending_function(url_) == new
    command.upgrade(cfg, "head")
