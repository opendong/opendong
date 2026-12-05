"""Application settings: environment variables or ``*_FILE`` secret files only."""

import os
from pathlib import Path
from typing import Any

from pydantic import Field, SecretStr, field_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

ENV_PREFIX = "OPENDONG_"


class FileSecretsSource(PydanticBaseSettingsSource):
    """Reads ``OPENDONG_<NAME>_FILE`` and uses the file content as the value of ``<name>``."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False  # unused: __call__ does the work

    def __call__(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for name in self.settings_cls.model_fields:
            path = os.environ.get(f"{ENV_PREFIX}{name.upper()}_FILE")
            if path:
                values[name] = Path(path).read_text(encoding="utf-8").strip()
        return values


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX, extra="ignore")

    # Connection used by the running API: the non-owner role `opendong_app`.
    database_url: SecretStr
    # Connection used by Alembic: the schema owner `opendong_owner`. Optional at runtime.
    migration_database_url: SecretStr | None = None
    debug: bool = False
    # Auth (ADR-0002). All optional here so tests can build Settings with only a database URL;
    # app.auth.setup validates them at startup (lifespan) and fails fast.
    # PKCS#8 PEM of the Ed25519 signing key (OPENDONG_JWT_PRIVATE_KEY_FILE).
    jwt_private_key: SecretStr | None = None
    # PEM bundle of older public keys that still verify during a key rotation.
    jwt_previous_public_keys: str | None = None
    jwt_issuer: str = "opendong"
    redis_url: SecretStr | None = None
    # Number of reverse proxies in front of the API; 0 ignores X-Forwarded-For.
    trusted_proxy_hops: int = Field(default=0, ge=0, le=8)
    # Optional: a CDN header with the client address, and the CDN's address ranges (comma-
    # separated CIDRs) it is accepted from. Both or neither; validated in app.auth.setup.
    client_ip_header: str | None = None
    client_ip_header_sources: str | None = None
    # Mail (ADR-0003). `mail_backend` is required at startup: "smtp" or "console" (needs `debug`).
    # Kept as plain strings and validated in app.mail.setup so errors never echo values.
    mail_backend: str | None = None
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    mail_from: str | None = None
    smtp_tls: str = "starttls"  # "starttls" or "tls"
    # S3-compatible object store for avatars (ADR-0002). All required at startup; validated in
    # app.storage.setup so errors never echo values.
    s3_endpoint_url: str | None = None
    s3_bucket: str | None = None
    s3_region: str | None = None
    s3_access_key: SecretStr | None = None
    s3_secret_key: SecretStr | None = None
    # HMAC key of the stored invite codes (ADR-0004), at least 32 bytes. Required at startup;
    # validated in app.groups.codes so errors never echo it.
    invite_code_key: SecretStr | None = None
    # Push notifications (ADR-0008): comma-separated https origins of UnifiedPush servers.
    # Empty means push is off. Validated in app.push.setup so errors never echo values.
    push_allowed_origins: str | None = None
    # How often the background sweeper retries queued object deletions.
    object_sweep_interval_seconds: int = Field(default=300, ge=1, le=86400)
    # Paid modules on Cafe Bazaar (ADR-0011). The API token is read from the file named by
    # OPENDONG_BAZAAR_API_TOKEN_FILE and has no plain-value setting. It is read lazily
    # (`read_bazaar_token`), so a missing file means "billing not configured", not a crash.
    bazaar_package_name: str = "io.github.opendong.dongino"
    bazaar_api_token_file: Path | None = None
    bazaar_base_url: str = "https://pardakht.cafebazaar.ir/devapi/v2/api"
    # Off: every entitlement check passes (a self-hosted fork never meets a paywall). Refused at
    # startup unless billing is configured (app.billing.setup).
    entitlement_enforced: bool = False
    # The irreversible day-15 deletion of an ended media entitlement stays off until confirmed.
    billing_delete_enabled: bool = False
    # Use the active-subscriptions endpoint (documented by Bazaar with OAuth only).
    bazaar_use_active_subscriptions: bool = False

    @field_validator("database_url")
    @classmethod
    def _database_url_not_empty(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("must not be empty")  # never echo the value
        return value

    @property
    def billing_configured(self) -> bool:
        """True only when the Bazaar token file exists and is not empty."""
        path = self.bazaar_api_token_file
        try:
            return path is not None and path.is_file() and path.stat().st_size > 0
        except OSError:
            return False

    def read_bazaar_token(self) -> SecretStr | None:
        """The token from its file, or None when billing is not configured."""
        path = self.bazaar_api_token_file
        if path is None or not self.billing_configured:
            return None
        return SecretStr(path.read_text(encoding="utf-8").strip())

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        sources: list[PydanticBaseSettingsSource] = [
            init_settings,
            env_settings,
            FileSecretsSource(settings_cls),
        ]
        # A .env file is read only when the operator names it explicitly.
        env_file = os.environ.get(f"{ENV_PREFIX}ENV_FILE")
        if env_file:
            sources.append(DotEnvSettingsSource(settings_cls, env_file=env_file))
        return tuple(sources)
