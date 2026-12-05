"""Test setup: throwaway Postgres, the two roles, migrations run as the owner role."""

import asyncio
import os
import re
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import fakeredis
import httpx
import pytest
from alembic import command
from alembic.config import Config
from argon2 import PasswordHasher
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import make_engine, make_sessionmaker
from app.events.lifecycle import system_clock
from app.main import create_app
from app.settings import Settings
from app.storage.memory import MemoryObjectStore

SERVER_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class DbEnv:
    admin_url: str
    owner_url: str
    app_url: str


def _url_for(base: str, user: str, password: str | None = None) -> str:
    url = make_url(base).set(username=user)
    if password is not None:
        url = url.set(password=password)
    return url.render_as_string(hide_password=False)


async def _admin_run(admin_url: str, statements: list[str]) -> None:
    engine = make_engine(admin_url, pooled=False)
    try:
        async with engine.begin() as conn:
            for statement in statements:
                await conn.execute(text(statement))
    finally:
        await engine.dispose()


async def _setup_roles(admin_url: str, owner_pw: str, app_pw: str) -> None:
    engine = make_engine(admin_url, pooled=False)
    try:
        async with engine.begin() as conn:
            existing = {r[0] for r in await conn.execute(text("SELECT rolname FROM pg_roles"))}
            if "opendong_owner" not in existing:
                await conn.execute(text("CREATE ROLE opendong_owner LOGIN"))
            if "opendong_app" not in existing:
                await conn.execute(text("CREATE ROLE opendong_app LOGIN"))
            for role, password in (("opendong_owner", owner_pw), ("opendong_app", app_pw)):
                # format() quotes the literal server-side; DDL cannot take bind parameters.
                ddl = await conn.execute(
                    text(
                        "SELECT format('ALTER ROLE %I PASSWORD %L NOSUPERUSER NOBYPASSRLS "
                        "NOCREATEDB NOCREATEROLE', cast(:role AS text), cast(:pw AS text))"
                    ),
                    {"role": role, "pw": password},
                )
                await conn.execute(text(ddl.scalar_one()))
    finally:
        await engine.dispose()


RESET_STATEMENTS = [
    # 0019_billing; the trigger on users goes with its function.
    "DROP FUNCTION IF EXISTS billing_user_deleted() CASCADE",
    "DROP TABLE IF EXISTS billing_intents, billing_purchase_tokens, billing_purchases, "
    "entitlement_grants CASCADE",
    "DROP FUNCTION IF EXISTS entitlement_active(uuid, text)",
    "DROP FUNCTION IF EXISTS billing_intent_create(uuid, text, bytea)",
    "DROP FUNCTION IF EXISTS billing_intent_consume(uuid, text, bytea)",
    "DROP FUNCTION IF EXISTS billing_purchase_bind(uuid, text, text, text, text, timestamptz, "
    "timestamptz)",
    "DROP FUNCTION IF EXISTS billing_purchase_list(uuid)",
    "DROP FUNCTION IF EXISTS billing_purchase_due(uuid)",
    "DROP FUNCTION IF EXISTS billing_purchase_refresh(uuid, uuid, timestamptz, text, timestamptz)",
    "DROP FUNCTION IF EXISTS billing_assert_caller(uuid, boolean)",
    "DROP FUNCTION IF EXISTS billing_assert_caller(uuid)",  # the signature before the lock flag
    # 0018_chat; the trigger on users goes with its function.
    "DROP FUNCTION IF EXISTS chat_user_deleted() CASCADE",
    "DROP TABLE IF EXISTS chat_former_senders, chat_reads, chat_hidden, chat_reactions, "
    "chat_mentions, chat_messages, chat_conversations CASCADE",
    "DROP FUNCTION IF EXISTS chat_ts(timestamptz)",
    "DROP FUNCTION IF EXISTS chat_sender_json(uuid, uuid)",
    "DROP FUNCTION IF EXISTS chat_reply_json(uuid, uuid, uuid)",
    "DROP FUNCTION IF EXISTS chat_message_json(uuid, uuid)",
    "DROP FUNCTION IF EXISTS chat_pin_json(uuid, uuid)",
    "DROP FUNCTION IF EXISTS chat_mentions_equal(uuid, jsonb)",
    "DROP FUNCTION IF EXISTS chat_open(text, uuid, text, uuid[])",
    "DROP FUNCTION IF EXISTS chat_state(text, uuid)",
    "DROP FUNCTION IF EXISTS chat_history(text, uuid, bigint, integer)",
    "DROP FUNCTION IF EXISTS chat_changes(text, uuid, bigint, integer)",
    "DROP FUNCTION IF EXISTS chat_message(text, uuid, uuid)",
    "DROP FUNCTION IF EXISTS chat_members(text, uuid)",
    "DROP FUNCTION IF EXISTS chat_summaries()",
    "DROP FUNCTION IF EXISTS chat_publish_view(text, uuid, text, uuid)",
    "DROP FUNCTION IF EXISTS chat_export()",
    "DROP FUNCTION IF EXISTS chat_send(text, uuid, uuid, text, uuid, jsonb)",
    "DROP FUNCTION IF EXISTS chat_edit(text, uuid, uuid, text, jsonb)",
    "DROP FUNCTION IF EXISTS chat_delete(text, uuid, uuid)",
    "DROP FUNCTION IF EXISTS chat_hide(text, uuid, uuid)",
    "DROP FUNCTION IF EXISTS chat_react(text, uuid, uuid, text, boolean)",
    "DROP FUNCTION IF EXISTS chat_pin(text, uuid, uuid)",
    "DROP FUNCTION IF EXISTS chat_mark_read(text, uuid, bigint)",
    "DROP FUNCTION IF EXISTS chat_access(text, uuid)",
    "DROP FUNCTION IF EXISTS chat_user_can_read(text, uuid, uuid)",
    "DROP FUNCTION IF EXISTS chat_audience(text, uuid)",
    "DROP FUNCTION IF EXISTS chat_user_name(uuid)",
    # app_can_see_event is dropped below; the wrapper calls event_visible_to without a
    # dependency, so the order does not matter.
    "DROP FUNCTION IF EXISTS event_visible_to(uuid, uuid)",
    # 0017_event_cover
    "DROP TABLE IF EXISTS event_covers CASCADE",
    "DROP FUNCTION IF EXISTS event_covers_queue_object()",
    "DROP FUNCTION IF EXISTS app_event_cards(uuid[])",
    # 0016_push
    "DROP TABLE IF EXISTS push_outbox, push_subscriptions CASCADE",
    "DROP FUNCTION IF EXISTS push_subscribe(uuid, text, text, text)",
    "DROP FUNCTION IF EXISTS push_unsubscribe(uuid)",
    "DROP FUNCTION IF EXISTS push_status(uuid)",
    "DROP FUNCTION IF EXISTS push_enqueue_event_finalized(uuid)",
    "DROP FUNCTION IF EXISTS push_enqueue_transfer(uuid)",
    "DROP FUNCTION IF EXISTS push_claim(integer, interval)",
    "DROP FUNCTION IF EXISTS push_done(uuid)",
    "DROP FUNCTION IF EXISTS push_gone(uuid)",  # an earlier draft of 0016
    "DROP FUNCTION IF EXISTS push_gone(uuid, text)",
    "DROP FUNCTION IF EXISTS push_session_revoked() CASCADE",  # its trigger is on sessions
    # 0015_transfer_receipts
    "DROP TABLE IF EXISTS transfer_receipts CASCADE",
    "DROP FUNCTION IF EXISTS transfer_receipts_stamp()",
    "DROP FUNCTION IF EXISTS transfer_receipts_queue_object()",
    "DROP FUNCTION IF EXISTS ledger_add_transfer_receipt(uuid, uuid, text, integer, integer, "
    "integer)",
    "DROP FUNCTION IF EXISTS ledger_remove_transfer_receipt(uuid, uuid)",
    # 0014_people_hardening
    "DROP FUNCTION IF EXISTS group_people_left_is_final() CASCADE",  # trigger on group_people
    # 0013_settlement_access
    "DROP FUNCTION IF EXISTS ledger_open_state_guard() CASCADE",  # its trigger is on group_people
    "DROP FUNCTION IF EXISTS ledger_adjusted_state(uuid)",
    "DROP FUNCTION IF EXISTS ledger_open_state(uuid, uuid)",
    "DROP FUNCTION IF EXISTS app_settlement_inputs()",
    "DROP FUNCTION IF EXISTS app_payee_account(uuid)",
    "DROP FUNCTION IF EXISTS app_member_open_state(uuid)",
    "DROP FUNCTION IF EXISTS my_ledger_line_export()",
    "DROP FUNCTION IF EXISTS my_transfer_export()",
    "DROP FUNCTION IF EXISTS my_debt_export()",
    # 0012_debts_payments; the functions it replaces are dropped with those of 0011.
    "DROP TABLE IF EXISTS ledger_debts CASCADE",
    "DROP FUNCTION IF EXISTS ledger_debts_guard()",
    "DROP FUNCTION IF EXISTS ledger_post_debt(uuid, uuid, uuid)",
    "DROP FUNCTION IF EXISTS ledger_create_debt(uuid, uuid, uuid, bigint, text, bytea)",
    "DROP FUNCTION IF EXISTS ledger_accept_debt(uuid)",
    "DROP FUNCTION IF EXISTS ledger_reject_debt(uuid)",
    "DROP FUNCTION IF EXISTS ledger_cancel_debt(uuid)",
    # 0011_fund
    "DROP TABLE IF EXISTS fund_custodian_offers, ledger_transfers CASCADE",
    "DROP FUNCTION IF EXISTS ledger_transfers_guard()",
    "DROP FUNCTION IF EXISTS ledger_drop_custodian_offer() CASCADE",  # its trigger is on groups
    "DROP FUNCTION IF EXISTS ledger_lock_group()",
    "DROP FUNCTION IF EXISTS ledger_check_fund(uuid, uuid)",
    "DROP FUNCTION IF EXISTS ledger_cover(uuid, uuid[], uuid, uuid)",
    "DROP FUNCTION IF EXISTS ledger_post_transfer(uuid, uuid, uuid)",
    "DROP FUNCTION IF EXISTS ledger_create_transfer(uuid, text, uuid, uuid, bigint, text, bytea)",
    "DROP FUNCTION IF EXISTS ledger_confirm_transfer(uuid)",
    "DROP FUNCTION IF EXISTS ledger_reject_transfer(uuid)",
    "DROP FUNCTION IF EXISTS ledger_cancel_transfer(uuid)",
    "DROP FUNCTION IF EXISTS ledger_offer_custodian(uuid)",
    "DROP FUNCTION IF EXISTS ledger_withdraw_custodian_offer()",
    "DROP FUNCTION IF EXISTS ledger_accept_custodian_offer()",
    "DROP FUNCTION IF EXISTS ledger_custodian_guard() CASCADE",  # its trigger is on groups
    "DROP FUNCTION IF EXISTS ledger_release_guard() CASCADE",  # on group_people
    "DROP FUNCTION IF EXISTS ledger_release_deleted_member()",
    "DROP FUNCTION IF EXISTS app_fund_overview()",
    "DROP FUNCTION IF EXISTS users_deletion_final() CASCADE",  # its trigger is on users
    # 0010_ledger
    "DROP TABLE IF EXISTS event_guest_dues, ledger_lines, ledger_entries CASCADE",
    "DROP FUNCTION IF EXISTS ledger_entries_stamp()",
    "DROP FUNCTION IF EXISTS ledger_lines_guard()",
    "DROP FUNCTION IF EXISTS ledger_append_only()",
    "DROP FUNCTION IF EXISTS ledger_entry_balanced()",
    "DROP FUNCTION IF EXISTS ledger_lock_event(uuid)",
    "DROP FUNCTION IF EXISTS ledger_write_event(uuid, uuid, uuid, jsonb, jsonb)",
    "DROP FUNCTION IF EXISTS ledger_reverse_entry(uuid, text, uuid)",
    "DROP FUNCTION IF EXISTS ledger_post_event(uuid, jsonb, jsonb)",
    "DROP FUNCTION IF EXISTS ledger_reopen_event(uuid)",
    "DROP FUNCTION IF EXISTS ledger_mark_guest_due(uuid, uuid, boolean)",
    "DROP FUNCTION IF EXISTS app_event_posted_lines(uuid)",
    "DROP TABLE IF EXISTS expense_receipts CASCADE",
    "DROP TABLE IF EXISTS expense_revisions, expense_lines, expense_payers, expenses CASCADE",
    "DROP TABLE IF EXISTS event_guests, event_attendees, events CASCADE",
    "DROP FUNCTION IF EXISTS events_ledger_posted()",  # 0010; its trigger was on events
    "DROP FUNCTION IF EXISTS app_can_see_event(uuid)",
    "DROP FUNCTION IF EXISTS events_release_left_people()",
    "DROP FUNCTION IF EXISTS events_guard()",
    "DROP FUNCTION IF EXISTS events_child_guard()",
    "DROP FUNCTION IF EXISTS events_count_open()",
    "DROP FUNCTION IF EXISTS app_event_counts(uuid[])",
    "DROP FUNCTION IF EXISTS app_current_person_id()",
    "DROP TABLE IF EXISTS group_invites, group_people, groups CASCADE",
    "DROP FUNCTION IF EXISTS app_is_group_member()",
    "DROP FUNCTION IF EXISTS group_create(text, integer)",
    "DROP FUNCTION IF EXISTS my_group_memberships()",
    "DROP FUNCTION IF EXISTS group_member_profiles()",
    "DROP FUNCTION IF EXISTS invite_code_lookup(bytea)",
    "DROP FUNCTION IF EXISTS invite_code_redeem(bytea)",
    "DROP FUNCTION IF EXISTS my_phone_invites()",
    "DROP FUNCTION IF EXISTS phone_invite_accept(uuid)",
    "DROP FUNCTION IF EXISTS phone_invite_decline(uuid)",
    "DROP FUNCTION IF EXISTS my_group_export()",
    "DROP TABLE IF EXISTS pending_object_deletes",
    "DROP FUNCTION IF EXISTS object_delete_pending(integer)",
    "DROP FUNCTION IF EXISTS object_delete_done(text)",
    "DROP FUNCTION IF EXISTS object_delete_failed(text)",
    "DROP TABLE IF EXISTS refresh_tokens, sessions, users CASCADE",
    "DROP FUNCTION IF EXISTS auth_signup(text, text, text, text)",  # earlier 0002 draft
    "DROP FUNCTION IF EXISTS auth_signup(text, text, text)",
    "DROP FUNCTION IF EXISTS auth_login_lookup(text)",
    "DROP FUNCTION IF EXISTS auth_recovery_lookup(text)",
    "DROP FUNCTION IF EXISTS auth_refresh_lookup(bytea)",
    # 0008_expenses; after the tables whose triggers use them.
    "DROP FUNCTION IF EXISTS expenses_guard()",
    "DROP FUNCTION IF EXISTS expense_children_guard()",
    "DROP FUNCTION IF EXISTS expense_commit()",
    "DROP FUNCTION IF EXISTS event_attendees_keep_payers()",
    "DROP FUNCTION IF EXISTS group_people_keep_payers()",
    "DROP FUNCTION IF EXISTS users_keep_payers()",
    "DROP FUNCTION IF EXISTS events_keep_expenses()",
    "DROP FUNCTION IF EXISTS app_expense_list_extras(uuid)",
    "DROP FUNCTION IF EXISTS my_expense_paid_export()",
    "DROP FUNCTION IF EXISTS my_expense_entry_export()",
    # 0009_expense_receipts
    "DROP FUNCTION IF EXISTS expense_receipts_stamp()",
    "DROP FUNCTION IF EXISTS expense_receipts_queue_object()",
    "DROP TABLE IF EXISTS rls_probe",
    "DROP FUNCTION IF EXISTS app_current_group_id()",
    "DROP FUNCTION IF EXISTS app_current_user_id()",
    "DROP TABLE IF EXISTS alembic_version",
    "GRANT USAGE, CREATE ON SCHEMA public TO opendong_owner",
    "GRANT USAGE ON SCHEMA public TO opendong_app",
]


def alembic_config(owner_url: str) -> Config:
    cfg = Config(str(SERVER_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(SERVER_DIR / "migrations"))
    cfg.attributes["url"] = owner_url
    return cfg


LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def destructive_guard_error(url: str, allow_destructive: bool) -> str | None:
    """Return why the tests must not run against this database, or None when it is safe.

    The test setup resets role passwords and drops objects, so it only runs against a loopback
    (or unix-socket) database whose name ends in ``_test``, unless explicitly overridden.
    Never put the password in the message.
    """
    if allow_destructive:
        return None
    parsed = make_url(url)
    host = parsed.host or str(parsed.query.get("host", ""))
    database = parsed.database or ""
    problems = []
    if not (host == "" or host.startswith("/") or host in LOOPBACK_HOSTS):
        problems.append(f"host {host!r} is not loopback or a unix socket")
    if not database.endswith("_test"):
        problems.append(f"database name {database!r} does not end with '_test'")
    if not problems:
        return None
    return (
        "Refusing to run destructive test setup: "
        + "; ".join(problems)
        + ". Use a disposable local database, or set OPENDONG_TEST_ALLOW_DESTRUCTIVE=1 "
        "(for CI service containers only)."
    )


@pytest.fixture(scope="session")
def db_env() -> DbEnv:
    admin_url = os.environ.get("OPENDONG_TEST_DATABASE_URL")
    if not admin_url:
        pytest.fail("OPENDONG_TEST_DATABASE_URL must point to a disposable test database")
    refusal = destructive_guard_error(
        admin_url, os.environ.get("OPENDONG_TEST_ALLOW_DESTRUCTIVE") == "1"
    )
    if refusal:
        pytest.exit(refusal, returncode=2)
    owner_pw, app_pw = secrets.token_hex(16), secrets.token_hex(16)
    asyncio.run(_setup_roles(admin_url, owner_pw, app_pw))
    asyncio.run(_admin_run(admin_url, RESET_STATEMENTS))
    env = DbEnv(
        admin_url=admin_url,
        owner_url=_url_for(admin_url, "opendong_owner", owner_pw),
        app_url=_url_for(admin_url, "opendong_app", app_pw),
    )
    command.upgrade(alembic_config(env.owner_url), "head")
    return env


# Superuser only: the journal of 0010 refuses TRUNCATE for every role, and so does every
# TRUNCATE that cascades to it. Replica mode skips that trigger, for test cleanup alone.
_NO_TRIGGERS = "SET LOCAL session_replication_role = replica"


async def wipe(admin_url: str, statement: str) -> None:
    """A ``TRUNCATE`` of the test setup."""
    await _admin_run(admin_url, [_NO_TRIGGERS, statement])


@pytest.fixture
def no_receipts(db_env: DbEnv) -> None:
    """For tests that downgrade: 0009 refuses while a receipt exists, 0010 while the ledger
    has a row, 0011 while the fund has one, 0012 while there is a debt and 0015 while a
    transfer has a receipt, 0017 while an event has a cover, 0018 while a chat message exists,
    0019 while a purchase exists, and earlier tests leave some."""
    asyncio.run(
        wipe(
            db_env.admin_url,
            "TRUNCATE expense_receipts, event_guest_dues, ledger_lines, ledger_entries, "
            "ledger_transfers, fund_custodian_offers, ledger_debts, transfer_receipts, "
            "event_covers, billing_intents, billing_purchase_tokens, billing_purchases, "
            "entitlement_grants, "
            "chat_former_senders, chat_reads, chat_hidden, chat_reactions, "
            "chat_mentions, chat_messages, chat_conversations",
        )
    )


@pytest.fixture
async def app_sessionmaker(db_env: DbEnv) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Sessions that connect as the non-owner application role."""
    await _admin_run(db_env.admin_url, ["DELETE FROM rls_probe"])
    engine = make_engine(db_env.app_url, pooled=False)
    try:
        yield make_sessionmaker(engine)
    finally:
        await engine.dispose()


@pytest.fixture
def ids() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """(user, group A, group B)."""
    return uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


async def admin_query(admin_url: str, sql: str, **params: object) -> list[tuple]:
    """Run SQL as the superuser (bypasses RLS) and return the rows, if any."""
    engine = make_engine(admin_url, pooled=False)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return [tuple(r) for r in result.fetchall()] if result.returns_rows else []
    finally:
        await engine.dispose()


# ---------------------------------------------------------------- auth API fixtures
PHONE = "09121234567"
PASSWORD = "correct horse battery"


def new_ed25519_pem() -> str:
    key = Ed25519PrivateKey.generate()
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


EMAIL = "ali@example.org"

# A test-only HMAC key for invite codes; set here so that no environment variable is needed.
INVITE_KEY = "test-only-invite-code-key-0123456789"

# A complete (fake) object-store configuration, for tests that start the real backends.
S3_SETTINGS = {
    "s3_endpoint_url": "http://127.0.0.1:1",
    "s3_bucket": "opendong-test",
    "s3_region": "garage",
    "s3_access_key": "test-access-key",
    "s3_secret_key": "test-secret-key",
}


@dataclass
class SentMail:
    to: str
    subject: str
    body: str
    html: str | None = None


class FakeMailer:
    """In-memory mailer: records messages; ``fail`` makes every send raise."""

    def __init__(self) -> None:
        self.sent: list[SentMail] = []
        self.fail = False

    async def send(self, to: str, subject: str, body: str, html: str | None = None) -> None:
        if self.fail:
            raise OSError("smtp down")
        self.sent.append(SentMail(to, subject, body, html))

    def to(self, address: str) -> list[SentMail]:
        return [m for m in self.sent if m.to == address]

    def last_code(self, address: str) -> str:
        """The 6-digit code of the newest mail to ``address``."""
        found = re.findall(r"(?<!\d)\d{6}(?!\d)", self.to(address)[-1].body)
        assert found, "no 6-digit code in the mail"
        return found[0]


class AuthApi:
    """An app wired to fakeredis, a fake mailer and the test database, with helpers."""

    def __init__(
        self, app, client: httpx.AsyncClient, server, redis, mailer, store, db_env: DbEnv, pem: str
    ):
        self.store: MemoryObjectStore = store
        self.app = app
        self.client = client
        self.server = server
        self.redis = redis
        self.mailer: FakeMailer = mailer
        self.db_env = db_env
        self.pem = pem

    def device(self, device_id: str | None = None, name: str = "Pixel") -> dict:
        return {"device_id": device_id or str(uuid.uuid4()), "name": name, "platform": "android"}

    async def signup(
        self, phone: str = PHONE, password: str = PASSWORD, name: str = "Ali", device=None
    ) -> httpx.Response:
        return await self.client.post(
            "/v1/auth/signup",
            json={
                "phone": phone,
                "password": password,
                "display_name": name,
                "device": device or self.device(),
            },
        )

    async def login(
        self, phone: str = PHONE, password: str = PASSWORD, device=None, **kw
    ) -> httpx.Response:
        return await self.client.post(
            "/v1/auth/login",
            json={"phone": phone, "password": password, "device": device or self.device()},
            **kw,
        )

    async def refresh(self, token: str, device_id: str) -> httpx.Response:
        return await self.client.post(
            "/v1/auth/refresh", json={"refresh_token": token, "device_id": device_id}
        )

    async def recover_request(self, phone: str = PHONE) -> httpx.Response:
        return await self.client.post("/v1/auth/recover/request", json={"phone": phone})

    async def recover(self, code: str, new_password: str, phone: str = PHONE, device=None):
        return await self.client.post(
            "/v1/auth/recover",
            json={
                "phone": phone,
                "code": code,
                "new_password": new_password,
                "device": device or self.device(),
            },
        )

    async def set_email(self, tokens: dict, email: str = EMAIL, **extra) -> httpx.Response:
        """Sends ``PASSWORD`` as current_password; pass ``current_password=None`` to omit it."""
        body = {"email": email, "current_password": PASSWORD, **extra}
        return await self.client.put(
            "/v1/me/email",
            json={k: v for k, v in body.items() if v is not None},
            headers=self.bearer(tokens),
        )

    async def verify_email_code(self, tokens: dict, code: str) -> httpx.Response:
        return await self.client.post(
            "/v1/me/email/verify", json={"code": code}, headers=self.bearer(tokens)
        )

    async def verify_email(self, tokens: dict, email: str = EMAIL) -> httpx.Response:
        """Set ``email`` and confirm it with the code the fake mailer received."""
        assert (await self.set_email(tokens, email)).status_code == 202
        return await self.verify_email_code(tokens, self.mailer.last_code(email))

    async def verified_account(
        self, phone: str = PHONE, email: str = EMAIL, device=None
    ) -> tuple[dict, str]:
        """Sign up, verify an email; returns (tokens, device_id)."""
        device = device or self.device()
        tokens = (await self.signup(phone=phone, device=device)).json()["tokens"]
        assert (await self.verify_email(tokens, email)).status_code == 200
        return tokens, device["device_id"]

    @staticmethod
    def bearer(tokens: dict) -> dict:
        return {"Authorization": f"Bearer {tokens['access_token']}"}

    async def sql(self, sql: str, **params: object) -> list[tuple]:
        return await admin_query(self.db_env.admin_url, sql, **params)


# Cheap Argon2 parameters keep the suite fast; the production profile has its own test.
TEST_HASHER = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)


@pytest.fixture
def jwt_pem() -> str:
    return new_ed25519_pem()


@pytest.fixture
async def make_api(db_env: DbEnv, jwt_pem: str):
    """Factory for an AuthApi; extra Settings fields and the client address are arguments."""
    await wipe(
        db_env.admin_url,
        "TRUNCATE refresh_tokens, sessions, users, pending_object_deletes CASCADE",
    )
    opened: list = []

    async def factory(
        *,
        client_addr=("203.0.113.9", 5000),
        pem=None,
        hasher=TEST_HASHER,
        balance_guard=None,
        clock=system_clock,
        push_transport=None,
        **extra,
    ):
        store = MemoryObjectStore()
        server = fakeredis.FakeServer()
        redis = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
        mailer = FakeMailer()
        settings = Settings(
            database_url=db_env.app_url,
            jwt_private_key=pem or jwt_pem,
            redis_url="redis://localhost:6379/0",
            mail_backend="console",
            **({"invite_code_key": INVITE_KEY} | extra),
        )
        app = create_app(
            settings,
            redis_client=redis,
            hasher=hasher,
            mailer=mailer,
            store=store,
            balance_guard=balance_guard,
            clock=clock,
            push_transport=push_transport,
            # Tests run the rounds of the sender themselves.
            push_interval=3600,
        )
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=client_addr),
            base_url="http://localhost",
        )
        opened.append((lifespan, client, redis))
        return AuthApi(app, client, server, redis, mailer, store, db_env, pem or jwt_pem)

    yield factory
    for lifespan, client, redis in opened:
        await client.aclose()
        await lifespan.__aexit__(None, None, None)
        await redis.aclose()


@pytest.fixture
async def api(make_api) -> AuthApi:
    return await make_api()
