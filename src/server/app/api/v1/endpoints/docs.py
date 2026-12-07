"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Authenticated OpenAPI schema viewer and schema endpoint.

These replace FastAPI's built-in `docs_url` / `openapi_url` routes so the
OpenAPI schema can only be fetched with a valid bearer token, while the local
HTML gate remains reachable from a normal browser address bar.
"""
# spell-checker:ignore noauth

import html
import secrets
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

noauth = APIRouter()
auth = APIRouter()


@auth.get("/openapi.json", include_in_schema=False)
async def openapi_schema(request: Request) -> JSONResponse:
    """Return the OpenAPI schema, injecting root_path into servers.

    Mirrors FastAPI's built-in /openapi.json behavior so Swagger UI and
    generated clients target the correct base URL when deployed behind a
    prefix (AIO_SERVER_URL_PREFIX). The cached app schema is not mutated.
    """
    schema: dict[str, Any] = request.app.openapi()
    root_path = request.scope.get("root_path", "").rstrip("/")
    if root_path:
        servers = schema.get("servers", [])
        if not any(s.get("url") == root_path for s in servers):
            schema = {**schema, "servers": [{"url": root_path}, *servers]}
    return JSONResponse(schema)


@noauth.get("/docs", include_in_schema=False, response_class=HTMLResponse)
async def openapi_docs(request: Request) -> HTMLResponse:
    """Serve a local authenticated OpenAPI schema viewer."""
    title = html.escape(f"{request.app.title}")
    nonce = secrets.token_urlsafe(18)
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <style nonce="{nonce}">
    body {{ margin: 2rem; color: #202020; font: 16px/1.5 system-ui, sans-serif; }}
    main {{ max-width: 72rem; margin: auto; }}
    .gate {{ max-width: 36rem; }}
    input {{ width: 100%; padding: .6rem; box-sizing: border-box; }}
    button {{ margin-top: .75rem; padding: .55rem 1rem; cursor: pointer; }}
    #error {{ color: #a00; min-height: 1.5rem; }}
    pre {{ display: none; padding: 1rem; overflow: auto; background: #f4f4f4; white-space: pre-wrap; }}
  </style>
</head>
<body>
  <main>
    <section class="gate" id="gate">
      <h1>{title} API</h1>
      <p>Enter an access token to load the OpenAPI schema.</p>
      <label for="api-key">Bearer token</label>
      <input id="api-key" type="password" autocomplete="off" autofocus>
      <button id="load" type="button">Load schema</button>
      <div id="error" role="alert"></div>
    </section>
    <pre id="schema"></pre>
  </main>
  <script nonce="{nonce}">
    (function () {{
      const keyInput = document.getElementById('api-key');
      const button = document.getElementById('load');
      const errorBox = document.getElementById('error');
      const gate = document.getElementById('gate');
      const schemaBox = document.getElementById('schema');

      async function loadDocs() {{
        errorBox.textContent = '';
        const key = keyInput.value.trim();
        if (!key) {{
          errorBox.textContent = 'Access token is required.';
          return;
        }}
        try {{
          const resp = await fetch('./openapi.json', {{ headers: {{ 'Authorization': 'Bearer ' + key }} }});
          if (resp.status === 401) {{
            errorBox.textContent = 'Invalid access token.';
            return;
          }}
          if (!resp.ok) {{
            errorBox.textContent = 'Failed to load spec: HTTP ' + resp.status;
            return;
          }}
          const spec = await resp.json();
          gate.style.display = 'none';
          keyInput.value = '';
          schemaBox.textContent = JSON.stringify(spec, null, 2);
          schemaBox.style.display = 'block';
        }} catch (err) {{
          errorBox.textContent = 'Failed to load spec: ' + err;
        }}
      }}

      button.addEventListener('click', loadDocs);
      keyInput.addEventListener('keydown', function (e) {{
        if (e.key === 'Enter') {{ loadDocs(); }}
      }});
    }})();
  </script>
</body>
</html>"""
    return HTMLResponse(
        content=page,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'none'; "
                f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            ),
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )
