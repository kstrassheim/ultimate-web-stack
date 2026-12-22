"""Self-hosted API documentation pages (issue #172).

FastAPI's built-in ``/docs`` and ``/redoc`` pages are not usable in this
app: both of them load their UI from ``cdn.jsdelivr.net`` and inline a
bootstrap ``<script>``. The app's own Content-Security-Policy (issue
#98) allows ``script-src 'self'`` and nothing else, so the browser
blocked the Swagger UI bundle, the inline bootstrap and the favicon -
and ``/docs`` rendered as a blank white page (issue #172).

This module serves the same documentation UI from the app itself:

* the Swagger UI / ReDoc bundles come from the ``fastapi-offline``
  package - the very files FastAPI's "self-hosting the JavaScript and
  CSS for docs" guide tells you to host yourself. They are mounted under
  ``/docs-static``, i.e. they are served from the app's own origin, so
  ``script-src 'self'`` allows them;
* the bootstrap scripts live in their own same-origin files instead of
  inline ``<script>`` blocks, so the policy does not have to be weakened
  with ``'unsafe-inline'``, a script hash or a per-request nonce. That
  matches the decision issue #145 took for the SPA's theme bootstrap
  script (external file, not hash, not nonce);
* the favicon is served from the app as well, so ``img-src 'self'``
  allows it.

The consequence is that the Content-Security-Policy is NOT changed by
this module: ``script-src 'self'`` stays exactly as strict as it is for
the SPA, and the documentation page renders inside it.

The pages are registered in the dev environment only - outside dev the
API discovery surface stays hidden (issue #95).
"""

import json
from pathlib import Path

import fastapi_offline
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from starlette.responses import HTMLResponse, Response

# URL prefix under which the bundled Swagger UI / ReDoc files are served.
# Same origin as the API, so `script-src 'self'` / `img-src 'self'`
# allow them.
DOCS_ASSETS_URL = "/docs-static"

# The files the documentation pages need. `fastapi-offline` ships exactly
# these four; the check below turns a broken installation into a clear
# error instead of a 404 on every asset request.
_REQUIRED_ASSETS = (
    "swagger-ui-bundle.js",
    "swagger-ui.css",
    "redoc.standalone.js",
    "favicon.png",
)

# Swagger UI's own parameters - the same set FastAPI uses for its own
# /docs page (see fastapi.openapi.docs.swagger_ui_default_parameters).
# `dom_id` points at the container in the page below, `layout` is the
# plain one (the StandaloneLayout needs the standalone preset, which is
# not part of swagger-ui-bundle.js).
_SWAGGER_UI_PARAMETERS = {
    "dom_id": "#swagger-ui",
    "layout": "BaseLayout",
    "deepLinking": True,
    "showExtensions": True,
    "showCommonExtensions": True,
}


def _assets_directory() -> Path:
    """Return the directory holding the bundled Swagger UI / ReDoc files.

    The files live in the installed ``fastapi-offline`` package, which
    ships them precisely so an app can serve them itself instead of
    pointing at a CDN.
    """
    static_dir = Path(fastapi_offline.__file__).resolve().parent / "static"
    missing = [name for name in _REQUIRED_ASSETS if not (static_dir / name).is_file()]
    if missing:
        raise RuntimeError(
            "The installed fastapi-offline package does not ship the "
            "expected API documentation assets (missing: "
            f"{', '.join(missing)}). The /docs page cannot be rendered "
            "without them."
        )
    return static_dir


def swagger_ui_init_js(*, openapi_url: str, oauth2_redirect_url: str) -> str:
    """Return the Swagger UI bootstrap as a standalone JavaScript file.

    FastAPI inlines this snippet into its /docs page. An inline script is
    blocked by ``script-src 'self'`` (issue #172), so it lives in its own
    same-origin file here - the same fix issue #145 chose for the SPA's
    theme bootstrap script.

    The URLs are injected by the server (the redirect URL is resolved
    against the page's own origin at runtime), so the page keeps working
    when the app is served under a root path.
    """
    # Every value is rendered as a JavaScript expression: the plain
    # parameters are JSON literals, the OAuth2 redirect URL is resolved
    # against the page's own origin at runtime.
    options = [
        f"    {json.dumps(key)}: {json.dumps(value)}"
        for key, value in _SWAGGER_UI_PARAMETERS.items()
    ]
    options.append(f"    {json.dumps('url')}: {json.dumps(openapi_url)}")
    options.append(
        f"    {json.dumps('oauth2RedirectUrl')}: "
        f"window.location.origin + {json.dumps(oauth2_redirect_url)}"
    )
    # `SwaggerUIBundle.presets.apis` is the only preset that ships inside
    # swagger-ui-bundle.js. The standalone preset lives in a separate file
    # (swagger-ui-standalone-preset.js) which is not part of the bundle -
    # and the plain "BaseLayout" does not need it.
    options.append('    "presets": [SwaggerUIBundle.presets.apis]')
    options = ",\n".join(options)
    return (
        "// Swagger UI bootstrap for the self-hosted /docs page (issue #172).\n"
        "//\n"
        "// This file is served from the app's own origin instead of being inlined\n"
        "// into the page: the Content-Security-Policy (issue #98) allows\n"
        "// `script-src 'self'` only, so an inline <script> is blocked - which is\n"
        "// exactly what blanked the CDN-hosted page (issue #172).\n"
        "window.ui = SwaggerUIBundle({\n"
        f"{options}\n"
        "});\n"
    )


def swagger_ui_html(
    *,
    title: str,
    swagger_js_url: str,
    swagger_css_url: str,
    favicon_url: str,
    init_js_url: str,
) -> str:
    """Return the HTML of the self-hosted Swagger UI page.

    Every script is an external, same-origin file - there is no inline
    script, so the strict CSP of issue #98 applies unchanged.
    """
    return f"""<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link type="text/css" rel="stylesheet" href="{swagger_css_url}">
<link rel="shortcut icon" href="{favicon_url}">
<title>{title}</title>
</head>
<body>
<div id="swagger-ui">
</div>
<script src="{swagger_js_url}"></script>
<!-- `SwaggerUIBundle` is now available on the page -->
<script src="{init_js_url}"></script>
</body>
</html>
"""


def redoc_html(*, title: str, openapi_url: str, redoc_js_url: str, favicon_url: str) -> str:
    """Return the HTML of the self-hosted ReDoc page.

    ReDoc's standalone bundle initialises the ``<redoc>`` element itself,
    so - as in FastAPI's own /redoc page - there is no inline script here
    either.
    """
    return f"""<!DOCTYPE html>
<html>
<head>
<title>{title}</title>
<!-- needed for adaptive design -->
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="shortcut icon" href="{favicon_url}">
<!--
ReDoc doesn't change outer page styles
-->
<style>
  body {{
    margin: 0;
    padding: 0;
  }}
</style>
</head>
<body>
<noscript>
    ReDoc requires Javascript to function. Please enable it to browse the documentation.
</noscript>
<redoc spec-url="{openapi_url}"></redoc>
<script src="{redoc_js_url}"> </script>
</body>
</html>
"""


def oauth2_redirect_js() -> str:
    """Return the Swagger UI OAuth2 redirect handler as a JavaScript file.

    The logic is the one FastAPI inlines into its /docs/oauth2-redirect
    page, which FastAPI itself copied from swagger-ui's
    ``dist/oauth2-redirect.html`` (Apache-2.0). It is kept in an external
    file for the same reason as the Swagger UI bootstrap: an inline
    script is blocked by ``script-src 'self'`` (issue #172).

    Swagger UI opens this page in a popup during the authorization-code
    flow and reads the result back through ``window.opener``.
    """
    return """// Swagger UI OAuth2 redirect handler (issue #172).
//
// The logic below is FastAPI's (which copied it from swagger-ui's
// dist/oauth2-redirect.html, Apache-2.0). It lives in an external file
// because the Content-Security-Policy (issue #98) allows
// `script-src 'self'` only - an inline script would be blocked.
'use strict';
function run () {
    var oauth2 = window.opener.swaggerUIRedirectOauth2;
    var sentState = oauth2.state;
    var redirectUrl = oauth2.redirectUrl;
    var isValid, qp, arr;

    if (/code|token|error/.test(window.location.hash)) {
        qp = window.location.hash.substring(1).replace('?', '&');
    } else {
        qp = location.search.substring(1);
    }

    arr = qp.split("&");
    arr.forEach(function (v,i,_arr) { _arr[i] = '"' + v.replace('=', '":"') + '"';});
    qp = qp ? JSON.parse('{' + arr.join() + '}',
            function (key, value) {
                return key === "" ? value : decodeURIComponent(value);
            }
    ) : {};

    isValid = qp.state === sentState;

    if ((
      oauth2.auth.schema.get("flow") === "accessCode" ||
      oauth2.auth.schema.get("flow") === "authorizationCode" ||
      oauth2.auth.schema.get("flow") === "authorization_code"
    ) && !oauth2.auth.code) {
        if (!isValid) {
            oauth2.errCb({
                authId: oauth2.auth.name,
                source: "auth",
                level: "warning",
                message: "Authorization may be unsafe, passed state was changed in server. The passed state wasn't returned from auth server."
            });
        }

        if (qp.code) {
            delete oauth2.state;
            oauth2.auth.code = qp.code;
            oauth2.callback({auth: oauth2.auth, redirectUrl: redirectUrl});
        } else {
            let oauthErrorMsg;
            if (qp.error) {
                oauthErrorMsg = "["+qp.error+"]: " +
                    (qp.error_description ? qp.error_description+ ". " : "no accessCode received from the server. ") +
                    (qp.error_uri ? "More info: "+qp.error_uri : "");
            }

            oauth2.errCb({
                authId: oauth2.auth.name,
                source: "auth",
                level: "error",
                message: oauthErrorMsg || "[Authorization failed]: no accessCode received from the server."
            });
        }
    } else {
        oauth2.callback({auth: oauth2.auth, token: qp, isValid: isValid, redirectUrl: redirectUrl});
    }
    window.close();
}

if (document.readyState !== 'loading') {
    run();
} else {
    document.addEventListener('DOMContentLoaded', function () {
        run();
    });
}
"""


def oauth2_redirect_html(*, script_url: str) -> str:
    """Return the HTML of the Swagger UI OAuth2 redirect page.

    The page only loads the external handler script - the inline script
    FastAPI uses here would be blocked by the CSP.
    """
    return f"""<!doctype html>
<html lang="en-US">
<head>
    <title>Swagger UI: OAuth2 Redirect</title>
</head>
<body>
<script src="{script_url}"></script>
</body>
</html>
"""


def register_api_docs(
    app: FastAPI,
    *,
    openapi_url: str,
    title: str,
    docs_url: str = "/docs",
    redoc_url: str = "/redoc",
    assets_url: str = DOCS_ASSETS_URL,
) -> None:
    """Register the self-hosted documentation pages on ``app``.

    Replaces FastAPI's built-in ``/docs`` and ``/redoc`` routes, which
    depend on a CDN and on an inline script and therefore render blank
    under this app's Content-Security-Policy (issue #172).

    The routes are registered without ``include_in_schema`` so the
    documentation pages do not show up in the OpenAPI schema - exactly
    like FastAPI's own documentation routes.
    """
    assets_directory = _assets_directory()
    oauth2_redirect_url = f"{docs_url}/oauth2-redirect"
    init_js_url = f"{docs_url}/swagger-ui-init.js"
    redirect_js_url = f"{docs_url}/oauth2-redirect.js"

    @app.get(docs_url, include_in_schema=False)
    async def swagger_ui_docs(request: Request) -> HTMLResponse:
        root = request.scope.get("root_path") or ""
        return HTMLResponse(
            swagger_ui_html(
                title=f"{title} - Swagger UI",
                swagger_js_url=f"{root}{assets_url}/swagger-ui-bundle.js",
                swagger_css_url=f"{root}{assets_url}/swagger-ui.css",
                favicon_url=f"{root}{assets_url}/favicon.png",
                init_js_url=f"{root}{init_js_url}",
            )
        )

    @app.get(init_js_url, include_in_schema=False)
    async def swagger_ui_init(request: Request) -> Response:
        root = request.scope.get("root_path") or ""
        return Response(
            content=swagger_ui_init_js(
                openapi_url=f"{root}{openapi_url}",
                oauth2_redirect_url=f"{root}{oauth2_redirect_url}",
            ),
            media_type="application/javascript",
        )

    @app.get(oauth2_redirect_url, include_in_schema=False)
    async def swagger_ui_oauth2_redirect(request: Request) -> HTMLResponse:
        root = request.scope.get("root_path") or ""
        return HTMLResponse(
            oauth2_redirect_html(script_url=f"{root}{redirect_js_url}")
        )

    @app.get(redirect_js_url, include_in_schema=False)
    async def swagger_ui_oauth2_redirect_script() -> Response:
        return Response(
            content=oauth2_redirect_js(),
            media_type="application/javascript",
        )

    @app.get(redoc_url, include_in_schema=False)
    async def redoc_docs(request: Request) -> HTMLResponse:
        root = request.scope.get("root_path") or ""
        return HTMLResponse(
            redoc_html(
                title=f"{title} - ReDoc",
                openapi_url=f"{root}{openapi_url}",
                redoc_js_url=f"{root}{assets_url}/redoc.standalone.js",
                favicon_url=f"{root}{assets_url}/favicon.png",
            )
        )

    # The bundled Swagger UI / ReDoc files. Mounted on the app's own
    # origin so that `script-src 'self'` and `img-src 'self'` allow them
    # without the policy having to name a third-party host.
    app.mount(
        assets_url,
        StaticFiles(directory=str(assets_directory)),
        name="docs-assets",
    )
