"""Startup check of the billing settings; fails fast without echoing values."""

import logging

from app.auth.setup import StartupConfigError
from app.billing.bazaar import check_api_token
from app.settings import Settings

logger = logging.getLogger("opendong.billing")


def check_billing(settings: Settings) -> None:
    """Refuse to start when enforcement is on but billing cannot work, or when the token file
    or base URL is unusable. No token file and enforcement off is the normal state of a
    self-hosted server."""
    if not settings.billing_configured:
        if settings.entitlement_enforced:
            logger.error(
                "OPENDONG_ENTITLEMENT_ENFORCED is on but billing is not configured "
                "(OPENDONG_BAZAAR_API_TOKEN_FILE unset, missing or empty); refusing to start"
            )
            raise StartupConfigError(
                "OPENDONG_ENTITLEMENT_ENFORCED needs OPENDONG_BAZAAR_API_TOKEN_FILE to name "
                "an existing, non-empty file"
            )
        return
    try:
        token = settings.read_bazaar_token()
        if token is None:
            raise ValueError("no token")
        check_api_token(token.get_secret_value())
    except (OSError, ValueError):  # never echo: the file content is the secret
        logger.error("the Bazaar API token file is unreadable or not a valid token")
        raise StartupConfigError(
            "OPENDONG_BAZAAR_API_TOKEN_FILE must contain one printable ASCII token"
        ) from None
    if not (settings.debug or settings.bazaar_base_url.startswith("https://")):
        logger.error("OPENDONG_BAZAAR_BASE_URL must be https")
        raise StartupConfigError("OPENDONG_BAZAAR_BASE_URL must be an https URL")
