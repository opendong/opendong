"""The Bazaar API client, the SKU table, the billing settings and the startup check (DONG-105).

No network: every call goes through httpx.MockTransport.
"""

import asyncio
import logging
import os
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.auth.setup import StartupConfigError
from app.billing import bazaar, skus
from app.billing.bazaar import (
    BazaarClient,
    BazaarFeatureDisabled,
    BazaarRejected,
    BazaarUnavailable,
)
from app.billing.setup import check_billing
from app.main import create_app
from app.settings import Settings

API_TOKEN = "api-token-SECRET-1234"
PURCHASE = "purchase-token-SECRET-5678"
LINKED = "linked-token-SECRET-9012"
BASE = "https://bazaar.test/devapi/v2/api"
PACKAGE = "io.github.opendong.dongino"
SECRETS = (API_TOKEN, PURCHASE, LINKED)

Handler = Callable[[httpx.Request], httpx.Response]


def make_client(
    handler: Handler, base: str = BASE, **kwargs: object
) -> tuple[BazaarClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = BazaarClient(
        base, API_TOKEN, PACKAGE, transport=httpx.MockTransport(wrapped), **kwargs
    )
    return client, seen


def reply(status: int, body: object) -> Handler:
    return lambda request: httpx.Response(status, json=body)


INAPP = {
    "consumptionState": 0,
    "purchaseState": 0,
    "kind": "androidpublisher#inappPurchase",
    "developerPayload": "payload-1",
    "purchaseTime": 1_765_000_000_000,
}
SUBSCRIPTION = {
    "kind": "androidpublisher#subscriptionPurchase",
    "initiationTimestampMsec": 1_765_000_000_000,
    "validUntilTimestampMsec": 1_767_592_000_000,
    "autoRenewing": True,
    "linkedSubscriptionToken": LINKED,
}


def assert_no_secrets(*texts: str) -> None:
    for text in texts:
        for secret in SECRETS:
            assert secret not in text


def error_text(exc: BaseException) -> str:
    return "\n".join(
        (str(exc), repr(exc), "".join(traceback.format_exception(exc)), repr(exc.args))
    )


# --- requests -------------------------------------------------------------------------------


async def test_validate_inapp_request_and_result() -> None:
    client, seen = make_client(reply(200, INAPP))
    result = await client.validate_inapp("chat_unlock", PURCHASE)
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert str(request.url) == f"{BASE}/validate/{PACKAGE}/inapp/chat_unlock/purchases/{PURCHASE}/"
    assert result.purchase_state == 0 and result.is_valid and not result.is_refunded
    assert result.purchased_at == datetime.fromtimestamp(1_765_000_000, tz=UTC)
    assert result.developer_payload == "payload-1"


async def test_get_subscription_request_and_result() -> None:
    client, seen = make_client(reply(200, SUBSCRIPTION))
    result = await client.get_subscription("media_30d", PURCHASE)
    assert str(seen[0].url) == (
        f"{BASE}/applications/{PACKAGE}/subscriptions/media_30d/purchases/{PURCHASE}/"
    )
    assert result.valid_until == datetime.fromtimestamp(1_767_592_000, tz=UTC)
    assert result.started_at == datetime.fromtimestamp(1_765_000_000, tz=UTC)
    assert result.auto_renewing is True
    assert result.linked_token == LINKED


async def test_get_subscription_without_linked_token() -> None:
    body = {k: v for k, v in SUBSCRIPTION.items() if k != "linkedSubscriptionToken"}
    client, _ = make_client(reply(200, body))
    assert (await client.get_subscription("media_30d", PURCHASE)).linked_token is None


async def test_active_subscriptions_request_and_result() -> None:
    body = {"subscriptions": [{**SUBSCRIPTION, "sku": "media_90d"}]}
    client, seen = make_client(reply(200, body), use_active_subscriptions=True)
    result = await client.get_active_subscriptions(PURCHASE)
    assert str(seen[0].url) == f"{BASE}/applications/{PACKAGE}/active-subscriptions/{PURCHASE}/"
    assert [r.sku for r in result] == ["media_90d"]
    assert result[0].auto_renewing and result[0].linked_token == LINKED


async def test_active_subscriptions_empty_list() -> None:
    client, _ = make_client(reply(200, {"subscriptions": []}), use_active_subscriptions=True)
    assert await client.get_active_subscriptions(PURCHASE) == []


async def test_active_subscriptions_off_by_default_and_makes_no_call() -> None:
    client, seen = make_client(reply(200, {"subscriptions": []}))
    with pytest.raises(BazaarFeatureDisabled):
        await client.get_active_subscriptions(PURCHASE)
    assert seen == []


async def test_header_name_and_value_exact() -> None:
    client, seen = make_client(reply(200, INAPP))
    await client.validate_inapp("chat_unlock", PURCHASE)
    raw = dict(seen[0].headers.raw)
    assert raw[b"CAFEBAZAAR-PISHKHAN-API-SECRET"] == API_TOKEN.encode()
    assert bazaar.AUTH_HEADER == "CAFEBAZAAR-PISHKHAN-API-SECRET"
    assert b"authorization" not in {k.lower() for k in raw}


async def test_base_url_trailing_slash_and_path_quoting() -> None:
    client, seen = make_client(reply(200, INAPP), base=BASE + "/")
    await client.validate_inapp("chat_unlock", "a/b?c#d")
    assert str(seen[0].url) == (
        f"{BASE}/validate/{PACKAGE}/inapp/chat_unlock/purchases/a%2Fb%3Fc%23d/"
    )


async def test_empty_purchase_token_is_refused_before_any_call() -> None:
    client, seen = make_client(reply(200, INAPP))
    with pytest.raises(ValueError):
        await client.validate_inapp("chat_unlock", "")
    assert seen == []


def test_constructor_refuses_bad_token_without_echoing_it() -> None:
    for bad in ("", "has space", "line\nbreak", "ünïcode"):
        with pytest.raises(ValueError) as caught:
            BazaarClient(BASE, bad, PACKAGE)
        assert bad not in error_text(caught.value) or bad == ""


def test_repr_hides_the_token() -> None:
    client, _ = make_client(reply(200, INAPP))
    assert_no_secrets(repr(client), str(vars(client)))
    assert_no_secrets(
        repr(bazaar.SubscriptionResult(datetime.now(UTC), True, LINKED, datetime.now(UTC)))
    )


# --- results --------------------------------------------------------------------------------


async def test_refunded_state() -> None:
    client, _ = make_client(reply(200, {**INAPP, "purchaseState": 1}))
    result = await client.validate_inapp("chat_unlock", PURCHASE)
    assert result.purchase_state == 1 and result.is_refunded and not result.is_valid


async def test_unknown_purchase_state_is_not_valid() -> None:
    client, _ = make_client(reply(200, {**INAPP, "purchaseState": 7}))
    result = await client.validate_inapp("chat_unlock", PURCHASE)
    assert not result.is_valid and not result.is_refunded


async def test_missing_developer_payload_is_none() -> None:
    body = {k: v for k, v in INAPP.items() if k != "developerPayload"}
    client, _ = make_client(reply(200, body))
    assert (await client.validate_inapp("chat_unlock", PURCHASE)).developer_payload is None


# --- failures -------------------------------------------------------------------------------


async def test_404_not_found_is_rejected_with_code() -> None:
    body = {"error": "not_found", "error_description": f"no purchase {PURCHASE}"}
    client, _ = make_client(reply(404, body))
    with pytest.raises(BazaarRejected) as caught:
        await client.validate_inapp("chat_unlock", PURCHASE)
    assert caught.value.code == "not_found" and caught.value.status == 404
    assert_no_secrets(error_text(caught.value))


async def test_other_4xx_is_rejected_and_odd_code_is_replaced() -> None:
    client, _ = make_client(reply(400, {"error": f"bad {PURCHASE}", "error_description": "x"}))
    with pytest.raises(BazaarRejected) as caught:
        await client.get_subscription("media_30d", PURCHASE)
    assert caught.value.code == "http_400"
    assert_no_secrets(error_text(caught.value))


async def test_4xx_without_json_body_is_rejected() -> None:
    client, _ = make_client(lambda request: httpx.Response(403, text="<html>no</html>"))
    with pytest.raises(BazaarRejected) as caught:
        await client.validate_inapp("chat_unlock", PURCHASE)
    assert caught.value.code == "http_403"


async def test_refused_api_token_is_logged_as_error(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    client, _ = make_client(reply(401, {"error": "invalid_credentials"}))
    with pytest.raises(BazaarRejected):
        await client.validate_inapp("chat_unlock", PURCHASE)
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    assert_no_secrets(caplog.text)


@pytest.mark.parametrize("status", [500, 502, 503, 408, 429, 302])
async def test_5xx_and_transient_statuses_are_unavailable(status: int) -> None:
    client, _ = make_client(reply(status, {"error": "server_error"}))
    with pytest.raises(BazaarUnavailable) as caught:
        await client.validate_inapp("chat_unlock", PURCHASE)
    assert not isinstance(caught.value, BazaarRejected)
    assert_no_secrets(error_text(caught.value))


def _raises(exc: Exception) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ReadTimeout("timed out"),
        httpx.ConnectTimeout("timed out"),
        httpx.ConnectError(f"cannot connect for {PURCHASE}"),
        httpx.RemoteProtocolError(f"protocol {API_TOKEN}"),
        OSError(f"socket {PURCHASE}"),
    ],
)
async def test_network_errors_are_unavailable(
    exc: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client, seen = make_client(_raises(exc))
    with pytest.raises(BazaarUnavailable) as caught:
        await client.get_subscription("media_30d", PURCHASE)
    assert len(seen) == 1  # no retry inside a call
    assert_no_secrets(error_text(caught.value), caplog.text)


async def test_slow_answer_times_out() -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=INAPP)

    client = BazaarClient(
        BASE, API_TOKEN, PACKAGE, transport=httpx.MockTransport(slow), timeout=0.05
    )
    with pytest.raises(BazaarUnavailable) as caught:
        await client.validate_inapp("chat_unlock", PURCHASE)
    assert_no_secrets(error_text(caught.value))


def test_default_timeout_is_ten_seconds() -> None:
    assert bazaar.TIMEOUT_SECONDS == 10.0
    assert BazaarClient(BASE, API_TOKEN, PACKAGE)._timeout == 10.0  # noqa: SLF001


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"{not json"),
        httpx.Response(200, content=b""),
        httpx.Response(200, content=b"\xff\xfe"),
        httpx.Response(200, json=["a list"]),
        httpx.Response(200, json=None),
        httpx.Response(200, json={}),
        httpx.Response(200, json={**INAPP, "purchaseState": "0"}),
        httpx.Response(200, json={**INAPP, "purchaseState": True}),
        httpx.Response(200, json={**INAPP, "purchaseTime": "soon"}),
        httpx.Response(200, json={**INAPP, "purchaseTime": 10**30}),
        httpx.Response(200, json={**INAPP, "developerPayload": 5}),
    ],
)
async def test_malformed_inapp_answer_is_unavailable(
    response: httpx.Response, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client, _ = make_client(lambda request: response)
    with pytest.raises(BazaarUnavailable):
        await client.validate_inapp("chat_unlock", PURCHASE)
    assert_no_secrets(caplog.text)


@pytest.mark.parametrize(
    "body",
    [
        {**SUBSCRIPTION, "autoRenewing": "yes"},
        {**SUBSCRIPTION, "validUntilTimestampMsec": None},
        {**SUBSCRIPTION, "initiationTimestampMsec": 1.5},
        {**SUBSCRIPTION, "linkedSubscriptionToken": 12},
        {"kind": "x"},
    ],
)
async def test_malformed_subscription_answer_is_unavailable(body: dict) -> None:
    client, _ = make_client(reply(200, body))
    with pytest.raises(BazaarUnavailable):
        await client.get_subscription("media_30d", PURCHASE)


@pytest.mark.parametrize(
    "body",
    [
        {"subscriptions": "x"},
        {"nothing": []},
        {"subscriptions": [{**SUBSCRIPTION}]},  # no sku
        {"subscriptions": ["x"]},
        {"subscriptions": [{**SUBSCRIPTION, "sku": "media_30d", "autoRenewing": 1}]},
    ],
)
async def test_malformed_active_subscriptions_answer_is_unavailable(body: dict) -> None:
    client, _ = make_client(reply(200, body), use_active_subscriptions=True)
    with pytest.raises(BazaarUnavailable):
        await client.get_active_subscriptions(PURCHASE)


async def test_oversized_answer_is_unavailable() -> None:
    client, _ = make_client(
        lambda request: httpx.Response(200, content=b" " * (bazaar.MAX_BODY_BYTES + 1))
    )
    with pytest.raises(BazaarUnavailable):
        await client.validate_inapp("chat_unlock", PURCHASE)


async def test_no_secret_in_any_log_line_on_success_or_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    for status, body in ((200, INAPP), (404, {"error": "not_found"}), (500, {})):
        client, _ = make_client(reply(status, body))
        try:
            await client.validate_inapp("chat_unlock", PURCHASE)
        except (BazaarUnavailable, BazaarRejected):
            pass
    assert caplog.records
    assert_no_secrets(caplog.text)


# --- SKU table ------------------------------------------------------------------------------


def test_sku_table() -> None:
    chat = skus.sku_info("chat_unlock")
    assert (chat.kind, chat.type, chat.days) == (
        skus.EntitlementKind.CHAT,
        skus.SkuType.ONE_TIME,
        None,
    )
    for sku, days in (
        ("media_30d", 30),
        ("media_90d", 90),
        ("media_180d", 180),
        ("media_365d", 365),
    ):
        info = skus.sku_info(sku)
        assert (info.sku, info.kind, info.type, info.days) == (
            sku,
            skus.EntitlementKind.MEDIA,
            skus.SkuType.SUBSCRIPTION,
            days,
        )
    assert len(skus.all_skus()) == 5


@pytest.mark.parametrize("sku", ["", "media_7d", "CHAT_UNLOCK", "chat_unlock ", "x" * 500])
def test_unknown_sku_raises_without_echo(sku: str) -> None:
    with pytest.raises(skus.UnknownSku) as caught:
        skus.sku_info(sku)
    assert sku not in str(caught.value) or sku == ""


# --- settings and the startup check ---------------------------------------------------------


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("OPENDONG_"):
            monkeypatch.delenv(name)


def settings_for(**values: object) -> Settings:
    return Settings(database_url="postgresql+asyncpg://u:p@127.0.0.1:1/x", **values)  # type: ignore[arg-type]


def test_settings_defaults(clean_env: None) -> None:
    s = settings_for()
    assert s.bazaar_package_name == "io.github.opendong.dongino"
    assert s.bazaar_base_url == "https://pardakht.cafebazaar.ir/devapi/v2/api"
    assert s.bazaar_api_token_file is None
    assert s.entitlement_enforced is False
    assert s.billing_delete_enabled is False
    assert s.bazaar_use_active_subscriptions is False
    assert s.billing_configured is False
    assert s.read_bazaar_token() is None
    assert bazaar.DEFAULT_BASE_URL == s.bazaar_base_url
    assert bazaar.DEFAULT_PACKAGE_NAME == s.bazaar_package_name


def test_settings_from_environment(
    clean_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token_file = tmp_path / "bazaar_token"
    token_file.write_text(f"{API_TOKEN}\n")
    monkeypatch.setenv("OPENDONG_DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:1/x")
    monkeypatch.setenv("OPENDONG_BAZAAR_API_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("OPENDONG_ENTITLEMENT_ENFORCED", "true")
    monkeypatch.setenv("OPENDONG_BILLING_DELETE_ENABLED", "1")
    monkeypatch.setenv("OPENDONG_BAZAAR_USE_ACTIVE_SUBSCRIPTIONS", "true")
    monkeypatch.setenv("OPENDONG_BAZAAR_PACKAGE_NAME", "com.example.app")
    s = Settings()
    assert s.billing_configured
    token = s.read_bazaar_token()
    assert token is not None and token.get_secret_value() == API_TOKEN
    assert API_TOKEN not in repr(s)
    assert s.entitlement_enforced and s.billing_delete_enabled and s.bazaar_use_active_subscriptions
    assert s.bazaar_package_name == "com.example.app"


def test_billing_not_configured_when_file_is_missing_or_empty(
    clean_env: None, tmp_path: Path
) -> None:
    assert not settings_for(bazaar_api_token_file=tmp_path / "absent").billing_configured
    empty = tmp_path / "empty"
    empty.write_text("")
    s = settings_for(bazaar_api_token_file=empty)
    assert not s.billing_configured and s.read_bazaar_token() is None
    assert not settings_for(bazaar_api_token_file=tmp_path).billing_configured  # a directory


async def test_client_from_settings(clean_env: None, tmp_path: Path) -> None:
    token_file = tmp_path / "t"
    token_file.write_text(API_TOKEN)
    s = settings_for(bazaar_api_token_file=token_file, bazaar_base_url=BASE)
    seen: list[httpx.Request] = []
    client = BazaarClient.from_settings(
        s,
        transport=httpx.MockTransport(
            lambda request: (seen.append(request), httpx.Response(200, json=INAPP))[1]
        ),
    )
    await client.validate_inapp("chat_unlock", PURCHASE)
    assert dict(seen[0].headers.raw)[b"CAFEBAZAAR-PISHKHAN-API-SECRET"] == API_TOKEN.encode()
    with pytest.raises(ValueError):
        BazaarClient.from_settings(settings_for())


def test_startup_refuses_enforcement_without_billing(
    clean_env: None, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for token_file in (None, tmp_path / "absent"):
        caplog.clear()
        with pytest.raises(StartupConfigError), caplog.at_level(logging.ERROR):
            check_billing(settings_for(entitlement_enforced=True, bazaar_api_token_file=token_file))
        assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_startup_allows_the_normal_states(clean_env: None, tmp_path: Path) -> None:
    check_billing(settings_for())  # self-hosted: nothing configured, nothing enforced
    token_file = tmp_path / "t"
    token_file.write_text(API_TOKEN)
    check_billing(settings_for(bazaar_api_token_file=token_file))
    check_billing(settings_for(bazaar_api_token_file=token_file, entitlement_enforced=True))


def test_startup_refuses_a_bad_token_file_without_echoing_it(
    clean_env: None, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    token_file = tmp_path / "t"
    token_file.write_text("two words\nSECRET")
    with pytest.raises(StartupConfigError) as caught, caplog.at_level(logging.DEBUG):
        check_billing(settings_for(bazaar_api_token_file=token_file))
    assert "SECRET" not in error_text(caught.value) + caplog.text


def test_startup_refuses_plain_http_base_url_outside_debug(clean_env: None, tmp_path: Path) -> None:
    token_file = tmp_path / "t"
    token_file.write_text(API_TOKEN)
    with pytest.raises(StartupConfigError):
        check_billing(
            settings_for(bazaar_api_token_file=token_file, bazaar_base_url="http://x.test")
        )
    check_billing(
        settings_for(bazaar_api_token_file=token_file, bazaar_base_url="http://x.test", debug=True)
    )


async def test_app_lifespan_refuses_to_start(clean_env: None) -> None:
    """The check is wired into the application: no database is reached before it fails."""
    app = create_app(settings_for(entitlement_enforced=True))
    with pytest.raises(StartupConfigError):
        async with app.router.lifespan_context(app):
            pytest.fail("the app must not start")
