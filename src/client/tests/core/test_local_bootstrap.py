"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/upl.

Tests for transient local CORE launch configuration.
"""

from pydantic import SecretStr

from client.app.core.local_bootstrap import LocalCoreConfig


def test_configuration_is_translated_only_for_server_child():
    config = LocalCoreConfig(
        username="aio-user",
        password=SecretStr("aio-password"),
        dsn="aio-dsn",
        wallet_password=SecretStr("aio-wallet-password"),
    )

    assert config.child_environment() == {
        "AIO_DB_USERNAME": "aio-user",
        "AIO_DB_PASSWORD": "aio-password",
        "AIO_DB_DSN": "aio-dsn",
        "AIO_DB_WALLET_PASSWORD": "aio-wallet-password",
    }


def test_password_whitespace_is_preserved():
    config = LocalCoreConfig(username=" AI_OPTIMIZER ", password=SecretStr(" secret "), dsn=" database ")

    assert config.username == "AI_OPTIMIZER"
    assert config.password.get_secret_value() == " secret "
    assert config.dsn == "database"
