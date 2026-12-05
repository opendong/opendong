"""The Cafe Bazaar developer API client (ADR-0011, "Purchase flow", open question 4).

Authentication is one per-app token in the header ``CAFEBAZAAR-PISHKHAN-API-SECRET`` (no OAuth).

**Retry policy for the caller.** The client makes one attempt per call and never retries. Every
failure is one of two classes:

* ``BazaarUnavailable``: the network failed, the call timed out (10 s), Bazaar answered 5xx, 408
  or 429, or the answer was not the JSON we expect. Nothing is known about the purchase, so the
  caller may try again later and must keep the last known state (ADR-0011, "Keeping state fresh").
* ``BazaarRejected(code)``: Bazaar answered another 4xx (``not_found`` for a token it does not
  know). Retrying the same call gives the same answer; the caller refuses the request. A 401 or
  403 means our own token is wrong; it is logged as an error for the operator and also rejected.

**Secrets.** Neither the API token nor a purchase token is ever put into an exception message or a
log line. Requests go through an httpx *transport*, not a client, because the client logs every
request URL (and a purchase token is part of the path). Log lines carry the operation name, the
status and the exception class, nothing else. No redirect is followed, no proxy or netrc of the
environment is read.
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
from pydantic import SecretStr

if TYPE_CHECKING:
    from app.settings import Settings

logger = logging.getLogger("opendong.billing.bazaar")

DEFAULT_BASE_URL = "https://pardakht.cafebazaar.ir/devapi/v2/api"
DEFAULT_PACKAGE_NAME = "io.github.opendong.dongino"
AUTH_HEADER = "CAFEBAZAAR-PISHKHAN-API-SECRET"
TIMEOUT_SECONDS = 10.0
CONNECT_TIMEOUT_SECONDS = 5.0
MAX_BODY_BYTES = 1 << 20

PURCHASE_STATE_NORMAL = 0
PURCHASE_STATE_REFUNDED = 1

_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_RETRYABLE_4XX = frozenset({408, 429})
# Header values: printable ASCII only, so a stray newline in a token file cannot split a header.
_HEADER_SAFE = re.compile(r"[\x21-\x7e]+")


class BazaarError(Exception):
    """Base of the errors of this module. The message never carries a token."""


class BazaarUnavailable(BazaarError):  # noqa: N818 - named for the caller's retry policy
    """Network error, timeout, 5xx/408/429 or an unreadable answer: try again later."""


class BazaarRejected(BazaarError):  # noqa: N818
    """Bazaar refused the call (4xx). ``code`` is Bazaar's ``error`` (``not_found``) or
    ``http_<status>``; ``status`` is the HTTP status."""

    def __init__(self, code: str, status: int) -> None:
        super().__init__(f"Bazaar rejected the request ({code})")
        self.code = code
        self.status = status


class BazaarFeatureDisabled(BazaarError):  # noqa: N818
    """A method behind a setting was called while the setting is off."""


@dataclass(frozen=True)
class InAppResult:
    purchase_state: int  # 0 normal, 1 refunded
    purchased_at: datetime
    developer_payload: str | None = field(repr=False)

    @property
    def is_valid(self) -> bool:
        """True only for the state Bazaar documents as a normal purchase."""
        return self.purchase_state == PURCHASE_STATE_NORMAL

    @property
    def is_refunded(self) -> bool:
        return self.purchase_state == PURCHASE_STATE_REFUNDED


@dataclass(frozen=True)
class SubscriptionResult:
    valid_until: datetime
    auto_renewing: bool
    linked_token: str | None = field(repr=False)  # a purchase token: never in a repr
    started_at: datetime


@dataclass(frozen=True)
class ActiveSubscriptionResult(SubscriptionResult):
    sku: str


def check_api_token(value: str) -> str:
    """The token itself if it is a usable header value; ``ValueError`` (never echoing it) if not."""
    if not _HEADER_SAFE.fullmatch(value):
        raise ValueError("the Bazaar API token must be non-empty printable ASCII")
    return value


def _path(value: str) -> str:
    return quote(value, safe="")


def _purchase_token(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError("the purchase token must be a non-empty string")
    return _path(value)


def _ms(doc: dict[str, Any], key: str) -> datetime:
    value = doc.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(key)
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        raise ValueError(key) from None


def _optional_str(doc: dict[str, Any], key: str) -> str | None:
    value = doc.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(key)
    return value


def _subscription(doc: Any) -> dict[str, Any]:
    """The fields shared by both subscription answers; ``ValueError`` if one is wrong."""
    if not isinstance(doc, dict):
        raise ValueError("answer")
    auto = doc.get("autoRenewing")
    if not isinstance(auto, bool):
        raise ValueError("autoRenewing")
    return {
        "valid_until": _ms(doc, "validUntilTimestampMsec"),
        "auto_renewing": auto,
        "linked_token": _optional_str(doc, "linkedSubscriptionToken"),
        "started_at": _ms(doc, "initiationTimestampMsec"),
    }


class BazaarClient:
    def __init__(
        self,
        base_url: str,
        api_token: SecretStr | str,
        package_name: str,
        *,
        use_active_subscriptions: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = TIMEOUT_SECONDS,
    ) -> None:
        """``transport`` and ``timeout`` are test injection points."""
        secret = api_token.get_secret_value() if isinstance(api_token, SecretStr) else api_token
        self._token = SecretStr(check_api_token(secret))
        base = base_url.strip().rstrip("/")
        if not base.startswith(("https://", "http://")):
            raise ValueError("the Bazaar base URL must be an http(s) URL")
        if not package_name or not package_name.strip():
            raise ValueError("the Bazaar package name must not be empty")
        self._base = base
        self._package = _path(package_name)
        self._use_active = use_active_subscriptions
        self._timeout = timeout
        self._transport = transport or httpx.AsyncHTTPTransport(
            verify=True, trust_env=False, retries=0
        )

    @classmethod
    def from_settings(
        cls, settings: "Settings", *, transport: httpx.AsyncBaseTransport | None = None
    ) -> "BazaarClient":
        """Needs ``settings.billing_configured``; ``ValueError`` otherwise."""
        token = settings.read_bazaar_token()
        if token is None:
            raise ValueError("billing is not configured")
        return cls(
            settings.bazaar_base_url,
            token,
            settings.bazaar_package_name,
            use_active_subscriptions=settings.bazaar_use_active_subscriptions,
            transport=transport,
        )

    def __repr__(self) -> str:
        return f"BazaarClient(base={self._base!r}, package={self._package!r})"

    async def aclose(self) -> None:
        await self._transport.aclose()

    async def _get(self, operation: str, path: str) -> Any:
        """One GET and its parsed JSON. ``operation`` is the only thing that is logged."""
        request = httpx.Request(
            "GET",
            f"{self._base}{path}",
            headers={AUTH_HEADER: self._token.get_secret_value(), "Accept": "application/json"},
            extensions={
                "timeout": {
                    "connect": min(CONNECT_TIMEOUT_SECONDS, self._timeout),
                    "read": self._timeout,
                    "write": self._timeout,
                    "pool": min(CONNECT_TIMEOUT_SECONDS, self._timeout),
                }
            },
        )
        try:
            async with asyncio.timeout(self._timeout):
                response = await self._transport.handle_async_request(request)
                try:
                    body = await self._read(response)
                finally:
                    await response.aclose()
        except (httpx.HTTPError, TimeoutError, OSError) as exc:
            logger.warning("bazaar %s failed (%s)", operation, type(exc).__name__)
            raise BazaarUnavailable("Bazaar could not be reached") from None
        status = response.status_code
        if 200 <= status < 300:
            try:
                return json.loads(body)
            except ValueError:
                logger.warning("bazaar %s answered unreadable JSON", operation)
                raise BazaarUnavailable("Bazaar answered an unreadable body") from None
        if status >= 500 or status in _RETRYABLE_4XX or status < 400:
            logger.warning("bazaar %s answered status %d", operation, status)
            raise BazaarUnavailable(f"Bazaar answered status {status}")
        code = self._error_code(body, status)
        if status in (401, 403):
            logger.error("bazaar %s refused our API token (status %d)", operation, status)
        else:
            logger.info("bazaar %s rejected (%s)", operation, code)
        raise BazaarRejected(code, status)

    @staticmethod
    async def _read(response: httpx.Response) -> bytes:
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > MAX_BODY_BYTES:
                raise httpx.ReadError("answer too large")
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _error_code(body: bytes, status: int) -> str:
        """Bazaar's ``error`` if it is a short identifier, else ``http_<status>``.
        ``error_description`` is never used: it is free text."""
        try:
            doc = json.loads(body)
            code = doc.get("error") if isinstance(doc, dict) else None
        except ValueError:
            code = None
        if isinstance(code, str) and _ERROR_CODE.fullmatch(code):
            return code
        return f"http_{status}"

    def _unreadable(self, operation: str) -> BazaarUnavailable:
        logger.warning("bazaar %s answered an unexpected document", operation)
        return BazaarUnavailable("Bazaar answered an unexpected document")

    async def validate_inapp(self, sku: str, token: str) -> InAppResult:
        """``GET validate/{package}/inapp/{sku}/purchases/{token}/`` for a one-time purchase."""
        path = f"/validate/{self._package}/inapp/{_path(sku)}/purchases/{_purchase_token(token)}/"
        doc = await self._get("validate_inapp", path)
        try:
            if not isinstance(doc, dict):
                raise ValueError("answer")
            state = doc.get("purchaseState")
            if isinstance(state, bool) or not isinstance(state, int):
                raise ValueError("purchaseState")
            return InAppResult(
                purchase_state=state,
                purchased_at=_ms(doc, "purchaseTime"),
                developer_payload=_optional_str(doc, "developerPayload"),
            )
        except ValueError:
            raise self._unreadable("validate_inapp") from None

    async def get_subscription(self, sku: str, token: str) -> SubscriptionResult:
        """``GET applications/{package}/subscriptions/{sku}/purchases/{token}/``.

        Bazaar answers only for the INITIAL purchase token of a subscription."""
        path = (
            f"/applications/{self._package}/subscriptions/{_path(sku)}"
            f"/purchases/{_purchase_token(token)}/"
        )
        doc = await self._get("get_subscription", path)
        try:
            return SubscriptionResult(**_subscription(doc))
        except ValueError:
            raise self._unreadable("get_subscription") from None

    async def get_active_subscriptions(self, token: str) -> list[ActiveSubscriptionResult]:
        """``GET applications/{package}/active-subscriptions/{token}/``.

        Documented by Bazaar with OAuth only, so it is behind ``BAZAAR_USE_ACTIVE_SUBSCRIPTIONS``
        (default off); ``BazaarFeatureDisabled`` while the flag is off."""
        if not self._use_active:
            raise BazaarFeatureDisabled("active-subscriptions is not enabled")
        path = f"/applications/{self._package}/active-subscriptions/{_purchase_token(token)}/"
        doc = await self._get("get_active_subscriptions", path)
        try:
            items = doc.get("subscriptions") if isinstance(doc, dict) else None
            if not isinstance(items, list):
                raise ValueError("subscriptions")
            result = []
            for item in items:
                sku = item.get("sku") if isinstance(item, dict) else None
                if not isinstance(sku, str) or not sku:
                    raise ValueError("sku")
                result.append(ActiveSubscriptionResult(**_subscription(item), sku=sku))
            return result
        except ValueError:
            raise self._unreadable("get_active_subscriptions") from None
