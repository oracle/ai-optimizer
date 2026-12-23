"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Transient CORE launch configuration submitted by the all-in-one setup page.
"""

from pydantic import BaseModel, Field, SecretStr, field_validator


class LocalCoreConfig(BaseModel):
    """CORE credentials passed once to the all-in-one Server child process."""

    username: str = Field(min_length=1)
    password: SecretStr
    dsn: str = Field(min_length=1)
    wallet_password: SecretStr | None = None
    wallet_location: str | None = None

    @field_validator("username", "wallet_location", mode="before")
    @classmethod
    def _normalize_single_line_value(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if any(character in value for character in ("\n", "\r", "\x00")):
            raise ValueError("must not contain control characters")
        return value.strip()

    @field_validator("dsn", mode="before")
    @classmethod
    def _normalize_dsn(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("must not contain NUL")
        return value.strip()

    @field_validator("password", "wallet_password")
    @classmethod
    def _require_nonempty_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value():
            raise ValueError("must not be empty")
        return value

    def child_environment(self) -> dict[str, str]:
        """Return Server-only environment values for the local child process."""
        environment = {
            "AIO_DB_USERNAME": self.username,
            "AIO_DB_PASSWORD": self.password.get_secret_value(),
            "AIO_DB_DSN": self.dsn,
        }
        if self.wallet_password is not None:
            environment["AIO_DB_WALLET_PASSWORD"] = self.wallet_password.get_secret_value()
        if self.wallet_location:
            environment["AIO_DB_WALLET_LOCATION"] = self.wallet_location
        return environment
