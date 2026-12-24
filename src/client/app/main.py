"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
"""
# spell-checker:ignore streamlit

import logging
from pathlib import Path
from uuid import uuid4

import streamlit as st
from streamlit import session_state as state

from _version import __version__
from client.app.content.local_database_setup import display_local_database_setup
from client.app.core.api import (
    _server_module_available,
    api_get,
    get_auth_config,
    get_server_settings,
    start_server,
    stop_server,
)
from client.app.core.auth import require_sign_in
from logging_config import configure_logging

configure_logging()

LOGGER = logging.getLogger(__name__)
ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"

if "optimizer_client" not in state:
    state.optimizer_client = str(uuid4())


def _about_text() -> str:
    principal = state.get("auth_principal") or {}
    user = principal.get("display_name") or principal.get("username")
    details = [f"Version: v{__version__}"]
    if user:
        details.append(f"User: {user}")
    return "\n\n".join(details)


st.set_page_config(
    page_title="Oracle AI Optimizer and Toolkit",
    page_icon=str(ASSETS_DIR / "favicon.png"),
    layout="wide",
    initial_sidebar_state="expanded",
    menu_items={
        "Get Help": "https://oracle.github.io/ai-optimizer/",
        "Report a bug": "https://github.com/oracle/ai-optimizer/issues/new?template=2-bug_report.yml",
        "About": _about_text(),
    },
)
st.html(
    """
    <style>
        .stSidebar img[alt="Logo"] {
            height: auto;
            width: 100%;
        }
        [data-testid="stSidebarLogo"] {
            padding-top: 3rem;
        }
        [data-testid="stSidebarNav"] {
            margin-top: 3.5rem;
        }
        .stAppHeader img[alt="Logo"] {
            width: 50%;
        }
        /* Fix emoji rendering in tab labels */
        [data-testid="stMarkdownContainer"] p {
            font-family: "sans-serif-pro" !important;
        }
    </style>
    """,
)
st.logo(str(ASSETS_DIR / "logo.png"))


def _clear_local_core_configuration() -> None:
    if state.pop("_clear_local_core_configuration", False):
        for name in (
            "local_core_username",
            "local_core_password",
            "local_core_dsn",
            "local_core_wallet_location",
            "local_core_wallet_password",
        ):
            state.pop(name, None)


def _start_local_server() -> None:
    with st.spinner("Starting Server...", show_time=True):
        if start_server():
            return
    stop_server()

    candidate = display_local_database_setup(
        error=state.pop("_local_core_setup_error", None),
    )
    if candidate is None:
        st.stop()

    with st.spinner("Connecting to CORE and starting Server...", show_time=True):
        started = start_server(candidate.child_environment())
    state["_clear_local_core_configuration"] = True
    if not started:
        stop_server()
        state["_local_core_setup_error"] = (
            "CORE connection or initialization failed. Check the Server log and try again."
        )
        st.rerun()

    st.rerun()


_clear_local_core_configuration()

st.sidebar.space(size="small")
with st.sidebar.spinner("Connecting to server...", show_time=True):
    auth_config = get_auth_config()
if auth_config is None:
    if _server_module_available():
        _start_local_server()
        auth_config = get_auth_config()

if auth_config is None:
    st.error("Unable to connect to the server. Please check that the server is running.")
    st.stop()

state.auth_mode = auth_config["mode"]
require_sign_in(auth_config)
st.set_page_config(menu_items={"About": _about_text()})

if state.get("settings") is None:
    state.settings = get_server_settings()
if state.settings is None:
    st.error("Unable to load server settings.")
    st.stop()

if "optimizer_help" not in state:
    state.optimizer_help = {item["key"]: item["text"] for item in api_get("help")}

# Left Hand Side - Navigation
chatbot = st.Page("content/chatbot.py", title="ChatBot", icon="💬", default=True)
sidebar_navigation = {
    "": [chatbot],
}
agents = st.Page("content/agents.py", title="Agents", icon="⚡️")
sidebar_navigation[""].append(agents)
jobs = st.Page("content/jobs.py", title="Jobs", icon="📋")
sidebar_navigation[""].append(jobs)
testbed = st.Page("content/testbed.py", title="Testbed", icon="🧪")
sidebar_navigation[""].append(testbed)
api_server = st.Page("content/api_server.py", title="API Server", icon="📡")
sidebar_navigation[""].append(api_server)
tools = st.Page("content/tools/tools.py", title="Tools", icon="🧰")
sidebar_navigation[""].append(tools)
config = st.Page("content/config/config.py", title="Configuration", icon="⚙️")
sidebar_navigation[""].append(config)
sidebar_navigation[""].append(st.Page("content/signout.py", title="Sign-out", icon="🔓"))

pg_sidebar = st.navigation(sidebar_navigation, position="sidebar", expanded=False)
pg_sidebar.run()
