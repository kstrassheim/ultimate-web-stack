"""Regression coverage for issue #172: the API documentation pages must
render inside the app's own Content-Security-Policy.

Issue #172: FastAPI's built-in ``/docs`` and ``/redoc`` pages load
Swagger UI / ReDoc from ``cdn.jsdelivr.net`` and inline a bootstrap
script. The app's CSP (issue #98) allows ``script-src 'self'`` and
nothing else, so the browser blocked every one of those assets and
``/docs`` rendered as a blank white page.

The fix serves the documentation from the app itself: the UI bundle is
served from the app's own origin and every script is an external file,
so the policy does not have to be weakened. These tests pin that:

* no page contains an inline ``<script>`` (it would be blocked);
* no page references a third-party origin (it would be blocked);
* every script the pages load is served by the app itself;
* the CSP on the documentation responses is still the strict one;
* no ReDoc page and no ReDoc bundle are exposed - the ReDoc bundle
  needs a ``blob:`` Web Worker and hard-codes a third-party logo, so it
  cannot be served under this policy without weakening it.
"""

from html.parser import HTMLParser

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api_docs
from api_docs import register_api_docs
from main import SecurityHeadersMiddleware

# The origins FastAPI's built-in documentation pages pull their assets
# from. The CSP of issue #98 blocks all of them - that is what blanked
# the page (issue #172). `cdn.redoc.ly` is the logo the ReDoc bundle
# hard-codes: the ReDoc page is not exposed at all, so nothing may
# reference it either.
THIRD_PARTY_ORIGINS = (
    "cdn.jsdelivr.net",
    "fastapi.tiangolo.com",
    "cdn.redoc.ly",
)


class _ScriptTagParser(HTMLParser):
    """Collect the script tags of an HTML document.

    A real HTML parser is used instead of a regular expression: browsers
    accept sloppy markup (upper case tag names, whitespace before the
    closing bracket, attributes in any order), and a regex that tries to
    cope with that is exactly what CodeQL flags as an unsafe HTML filter
    (``py/bad-tag-filter``). The parser also gives the same treatment
    as the browser, so a page that passes here renders in the browser.
    """

    def __init__(self) -> None:
        super().__init__()
        self.sources: list[str] = []
        self.inline_bodies: list[str] = []
        self._body: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag != "script":
            return
        attributes = dict(attrs)
        if "src" in attributes:
            self.sources.append(attributes["src"] or "")
            self._body = None
        else:
            self._body = []

    def handle_endtag(self, tag):
        if tag != "script":
            return
        if self._body is not None:
            self.inline_bodies.append("".join(self._body))
        self._body = None

    def handle_data(self, data):
        if self._body is not None:
            self._body.append(data)


def _parse_scripts(html: str) -> _ScriptTagParser:
    parser = _ScriptTagParser()
    parser.feed(html)
    parser.close()
    return parser


def _script_sources(html: str) -> list:
    """Return the ``src`` of every ``<script>`` tag in ``html``."""
    return _parse_scripts(html).sources


def _inline_script_bodies(html: str) -> list:
    """Return the body of every ``<script>`` tag that has no ``src``.

    An inline script is exactly what ``script-src 'self'`` blocks, so
    the documentation pages must not contain one.
    """
    return _parse_scripts(html).inline_bodies


def _csp_sources(csp: str, directive: str) -> list:
    """Return the source tokens of one CSP directive.

    Mirrors the helper in main_test.py: the header looks like
    ``default-src 'self'; script-src 'self'; ...``.
    """
    for raw in csp.split(";"):
        parts = raw.strip().split(maxsplit=1)
        if parts and parts[0] == directive:
            if len(parts) == 1:
                return []
            return parts[1].split()
    return []


@pytest.fixture
def docs_app():
    """A bare app with the self-hosted documentation pages registered.

    The security headers middleware of issue #98 is added as well, so the
    CSP under test is the one the app really sends.
    """
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url="/openapi.json")
    register_api_docs(app, openapi_url="/openapi.json", title="Test API")
    app.add_middleware(SecurityHeadersMiddleware)
    return app


@pytest.fixture
def docs_client(docs_app):
    return TestClient(docs_app)


class TestApiDocsPages:
    """The documentation pages the app serves itself (issue #172)."""

    def test_docs_page_is_served(self, docs_client):
        response = docs_client.get("/docs")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")

    def test_redoc_page_is_not_exposed(self, docs_client):
        """There is no ReDoc page (issue #172).

        The ReDoc bundle builds its search index in a ``blob:`` Web
        Worker and hard-codes a third-party logo, so serving it under
        this app's CSP would need either a weaker policy or a patched
        vendor bundle. The issue allows the rendered documentation not
        to be exposed - the Swagger UI page and ``/openapi.json`` cover
        the same ground.
        """
        response = docs_client.get("/redoc")
        assert response.status_code == 404

    def test_oauth2_redirect_page_is_served(self, docs_client):
        """Swagger UI needs the redirect page for the authorization-code
        flow (the Entra ID scheme is a PKCE code flow)."""
        response = docs_client.get("/docs/oauth2-redirect")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")

    @pytest.mark.parametrize("path", ["/docs", "/docs/oauth2-redirect"])
    def test_pages_contain_no_inline_script(self, docs_client, path):
        """An inline <script> is blocked by `script-src 'self'` (issue #98)
        - it is what blanked the page in the first place (issue #172)."""
        html = docs_client.get(path).text
        inline = _inline_script_bodies(html)
        assert not inline, (
            f"{path} must not contain an inline <script>: the CSP allows "
            f"`script-src 'self'` only, so it would be blocked. Found: {inline}"
        )

    @pytest.mark.parametrize("path", ["/docs", "/docs/oauth2-redirect"])
    def test_pages_reference_no_third_party_origin(self, docs_client, path):
        """A third-party asset is blocked by the CSP as well - the CDN
        assets are exactly what the built-in pages used (issue #172)."""
        html = docs_client.get(path).text
        for origin in THIRD_PARTY_ORIGINS:
            assert origin not in html, (
                f"{path} must not reference {origin}: the CSP does not allow "
                "that origin, so the asset would be blocked."
            )

    @pytest.mark.parametrize("path", ["/docs", "/docs/oauth2-redirect"])
    def test_pages_only_load_same_origin_scripts(self, docs_client, path):
        """Every script the page loads must come from the app itself, so
        `script-src 'self'` allows it."""
        html = docs_client.get(path).text
        sources = _script_sources(html)
        assert sources, f"{path} must load at least one script"
        for source in sources:
            assert source.startswith("/"), (
                f"{path} loads {source}, which is not a same-origin path - "
                "the CSP would block it."
            )

    def test_docs_page_loads_the_local_swagger_ui_assets(self, docs_client):
        html = docs_client.get("/docs").text
        assert "/docs-static/swagger-ui-bundle.js" in _script_sources(html)
        assert "/docs-static/swagger-ui.css" in html
        assert "/docs-static/favicon.png" in html

    def test_redoc_bundle_is_not_served(self, docs_client):
        """The ReDoc bundle is not reachable either - it would carry the
        third-party logo URL into the app (issue #172)."""
        response = docs_client.get("/docs-static/redoc.standalone.js")
        assert response.status_code == 404

    def test_swagger_ui_bootstrap_is_an_external_file(self, docs_client):
        """The bootstrap that initialises Swagger UI lives in its own
        same-origin file instead of inline in the page."""
        html = docs_client.get("/docs").text
        assert "/docs/swagger-ui-init.js" in _script_sources(html)

        response = docs_client.get("/docs/swagger-ui-init.js")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/javascript")
        script = response.text
        assert "SwaggerUIBundle(" in script
        assert '"/openapi.json"' in script
        assert "/docs/oauth2-redirect" in script

    def test_oauth2_redirect_handler_is_an_external_file(self, docs_client):
        html = docs_client.get("/docs/oauth2-redirect").text
        assert "/docs/oauth2-redirect.js" in _script_sources(html)

        response = docs_client.get("/docs/oauth2-redirect.js")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/javascript")
        assert "swaggerUIRedirectOauth2" in response.text

    @pytest.mark.parametrize(
        "name,content_type",
        [
            ("swagger-ui-bundle.js", "javascript"),
            ("swagger-ui.css", "text/css"),
            ("favicon.png", "image/png"),
        ],
    )
    def test_bundled_assets_are_served_from_the_app(
        self, docs_client, name, content_type
    ):
        """The Swagger UI files are served by the app itself, so the CSP
        does not have to name a CDN."""
        response = docs_client.get(f"/docs-static/{name}")
        assert response.status_code == 200
        assert content_type in response.headers["content-type"]
        assert response.content

    def test_only_the_needed_assets_are_served(self, docs_client):
        """The asset route serves an allow list, not the whole directory
        of the ``fastapi-offline`` package - so no other bundled file
        (the ReDoc bundle among them) can be reached."""
        response = docs_client.get("/docs-static/anything-else.js")
        assert response.status_code == 404

    def test_docs_pages_stay_out_of_the_openapi_schema(self, docs_client):
        """The documentation routes are not part of the API surface."""
        schema = docs_client.get("/openapi.json").json()
        assert "/docs" not in schema["paths"]
        assert "/redoc" not in schema["paths"]


class TestScriptTagParsing:
    """The helper the page assertions are built on.

    It parses the HTML the way a browser does, so sloppy markup is
    recognised exactly as the browser would recognise it - an inline
    script in any spelling is an inline script for the CSP.
    """

    def test_external_scripts_are_found(self):
        html = '<script src="/docs-static/swagger-ui-bundle.js"></script>'
        assert _script_sources(html) == ["/docs-static/swagger-ui-bundle.js"]
        assert _inline_script_bodies(html) == []

    def test_inline_script_is_found(self):
        html = "<script>window.alert(1)</script>"
        assert _script_sources(html) == []
        assert _inline_script_bodies(html) == ["window.alert(1)"]

    def test_upper_case_tags_are_recognised(self):
        """HTML tag names are case-insensitive - a ``<SCRIPT>`` is just as
        blockable by the CSP as a ``<script>``."""
        html = '<SCRIPT SRC="/x.js"></SCRIPT><SCRIPT>alert(1)</SCRIPT>'
        assert _script_sources(html) == ["/x.js"]
        assert _inline_script_bodies(html) == ["alert(1)"]

    def test_sloppy_end_tags_are_recognised(self):
        """Browsers accept ``</script >`` and ``</script foo="bar">`` as
        the end of a script, so the parser must too - a regex that did
        not would let an inline script slip through."""
        html = '<script src="/x.js"></script ><script>alert(1)</script foo="bar">'
        assert _script_sources(html) == ["/x.js"]
        assert _inline_script_bodies(html) == ["alert(1)"]

    def test_multiple_scripts_keep_their_order(self):
        html = (
            '<script src="/one.js"></script>'
            '<script>alert(1)</script>'
            '<script src="/two.js"></script>'
        )
        assert _script_sources(html) == ["/one.js", "/two.js"]
        assert _inline_script_bodies(html) == ["alert(1)"]


class TestApiDocsUnderTheStrictCsp:
    """The pages must render under the CSP of issue #98 - unchanged."""

    def test_docs_response_carries_the_strict_csp(self, docs_client):
        csp = docs_client.get("/docs").headers["content-security-policy"]
        assert _csp_sources(csp, "script-src") == ["'self'"]
        assert _csp_sources(csp, "default-src") == ["'self'"]
        assert _csp_sources(csp, "img-src") == [
            "'self'",
            "data:",
            "https://graph.microsoft.com",
        ]

    def test_asset_responses_carry_the_csp_too(self, docs_client):
        csp = docs_client.get("/docs-static/swagger-ui-bundle.js").headers[
            "content-security-policy"
        ]
        assert _csp_sources(csp, "script-src") == ["'self'"]

    def test_the_policy_was_not_relaxed_for_the_documentation(self, docs_client):
        """The pages are served under the unchanged policy of issue #98.

        In particular there is no ``worker-src`` directive: a
        ``worker-src 'self' blob:`` would allow blob workers, which is
        what the ReDoc bundle needs and what the issue explicitly does
        not want (a relaxed policy instead of a stricter one).
        """
        csp = docs_client.get("/docs").headers["content-security-policy"]
        assert "worker-src" not in csp
        assert "blob:" not in csp
        assert "unsafe-inline" not in _csp_sources(csp, "script-src")


class TestApiDocsHelpers:
    """Unit-level coverage of the page builders."""

    def test_swagger_ui_init_js_uses_the_given_urls(self):
        script = api_docs.swagger_ui_init_js(
            openapi_url="/openapi.json",
            oauth2_redirect_url="/docs/oauth2-redirect",
        )
        assert '"url": "/openapi.json"' in script
        assert 'window.location.origin + "/docs/oauth2-redirect"' in script
        # The parameters FastAPI's own /docs page uses.
        assert '"dom_id": "#swagger-ui"' in script
        assert '"deepLinking": true' in script

    def test_swagger_ui_init_js_escapes_the_urls(self):
        """The URLs are embedded in a JavaScript file, so a quote in them
        must not break out of the string literal."""
        script = api_docs.swagger_ui_init_js(
            openapi_url='/openapi.json";alert(1);//',
            oauth2_redirect_url="/docs/oauth2-redirect",
        )
        assert "alert(1)" in script
        assert '\\";alert(1)' in script or '\\u0022' in script
        # The injected value must stay inside a single string literal.
        assert script.count('"url": "') == 1

    def test_swagger_ui_html_has_no_inline_script(self):
        html = api_docs.swagger_ui_html(
            title="Test API - Swagger UI",
            swagger_js_url="/docs-static/swagger-ui-bundle.js",
            swagger_css_url="/docs-static/swagger-ui.css",
            favicon_url="/docs-static/favicon.png",
            init_js_url="/docs/swagger-ui-init.js",
        )
        assert not _inline_script_bodies(html)
        assert _script_sources(html) == [
            "/docs-static/swagger-ui-bundle.js",
            "/docs/swagger-ui-init.js",
        ]

    def test_oauth2_redirect_html_has_no_inline_script(self):
        html = api_docs.oauth2_redirect_html(script_url="/docs/oauth2-redirect.js")
        assert not _inline_script_bodies(html)
        assert _script_sources(html) == ["/docs/oauth2-redirect.js"]

    def test_oauth2_redirect_js_keeps_the_swagger_ui_contract(self):
        """The handler has to talk to Swagger UI the way the upstream
        oauth2-redirect page does."""
        script = api_docs.oauth2_redirect_js()
        assert "window.opener.swaggerUIRedirectOauth2" in script
        assert "oauth2.callback(" in script
        assert "window.close()" in script

    def test_missing_bundled_assets_are_reported_clearly(self, monkeypatch, tmp_path):
        """A broken installation must fail with a helpful message instead
        of 404-ing every asset."""
        broken = tmp_path / "static"
        broken.mkdir()
        monkeypatch.setattr(api_docs.fastapi_offline, "__file__", str(broken / "__init__.py"))
        with pytest.raises(RuntimeError) as excinfo:
            api_docs._assets_directory()
        message = str(excinfo.value)
        assert "fastapi-offline" in message
        assert "swagger-ui-bundle.js" in message
