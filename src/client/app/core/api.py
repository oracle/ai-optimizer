"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
"""
# spell-checker:ignore apiserver pypath

import atexit
import contextlib
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Generator, Mapping
from io import TextIOWrapper
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx
import streamlit as st

from client.app.core.settings import settings
from net_addressing import connect_host, netloc, resolve_or_generate_cert, should_inject_server_port, verify_for_url

LOGGER = logging.getLogger(__name__)


class APIError(httpx.RequestError):
    """Raised when an API request cannot reach the server or times out.

    Transport and timeout failures (connection refused, read/connect timeout,
    network errors) are translated into this single type at the ``api`` layer so
    callers catch one project exception instead of guessing httpx's hierarchy —
    the gap that let a ``ReadTimeout`` escape as a raw traceback.  HTTP *status*
    errors (4xx/5xx) are intentionally **not** wrapped; they keep propagating as
    ``httpx.HTTPStatusError`` so callers can branch on the status code and read
    the server's error detail.

    The base is ``httpx.RequestError`` (itself a subclass of ``httpx.HTTPError``),
    which is what httpx raises for a request that never completes — so existing
    ``except httpx.RequestError`` *and* ``except httpx.HTTPError`` recovery paths
    keep catching it, while ``except httpx.HTTPStatusError`` correctly does not.
    New code should prefer ``except APIError``.  The originating exception is
    chained via ``__cause__``.

    Note: streaming (:func:`api_post_stream`) is left on raw httpx semantics —
    long-lived streams need fine-grained ``ReadTimeout`` vs connect handling that
    a single translated type would flatten.
    """


@contextlib.contextmanager
def _translate_transport_errors(url: str):
    """Convert httpx transport/timeout errors for *url* into :class:`APIError`.

    ``httpx.HTTPStatusError`` (from ``raise_for_status``) is not a
    ``TransportError`` subclass, so it passes through untouched.
    """
    try:
        yield
    except httpx.TransportError as exc:
        LOGGER.warning("API request to %s failed: %s", url, exc)
        raise APIError(f"Could not reach the API server at {url}: {exc}") from exc


_SERVER: dict = {"process": None, "log_file": None}

_SERVER_READY_TIMEOUT_SECONDS = float(os.environ.get("AIO_SERVER_READY_TIMEOUT", "180"))
_SERVER_READY_POLL_INTERVAL = 5.0


_SRC_DIR = Path(__file__).resolve().parents[3]


def _server_module_available() -> bool:
    """The spawn path runs `uvicorn server.app.main:app`, which only resolves
    when the server source ships in this image. Component-specific Docker
    images and Helm split-pod deployments strip the unused tree (mirrors
    entrypoint.py:detect_component), so an absent `server/` directory is
    hard proof that the server is running in another process or pod."""
    return (_SRC_DIR / "server").is_dir()


def _spawn_server(port: str, env: dict, log_path: Path) -> tuple[subprocess.Popen, TextIOWrapper]:
    """Spawn a uvicorn server subprocess and return the Popen handle and log file."""
    LOGGER.info("Writing API Server logs to: %s", log_path)
    log_fh = log_path.open("a")
    args = [
        sys.executable,
        "-m",
        "uvicorn",
        "server.app.main:app",
        "--host",
        settings.server_address,
        "--port",
        port,
    ]

    if getattr(settings, "server_ssl", True):
        cert, key = resolve_or_generate_cert(settings.server_ssl_cert_file, settings.server_ssl_key_file, _SRC_DIR)
        args.extend(["--ssl-certfile", str(cert), "--ssl-keyfile", str(key)])

    proc = subprocess.Popen(  # keep handle open for uvicorn logging; closed in _stop_server
        args,
        env=env,
        stdout=log_fh,
        stderr=log_fh,
    )
    return proc, log_fh


def _prepare_authentication(env: dict[str, str]) -> bool:
    setup = subprocess.run(
        [sys.executable, "-m", "server.app.auth.setup"],
        cwd=_SRC_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if setup.returncode != 0:
        LOGGER.error("Authentication setup failed: %s", setup.stderr.strip())
        return False
    return True


def _wait_for_server_ready(proc: subprocess.Popen, timeout: float = _SERVER_READY_TIMEOUT_SECONDS) -> bool:
    """Poll the no-auth liveness endpoint until it responds or the process exits.

    The probe is independent of the server's log level (unlike scraping uvicorn
    stderr). Returns True once /liveness returns 200, False if the subprocess
    exits early or the timeout is reached.
    """
    url = f"{_local_server_base_url()}/liveness"
    request_kwargs: dict[str, Any] = {"timeout": 1.0, "verify": verify_for_url(url)}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            resp = httpx.get(url, **request_kwargs)
            if resp.status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(_SERVER_READY_POLL_INTERVAL)
    return False


def start_server(core_environment: Mapping[str, str] | None = None) -> bool:
    """Start the local server and return whether lifespan completed."""
    if not _server_module_available():
        LOGGER.info("Server source not present in this image; skipping local spawn.")
        return False
    LOGGER.info("Starting the AI Optimizer All-In-One mode...")
    proc = _SERVER["process"]
    if proc is not None and proc.poll() is None:
        settings.server_url = _local_server_origin_url()
        LOGGER.info("Using local API Server URL for existing subprocess: %s", settings.server_url)
        return True

    port = str(settings.server_port)
    src_dir = str(Path(__file__).resolve().parents[3])
    existing_pypath = os.environ.get("PYTHONPATH", "")
    pypath = f"{src_dir}{os.pathsep}{existing_pypath}" if existing_pypath else src_dir
    env = {**os.environ, "PYTHONPATH": pypath, **(core_environment or {})}
    for name in ("AIO_API_KEY", "AIO_ADMIN_PASSWORD"):
        env.pop(name, None)
    if core_environment is not None and not _prepare_authentication(env):
        return False

    log_path = Path(src_dir) / f"apiserver_{port}.log"
    proc, log_fh = _spawn_server(port, env, log_path)
    settings.server_url = _local_server_origin_url()
    LOGGER.info("Using local API Server URL after subprocess start: %s", settings.server_url)

    # Track the subprocess immediately so it isn't killed on timeout — slow
    # imports (langchain, etc.) can push first-byte well past any sane wait,
    # and the next Streamlit rerun will pick it up once it's actually ready.
    _SERVER["process"] = proc
    _SERVER["log_file"] = log_fh
    atexit.register(_stop_server)

    if not _wait_for_server_ready(proc):
        if proc.poll() is not None:
            LOGGER.error(
                "Server process exited during startup (code %d). See server log: %s",
                proc.returncode,
                log_path,
            )
            _SERVER["process"] = None
            log_fh.close()
            _SERVER["log_file"] = None
            return False
        LOGGER.warning(
            "Server not ready after %.0fs; leaving it running (set AIO_SERVER_READY_TIMEOUT to extend). See %s",
            _SERVER_READY_TIMEOUT_SECONDS,
            log_path,
        )
        return False
    return True


def _local_server_base_url(api_prefix: str = "/v1") -> str:
    """Return the direct URL for the locally spawned API server."""
    return f"{_local_server_origin_url()}{api_prefix.rstrip('/')}"


def _local_server_origin_url() -> str:
    """Return the origin URL for the locally spawned API server."""
    scheme = "https" if getattr(settings, "server_ssl", True) else "http"
    host = connect_host(settings.server_address)
    return f"{scheme}://{netloc(host, settings.server_port)}"


def _stop_process(proc: subprocess.Popen) -> None:
    """Terminate a subprocess, escalating to kill if needed."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _stop_server() -> None:
    """Terminate the server subprocess if it is still running."""
    proc = _SERVER["process"]
    if proc is not None:
        _stop_process(proc)
    _SERVER["process"] = None
    log_fh = _SERVER["log_file"]
    if log_fh:
        log_fh.close()
    _SERVER["log_file"] = None


def stop_server() -> None:
    """Stop the locally managed server subprocess."""
    _stop_server()


def _base_url(api_prefix: str = "/v1") -> str:
    parsed = urlparse(settings.server_url)
    host = connect_host(parsed.hostname)
    port = parsed.port
    if port is None and should_inject_server_port(parsed.hostname, host):
        port = settings.server_port
    path = (parsed.path.rstrip("/") + settings.server_url_prefix + api_prefix).rstrip("/")
    return urlunparse((parsed.scheme, netloc(host, port), path, "", "", ""))


def _headers() -> dict:
    token = st.session_state.get("auth_token")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _request_headers(extra_headers: dict | None = None) -> dict:
    return {
        **_headers(),
        **{key: value for key, value in (extra_headers or {}).items() if key.casefold() != "client"},
    }


def get_auth_config() -> dict | None:
    """Fetch the public authentication flow configuration."""
    base = _base_url()
    try:
        with httpx.Client(timeout=5, verify=verify_for_url(base)) as client:
            response = client.get(f"{base}/auth/config")
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as exc:
        LOGGER.warning("Failed to fetch authentication configuration from %s: %s", base, exc)
        return None


def api_get(
    path: str,
    params: dict | None = None,
    timeout: int = 10,
    api_prefix: str = "/v1",
    extra_headers: dict | None = None,
) -> Any:
    """GET request to the API server. Returns parsed JSON."""
    headers = _request_headers(extra_headers)
    base = _base_url(api_prefix)
    url = f"{base}/{path.lstrip('/')}"
    with (
        _translate_transport_errors(url),
        httpx.Client(headers=headers, timeout=timeout, verify=verify_for_url(base)) as client,
    ):
        resp = client.get(url, params=params)
        resp.raise_for_status()
        return resp.json()


def api_get_bytes(path: str, *, api_prefix: str = "/v1", timeout: int = 10) -> bytes:
    """Fetch an authenticated bounded artifact response."""
    base = _base_url(api_prefix)
    url = f"{base}/{path.lstrip('/')}"
    with (
        _translate_transport_errors(url),
        httpx.Client(headers=_request_headers(None), timeout=timeout, verify=verify_for_url(base)) as client,
    ):
        response = client.get(url)
        response.raise_for_status()
        return response.content


def api_post(
    path: str,
    json: dict | list | None = None,
    files: list[tuple] | None = None,
    data: dict | None = None,
    params: dict | None = None,
    toast: str | None = None,
    timeout: int = 10,
    api_prefix: str = "/v1",
    extra_headers: dict | None = None,
) -> dict:
    """POST request to the API server. Returns parsed JSON.

    When *files* or *data* are provided the request is sent as
    ``multipart/form-data`` instead of JSON.
    """
    headers = _request_headers(extra_headers)
    url = f"{_base_url(api_prefix)}/{path.lstrip('/')}"
    with (
        _translate_transport_errors(url),
        httpx.Client(headers=headers, timeout=timeout, verify=verify_for_url(url)) as client,
    ):
        if files is not None or data is not None:
            resp = client.post(url, files=files, data=data, params=params)
        else:
            resp = client.post(url, json=json, params=params)
        resp.raise_for_status()
        if toast:
            st.toast(toast, icon="✅")
        return resp.json()


def api_post_stream(
    path: str,
    json_body: dict | None = None,
    timeout: int = 600,
    api_prefix: str = "/v1",
) -> Generator[dict, None, None]:
    """Streaming POST request to the API server. Yields parsed NDJSON dicts."""
    url = f"{_base_url(api_prefix)}/{path.lstrip('/')}"
    with (
        httpx.Client(headers=_headers(), timeout=timeout, verify=verify_for_url(url)) as client,
        client.stream("POST", url, json=json_body) as resp,
    ):
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError:
            resp.read()
            raise
        for raw_line in resp.iter_lines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                yield json.loads(stripped)
            except json.JSONDecodeError:
                continue


def api_put(
    path: str,
    json: dict | None = None,
    toast: str | None = None,
    timeout: int = 10,
    api_prefix: str = "/v1",
    params: dict | None = None,
    extra_headers: dict | None = None,
) -> dict:
    """PUT request to the API server. Returns parsed JSON."""
    headers = _request_headers(extra_headers)
    url = f"{_base_url(api_prefix)}/{path.lstrip('/')}"
    with (
        _translate_transport_errors(url),
        httpx.Client(headers=headers, timeout=timeout, verify=verify_for_url(url)) as client,
    ):
        resp = client.put(url, json=json, params=params)
        resp.raise_for_status()
        if toast:
            st.toast(toast, icon="✅")
        return resp.json()


def api_patch(
    path: str,
    json: dict | None = None,
    params: dict | None = None,
    toast: str | None = None,
    timeout: int = 10,
    api_prefix: str = "/v1",
    extra_headers: dict | None = None,
) -> Any:
    """PATCH request to the API server. Returns parsed JSON (or None for 204)."""
    headers = _request_headers(extra_headers)
    url = f"{_base_url(api_prefix)}/{path.lstrip('/')}"
    with (
        _translate_transport_errors(url),
        httpx.Client(headers=headers, timeout=timeout, verify=verify_for_url(url)) as client,
    ):
        resp = client.patch(url, json=json, params=params)
        resp.raise_for_status()
        if toast:
            st.toast(toast, icon="✅")
        return resp.json() if resp.content else None


def api_delete(
    path: str,
    params: dict | None = None,
    toast: str | None = None,
    timeout: int = 10,
    api_prefix: str = "/v1",
    extra_headers: dict | None = None,
) -> None:
    """DELETE request to the API server. Expects 204 No Content."""
    headers = _request_headers(extra_headers)
    url = f"{_base_url(api_prefix)}/{path.lstrip('/')}"
    with (
        _translate_transport_errors(url),
        httpx.Client(headers=headers, timeout=timeout, verify=verify_for_url(url)) as client,
    ):
        resp = client.delete(url, params=params)
        resp.raise_for_status()
        if toast:
            st.toast(toast, icon="✅")


def get_server_settings(include_sensitive: bool = False) -> dict | None:
    """Fetch server settings (including database and OCI configs) from /settings.

    Returns ``None`` on any HTTP error so callers can decide how to recover
    (e.g. spawn the subprocess server in All-In-One mode).

    When *include_sensitive* is True, this routes through the dedicated
    export endpoint. For ``include_sensitive=False`` the response uses the
    standard settings endpoint.
    """
    if include_sensitive:
        return export_server_settings()

    base = _base_url()
    headers = _headers()
    try:
        with httpx.Client(headers=headers, timeout=5, verify=verify_for_url(base)) as client_settings:
            resp = client_settings.get(f"{base}/settings")
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPError as exc:
        LOGGER.warning("Failed to fetch server settings from %s: %s", base, exc)
        return None


def export_server_settings() -> dict | None:
    """Fetch the explicit settings export. Returns ``None`` on HTTP error."""
    base = _base_url()
    headers = {**_headers(), "X-Confirm-Export": "true"}
    try:
        with httpx.Client(headers=headers, timeout=5, verify=verify_for_url(base)) as client_settings:
            resp = client_settings.post(f"{base}/settings/export")
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPError as exc:
        LOGGER.warning("Failed to export server settings from %s: %s", base, exc)
        return None
