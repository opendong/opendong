"""The products sold on Cafe Bazaar (ADR-0011, "Products"). Prices are not here: the app reads
them from Bazaar at run time and the server never needs them."""

from dataclasses import dataclass
from enum import StrEnum


class EntitlementKind(StrEnum):
    CHAT = "chat"
    MEDIA = "media"


class SkuType(StrEnum):
    ONE_TIME = "one_time"
    SUBSCRIPTION = "subscription"


class UnknownSku(ValueError):
    """The SKU is not one of ours. The message never carries the SKU (it is client input)."""


@dataclass(frozen=True)
class SkuInfo:
    sku: str
    kind: EntitlementKind
    type: SkuType
    # Length of one subscription period; None for a one-time purchase.
    days: int | None


_SKUS: dict[str, SkuInfo] = {
    info.sku: info
    for info in (
        SkuInfo("chat_unlock", EntitlementKind.CHAT, SkuType.ONE_TIME, None),
        SkuInfo("media_30d", EntitlementKind.MEDIA, SkuType.SUBSCRIPTION, 30),
        SkuInfo("media_90d", EntitlementKind.MEDIA, SkuType.SUBSCRIPTION, 90),
        SkuInfo("media_180d", EntitlementKind.MEDIA, SkuType.SUBSCRIPTION, 180),
        SkuInfo("media_365d", EntitlementKind.MEDIA, SkuType.SUBSCRIPTION, 365),
    )
}


def sku_info(sku: str) -> SkuInfo:
    """The product of a SKU; raises ``UnknownSku`` for anything else."""
    try:
        return _SKUS[sku]
    except (KeyError, TypeError):
        raise UnknownSku("unknown SKU") from None


def all_skus() -> tuple[SkuInfo, ...]:
    return tuple(_SKUS.values())
