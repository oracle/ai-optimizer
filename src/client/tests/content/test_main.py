"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Unit tests for client.app.main — server connection and initialization logic.
"""
# spell-checker: disable

import contextlib
import sys
from unittest.mock import MagicMock, call, patch

import pytest
from pydantic import SecretStr

from client.app.core.local_bootstrap import LocalCoreConfig
from client.tests.conftest import AttrDict

MODULE = "client.app.main"
API_MODULE = "client.app.core.api"

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _remove_main_module():
    """Remove client.app.main from sys.modules so it can be re-imported."""
    sys.modules.pop("client.app.main", None)


def _core_config() -> LocalCoreConfig:
    return LocalCoreConfig(
        username="AI_OPTIMIZER",
        password=SecretStr("secret"),
        dsn="localhost:1521/FREEPDB1",
    )


def _import_main(
    state,
    get_settings_side_effect,
    *,
    get_auth_side_effect=None,
    server_available=True,
    submitted=None,
    server_started=True,
    server_start_side_effect=None,
):
    """Import client.app.main with all module-level dependencies mocked.

    Mock target *source* modules so that ``from X import Y`` picks up mocks
    during the fresh import.  Streamlit is replaced via ``patch.object`` on the
    real module so ``from streamlit import session_state as state`` binds to
    our AttrDict.
    """
    import streamlit as real_st

    mock_get_settings = MagicMock(side_effect=get_settings_side_effect)
    mock_get_auth = MagicMock(
        side_effect=get_auth_side_effect or [{"mode": "local_users"}],
    )
    mock_start = MagicMock(return_value=server_started, side_effect=server_start_side_effect)
    mock_api_get = MagicMock(return_value=[])
    mock_stop = MagicMock()
    mock_display_setup = MagicMock(return_value=submitted)

    _remove_main_module()

    with (  # noqa: SIM117
        # Streamlit session_state binding
        patch.object(real_st, "session_state", state),
        # Prevent real HTTP calls — patch at the SOURCE module
        patch(f"{API_MODULE}.get_auth_config", mock_get_auth),
        patch(f"{API_MODULE}.get_server_settings", mock_get_settings),
        patch(f"{API_MODULE}.start_server", mock_start),
        patch(f"{API_MODULE}._server_module_available", return_value=server_available),
        patch(f"{API_MODULE}.api_get", mock_api_get),
        patch(f"{API_MODULE}.stop_server", mock_stop),
        patch("client.app.content.local_database_setup.display_local_database_setup", mock_display_setup),
        patch("client.app.core.auth.require_sign_in"),
        patch.object(real_st, "stop", side_effect=SystemExit),
        patch.object(real_st, "rerun", side_effect=SystemExit),
        # Suppress logging config
        patch("logging_config.configure_logging"),
    ):
        with contextlib.suppress(SystemExit):
            import client.app.main  # noqa: F401

    return mock_get_settings, mock_get_auth, mock_start, mock_stop, mock_display_setup


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestMainConnectionLogic:
    """Tests for the server connection logic in client/app/main.py."""

    def setup_method(self):
        """Remove cached module before each test."""
        _remove_main_module()

    def test_successful_first_connection(self):
        """When get_server_settings returns data, start_server is not called."""
        state = AttrDict({"optimizer_client": "test-123"})
        valid_settings = {"database_configs": [], "model_configs": [], "client_settings": {}}

        _, _, mock_start, _, _ = _import_main(state, get_settings_side_effect=[valid_settings])

        mock_start.assert_not_called()
        assert "settings" in state

    def test_about_identifies_authenticated_user(self):
        state = AttrDict(
            {
                "optimizer_client": "test-123",
                "auth_principal": {"username": "ADMIN", "display_name": "Admin"},
            }
        )
        valid_settings = {"database_configs": [], "model_configs": [], "client_settings": {}}

        with patch("streamlit.set_page_config") as set_page_config:
            _import_main(state, get_settings_side_effect=[valid_settings])

        about_values = [call.kwargs["menu_items"]["About"] for call in set_page_config.call_args_list]
        assert about_values[-1].endswith("User: Admin")
        assert all("Client:" not in value for value in about_values)

    def test_navigation_includes_agents_page(self):
        state = AttrDict({"optimizer_client": "test-123"})
        valid_settings = {"database_configs": [], "model_configs": [], "client_settings": {}}

        with patch("streamlit.Page") as page:
            _import_main(state, get_settings_side_effect=[valid_settings])

        assert any(call.kwargs.get("title") == "Agents" for call in page.call_args_list)

    def test_submitted_database_configuration_is_cleared_after_server_launch(self):
        state = AttrDict(
            {
                "optimizer_client": "test-clear-core",
                "_clear_local_core_configuration": True,
                "local_core_username": "AI_OPTIMIZER",
                "local_core_password": "secret",
                "local_core_dsn": "database",
                "local_core_wallet_location": "/wallet",
                "local_core_wallet_password": "wallet-secret",
            }
        )
        valid_settings = {"database_configs": [], "model_configs": [], "client_settings": {}}

        _import_main(state, get_settings_side_effect=[valid_settings])

        for name in (
            "local_core_username",
            "local_core_password",
            "local_core_dsn",
            "local_core_wallet_location",
            "local_core_wallet_password",
        ):
            assert name not in state

    def test_connection_retry_after_start(self):
        """When first connection fails, starts server and retries."""
        state = AttrDict({"optimizer_client": "test-456"})
        valid_settings = {"database_configs": [], "model_configs": [], "client_settings": {}}

        mock_get, mock_get_auth, mock_start, _, _ = _import_main(
            state,
            get_settings_side_effect=[valid_settings],
            get_auth_side_effect=[None, {"mode": "local_users"}],
        )

        mock_start.assert_called_once_with()
        assert mock_get_auth.call_count == 2
        assert mock_get.call_count == 1

    def test_connection_failure_shows_error(self):
        """When all connection attempts fail, st.error is called."""
        state = AttrDict({"optimizer_client": "test-789"})

        _import_main(state, get_settings_side_effect=[], get_auth_side_effect=[None], server_available=False)

        # state.settings should be None after both attempts fail
        assert state.get("settings") is None

    def test_split_pod_retries_on_subsequent_rerun(self):
        """In split client images all-in-one startup is disabled, so
        the inner spawn-and-retry block is skipped. A transient first
        /settings failure must not be cached as a permanent None — the next
        Streamlit rerun has to retry once the remote server pod becomes
        ready. Otherwise the UI is stuck on the connection error until the
        session is reset."""
        state = AttrDict({"optimizer_client": "test-split"})
        valid_settings = {"database_configs": [], "model_configs": [], "client_settings": {}}

        # First rerun: remote server still booting.
        _, _, mock_start, _, _ = _import_main(
            state,
            get_settings_side_effect=[],
            get_auth_side_effect=[None],
            server_available=False,
        )
        mock_start.assert_not_called()
        assert state.get("settings") is None

        # Second rerun (simulated by re-importing main against the same
        # session state): the remote server is now answering /settings.
        mock_get2, mock_get_auth2, mock_start2, _, _ = _import_main(
            state,
            get_settings_side_effect=[valid_settings],
            server_available=False,
        )
        mock_start2.assert_not_called()
        assert state.get("settings") == valid_settings, (
            "second rerun must retry the connection; the previous failed "
            "attempt was cached and the UI would stay stuck on the error."
        )
        assert mock_get_auth2.call_count == 1
        assert mock_get2.call_count == 1

    def test_missing_configuration_shows_setup_page(self):
        state = AttrDict({"optimizer_client": "test-setup"})

        _, _, mock_start, _, mock_display = _import_main(
            state,
            get_settings_side_effect=[],
            get_auth_side_effect=[None],
            server_started=False,
        )

        mock_display.assert_called_once()
        mock_start.assert_called_once_with()

    def test_submitted_configuration_is_injected_into_server_child(self):
        state = AttrDict({"optimizer_client": "test-setup-valid"})
        submitted = _core_config()

        _, _, mock_start, mock_stop, _ = _import_main(
            state,
            get_settings_side_effect=[],
            get_auth_side_effect=[None],
            submitted=submitted,
            server_start_side_effect=[False, True],
        )

        assert mock_start.call_args_list == [
            call(),
            call(submitted.child_environment()),
        ]
        mock_stop.assert_called_once_with()
        assert state.get("_local_core_config") is None
        assert state.get("_clear_local_core_configuration") is True

    def test_failed_submitted_configuration_can_be_edited(self):
        state = AttrDict({"optimizer_client": "test-setup-invalid"})

        _, _, mock_start, mock_stop, _ = _import_main(
            state,
            get_settings_side_effect=[],
            get_auth_side_effect=[None],
            submitted=_core_config(),
            server_start_side_effect=[False, False],
        )

        assert mock_start.call_count == 2
        assert mock_stop.call_count == 2
        assert state.get("_local_core_config") is None
