"""RLS and SECURITY DEFINER functions of 0004_groups, checked as the non-owner app role."""

import uuid
from dataclasses import dataclass

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import tenant_session, user_session
from tests.conftest import DbEnv, admin_query, wipe

Sm = async_sessionmaker[AsyncSession]
TABLES = ("groups", "group_people", "group_invites")
FUNCTIONS = [
    "app_event_cards",  # 0017_event_cover
    "app_is_group_member",
    "group_create",
    "group_member_profiles",
    "invite_code_lookup",
    "invite_code_redeem",
    "my_group_export",
    "my_group_memberships",
    "my_phone_invites",
    "phone_invite_accept",
    "phone_invite_decline",
]
HASH_B = b"b" * 32


@dataclass
class World:
    """User A alone in group A, user B alone in group B, an invite and a dependent in each."""

    a: uuid.UUID
    b: uuid.UUID
    group_a: uuid.UUID
    group_b: uuid.UUID
    person_b: uuid.UUID
    phone_invite_b: uuid.UUID


@pytest.fixture
async def world(db_env: DbEnv, app_sessionmaker: Sm) -> World:
    await wipe(db_env.admin_url, "TRUNCATE refresh_tokens, sessions, users CASCADE")

    async def one(sql: str, **params: object):
        return (await admin_query(db_env.admin_url, sql, **params))[0][0]

    users, groups, persons = [], [], []
    for i, phone in enumerate(("+989121111111", "+989122222222")):
        users.append(
            await one(
                "INSERT INTO users (phone_e164, password_hash, display_name) "
                "VALUES (:p, 'h', :n) RETURNING id",
                p=phone,
                n=f"user{i}",
            )
        )
        async with user_session(users[i], sessionmaker=app_sessionmaker) as s:
            groups.append(
                (
                    await s.execute(text("SELECT new_group_id FROM group_create('g', 1000)"))
                ).scalar_one()
            )
        persons.append(await one("SELECT id FROM group_people WHERE group_id = :g", g=groups[i]))
        await one(
            "INSERT INTO group_people (group_id, kind, display_name, weight_permille, "
            "bearer_person_id, guardian_person_id) "
            "VALUES (:g, 'dependent', 'd', 500, :p, :p) RETURNING id",
            g=groups[i],
            p=persons[i],
        )
        await one(
            "INSERT INTO group_invites (group_id, kind, code_hash, max_uses, "
            "created_by_person_id, expires_at) "
            "VALUES (:g, 'code', :h, 5, :p, now() + interval '1 day') RETURNING id",
            g=groups[i],
            h=bytes([97 + i]) * 32,
            p=persons[i],
        )
    # B's number invites nobody; A's group invites B's number.
    invite = await one(
        "INSERT INTO group_invites (group_id, kind, phone, max_uses, created_by_person_id, "
        "expires_at) VALUES (:g, 'phone', '+989122222222', 1, :p, now() + interval '1 day') "
        "RETURNING id",
        g=groups[0],
        p=persons[0],
    )
    return World(users[0], users[1], groups[0], groups[1], persons[1], invite)


async def _counts(s: AsyncSession) -> dict[str, int]:
    return {
        t: (await s.execute(text(f"SELECT count(*) FROM {t}"))).scalar_one()  # noqa: S608
        for t in TABLES
    }


NOTHING = dict.fromkeys(TABLES, 0)
UPDATES = (
    "UPDATE groups SET name = 'x'",
    "UPDATE group_people SET weight_permille = 1",
    "UPDATE group_people SET left_at = now()",
    "UPDATE group_invites SET revoked_at = now()",
)


def _inserts(group: uuid.UUID, person: uuid.UUID, user: uuid.UUID) -> list[tuple[str, dict]]:
    return [
        (
            "INSERT INTO group_people (group_id, kind, user_id, role, weight_permille, "
            "bearer_person_id) VALUES (:g, 'member', :u, 'admin', 1000, :p)",
            {"g": group, "u": user, "p": person},
        ),
        (
            "INSERT INTO group_people (group_id, kind, display_name, weight_permille, "
            "bearer_person_id, guardian_person_id) VALUES (:g, 'dependent', 'e', 1, :p, :p)",
            {"g": group, "p": person},
        ),
        (
            "INSERT INTO group_invites (group_id, kind, code_hash, max_uses, "
            "created_by_person_id, expires_at) "
            "VALUES (:g, 'code', :h, 1, :p, now() + interval '1 day')",
            {"g": group, "p": person, "h": uuid.uuid4().bytes * 2},
        ),
    ]


async def test_member_sees_exactly_the_own_group(app_sessionmaker: Sm, world: World) -> None:
    async with tenant_session(world.a, world.group_a, sessionmaker=app_sessionmaker) as s:
        assert await _counts(s) == {"groups": 1, "group_people": 2, "group_invites": 2}


async def test_non_member_sees_and_changes_nothing(
    db_env: DbEnv, app_sessionmaker: Sm, world: World
) -> None:
    snapshot = [
        await admin_query(db_env.admin_url, f"SELECT * FROM {t} ORDER BY id")  # noqa: S608
        for t in TABLES
    ]
    async with tenant_session(world.a, world.group_b, sessionmaker=app_sessionmaker) as s:
        assert await _counts(s) == NOTHING
        assert (await s.execute(text("SELECT app_is_group_member()"))).scalar_one() is False
        assert (await s.execute(text("SELECT * FROM group_member_profiles()"))).all() == []
        for statement in UPDATES:
            assert (await s.execute(text(statement))).rowcount == 0, statement
    # Inserting into B fails, also for a row that would make A its member.
    for statement, params in _inserts(world.group_b, world.person_b, world.a):
        with pytest.raises(DBAPIError, match="row-level security"):
            async with tenant_session(world.a, world.group_b, sessionmaker=app_sessionmaker) as s:
                await s.execute(text(statement), params)
        # The same from A's own group context.
        with pytest.raises(DBAPIError, match="row-level security"):
            async with tenant_session(world.a, world.group_a, sessionmaker=app_sessionmaker) as s:
                await s.execute(text(statement), params)
    after = [
        await admin_query(db_env.admin_url, f"SELECT * FROM {t} ORDER BY id")  # noqa: S608
        for t in TABLES
    ]
    assert after == snapshot


async def test_rows_cannot_move_to_another_group(app_sessionmaker: Sm, world: World) -> None:
    # Since 0011 the application has no UPDATE on group_people.group_id at all.
    for table, refusal in (
        ("group_people", "permission denied"),
        ("group_invites", "row-level security|foreign key"),
    ):
        with pytest.raises(DBAPIError, match=refusal):
            async with tenant_session(world.a, world.group_a, sessionmaker=app_sessionmaker) as s:
                await s.execute(
                    text(f"UPDATE {table} SET group_id = :g"),  # noqa: S608
                    {"g": world.group_b},
                )


async def test_references_cannot_leave_the_group(app_sessionmaker: Sm, world: World) -> None:
    for statement in (
        "UPDATE groups SET custodian_person_id = :p",
        "UPDATE group_people SET bearer_person_id = :p",
        "UPDATE group_people SET guardian_person_id = :p WHERE kind = 'dependent'",
    ):
        with pytest.raises(DBAPIError, match="foreign key"):
            async with tenant_session(world.a, world.group_a, sessionmaker=app_sessionmaker) as s:
                await s.execute(text(statement), {"p": world.person_b})


async def test_empty_and_missing_group_setting_match_nothing(
    app_sessionmaker: Sm, world: World
) -> None:
    for settings in ({}, {"app.group_id": ""}):
        async with user_session(world.a, sessionmaker=app_sessionmaker) as s:
            for key, value in settings.items():
                await s.execute(text("SELECT set_config(:k, :v, true)"), {"k": key, "v": value})
            assert await _counts(s) == NOTHING
            assert (await s.execute(text("SELECT * FROM group_member_profiles()"))).all() == []
            for statement in UPDATES:
                assert (await s.execute(text(statement))).rowcount == 0
        for statement, params in _inserts(world.group_b, world.person_b, world.a):
            with pytest.raises(DBAPIError, match="row-level security"):
                async with user_session(world.a, sessionmaker=app_sessionmaker) as s:
                    await s.execute(text(statement), params)
    # A group without a user matches nothing either.
    async with app_sessionmaker() as s, s.begin():
        await s.execute(
            text("SELECT set_config('app.group_id', :g, true)"), {"g": str(world.group_a)}
        )
        assert await _counts(s) == NOTHING


async def test_a_left_member_and_a_deleted_row_see_nothing(
    db_env: DbEnv, app_sessionmaker: Sm, world: World
) -> None:
    await admin_query(
        db_env.admin_url,
        "UPDATE group_people SET left_at = now() WHERE user_id = :u",
        u=world.a,
    )
    async with tenant_session(world.a, world.group_a, sessionmaker=app_sessionmaker) as s:
        assert await _counts(s) == NOTHING


@pytest.mark.parametrize("table", TABLES)
async def test_no_delete(app_sessionmaker: Sm, world: World, table: str) -> None:
    with pytest.raises(DBAPIError, match="permission denied"):
        async with tenant_session(world.a, world.group_a, sessionmaker=app_sessionmaker) as s:
            await s.execute(text(f"DELETE FROM {table}"))  # noqa: S608


async def test_groups_are_created_only_by_the_function(app_sessionmaker: Sm, world: World) -> None:
    with pytest.raises(DBAPIError, match="permission denied"):
        async with tenant_session(world.a, world.group_a, sessionmaker=app_sessionmaker) as s:
            await s.execute(
                text("INSERT INTO groups (name, created_by_user_id) VALUES ('x', :u)"),
                {"u": world.a},
            )


async def test_functions_use_only_the_session_user(app_sessionmaker: Sm, world: World) -> None:
    async with user_session(world.a, sessionmaker=app_sessionmaker) as s:
        mine = (await s.execute(text("SELECT group_id FROM my_group_memberships()"))).scalars()
        assert mine.all() == [world.group_a]
        assert (
            await s.execute(text("SELECT group_id FROM my_group_export()"))
        ).scalars().all() == [world.group_a]
        # The invite is for B's number.
        assert (await s.execute(text("SELECT * FROM my_phone_invites()"))).all() == []
        for call in ("phone_invite_accept(:i)", "phone_invite_decline(:i)"):
            row = (
                await s.execute(text(f"SELECT * FROM {call}"), {"i": world.phone_invite_b})  # noqa: S608
            ).one()
            assert row[0] in ("invalid", False)
    async with user_session(world.b, sessionmaker=app_sessionmaker) as s:
        assert (await s.execute(text("SELECT invite_id FROM my_phone_invites()"))).scalars().all()
    # Without a user every function is empty or refuses.
    async with app_sessionmaker() as s, s.begin():
        for query in (
            "SELECT * FROM my_group_memberships()",
            "SELECT * FROM my_phone_invites()",
            "SELECT * FROM my_group_export()",
        ):
            assert (await s.execute(text(query))).all() == []
        assert (
            await s.execute(text("SELECT * FROM invite_code_lookup(:h)"), {"h": HASH_B})
        ).all() == []
        for query, params in (
            ("SELECT outcome FROM group_create('x', 1000)", {}),
            ("SELECT outcome FROM invite_code_redeem(:h)", {"h": HASH_B}),
            ("SELECT outcome FROM phone_invite_accept(:i)", {"i": world.phone_invite_b}),
        ):
            assert (await s.execute(text(query), params)).scalar_one() == "invalid"
        assert not (
            await s.execute(text("SELECT phone_invite_decline(:i)"), {"i": world.phone_invite_b})
        ).scalar_one()


async def test_member_profiles_hold_no_private_columns(app_sessionmaker: Sm, world: World) -> None:
    async with tenant_session(world.a, world.group_a, sessionmaker=app_sessionmaker) as s:
        result = await s.execute(text("SELECT * FROM group_member_profiles()"))
        assert list(result.keys()) == ["person_id", "display_name", "avatar_key", "deleted"]
        assert len(result.all()) == 1  # members only
        # The users table itself still shows only the caller.
        assert (await s.execute(text("SELECT id FROM users"))).scalars().all() == [world.a]


async def test_tables_force_rls_and_policies(db_env: DbEnv) -> None:
    rows = await admin_query(
        db_env.admin_url,
        "SELECT relname, relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner), "
        "has_table_privilege('opendong_app', oid, 'DELETE'), "
        "has_table_privilege('opendong_app', oid, 'TRUNCATE') "
        "FROM pg_class WHERE relname IN ('groups', 'group_people', 'group_invites') "
        "AND relkind = 'r' ORDER BY relname",
    )
    assert [r[0] for r in rows] == ["group_invites", "group_people", "groups"]
    for _, enabled, forced, owner, can_delete, can_truncate in rows:
        assert enabled and forced and owner == "opendong_owner"
        assert not can_delete and not can_truncate


async def test_security_definer_functions(db_env: DbEnv) -> None:
    rows = await admin_query(
        db_env.admin_url,
        "SELECT p.proname, p.prosecdef, p.proconfig, pg_get_userbyid(p.proowner), "
        "p.proacl IS NOT NULL, "
        "ARRAY(SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE "
        "pg_get_userbyid(a.grantee)::text END FROM aclexplode(p.proacl) a ORDER BY 1), "
        "COALESCE(p.proargnames[1:p.pronargs], '{}') "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.proname = ANY(:names) ORDER BY p.proname",
        names=FUNCTIONS,
    )
    assert [r[0] for r in rows] == FUNCTIONS
    for name, secdef, config, owner, has_acl, grantees, arguments in rows:
        assert secdef, name
        assert config == ["search_path=pg_catalog, public, pg_temp"], name
        assert owner == "opendong_owner", name
        assert has_acl and grantees == ["opendong_app", "opendong_owner"], name
        # The caller is never an argument.
        assert not any("user" in a for a in arguments), name
    # No other definer function slipped in.
    ((total,),) = await admin_query(
        db_env.admin_url,
        "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.prosecdef",
    )
    # 0002, 0003, 0005, 0007, 0008, 0010, 0011, 0012, 0013, 0015, 0016 and 0018 (22 of the
    # module, 6 of the host: event_visible_to, the four chat host functions and the deletion
    # trigger function) and 0019 (7 for the app, a helper and a trigger function); that of 0017
    # is in FUNCTIONS.
    assert total == len(FUNCTIONS) + 4 + 3 + 2 + 3 + 8 + 6 + 12 + 4 + 7 + 2 + 9 + 28 + 9
