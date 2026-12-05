"""0018_chat as a migration: the downgrade restores 0017 exactly (also the body of
``app_can_see_event``), refuses while a message exists, and the upgrade can run again."""

import asyncio

import pytest
from alembic import command
from sqlalchemy.exc import DBAPIError

from tests.chat_helpers import clean_chat, open_chat, world  # noqa: F401
from tests.conftest import DbEnv, admin_query, alembic_config
from tests.events_helpers import World
from tests.test_migrations import _schema

BEFORE = "0017_event_cover"
TABLES = [
    ("chat_conversations",),
    ("chat_former_senders",),
    ("chat_hidden",),
    ("chat_mentions",),
    ("chat_messages",),
    ("chat_reactions",),
    ("chat_reads",),
]


def _tables(url: str) -> list[tuple]:
    return asyncio.run(
        admin_query(
            url,
            "SELECT relname FROM pg_class WHERE relkind = 'r' AND relname LIKE 'chat\\_%' "
            "ORDER BY 1",
        )
    )


def _chat_functions(url: str) -> int:
    ((count,),) = asyncio.run(
        admin_query(
            url,
            "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'public' AND (p.proname LIKE 'chat\\_%' "
            "OR p.proname = 'event_visible_to')",
        )
    )
    return count


@pytest.mark.usefixtures("no_receipts")
def test_chat_downgrade_then_upgrade(db_env: DbEnv) -> None:
    cfg = alembic_config(db_env.owner_url)
    url = db_env.admin_url
    # Everything up to 0017 built again: what the downgrade of 0018 has to restore.
    command.downgrade(cfg, "0003_profile")
    command.upgrade(cfg, BEFORE)
    before = _schema(url)
    assert _tables(url) == [] and _chat_functions(url) == 0
    command.upgrade(cfg, "0018_chat")
    after = _schema(url)
    for part in ("functions", "triggers", "policies", "indexes", "constraints"):
        assert after[part] != before[part], part
    # Nothing is granted on a table or a column.
    for part in ("table_grants", "column_grants"):
        assert after[part] == before[part], part
    assert _tables(url) == TABLES
    assert _chat_functions(url) == 28  # 22 of the module, 5 chat host functions, event_visible_to
    for _ in range(2):
        command.downgrade(cfg, BEFORE)
        # The schema is the one of 0017, which includes the exact body of app_can_see_event.
        assert _schema(url) == before
        assert _tables(url) == [] and _chat_functions(url) == 0
        command.upgrade(cfg, "0018_chat")
        assert _schema(url) == after
    command.upgrade(cfg, "head")


async def test_the_downgrade_refuses_while_a_message_exists(world: World, db_env: DbEnv) -> None:
    chat = await open_chat(world)
    await chat.say(world.alice, "I must not be lost")
    schema = await asyncio.to_thread(_schema, db_env.admin_url)
    with pytest.raises(DBAPIError) as excinfo:
        await asyncio.to_thread(command.downgrade, alembic_config(db_env.owner_url), BEFORE)
    assert "cannot downgrade 0018_chat" in str(excinfo.value)
    assert "Nothing was changed" in str(excinfo.value)
    assert "I must not be lost" not in str(excinfo.value)
    assert await asyncio.to_thread(_schema, db_env.admin_url) == schema
    assert await admin_query(db_env.admin_url, "SELECT count(*) FROM chat_messages") == [(1,)]
    # The head: the refusal also rolls back the downgrade of the later, empty migration.
    assert await admin_query(db_env.admin_url, "SELECT version_num FROM alembic_version") == [
        ("0019_billing",)
    ]
