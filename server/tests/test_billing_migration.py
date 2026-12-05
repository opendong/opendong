"""0019_billing as a migration: the downgrade restores 0018 exactly, refuses while a purchase
exists (and changes nothing), and the upgrade can run again."""

import asyncio

import pytest
from alembic import command
from sqlalchemy.exc import DBAPIError

from tests.conftest import DbEnv, admin_query, alembic_config
from tests.test_migrations import _schema

BEFORE = "0018_chat"
TABLES = [
    ("billing_intents",),
    ("billing_purchase_tokens",),
    ("billing_purchases",),
    ("entitlement_grants",),
]
FUNCTIONS = [
    ("billing_assert_caller",),
    ("billing_intent_consume",),
    ("billing_intent_create",),
    ("billing_purchase_bind",),
    ("billing_purchase_due",),
    ("billing_purchase_list",),
    ("billing_purchase_refresh",),
    ("billing_user_deleted",),
    ("entitlement_active",),
]


def _tables(url: str) -> list[tuple]:
    return asyncio.run(
        admin_query(
            url,
            "SELECT relname FROM pg_class WHERE relkind = 'r' "
            "AND relname IN ('billing_intents', 'billing_purchases', 'billing_purchase_tokens', "
            "'entitlement_grants') "
            "ORDER BY 1",
        )
    )


def _functions(url: str) -> list[tuple]:
    return asyncio.run(
        admin_query(
            url,
            "SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'public' AND (p.proname LIKE 'billing\\_%' "
            "OR p.proname = 'entitlement_active') ORDER BY 1",
        )
    )


def _trigger(url: str) -> list[tuple]:
    return asyncio.run(
        admin_query(url, "SELECT tgname FROM pg_trigger WHERE tgname = 'users_billing_deleted'")
    )


@pytest.mark.usefixtures("no_receipts")
def test_billing_downgrade_then_upgrade(db_env: DbEnv) -> None:
    cfg = alembic_config(db_env.owner_url)
    url = db_env.admin_url
    command.downgrade(cfg, BEFORE)
    before = _schema(url)
    assert _tables(url) == [] and _functions(url) == [] and _trigger(url) == []
    command.upgrade(cfg, "0019_billing")
    after = _schema(url)
    for part in ("functions", "triggers", "policies", "indexes", "constraints"):
        assert after[part] != before[part], part
    # Nothing is granted on a table or a column: the application has no direct access.
    for part in ("table_grants", "column_grants"):
        assert after[part] == before[part], part
    assert _tables(url) == TABLES
    assert _functions(url) == FUNCTIONS
    assert _trigger(url) == [("users_billing_deleted",)]
    for _ in range(2):
        command.downgrade(cfg, BEFORE)
        assert _schema(url) == before
        assert _tables(url) == [] and _functions(url) == [] and _trigger(url) == []
        command.upgrade(cfg, "0019_billing")
        assert _schema(url) == after
    command.upgrade(cfg, "head")


_USER = (
    "INSERT INTO users (id, phone_e164, password_hash, display_name) "
    "VALUES ('00000000-0000-4000-8000-0000000000b1', '+989129990001', 'x', 'Bill')"
)


@pytest.mark.usefixtures("no_receipts")
def test_the_downgrade_refuses_while_a_purchase_exists(db_env: DbEnv) -> None:
    url = db_env.admin_url
    asyncio.run(admin_query(url, "DELETE FROM users WHERE phone_e164 = '+989129990001'"))
    asyncio.run(admin_query(url, _USER))
    asyncio.run(
        admin_query(
            url,
            "INSERT INTO billing_purchases (user_id, sku, kind, purchase_token) "
            "VALUES ('00000000-0000-4000-8000-0000000000b1', 'chat_unlock', 'chat', 'tok-secret')",
        )
    )
    try:
        schema = _schema(url)
        with pytest.raises(DBAPIError) as excinfo:
            command.downgrade(alembic_config(db_env.owner_url), BEFORE)
        message = str(excinfo.value)
        assert "cannot downgrade 0019_billing" in message
        assert "Nothing was changed" in message
        assert "tok-secret" not in message
        assert _schema(url) == schema
        assert asyncio.run(admin_query(url, "SELECT count(*) FROM billing_purchases")) == [(1,)]
        assert asyncio.run(admin_query(url, "SELECT version_num FROM alembic_version")) == [
            ("0019_billing",)
        ]
    finally:
        asyncio.run(admin_query(url, "DELETE FROM users WHERE phone_e164 = '+989129990001'"))
    assert asyncio.run(admin_query(url, "SELECT count(*) FROM billing_purchases")) == [(0,)]


_GRANT = (
    "INSERT INTO entitlement_grants (kind, user_id, reason, granted_by, valid_until, revoked_at) "
    "VALUES ('chat', '00000000-0000-4000-8000-0000000000b1', 'team', 'cli', {until}, {revoked})"
)


@pytest.mark.usefixtures("no_receipts")
def test_the_downgrade_refuses_while_a_grant_is_live(db_env: DbEnv) -> None:
    url = db_env.admin_url
    cfg = alembic_config(db_env.owner_url)
    asyncio.run(admin_query(url, "DELETE FROM users WHERE phone_e164 = '+989129990001'"))
    asyncio.run(admin_query(url, _USER))
    try:
        # Without an end, and with an end in the future: both are live.
        for until in ("NULL", "now() + interval '1 day'"):
            asyncio.run(admin_query(url, "DELETE FROM entitlement_grants"))
            asyncio.run(admin_query(url, _GRANT.format(until=until, revoked="NULL")))
            schema = _schema(url)
            with pytest.raises(DBAPIError) as excinfo:
                command.downgrade(cfg, BEFORE)
            assert "cannot downgrade 0019_billing" in str(excinfo.value), until
            assert "Nothing was changed" in str(excinfo.value), until
            assert _schema(url) == schema
            assert asyncio.run(admin_query(url, "SELECT version_num FROM alembic_version")) == [
                ("0019_billing",)
            ]
        # A revoked grant and an expired one do not block it.
        asyncio.run(admin_query(url, "DELETE FROM entitlement_grants"))
        asyncio.run(admin_query(url, _GRANT.format(until="NULL", revoked="now()")))
        asyncio.run(
            admin_query(url, _GRANT.format(until="now() - interval '1 day'", revoked="NULL"))
        )
        command.downgrade(cfg, BEFORE)
        assert _tables(url) == []
        command.upgrade(cfg, "head")
        assert _tables(url) == TABLES
    finally:
        asyncio.run(admin_query(url, "DELETE FROM users WHERE phone_e164 = '+989129990001'"))


@pytest.mark.usefixtures("no_receipts")
def test_intents_alone_do_not_block_the_downgrade(db_env: DbEnv) -> None:
    url = db_env.admin_url
    cfg = alembic_config(db_env.owner_url)
    asyncio.run(admin_query(url, "DELETE FROM users WHERE phone_e164 = '+989129990001'"))
    asyncio.run(admin_query(url, _USER))
    asyncio.run(
        admin_query(
            url,
            "INSERT INTO billing_intents (user_id, sku, payload_hash) VALUES "
            "('00000000-0000-4000-8000-0000000000b1', 'chat_unlock', "
            "decode(repeat('ab', 32), 'hex'))",
        )
    )
    command.downgrade(cfg, BEFORE)
    assert _tables(url) == []
    command.upgrade(cfg, "head")
    assert _tables(url) == TABLES
    asyncio.run(admin_query(url, "DELETE FROM users WHERE phone_e164 = '+989129990001'"))
