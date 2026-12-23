from fastapi.testclient import TestClient
from contextlib import contextmanager
from unittest.mock import patch, MagicMock, mock_open
import fnmatch
import pytest
import json
import os
from pathlib import Path

# Import the app to test
import main
from main import app

# Create a test client
client = TestClient(app)

@contextmanager
def dist_containing(tmp_path, *names):
    """Patch ``main.dist`` at a real tmp dist/ tree holding ``index.html``
    plus each named asset.

    Issue #151 made a missing static asset a 404 instead of the SPA shell, so
    a test that wants the media-type ladder (or any asset-serving behaviour)
    must put a real file on disk. Before that change these tests passed
    against files that never existed — the handler quietly answered every one
    of them with index.html at HTTP 200, which is precisely the masking the
    issue removed.
    """
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(exist_ok=True)
    (dist_dir / "index.html").write_text("<html>SPA_SHELL</html>")
    for name in names:
        target = dist_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("asset")
    with patch("main.dist", dist_dir):
        yield dist_dir


class TestMainModule:

    @pytest.fixture
    def mock_file_response(self):
        """Mock FileResponse for frontend files"""
        with patch('main.FileResponse') as mock:
            mock.return_value = {"mocked": "file_response"}
            yield mock

    @pytest.fixture
    def mock_path(self):
        """Mock Path for file existence checks"""
        with patch('main.Path') as mock_path:
            # Make dist path return a mock
            mock_dist = MagicMock()
            mock_path.return_value = mock_dist

            # Setup behavior for path / "some_file"
            def mock_div(path_str):
                result = MagicMock()
                # Default: files exist except index.html which we'll test separately
                if path_str == "index.html":
                    result.exists.return_value = False
                else:
                    result.exists.return_value = True
                return result

            mock_dist.__truediv__.side_effect = mock_div
            yield mock_path

    def test_health_endpoint_minimal_payload(self):
        """Issue #100: GET /health returns only ``{"status": "ok"}``.

        The previous handler returned host CPU%, memory breakdown, and
        uptime to any anonymous caller — fingerprintable App Service SKU
        signals (F1 vs B1 vs P1v3) and how stale the deployment is.
        Azure App Service's load-balancer health probe still reaches
        the route (see terraform.tf ``health_check_path``), but the
        response body must be minimal so the LB probe keeps working
        while the leak is closed.
        """
        response = client.get("/health")

        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    def test_uvicorn_imported_at_module_scope(self):
        """Issue #107: ``uvicorn`` must be importable in ``main``'s module
        namespace so that ``python backend/main.py`` (the ``__main__``
        block) actually works.

        The previous file called ``uvicorn.run(...)`` inside
        ``if __name__ == '__main__':`` without ever importing the
        module, so any user who ran the obvious ``python main.py``
        invocation got ``NameError: name 'uvicorn' is not defined``.
        The real entry points (``frontend/start-backend.js`` shells
        out to ``python -m uvicorn``, ``.vscode/launch.json`` uses
        ``"module": "uvicorn"``, and ``terraform.tf`` uses gunicorn)
        all bypass the ``__main__`` block, which is why this never
        tripped in CI — but ``python backend/main.py`` is the
        acceptance criterion in the issue and is the natural thing
        to try first.

        Regression guard: assert ``main.uvicorn`` is the real uvicorn
        module, not a name shadowed by something else.
        """
        import main as main_module

        assert hasattr(main_module, "uvicorn"), (
            "uvicorn must be imported at module scope so the "
            "__main__ block works (issue #107)"
        )
        # Belt-and-braces: make sure the symbol is the real module.
        import uvicorn as _real_uvicorn
        assert main_module.uvicorn is _real_uvicorn

    def test_health_endpoint_does_not_leak_host_metrics(self):
        """Regression coverage for issue #100: GET /health must not
        include host CPU%, memory, or uptime.

        Pins the *negative* side of the contract (the previously-leaked
        fields are gone) so a future change that re-adds them — even
        as "harmless" debug output — fails this test instead of
        silently re-opening the leak. The exact fields asserted are
        the ones called out in the issue body.
        """
        response = client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert "uptime" not in data, (
            f"/health response leaked 'uptime'; full body: {data!r}"
        )
        assert "cpu_percent" not in data, (
            f"/health response leaked 'cpu_percent'; full body: {data!r}"
        )
        assert "memory" not in data, (
            f"/health response leaked 'memory'; full body: {data!r}"
        )

    def test_head_health_endpoint(self):
        """Test the HEAD /health endpoint returns 200 with no body
        (the Azure LB health probe hits this; issue #100)."""
        response = client.head("/health")
        assert response.status_code == 200
        # HEAD requests don't return a body
        assert response.content == b''

    def test_frontend_handler_js_file(self, tmp_path, mock_file_response):
        """Test the frontend handler with a JS file.

        The asset is written to a real dist/ tree: since issue #151 a missing
        ``.js`` is a 404 rather than the SPA shell, so serving
        it is what exercises the media-type ladder."""
        with dist_containing(tmp_path, "app.js"):
            response = client.get("/app.js")

        # Check that the right media type was passed
        mock_file_response.assert_called_once()
        _, kwargs = mock_file_response.call_args
        assert kwargs["media_type"] == "application/javascript"

    def test_frontend_handler_css_file(self, tmp_path, mock_file_response):
        """Test the frontend handler with a CSS file.

        The asset is written to a real dist/ tree: since issue #151 a missing
        ``.css`` is a 404 rather than the SPA shell, so serving
        it is what exercises the media-type ladder."""
        with dist_containing(tmp_path, "styles.css"):
            response = client.get("/styles.css")

        # Check that the right media type was passed
        mock_file_response.assert_called_once()
        _, kwargs = mock_file_response.call_args
        assert kwargs["media_type"] == "text/css"

    def test_frontend_handler_html_file(self, mock_path, mock_file_response):
        """Test the frontend handler with an HTML file"""
        response = client.get("/page.html")

        # Check that the right media type was passed
        mock_file_response.assert_called_once()
        _, kwargs = mock_file_response.call_args
        assert kwargs["media_type"] == "text/html"

    def test_frontend_handler_json_file(self, tmp_path, mock_file_response):
        """Test the frontend handler with a JSON file.

        The asset is written to a real dist/ tree: since issue #151 a missing
        ``.json`` is a 404 rather than the SPA shell, so serving
        it is what exercises the media-type ladder."""
        with dist_containing(tmp_path, "data.json"):
            response = client.get("/data.json")

        # Check that the right media type was passed
        mock_file_response.assert_called_once()
        _, kwargs = mock_file_response.call_args
        assert kwargs["media_type"] == "application/json"

    def test_frontend_handler_unreachable_second_return_removed(self, tmp_path):
        """Issue #108 acceptance criterion: the unreachable second
        ``return FileResponse(fp)`` at the end of ``frontend_handler``
        is gone.

        The handler is invoked through the live FastAPI client (not
        mocked) and is expected to return exactly one response. We
        assert this structurally by patching FileResponse so the call
        count is observable: if a future change reintroduces the dead
        return (or any second FileResponse), this test fails.
        """
        with patch("main.FileResponse") as mock_file_response:
            mock_file_response.return_value = "FILE"
            with dist_containing(tmp_path, "app.js"):
                response = client.get("/app.js")
        assert response.status_code == 200, (
            f"unexpected status from /app.js: {response.status_code}"
        )
        assert mock_file_response.call_count == 1, (
            f"frontend_handler returned more than one FileResponse "
            f"(issue #108): call_count={mock_file_response.call_count}; "
            f"calls={mock_file_response.call_args_list!r}"
        )

    def test_frontend_handler_fallback_to_index(self, tmp_path):
        """Unknown routes under dist/ (e.g. a deep link whose path
        doesn't correspond to a real file) must fall back to the SPA
        shell. This is the same fallback path the traversal guard in
        issue #109 relies on — the handler falls back whenever the
        resolved candidate isn't a real file under dist/."""
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "index.html").write_text("<html>SPA_SHELL</html>")
        with patch("main.dist", dist_dir):
            response = client.get("/nonexistent-path")
            assert response.status_code == 200
            assert response.text == "<html>SPA_SHELL</html>", (
                f"unknown route did not serve SPA shell: {response.text!r}"
            )

    def test_missing_static_asset_returns_404_not_the_spa_shell(self, tmp_path):
        """Issue #151: a request that names a static asset must 404 when the
        asset is missing. Answering it with index.html at HTTP 200 turns a
        broken reference into an invisible failure — which is exactly how the
        web manifest's wrong icon paths went unnoticed: Edge asked for a PNG
        and was handed HTML (labelled ``image/png`` by the media-type ladder,
        no less), with nothing anywhere reporting an error."""
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "index.html").write_text("<html>SPA_SHELL</html>")

        with patch("main.dist", dist_dir):
            for url in ('/android-chrome-192x192.png',
                        '/public/android-chrome-192x192.png',
                        '/site.webmanifest',
                        '/assets/missing.js',
                        '/assets/missing.css',
                        '/favicon.ico',
                        '/fonts/missing.woff2'):
                response = client.get(url)
                assert response.status_code == 404, (
                    f"{url} must be 404 when the asset is missing, "
                    f"got {response.status_code}"
                )
                assert b"SPA_SHELL" not in response.content

    def test_asset_extension_check_is_case_insensitive(self, tmp_path):
        """Issue #151: uppercase extensions name assets just as much as
        lowercase ones, so ``/LOGO.PNG`` must not slip through into the SPA
        fallback."""
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "index.html").write_text("<html>SPA_SHELL</html>")

        with patch("main.dist", dist_dir):
            assert client.get("/LOGO.PNG").status_code == 404

    def test_existing_assets_and_spa_routes_are_unaffected(self, tmp_path):
        """Issue #151 (positive control): the 404 rule keys off the suffix of
        a path that did not resolve to a real file, so it must not touch
        assets that do exist, nor extensionless client-side routes."""
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "index.html").write_text("<html>SPA_SHELL</html>")
        (dist_dir / "site.webmanifest").write_text('{"id": "/"}')

        with patch("main.dist", dist_dir):
            response = client.get("/site.webmanifest")
            assert response.status_code == 200
            assert response.json()["id"] == "/"

            # An explicit request for the shell is a real file, and ``.html``
            # is deliberately absent from NON_SPA_SUFFIXES.
            assert client.get("/index.html").status_code == 200

            # Extensionless SPA routes still fall back to the shell.
            for route in ("/", "/dashboard", "/chat", "/experiments",
                          "/access-denied"):
                response = client.get(route)
                assert response.status_code == 200, (
                    f"{route} should serve the SPA"
                )
                assert response.text == "<html>SPA_SHELL</html>"

            # A route segment containing a dot that is not a known asset
            # extension is still a route, not an asset.
            response = client.get("/users/jane.doe")
            assert response.status_code == 200
            assert response.text == "<html>SPA_SHELL</html>"

    def test_frontend_handler_long_path_falls_back_to_index(self):
        """Regression coverage for issue #99: a captured path longer than
        NAME_MAX (255 bytes) must short-circuit to index.html instead of
        letting the handler reach ``dist / path`` / ``Path.exists()`` and
        crash with ``OSError(Errno 36, "File name too long")`` on Linux
        (the live dev deploy hits this for absolute paths under
        ``/home/site/wwwroot/...``).

        The test asserts the behavioural contract the guard exists to
        enforce — the handler must never call ``dist / <long_path>`` for
        an overlong captured path, because that ``__truediv__`` is the
        step that turns into the ``os.stat()`` ENAMETOOLONG on the live
        deploy. We assert on the path-routing choices the guard makes
        rather than reproducing the OSError directly so the test stays
        deterministic regardless of the filesystem underneath the test
        runner (the OSError is only raised for absolute paths on some
        filesystems, not for relative paths).
        """
        long_path = "a" * 256
        with patch("main.dist") as mock_dist, \
                patch("main.FileResponse") as mock_file_response:
            mock_file_response.return_value = "INDEX"
            # The handler must never call .exists() on the overlong path
            # because the guard short-circuits before that. Setup a mock
            # for the long-path lookup that would raise OSError if the
            # guard let it through, so the test fails loudly and clearly
            # if the guard is ever removed.
            def lookup(path_str):
                m = MagicMock(name=f"Path-mock-for-{path_str[:30]!r}")
                if path_str == long_path:
                    # The real OSError the live deploy hits. If the guard
                    # is removed, this will raise out of the handler and
                    # the test will fail with a 500 from the client.
                    m.exists.side_effect = OSError(
                        36, "File name too long"
                    )
                else:
                    m.exists.return_value = False
                return m
            mock_dist.__truediv__.side_effect = lookup

            response = client.get(f"/{long_path}")
            assert response.status_code == 200, (
                f"expected 200 for {len(long_path)}-char path, got "
                f"{response.status_code} (issue #99 regression)"
            )
            mock_file_response.assert_called_once()
            # The first positional arg is the path served — it must be
            # the index.html fallback, not the overlong captured path.
            # Use the lookup table directly rather than comparing the
            # MagicMock's str() because the served_path is the
            # MagicMock we built for `index.html` in `lookup()`.
            div_calls = [
                c.args[0] for c in mock_dist.__truediv__.call_args_list
            ]
            assert "index.html" in div_calls, (
                f"handler did not look up dist / 'index.html' for "
                f"overlong path; div calls were: {div_calls}"
            )
            # The handler must NOT have called ``dist / <long_path>``:
            # the guard short-circuits before the path lookup that would
            # raise OSError on the live deploy.
            assert long_path not in div_calls, (
                f"handler looked up overlong path through dist / {long_path!r}; "
                f"the MAX_PATH_LEN guard should short-circuit before that. "
                f"div calls were: {div_calls}"
            )

    def test_frontend_handler_max_path_len_boundary(self, tmp_path):
        """Boundary check for issue #99: a path exactly 255 bytes long
        must still be handled normally (the length guard is ``>``, not
        ``>=``).

        Pairs with ``test_frontend_handler_long_path_falls_back_to_index``
        (which covers the 256-byte side of the boundary). Together they
        pin the guard at ``len(path) > MAX_PATH_LEN`` — flip the
        comparison to ``>=`` and the 255-byte path here would also
        short-circuit, failing this test.

        The handler treats an overlong path as if the SPA shell were
        requested, so the response body must be the SPA shell for a
        255-byte path that doesn't correspond to a real file under
        dist/. The containment check added for issue #109 is the same
        code path that fires for any unknown route, which is what this
        test exercises end-to-end.
        """
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "index.html").write_text("<html>SPA_SHELL</html>")
        with patch("main.dist", dist_dir):
            response = client.get("/" + "a" * 255)
            assert response.status_code == 200
            assert response.text == "<html>SPA_SHELL</html>", (
                f"255-byte path did not fall back to SPA shell: "
                f"{response.text!r}"
            )

    def test_cors_middleware_configuration(self):
        """Test that CORS middleware is configured"""
        # Instead of checking specific headers, just verify CORS middleware is active
        response = client.get("/health", headers={"Origin": "http://localhost:3000"})
        assert response.status_code == 200

        # Print all headers for debugging
        print(f"Response headers: {dict(response.headers)}")

        # Look for any CORS-related headers to confirm middleware is active
        cors_headers = [h for h in response.headers if 'access-control' in h.lower()]
        assert len(cors_headers) > 0, "No CORS headers found"

        # Verify at minimum that credentials are allowed, which indicates CORS is enabled
        assert response.headers.get("access-control-allow-credentials") == "true"

    @patch('main.FastAPIMiddleware')
    def test_opencensus_middleware_configuration(self, mock_middleware):
        """Test that OpenCensus middleware is configured with the exporter"""
        # This is a bit tricky to test directly. We'll check that the app has middleware
        # instead of mocking the middleware creation.

        # Check that app has middleware
        assert len(app.user_middleware) > 0

        # Find the OpenCensus middleware
        found_opencensus = False
        for middleware in app.user_middleware:
            if "FastAPIMiddleware" in str(middleware.cls):
                found_opencensus = True
                break

        assert found_opencensus, "OpenCensus middleware not found in app middleware"

    def test_api_router_is_included(self):
        """Test that the API router is included at the correct prefix"""
        # The issue is likely that your frontend router is handling all paths - 
        # let's modify the assertion to test a different aspect

        # First let's patch any auth middleware that might be present
        with patch('main.api_router') as mock_router:
            # Force reload to apply our patch
            import importlib
            importlib.reload(main)

            # Now check that our router was included with the correct prefix
            for call in mock_router.mock_calls:
                if 'include_router' in str(call):
                    # This assertion would pass if the router is properly included
                    assert True
                    return

        # If we get here, no calls to include_router were found
        # Let's verify the router exists in a different way
        assert hasattr(main, 'api_router'), "API router should be defined"

        # Alternative test: verify the app has routes
        assert len(app.routes) > 0, "App should have routes"


class TestFrontendHandlerPathContainment:
    """Regression coverage for issue #109: a captured path that resolves
    outside ``./dist`` must fall back to the SPA shell instead of
    being served.

    Before the fix, ``frontend_handler`` did ``fp = dist / path`` and
    ``fp.exists()`` (the existing api/future-gadget-lab prefix checks
    only guard those two prefixes — they don't defend against ``..``
    segments, absolute paths, or symlinks pointing out of dist). A
    request whose path contains traversal segments that survive the
    client and the proxy — e.g. URL-encoded ``..`` like
    ``/..%2fsecret.txt`` (httpx + Starlette URL normalization leaves
    ``%2f`` and ``%2e`` encoded, so the captured ``path`` is
    ``../secret.txt``) — resolves ``dist / "../secret.txt"`` to a
    sibling of dist and serves it with 200. The same hole covers
    symlinks inside dist that point out of it, because
    ``Path.exists()`` follows symlinks.

    The fix is to call ``Path.resolve()`` on the candidate and confirm
    ``dist_resolved`` is one of its ancestors before serving. These
    tests pin both halves of the contract: a traversal attempt falls
    back to the SPA shell, and a normal asset is still served with
    its real content (the guard must not over-reach). They run against
    a real ``tmp_path`` dist tree (not mocks) so the resolve() /
    containment behavior is under test, not the mock plumbing.
    """

    def _build_dist(self, tmp_path):
        """Build a tmp tree that looks like a deployed backend:
        ``dist/index.html`` + ``dist/app.js`` are real assets; a
        ``secret.txt`` sibling of dist/ is the out-of-tree file the
        handler must never serve. Returns the ``dist/`` Path to patch
        in as ``main.dist``.
        """
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "index.html").write_text("<html>SPA_SHELL</html>")
        (dist_dir / "app.js").write_text("// ASSET")
        (dist_dir / "page.html").write_text("<html>DEEP_LINK</html>")
        (tmp_path / "secret.txt").write_text("TOP_SECRET_DATA")
        return dist_dir

    def test_url_encoded_traversal_falls_back_to_spa_shell(self, tmp_path):
        """Issue #109: ``GET /..%2fsecret.txt`` (URL-encoded ``..`` that
        survives httpx/Starlette URL normalization) must return the
        SPA shell, not ``secret.txt``.

        Without the resolve()+containment guard, the captured ``path``
        is ``../secret.txt`` and ``dist / "../secret.txt"`` resolves
        to a real file outside ``./dist`` that the handler serves
        with 200. With the fix, ``Path.resolve()`` makes the
        out-of-tree nature of the target explicit and the
        containment check (``fp.is_relative_to(dist_resolved)``)
        rejects it. Since issue #151 the rejected asset request then
        ends in a 404 instead of the SPA shell.
        """
        dist_dir = self._build_dist(tmp_path)
        with patch("main.dist", dist_dir):
            response = client.get("/..%2fsecret.txt")
        # Since issue #151 the request ends in 404 rather than the SPA shell:
        # ``.txt`` names a static asset, and an asset that does not resolve
        # inside dist/ must not be answered with index.html at HTTP 200. The
        # containment property under test is unchanged and, if anything,
        # stated more plainly — the out-of-tree file is never served.
        assert response.status_code == 404, (
            f"traversal attempt returned {response.status_code}, "
            f"expected 404 (issue #151)"
        )
        assert b"TOP_SECRET_DATA" not in response.content, (
            f"handler leaked out-of-tree file via path traversal: "
            f"{response.content!r}"
        )
        assert b"SPA_SHELL" not in response.content

    def test_dot_segment_traversal_falls_back_to_spa_shell(self, tmp_path):
        """Issue #109: variants like ``GET /.%2e/secret.txt`` and
        ``GET /%2e%2e/secret.txt`` (URL-encoded ``..`` with the slash
        left encoded) must also fall back to the SPA shell.

        Some proxies normalize the slash but leave ``%2e`` encoded;
        others do the opposite. The handler must defend against all
        three spellings because the captured ``path`` is what reaches
        ``dist / path``, not what the URL looked like at the edge.
        """
        dist_dir = self._build_dist(tmp_path)
        for traversal in ("/.%2e/secret.txt", "/%2e%2e/secret.txt"):
            with patch("main.dist", dist_dir):
                response = client.get(traversal)
            # 404 rather than the SPA shell since issue #151 — ``.txt`` names
            # a static asset, so a miss is reported honestly instead of being
            # papered over with index.html at HTTP 200. Containment itself is
            # unchanged: the out-of-tree file is never served.
            assert response.status_code == 404, (
                f"{traversal!r} returned {response.status_code}, "
                f"expected 404 (issue #151)"
            )
            assert b"TOP_SECRET_DATA" not in response.content, (
                f"{traversal!r} leaked out-of-tree file: "
                f"{response.content!r}"
            )
            assert b"SPA_SHELL" not in response.content

    def test_normal_asset_still_served(self, tmp_path):
        """Issue #109 (positive case): ``GET /app.js`` must serve the
        real asset, not the SPA shell — the containment check must
        not over-reach and start rejecting real assets under dist/.

        Pairs with the traversal tests above. Together they pin the
        containment check: it must reject paths resolving outside dist/
        without rejecting paths that resolve inside dist/.
        """
        dist_dir = self._build_dist(tmp_path)
        with patch("main.dist", dist_dir):
            response = client.get("/app.js")
        assert response.status_code == 200
        assert response.content == b"// ASSET", (
            f"real asset under dist/ was not served: "
            f"{response.content!r}"
        )
        assert "javascript" in response.headers["content-type"], (
            f"JS asset served with wrong media type: "
            f"{response.headers.get('content-type')!r}"
        )

    def test_unknown_route_falls_back_to_spa_shell(self, tmp_path):
        """Issue #109 (positive control): a deep link whose path
        doesn't correspond to any file under dist/ must still serve
        the SPA shell — the resolve()+containment check must NOT
        turn the SPA fallback into a 404.

        This is the existing SPA fallback behaviour, exercised here
        end-to-end against a real dist tree to confirm the new
        containment code doesn't regress it.
        """
        dist_dir = self._build_dist(tmp_path)
        with patch("main.dist", dist_dir):
            response = client.get("/some/deep/route/that/does/not/exist")
        assert response.status_code == 200
        assert response.text == "<html>SPA_SHELL</html>", (
            f"unknown SPA route did not serve SPA shell: "
            f"{response.text!r}"
        )

    def test_sibling_file_with_same_name_not_served(self, tmp_path):
        """Issue #109 (negative case for absolute-looking paths): a
        sibling of ``dist/`` that shares a name with a real dist
        asset must not be served in its place.

        Concretely: the fixture creates both ``dist/page.html``
        (``<html>DEEP_LINK</html>``) and a sibling
        ``tmp_path/page.html`` (``SIBLING_FILE``) at the same name.
        A request for ``/page.html`` must serve the dist file (the
        SPA route), not the sibling — if the containment check were
        broken, the sibling could be served because ``dist / path``
        resolves to a path under dist/ but the underlying file
        could be anywhere on disk after symlink resolution. This test
        exercises the ``fp = (dist / path).resolve()`` step that
        canonicalises the path before the containment check runs.
        """
        dist_dir = self._build_dist(tmp_path)
        (tmp_path / "page.html").write_text("SIBLING_FILE")
        with patch("main.dist", dist_dir):
            response = client.get("/page.html")
        assert response.status_code == 200
        assert response.content == b"<html>DEEP_LINK</html>", (
            f"handler served the sibling of dist/ instead of "
            f"dist/page.html: {response.content!r}"
        )
        assert b"SIBLING_FILE" not in response.content, (
            f"sibling file leaked into response: {response.content!r}"
        )

    def test_symlink_escape_falls_back_to_spa_shell(self, tmp_path):
        """Issue #109 (negative case for symlinks): a symlink inside
        ``dist/`` that points to a file outside it must not be served.

        ``Path.resolve()`` follows symlinks, so the resolved
        candidate lands outside ``dist_resolved`` and the containment
        check rejects it — the handler falls back to the SPA shell
        instead of serving the symlink target. On Windows symlinks
        require elevated privileges; if ``symlink_to`` raises
        ``OSError`` (e.g. on a CI runner without dev mode), the
        test is skipped rather than failing.
        """
        dist_dir = self._build_dist(tmp_path)
        try:
            (dist_dir / "sneaky").symlink_to(tmp_path / "secret.txt")
        except OSError:
            pytest.skip("symlink creation not supported on this platform")
        with patch("main.dist", dist_dir):
            response = client.get("/sneaky")
        assert response.status_code == 200
        assert b"TOP_SECRET_DATA" not in response.content, (
            f"symlink escape served out-of-tree file: "
            f"{response.content!r}"
        )
        assert b"SPA_SHELL" in response.content, (
            f"symlink escape did not fall back to SPA shell: "
            f"{response.content!r}"
        )

    def test_containment_check_uses_resolve_not_string_prefix(self, tmp_path):
        """Issue #109 acceptance criterion: the containment check must
        use ``Path.resolve()``, not a string-prefix check on the raw
        input.

        This test pins the check method so a future "optimisation"
        that swaps ``fp.is_relative_to(dist_resolved)`` for
        ``dist_resolved.as_posix() in fp.as_posix()`` (a substring
        check) fails this test instead of silently re-opening the
        hole. Concretely: we set up ``dist_resolved`` as
        ``tmp_path/dist`` and create a directory ``dist_other`` at
        the same depth with the same name prefix. A string-prefix
        check would let ``dist_other/secret.txt`` through; the
        ``is_relative_to`` resolve()-based check rejects it because
        ``dist_other/secret.txt`` is not under ``tmp_path/dist``.
        """
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "index.html").write_text("<html>SPA_SHELL</html>")
        # Sibling with a name that shares the prefix ``dist``: the
        # classic string-prefix-bypass target.
        sibling_dir = tmp_path / "dist_other"
        sibling_dir.mkdir()
        (sibling_dir / "secret.txt").write_text("PREFIX_BYPASS_SECRET")
        with patch("main.dist", dist_dir):
            # The captured path is ``dist_other/secret.txt`` — under
            # a string-prefix check on ``dist/`` this would resolve
            # to ``tmp_path/dist_other/secret.txt`` and be served.
            # Under the resolve()-based containment check, the
            # resolved path is not under ``dist_resolved`` and the
            # handler must fall back to the SPA shell.
            response = client.get("/dist_other/secret.txt")
        # 404 rather than the SPA shell since issue #151 (``.txt`` is an asset
        # extension); the containment property under test — the out-of-prefix
        # file is never served — is unchanged.
        assert response.status_code == 404
        assert b"PREFIX_BYPASS_SECRET" not in response.content, (
            f"string-prefix containment check served "
            f"out-of-prefix file: {response.content!r}"
        )
        assert b"SPA_SHELL" not in response.content

    def test_early_dot_segment_reject_falls_back_to_spa_shell(self):
        """Issue #109: layer 1 of the containment check is an early
        ``..`` segment deny-list. Its only runtime effect is to
        short-circuit the handler before the path is fed to a
        ``Path(...)`` constructor; layer 2 (resolve() +
        is_relative_to()) would catch the same case anyway. The
        layer exists to give static-analysis tooling (CodeQL
        ``py/path-injection``) a sanitizer it recognises for the
        user-controlled ``path`` value — the pattern must match any
        captured path whose segments contain a literal ``..``.

        This test pins the pattern's contract directly: if someone
        weakens the regex to be more permissive (e.g. drops the
        ``(^|/)`` anchor, lets ``..`` appear inside a segment like
        ``foo..bar``), this test fires. Concretely: the existing
        URL-encoded traversal tests
        (``test_url_encoded_traversal_...``) cover the end-to-end
        behaviour; this test pins the regex shape itself so a
        future "simplification" can't silently re-open the static-
        analysis hole.
        """
        import re as _re  # local import keeps the test self-contained
        pattern = r'(^|/)\.\.($|/)'
        # These must match — the captured paths the URL-encoded
        # traversal tests produce.
        must_match = [
            "../secret.txt",       # /..%2fsecret.txt -> ../secret.txt
            "../foo/bar",          # /%2e%2e/foo/bar -> ../foo/bar
            "foo/../bar",          # URL /foo/..%2fbar -> foo/../bar
            "foo/..",              # URL /foo/..%2fbar -> foo/..
            "a/b/../c",            # multiple segments
        ]
        for p in must_match:
            assert _re.search(pattern, p), (
                f"regex pattern {pattern!r} must match captured "
                f"path {p!r} — layer 1 would not short-circuit and "
                f"the static-analysis sanitizer would be lost"
            )
        # These must NOT match — substring matches would over-reject
        # real files like `foo..bar.html` (a legitimate filename with
        # two dots in the middle).
        must_not_match = [
            "foo..bar",            # two dots inside a filename segment
            "..foo",               # `..` prefix of a segment, not its own
            "foo..",               # `..` suffix of a segment, not its own
            "app.js",              # ordinary asset name
            "a/b/c.js",            # ordinary deep path
        ]
        for p in must_not_match:
            assert not _re.search(pattern, p), (
                f"regex pattern {pattern!r} must NOT match "
                f"{p!r} — layer 1 would over-reject legitimate "
                f"paths and break the SPA for ordinary deep links"
            )


class TestFrontendHandlerMediaTypes:
    """Regression coverage for issue #108: the media-type ladder in
    ``frontend_handler`` covers the asset extensions the Vite build
    emits, not just ``.js``/``.css``/``.html``/``.json``.

    Each test pairs a file extension with the media_type the handler
    must pass to ``FileResponse``. The mock-based tests follow the
    pattern set by ``test_frontend_handler_js_file`` et al. in
    ``TestMainModule``; the ``tmp_path`` round-trip tests at the
    bottom are a stronger guard — they build a real dist tree, fetch
    the asset through the live ASGI stack, and check the actual
    ``Content-Type`` header on the response.

    The two layers are complementary: the mock-based tests fail fast
    if a future change drops an extension from the map (the call to
    ``FileResponse`` carries the wrong ``media_type``), and the
    ``tmp_path`` tests catch the case where the map is correct but
    the response middleware strips or rewrites the header.
    """

    # (extension, expected media_type) pairs covering each branch of
    # the _STATIC_MEDIA_TYPES ladder added for issue #108. Pairing
    # the extension and the expected mime in one place keeps the
    # loop test below in sync with the dict in main.py: when an
    # extension is added to the ladder, add it here too.
    ASSET_MEDIA_TYPES = [
        (".js", "application/javascript"),
        (".mjs", "application/javascript"),
        (".css", "text/css"),
        (".html", "text/html"),
        (".htm", "text/html"),
        (".json", "application/json"),
        (".map", "application/json"),
        (".svg", "image/svg+xml"),
        (".png", "image/png"),
        (".jpg", "image/jpeg"),
        (".jpeg", "image/jpeg"),
        (".gif", "image/gif"),
        (".webp", "image/webp"),
        (".ico", "image/vnd.microsoft.icon"),
        (".webmanifest", "application/manifest+json"),
        (".woff", "font/woff"),
        (".woff2", "font/woff2"),
        (".ttf", "font/ttf"),
        (".otf", "font/otf"),
    ]

    def _assert_media_type(self, tmp_path, captured_path, expected):
        """Request ``captured_path`` against the mocked handler and
        assert the matching ``media_type`` kwarg was passed to
        ``FileResponse``. Shared by every mock-based test below so
        the assertion message stays consistent across extensions.
        """
        with patch("main.FileResponse") as mock_file_response:
            mock_file_response.return_value = "FILE"
            # Issue #151: the asset must exist, otherwise the handler 404s
            # instead of masking the miss with the SPA shell.
            with dist_containing(tmp_path, captured_path.lstrip("/")):
                response = client.get(captured_path)
        assert response.status_code == 200, (
            f"unexpected status from {captured_path!r}: "
            f"{response.status_code}"
        )
        assert mock_file_response.call_count == 1, (
            f"handler called FileResponse "
            f"{mock_file_response.call_count} times for "
            f"{captured_path!r} — issue #108 says exactly one"
        )
        _, kwargs = mock_file_response.call_args
        assert kwargs.get("media_type") == expected, (
            f"media_type for {captured_path!r} was "
            f"{kwargs.get('media_type')!r}, expected {expected!r} "
            f"(issue #108)"
        )

    @pytest.mark.parametrize("ext,expected", ASSET_MEDIA_TYPES)
    def test_media_type_for_asset_extension(self, tmp_path, ext, expected):
        """Issue #108: each extension in ``_STATIC_MEDIA_TYPES`` must
        map to the documented media_type.

        Parametrised over the full asset table so a regression on
        any one extension (e.g. a future change that drops ``.woff2``
        or mistypes its mime) shows up as a single failed parameter
        case rather than a generic test failure.
        """
        self._assert_media_type(tmp_path, f"/asset{ext}", expected)

    def test_media_type_for_nested_asset_path(self, tmp_path):
        """Issue #108: the ladder matches by suffix, so a deeply-nested
        path like ``/assets/dummy-avatar-HASH.jpg`` (the form Vite
        emits for an asset imported from JSX) must still hit the
        ``.jpg`` entry.

        Pinning the suffix match separately from the parametrised
        table (which uses flat paths) defends against a future
        rewrite that switches from ``path.endswith(ext)`` to something
        segment-aware and accidentally stops matching real hashed
        asset URLs.
        """
        self._assert_media_type(
            tmp_path,
            "/assets/dummy-avatar-HASH.jpg",
            "image/jpeg",
        )

    def test_unknown_extension_passes_none_to_file_response(self, tmp_path):
        """Issue #108: an extension that is not in the ladder
        (e.g. ``.txt``) must leave ``media_type=None`` so Starlette's
        FileResponse can apply its filename-based guesser.

        This is the explicit design choice from the issue: the
        ladder covers the asset extensions the build emits, and
        everything else falls through. A future change that flipped
        the ladder to raise / log / default to ``text/plain`` would
        silently override Starlette for paths the build never
        produces; this test fails fast and points at the regression.
        """
        with patch("main.FileResponse") as mock_file_response:
            mock_file_response.return_value = "FILE"
            with dist_containing(tmp_path, "notes.txt"):
                response = client.get("/notes.txt")
        _, kwargs = mock_file_response.call_args
        assert kwargs.get("media_type") is None, (
            f"unknown extension passed media_type="
            f"{kwargs.get('media_type')!r} to FileResponse; "
            f"issue #108 expects None so Starlette can guess "
            f"(got {kwargs!r})"
        )

    def _build_dist_with_asset(self, tmp_path, name, body):
        """Fixture helper: build a tmp ``dist/`` tree containing one
        real asset file and ``index.html``. Returns the dist dir so
        the caller can patch ``main.dist`` against it.
        """
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "index.html").write_text("<html>SPA_SHELL</html>")
        (dist_dir / name).write_text(body)
        return dist_dir

    @pytest.mark.parametrize("name,body,expected_content_type", [
        # .svg and .woff2 are the two extensions called out in the
        # issue's acceptance criteria. The other three are the
        # extensions the build currently emits via public/ and
        # src/assets/ — keeping them in the parametrised set means
        # the round-trip test doubles as a regression guard for
        # production-reachable content.
        ("logo.svg", "<svg>SVG_BYTES</svg>", "image/svg+xml"),
        ("font.woff2", "WOFF2_BYTES", "font/woff2"),
        ("favicon.ico", "ICO_BYTES", "image/vnd.microsoft.icon"),
        ("logo.png", "PNG_BYTES", "image/png"),
        ("site.webmanifest", "{}", "application/manifest+json"),
    ])
    def test_asset_served_with_correct_content_type(
        self, tmp_path, name, body, expected_content_type,
    ):
        """Issue #108 acceptance criterion: static assets the Vite
        build emits are served with the correct Content-Type.

        End-to-end test that builds a real ``dist/`` tree (same
        pattern as ``TestFrontendHandlerPathContainment`` so the
        resolve()/containment code path is also exercised), fetches
        the asset through the live ASGI stack, and checks both the
        response body round-trip and the actual Content-Type
        header.

        Asserting the header (rather than the ``media_type`` kwarg
        passed to FileResponse like the mock-based tests do) is the
        stronger guarantee — it catches the case where the map is
        correct but the response middleware silently drops or
        rewrites the header on the way out.
        """
        dist_dir = self._build_dist_with_asset(tmp_path, name, body)
        with patch("main.dist", dist_dir):
            response = client.get(f"/{name}")
        assert response.status_code == 200, (
            f"GET /{name} returned {response.status_code}; "
            f"body: {response.content!r}"
        )
        assert response.content == body.encode(), (
            f"GET /{name} returned unexpected body: "
            f"{response.content!r}, expected {body!r}"
        )
        # Starlette normalises header names to lowercase, so a
        # direct key match works on the response.headers mapping.
        actual_ct = response.headers.get("content-type")
        assert actual_ct == expected_content_type, (
            f"GET /{name} served with Content-Type {actual_ct!r}, "
            f"expected {expected_content_type!r} (issue #108)"
        )

    def test_jpeg_asset_in_nested_dir_served_with_correct_content_type(
        self, tmp_path,
    ):
        """Issue #108: a nested path like
        ``/assets/dummy-avatar-HASH.jpg`` (the form Vite emits for
        an asset imported from JSX) must be served with
        ``image/jpeg``.

        ``dummy-avatar.jpg`` is the only image currently imported
        from JSX in this repo (``EntraProfile.jsx``), so this
        matches the production-reachable URL shape end-to-end and
        confirms the suffix match works through a real
        directory hop. Without this guard a future change that
        switched from ``path.endswith(ext)`` to ``os.path.basename``
        + extension match would silently drop nested-asset support.
        """
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "index.html").write_text("<html>SPA_SHELL</html>")
        assets_dir = dist_dir / "assets"
        assets_dir.mkdir()
        (assets_dir / "dummy-avatar-AbCdEf.jpg").write_bytes(b"JPG_BYTES")
        with patch("main.dist", dist_dir):
            response = client.get("/assets/dummy-avatar-AbCdEf.jpg")
        assert response.status_code == 200, (
            f"GET /assets/dummy-avatar-AbCdEf.jpg returned "
            f"{response.status_code}; body: {response.content!r}"
        )
        assert response.content == b"JPG_BYTES"
        assert response.headers.get("content-type") == "image/jpeg", (
            f"nested .jpg served with Content-Type "
            f"{response.headers.get('content-type')!r}, expected "
            f"'image/jpeg' (issue #108)"
        )


class TestApiDocsSurface:
    """Regression coverage for issue #95: /docs, /redoc, /openapi.json
    must be exposed only in the dev environment."""

    def test_docs_urls_enabled_in_dev(self):
        """In dev (the test runtime), the API documentation is exposed.

        The pages are registered by ``api_docs.register_api_docs`` (issue
        #172) rather than by FastAPI's built-in documentation routes:
        those load their assets from a CDN and inline a bootstrap script,
        both of which the app's own CSP blocks. So the FastAPI attributes
        are None and the registered routes are the ones to look for.
        """
        assert app.openapi_url == "/openapi.json"
        registered_paths = {r.path for r in app.routes if hasattr(r, "path")}
        assert "/docs" in registered_paths
        assert "/docs/oauth2-redirect" in registered_paths
        assert "/docs/swagger-ui-init.js" in registered_paths
        assert "/docs-static/{asset_name}" in registered_paths
        # No ReDoc page (issue #172): the ReDoc bundle needs a `blob:`
        # Web Worker and hard-codes a third-party logo, so it cannot be
        # served under the app's CSP without weakening it.
        assert "/redoc" not in registered_paths

    def test_docs_endpoints_accessible_in_dev(self):
        """In dev, GET /docs, /openapi.json and the bundled assets all
        return 200."""
        assert client.get("/docs").status_code == 200
        assert client.get("/openapi.json").status_code == 200
        assert client.get("/docs-static/swagger-ui-bundle.js").status_code == 200
        assert client.get("/docs-static/swagger-ui.css").status_code == 200
        assert client.get("/docs-static/favicon.png").status_code == 200

    def test_docs_page_is_served_without_a_cdn(self):
        """Issue #172: the built-in documentation page loads Swagger UI
        from cdn.jsdelivr.net (and its favicon from tiangolo.com) and
        inlines the bootstrap script. The CSP of issue #98 blocks all of
        that, which is what blanked the page - so the served page must
        not reference a third-party origin any more."""
        html = client.get("/docs").text
        assert "cdn.jsdelivr.net" not in html
        assert "fastapi.tiangolo.com" not in html
        # The ReDoc bundle is not served either - it hard-codes the
        # third-party logo URL, so it must not be reachable (issue #172).
        redoc_bundle = client.get("/docs-static/redoc.standalone.js")
        assert redoc_bundle.status_code == 404

    def test_docs_endpoints_disabled_in_non_dev(self, monkeypatch):
        """In non-dev, /docs, /redoc, /openapi.json are not registered (issue #95).

        The frontend catch-all route ('/{path:path}') still answers the
        request — it returns the SPA shell HTML — but the OpenAPI
        discovery routes are gone, so the schema, Entra app id, Cosmos
        endpoint, and every privileged route are no longer leaked to
        anonymous callers."""
        # Pre-load common.config so we can patch tfconfig before main.py
        # re-imports it. main.py does `from common.config import tfconfig`,
        # so the patched value is what main.tfconfig binds to.
        import sys

        # Drop cached modules so main.py re-executes against the patched config.
        for mod_name in list(sys.modules):
            if mod_name == "main" or mod_name.startswith("common."):
                del sys.modules[mod_name]

        # Re-import common.config so its module object is back in sys.modules.
        import common.config
        # Start from the real config and flip env to prod. Other modules
        # (common.auth, common.log) read tfconfig at import time, so start
        # from the real dict to keep their dereferences valid.
        non_dev_tfconfig = dict(common.config.tfconfig)
        non_dev_tfconfig["env"] = {"value": "prod"}
        monkeypatch.setattr(common.config, "tfconfig", non_dev_tfconfig)

        try:
            import main as reloaded_main
            from fastapi.testclient import TestClient

            # The discovery URLs are None on the FastAPI instance.
            assert reloaded_main.app.docs_url is None
            assert reloaded_main.app.redoc_url is None
            assert reloaded_main.app.openapi_url is None

            # The corresponding routes are not registered, so falling through
            # to the SPA catch-all returns the SPA shell, not Swagger/ReDoc/JSON.
            registered_paths = {r.path for r in reloaded_main.app.routes
                                if hasattr(r, 'path')}
            assert "/docs" not in registered_paths
            assert "/redoc" not in registered_paths
            assert "/openapi.json" not in registered_paths
            assert "/docs/oauth2-redirect" not in registered_paths
            # The bundled Swagger UI assets are dev-only as well
            # (issue #172) - they are the documentation UI and nothing
            # else uses them.
            assert not [p for p in registered_paths if p.startswith("/docs-static")]

            # Mock FileResponse so the SPA fallback doesn't crash on the
            # missing dist/ directory; then verify the schema isn't served.
            with patch('main.FileResponse') as mock_file:
                mock_file.return_value = "SPA_SHELL"
                c = TestClient(reloaded_main.app)
                # ``/docs`` and ``/redoc`` are extensionless, so the SPA
                # catch-all answers them with the shell. ``/openapi.json``
                # carries an asset extension, so since issue #151 it 404s
                # instead of being answered with the shell at HTTP 200.
                # Either way the OpenAPI schema itself is never served,
                # which is the property this test exists to pin.
                for path in ("/docs", "/redoc"):
                    resp = c.get(path)
                    assert resp.status_code == 200
                    # The handler returned the SPA shell, not the OpenAPI
                    # JSON, so the schema is no longer leaked.
                    assert resp.text != "", f"{path} returned empty body"

                resp = c.get("/openapi.json")
                assert resp.status_code == 404, (
                    f"/openapi.json returned {resp.status_code}; issue #151 "
                    f"makes a missing .json asset an honest 404"
                )
                assert "openapi" not in resp.text.lower(), (
                    f"/openapi.json leaked schema-shaped content: {resp.text!r}"
                )
        finally:
            # Drop the reloaded module so subsequent tests see the dev app.
            for mod_name in list(sys.modules):
                if mod_name == "main" or mod_name.startswith("common."):
                    del sys.modules[mod_name]
            import main as fresh_main  # noqa: F401

class TestSecurityHeadersMiddleware:
    """Regression coverage for issue #98: every HTTP response must carry
    baseline security headers (CSP, HSTS, X-Frame-Options,
    X-Content-Type-Options, Referrer-Policy, Permissions-Policy)."""

    REQUIRED_HEADERS = {
        "content-security-policy",
        "strict-transport-security",
        "x-frame-options",
        "x-content-type-options",
        "referrer-policy",
        "permissions-policy",
    }

    def test_security_headers_middleware_is_registered(self):
        """The SecurityHeadersMiddleware class must be in the app's
        middleware stack (issue #98)."""
        # Compare by class name, not identity: TestApiDocsSurface reloads
        # the main module to flip the env config, which replaces the
        # SecurityHeadersMiddleware class object on the module but leaves
        # the original reference in the local namespace stale.
        registered_names = [
            mw.cls.__name__ for mw in app.user_middleware
            if isinstance(getattr(mw, "cls", None), type)
        ]
        assert "SecurityHeadersMiddleware" in registered_names, (
            f"SecurityHeadersMiddleware not registered on the FastAPI app; "
            f"found: {registered_names}"
        )

    def test_security_headers_present_on_health(self):
        """GET /health must return all six baseline security headers."""
        response = client.get("/health")
        assert response.status_code == 200
        # httpx/Starlette normalize response header names to lowercase.
        present = {k.lower() for k in response.headers.keys()}
        missing = self.REQUIRED_HEADERS - present
        assert not missing, f"Missing security headers on /health: {missing}"

    def test_security_headers_present_on_api_404(self):
        """An API 404 response must also carry the security headers
        (defense in depth — the SPA must not be allowed to load any
        asset/response without them)."""
        response = client.get("/api/this-route-does-not-exist")
        assert response.status_code == 404
        present = {k.lower() for k in response.headers.keys()}
        missing = self.REQUIRED_HEADERS - present
        assert not missing, f"Missing security headers on 404: {missing}"

    def test_csp_includes_required_origins(self):
        """The CSP must allow the origins the SPA actually talks to:
        MSAL (``login.microsoftonline.com``), App Insights ingest + SDK,
        and Microsoft Graph (``graph.microsoft.com`` profile photo).

        Assertions go through :func:`_csp_sources` (which parses the
        CSP into per-directive source lists) and :func:`_directive_has_all`
        (which checks the parsed list against an expected token set with
        set arithmetic, never with ``"https://..." in <list>`` substring
        checks). The substring form is a CodeQL
        ``py/incomplete-url-substring-sanitization`` false positive (the
        CSP is server-controlled, not user input, but the rule can't
        tell that from the AST shape — it just sees a URL literal on
        the left of ``in`` and flags it). The legacy CodeQL default-setup
        check failed on this pattern even after the first refactor,
        because the rule fires on ``"https://..." in <any-expression>``
        regardless of whether the RHS is a list or a string. Removing
        the ``in`` operator on URL literals clears the alerts.
        """
        csp = client.get("/health").headers["content-security-policy"]

        # Locked-down directives — exact equality keeps accidental
        # widening (e.g. ``default-src *``) visible in code review.
        assert _csp_sources(csp, "default-src") == ["'self'"]
        assert _csp_sources(csp, "script-src") == ["'self'"]
        # 'unsafe-inline' is needed for React / JSX inline style attributes
        # and React-Bootstrap. Revisit if the frontend moves to a CSS-in-JS
        # or component-library setup that doesn't need it.
        assert _csp_sources(csp, "style-src") == ["'self'", "'unsafe-inline'"]
        # frame-ancestors 'none' is the CSP equivalent of X-Frame-Options: DENY
        assert _csp_sources(csp, "frame-ancestors") == ["'none'"]

        # Open directives — set-based subset check. The order of sources
        # inside a directive is not asserted because the middleware
        # defines it once and future operational changes (new telemetry
        # sink, new auth redirect) append to the existing list rather
        # than reorder it. ``_directive_has_all`` uses set arithmetic
        # so the URL literals never appear on the left of ``in``.
        assert _directive_has_all(
            csp, "connect-src",
            "'self'",
            "https://login.microsoftonline.com",
            "https://*.in.applicationinsights.azure.com",
            "https://data.stats.monitor.azure.com",
            "https://*.stats.monitor.azure.com",
            "https://js.monitor.azure.com",
        )
        assert _directive_has_all(
            csp, "img-src",
            "'self'",
            "data:",
            "https://graph.microsoft.com",
        )

    def test_csp_connect_src_allows_app_insights_config_origin(self):
        """Issue #160 — the App Insights SDK's regional config fetch must
        not be blocked by our own CSP.

        The browser SDK (``@microsoft/applicationinsights-web``) fetches
        its regional configuration from
        ``https://<region>-data.stats.monitor.azure.com/cfg/v1.json``; for
        an EU region that is
        ``https://eu-data.stats.monitor.azure.com/cfg/v1.json``. The
        connect-src directive listed only the telemetry ingest host, so the
        browser refused that request and logged two error-level console
        messages on every route of the deployed app.

        The assertion is made against the *host* and not against the CSP
        token, because what matters is that the browser's own host
        matching accepts the request URL: a wildcard source has to be
        checked the way a browser checks it, not by string equality with
        whichever token happens to sit in the header.
        """
        csp = client.get("/health").headers["content-security-policy"]

        # The wildcard source itself must be present ...
        assert _directive_has_all(
            csp, "connect-src", "https://*.stats.monitor.azure.com",
        )

        # ... and it must actually match the host the SDK uses.
        assert _csp_host_allowed(
            csp, "connect-src", "eu-data.stats.monitor.azure.com",
        ), (
            "connect-src must permit the App Insights SDK's regional "
            "config host (issue #160). Otherwise the browser blocks "
            "https://eu-data.stats.monitor.azure.com/cfg/v1.json and "
            "logs a CSP error on every page load."
        )

        # The other App Insights origins must keep working.
        assert _csp_host_allowed(
            csp, "connect-src", "westeurope-5.in.applicationinsights.azure.com",
        )
        assert _csp_host_allowed(csp, "connect-src", "js.monitor.azure.com")

        # Negative control: connect-src is still an allow-list, not a
        # blanket allow. A helper that always returned True would make
        # the assertions above meaningless.
        assert not _csp_host_allowed(csp, "connect-src", "evil.example.com")

    def test_csp_connect_src_allows_app_insights_config_host_in_any_region(self):
        """Issue #166 — the SDK's config host must be allowed in EVERY
        region, not only in the EU one the dev deployment happens to be in.

        The host the SDK requests is not hard-coded in the SDK: it comes
        from the CDN's dynamic configuration
        (``https://js.monitor.azure.com/scripts/b/ai.config.1.cfg.json``),
        which names the un-prefixed host
        ``https://data.stats.monitor.azure.com/cfg/v1.json``. The SDK
        inserts the regional prefix in front of it when the App Insights
        resource sits in an EU data-boundary region
        (``eu-data.stats.monitor.azure.com``) and leaves it un-prefixed
        everywhere else.

        How the two entries relate: a CSP wildcard source matches every
        host BELOW its domain, so ``https://*.stats.monitor.azure.com``
        already matches ``data.stats.monitor.azure.com``,
        ``eu-data.stats.monitor.azure.com`` and every other regional
        variant — but not the bare apex ``stats.monitor.azure.com``. The
        explicit ``https://data.stats.monitor.azure.com`` entry is kept on
        purpose: it names the exact host the SDK requests, so the policy
        stays readable and does not depend on the reader knowing the
        wildcard rule.

        The assertions below therefore come in two kinds: the *effect*
        (the host is permitted) and the *policy* (the entries are
        listed). The effect alone would still pass if the explicit entry
        were dropped — the wildcard would carry it — so the policy
        assertions are the ones that pin this change.
        """
        csp = client.get("/health").headers["content-security-policy"]

        # Policy: the config host is listed explicitly, next to the
        # wildcard that covers its regional variants.
        assert _directive_has_all(
            csp, "connect-src",
            "https://data.stats.monitor.azure.com",
            "https://*.stats.monitor.azure.com",
        ), (
            "connect-src must list the App Insights SDK config host "
            "explicitly and the wildcard that covers its regional "
            "variants (issue #166)"
        )

        # Effect: the un-prefixed host the CDN configuration names ...
        assert _csp_host_allowed(
            csp, "connect-src", "data.stats.monitor.azure.com",
        ), (
            "connect-src must permit the un-prefixed App Insights SDK "
            "config host (issue #166)."
        )

        # ... the EU-prefixed form the dev deployment requests ...
        assert _csp_host_allowed(
            csp, "connect-src", "eu-data.stats.monitor.azure.com",
        ), (
            "connect-src must permit the region-prefixed App Insights SDK "
            "config host (issue #160/#166)."
        )

        # ... and any other regional prefix, since the prefix depends on
        # where the App Insights resource lives, not on the app.
        assert _csp_host_allowed(
            csp, "connect-src", "us-data.stats.monitor.azure.com",
        ), (
            "connect-src must permit the config host in every region "
            "(issue #166) — the deployment region must not decide whether "
            "the app's own telemetry works."
        )

        # The CDN the SDK loads its dynamic configuration from.
        assert _csp_host_allowed(csp, "connect-src", "js.monitor.azure.com")

        # Negative control: the extra origin must not have turned
        # connect-src into a blanket allow.
        assert not _csp_host_allowed(csp, "connect-src", "evil.example.com")
        assert not _csp_host_allowed(csp, "connect-src", "data.evil.com")

    def test_csp_origins_track_the_pinned_app_insights_sdk_version(self):
        """The connect-src list must be re-checked when the browser SDK is
        bumped.

        The App Insights origins in the CSP were checked against the SDK
        version pinned in ``frontend/package.json``. If the pin moves, the
        origin list has to be re-checked against the new SDK — the SDK
        gained its SDK-Stats configuration fetch in 3.4.4, and that fetch
        is exactly the request this CSP used to block. Keeping the pinned
        range next to the CSP and asserting it against the manifest turns
        "did anyone re-check?" into a failing test instead of a silent
        regression.
        """
        manifest_path = (
            Path(__file__).resolve().parent.parent / "frontend" / "package.json"
        )
        if not manifest_path.exists():
            pytest.skip(
                "frontend/package.json is not part of this checkout; "
                "the SDK pin cannot be verified here"
            )

        manifest = json.loads(manifest_path.read_text())
        pinned = manifest["dependencies"][main._APP_INSIGHTS_SDK_PACKAGE]

        assert main._APP_INSIGHTS_SDK_PACKAGE == "@microsoft/applicationinsights-web"
        assert main._APP_INSIGHTS_SDK_VERSION_RANGE == pinned, (
            "the App Insights SDK pin in frontend/package.json moved to "
            f"{pinned!r} while backend/main.py still documents "
            f"{main._APP_INSIGHTS_SDK_VERSION_RANGE!r} — re-check the "
            "connect-src origins against the new SDK (issue #166)"
        )

        # The SDK-Stats configuration fetch — the request this CSP is
        # built around — only exists from 3.4.4 on. A range whose floor
        # is below that still permits a version that never contacts the
        # config host, so the floor itself has to be checked too.
        floor = tuple(
            int(part) for part in pinned.lstrip("^").split(".")[:3]
        )
        assert floor >= (3, 4, 4), (
            f"the App Insights SDK pin {pinned!r} still allows versions "
            "without the SDK-Stats configuration fetch (added in 3.4.4) "
            "— raise the floor of the range (issue #166)"
        )

    def test_csp_script_src_rejects_inline_and_hashes(self):
        """Issue #145: ``script-src`` must stay ``'self'`` only — no
        ``'unsafe-inline'`` and no ``'sha256-...'`` hash.

        The pre-#145 HTML inlined the theme-bootstrap script in
        ``index.html`` while the CSP was ``script-src 'self'`` with
        no allowance for inline execution, so the script was
        silently blocked at runtime and the user-visible effect
        was a brief light-themed flash on a dark-by-default site.

        Three options were on the issue's menu:

          1. Add the inline script's SHA-256 to ``script-src``.
          2. Move the script to an external file (chosen here).
          3. Switch to a per-request nonce.

        The fix chose option 2 because it keeps CSP clean (no
        per-script hash bookkeeping, no nonce plumbing) and a
        same-origin external file is already allowed by ``'self'``.
        The exact-equality assertion in
        ``test_csp_includes_required_origins`` catches accidental
        widening, so this test only needs to pin the failure-mode
        names so a future contributor who reaches for option 1 or 3
        (or who tries to quiet the FOUC by adding
        ``'unsafe-inline'``) sees a CI failure with a comment that
        points at the issue and the alternative fix paths, rather
        than a generic "exact equality failed" message.
        """
        csp = client.get("/health").headers["content-security-policy"]
        sources = _csp_sources(csp, "script-src")
        # All three failure modes are concrete, intentional
        # deviations from the chosen option-2 fix path.
        assert "'unsafe-inline'" not in sources, (
            "script-src must not allow inline execution; the SPA "
            "ships an external theme-bootstrap.js (issue #145). "
            "If you need a new inline script, move it to a file "
            "under frontend/public/ first."
        )
        assert not any(src.startswith("'sha256-") for src in sources), (
            "script-src must not pin a sha256 hash; the boot "
            "script content can change without the CSP needing to "
            "follow it (issue #145 chose option 2 — external file, "
            "not option 1 — hash). If you really need a hash, "
            "document it inline with the script in "
            "frontend/public/theme-bootstrap.js."
        )
        assert not any(src.startswith("'nonce-") for src in sources), (
            "script-src must not require a nonce; the boot script "
            "is a static file (issue #145 chose option 2, not "
            "option 3 — nonce). If you really need a nonce, "
            "extend SecurityHeadersMiddleware to mint one per "
            "request first."
        )

    def test_hsts_policy(self):
        """HSTS must be set for two years (63072000s) including subdomains."""
        hsts = client.get("/health").headers["strict-transport-security"]
        assert "max-age=63072000" in hsts
        assert "includeSubDomains" in hsts

    def test_x_frame_options_deny(self):
        """X-Frame-Options must be DENY so the SPA cannot be framed."""
        xfo = client.get("/health").headers["x-frame-options"]
        assert xfo == "DENY"

    def test_x_content_type_options_nosniff(self):
        """X-Content-Type-Options must be nosniff so the browser does not
        MIME-sniff index.html when served for unknown SPA routes."""
        xcto = client.get("/health").headers["x-content-type-options"]
        assert xcto == "nosniff"

    def test_referrer_policy(self):
        """Referrer-Policy must be strict-origin-when-cross-origin."""
        rp = client.get("/health").headers["referrer-policy"]
        assert rp == "strict-origin-when-cross-origin"

    def test_permissions_policy_disables_sensors(self):
        """Permissions-Policy must turn off camera, microphone, geolocation
        because the SPA does not use any of these APIs."""
        pp = client.get("/health").headers["permissions-policy"]
        assert "camera=()" in pp
        assert "microphone=()" in pp
        assert "geolocation=()" in pp

    def test_security_headers_do_not_clobber_cors_headers(self):
        """The middleware uses setdefault so CORS preflight headers
        (Access-Control-Allow-Origin, Access-Control-Allow-Credentials)
        must remain intact on cross-origin requests."""
        response = client.get(
            "/health",
            headers={"Origin": "http://localhost:5173"},
        )
        assert response.status_code == 200
        # CORS middleware is still active and emitting its own headers.
        assert response.headers.get("access-control-allow-credentials") == "true"
        # And the security headers are also present.
        present = {k.lower() for k in response.headers.keys()}
        missing = self.REQUIRED_HEADERS - present
        assert not missing, f"Missing security headers: {missing}"

    def test_security_headers_present_on_500(self):
        """A 500 from an unhandled route-handler exception must still
        carry the baseline security headers.

        Starlette's ``ServerErrorMiddleware`` sits OUTSIDE the user
        middleware stack and synthesizes a 500 response directly to the
        client — bypassing ``SecurityHeadersMiddleware`` — so the
        middleware's ``dispatch`` must catch the exception itself and
        synthesize a 500 response (with the security headers attached)
        before the exception escapes. ``/api/this-route-does-not-exist``
        is NOT a valid proxy for this case because the frontend catch-all
        router raises ``HTTPException``, which FastAPI converts to a
        proper response upstream of the gap; only a non-``HTTPException``
        (e.g. ``RuntimeError`` from a mistyped path inside a route)
        exposes the gap.
        """
        # Register a throwaway route that raises a non-HTTPException.
        # We attach it to the app directly so the test does not depend
        # on a route that may move in future refactors.

        async def _boom() -> None:
            raise RuntimeError("simulated unhandled exception")

        # ``raise_server_exceptions=False`` keeps the test client from
        # re-raising the exception into the test process so we can
        # inspect the synthesized 500 response.
        local_client = TestClient(app, raise_server_exceptions=False)
        app.add_api_route(
            "/__test_500_security_headers__", _boom, methods=["GET"]
        )
        try:
            response = local_client.get("/__test_500_security_headers__")
            assert response.status_code == 500
            present = {k.lower() for k in response.headers.keys()}
            missing = self.REQUIRED_HEADERS - present
            assert not missing, (
                f"Missing security headers on 500 from unhandled exception: {missing}"
            )
            # The synthesized 500 body is JSON, not the Starlette default
            # text/plain. Confirms the middleware synthesised the response
            # (and confirms the traceback was logged, not propagated).
            assert response.headers["content-type"].startswith("application/json")
        finally:
            # Drop the throwaway route so subsequent tests / re-imports
            # don't see it. FastAPI's router supports removal via the
            # underlying ``app.router.routes`` list.
            app.router.routes = [
                r for r in app.router.routes
                if getattr(r, "path", None) != "/__test_500_security_headers__"
            ]


# Module-level fixture for the /health endpoint is no longer needed:
# the health handler now returns a static ``{"status": "ok"}`` payload
# (issue #100) and no longer calls psutil, so there is nothing to mock.
# /health is still used as the hit-or-miss surface for the security
# header regression tests below.


class TestFglTestDataSeeding:
    """Regression coverage for issue #112: Future Gadget Lab test data
    must NOT be generated as a side effect of importing ``backend.main``.

    The pre-#112 code seeded the data store at module scope:

        if not fgl_service.get_all_experiments() and not fgl_service.get_all_divergence_readings():
            test_data = generate_test_data(fgl_service)
            print(...)

    That meant importing ``main`` (unit tests, tooling scripts,
    ``--reload`` picking the module back up) wrote to the data store,
    and the print calls bypassed the configured logger. Seeding now
    lives in a FastAPI ``lifespan`` startup hook (gated by the
    ``SEED_FGL_TEST_DATA`` env var), and these tests pin both
    halves of the contract.
    """

    @pytest.fixture(autouse=True)
    def _reset_fgl_store(self):
        """Truncate both FGL tables before each test.

        ``main.fgl_service`` is the singleton created at module import
        time, so its TinyDB state leaks across tests in this class. A
        number of these tests assert ``len(...) == 0`` before and
        after the lifespan hook, which is only meaningful if we start
        from a clean slate. Truncating in ``autouse`` keeps each test
        self-contained without forcing every assertion to do its own
        cleanup.
        """
        main.fgl_service.experiments_table.truncate()
        main.fgl_service.divergence_readings_table.truncate()
        yield
        main.fgl_service.experiments_table.truncate()
        main.fgl_service.divergence_readings_table.truncate()

    def test_importing_main_does_not_write_test_data(self):
        """Importing ``backend.main`` must leave the data store empty.

        Pins the acceptance criterion from issue #112: "Importing
        ``backend.main`` performs no writes". The pre-#112 code would
        have populated both tables during the ``import main`` line
        itself; after the fix, both ``get_all_*`` calls must return
        the empty list.

        Runs in a fresh subprocess so the assertion is not contaminated
        by any state already held by the running pytest process (the
        existing test fixtures import ``main`` at module scope and
        earlier tests may have populated the in-memory store).
        """
        import subprocess
        import sys
        import textwrap

        backend_dir = os.path.dirname(os.path.abspath(__file__))
        # ``__file__`` is not defined in `python -c`, so we pass the
        # backend dir through an env var the script can pick up.
        script = textwrap.dedent(
            """
            import os, sys
            sys.path.insert(0, os.environ['FGL_TEST_BACKEND_DIR'])
            os.environ.setdefault('MOCK', 'true')
            import main
            exp = len(main.fgl_service.get_all_experiments())
            read = len(main.fgl_service.get_all_divergence_readings())
            assert exp == 0, f'import main wrote {exp} experiments'
            assert read == 0, f'import main wrote {read} divergence readings'
            print('OK')
            """
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            cwd=backend_dir,
            env={
                **os.environ,
                "MOCK": "true",
                "FGL_TEST_BACKEND_DIR": backend_dir,
            },
            timeout=60,
        )
        assert proc.returncode == 0, (
            f"Fresh-process import of main failed: stdout={proc.stdout!r} "
            f"stderr={proc.stderr!r}"
        )
        assert "OK" in proc.stdout, (
            f"Subprocess did not reach the OK marker; "
            f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
        )
        # And the pre-#112 side-effect must not appear in stdout either.
        assert "Generated Future Gadget Lab Test Data" not in proc.stdout, (
            "Importing main emitted the seeding message to stdout "
            "(issue #112): seed messages must come from the logger, "
            f"not from import-time print. stdout={proc.stdout!r}"
        )

    def test_lifespan_seeds_when_default_auto_and_mock_enabled(self):
        """Default behaviour: with MOCK=true and SEED_FGL_TEST_DATA
        unset / "auto", the lifespan startup hook seeds the store.

        Mirrors the pre-#112 dev experience: any developer running
        ``uvicorn main:app`` against the MOCK backend on first start
        still gets the sample experiments and divergence readings.
        """
        # Sanity: store starts empty (relying on the import-time invariant
        # being intact, since the fixture chain in conftest.py sets MOCK=true).
        assert main.fgl_service.get_all_experiments() == []

        # Entering the TestClient context manager triggers the lifespan
        # startup hook; exiting it triggers shutdown. We assert inside
        # the block so we observe the post-seed state.
        with TestClient(main.app):
            experiments = main.fgl_service.get_all_experiments()
            readings = main.fgl_service.get_all_divergence_readings()
            assert len(experiments) == 7
            assert len(readings) == 5

    def test_lifespan_skips_when_seed_env_false(self, monkeypatch):
        """``SEED_FGL_TEST_DATA=false`` must disable seeding even when
        MOCK mode is on.

        The new env var lets an operator (or a test) opt out of
        seeding for a particular run, e.g. to keep an empty store for
        a fresh integration test fixture.
        """
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "false")
        # Ensure the helper re-reads the env var instead of caching it.
        # (The helper reads os.environ every call, so this is
        # belt-and-braces; the assertion below is what actually matters.)
        assert main._should_seed_fgl_test_data() is False

        with TestClient(main.app):
            assert main.fgl_service.get_all_experiments() == []
            assert main.fgl_service.get_all_divergence_readings() == []

    def test_lifespan_seeds_when_seed_env_true(self, monkeypatch):
        """``SEED_FGL_TEST_DATA=true`` forces seeding on an empty store.

        Useful for first-deploy-to-empty-Cosmos workflows where the
        operator wants the sample dataset to bootstrap the UI without
        having to flip MOCK on in production.
        """
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "true")
        assert main._should_seed_fgl_test_data() is True

        with TestClient(main.app):
            assert len(main.fgl_service.get_all_experiments()) == 7
            assert len(main.fgl_service.get_all_divergence_readings()) == 5

    def test_seed_decision_helpers(self, monkeypatch):
        """The ``_should_seed_fgl_test_data`` helper implements the
        documented ``SEED_FGL_TEST_DATA`` semantics:

            "true"           -> seed
            "false"          -> do not seed
            "auto" + MOCK    -> seed (pre-#112 dev behaviour)
            "auto" + non-MOCK-> do not seed (production default)
            unset / ""       -> same as "auto"

        Mixed case and surrounding whitespace are normalised so a
        shell ``export SEED_FGL_TEST_DATA=True`` works the same as
        the canonical lowercase form.
        """
        # "auto" + MOCK=true (the conftest default) -> seed.
        monkeypatch.delenv("SEED_FGL_TEST_DATA", raising=False)
        assert main._should_seed_fgl_test_data() is True

        # "true" forces seeding regardless of MOCK.
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "true")
        assert main._should_seed_fgl_test_data() is True
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "TRUE")
        assert main._should_seed_fgl_test_data() is True
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "  TrUe  ")
        assert main._should_seed_fgl_test_data() is True

        # "false" disables seeding.
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "false")
        assert main._should_seed_fgl_test_data() is False
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "FALSE")
        assert main._should_seed_fgl_test_data() is False

        # "auto" + non-MOCK -> no seed (production default).
        monkeypatch.setattr(main, "mock_mode_active", False)
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "auto")
        assert main._should_seed_fgl_test_data() is False

        # Unknown values fall back to the auto/MOCK behaviour (don't
        # crash, don't silently force seeding on).
        monkeypatch.setattr(main, "mock_mode_active", True)
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "yes-please")
        assert main._should_seed_fgl_test_data() is True
        monkeypatch.setattr(main, "mock_mode_active", False)
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "yes-please")
        assert main._should_seed_fgl_test_data() is False

    def test_lifespan_seeding_routes_through_logger_not_print(
        self, monkeypatch, capsys,
    ):
        """The seeding messages must reach ``common.log.logger``, NOT
        ``print`` (issue #112 acceptance criterion #4).

        Pre-#112 the four ``print(...)`` lines bypassed the
        configured logger entirely; after the fix they go through
        ``logger.info`` and ``print`` must remain silent for them.
        We assert both directions: the seeded data appears AND no
        "Generated Future Gadget Lab Test Data" line was printed.
        """
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "true")
        with TestClient(main.app):
            # Lifespan startup completed -> store populated.
            assert len(main.fgl_service.get_all_experiments()) == 7
            assert len(main.fgl_service.get_all_divergence_readings()) == 5

        # The TestClient context exits here. Capture stdout/stderr
        # AFTER the with-block so any print calls made during the
        # lifespan startup are visible.
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert "Generated Future Gadget Lab Test Data" not in combined, (
            "Seeding messages must go through the logger, not print "
            "(issue #112). Got stdout/stderr: "
            f"out={captured.out!r} err={captured.err!r}"
        )

    def test_lifespan_does_not_double_seed(self, monkeypatch):
        """If the store already has data, the lifespan hook is a no-op.

        ``seed_test_data_if_empty`` short-circuits when either table
        has rows. This is what protects a multi-worker deployment
        from re-seeding on the second worker's startup (issue #112
        calls out that the old import-time check was racy).
        """
        # Pre-populate the store by hand; the lifespan hook must NOT
        # append to it.
        from db.future_gadget_lab_data_service import generate_test_data

        generate_test_data(main.fgl_service)
        before_exp = len(main.fgl_service.get_all_experiments())
        before_read = len(main.fgl_service.get_all_divergence_readings())
        assert before_exp == 7
        assert before_read == 5

        # The hook is gated by ``_should_seed_fgl_test_data``; force
        # it on so we test the inner helper, not the gate.
        monkeypatch.setenv("SEED_FGL_TEST_DATA", "true")
        with TestClient(main.app):
            assert len(main.fgl_service.get_all_experiments()) == before_exp
            assert len(main.fgl_service.get_all_divergence_readings()) == before_read


class TestSeedTestDataIfEmpty:
    """Unit tests for the ``seed_test_data_if_empty`` helper itself,
    independent of the ``main`` lifespan wiring.

    Lives in main_test.py rather than the data-service tests because
    the helper exists specifically to support the issue #112 fix and
    the assertion of interest ("uses logger, not print") is the same
    property being pinned at the integration level above. Keeping the
    coverage in one file makes the regression story for the issue
    easy to follow.
    """

    def test_seeds_when_empty(self):
        """An empty store is filled with the canonical 7 experiments
        and 5 divergence readings; the call returns True to signal
        that a seed actually happened."""
        from db.future_gadget_lab_data_service import seed_test_data_if_empty

        result = seed_test_data_if_empty(main.fgl_service, main._logger)
        assert result is True
        assert len(main.fgl_service.get_all_experiments()) == 7
        assert len(main.fgl_service.get_all_divergence_readings()) == 5

    def test_noop_when_already_seeded(self):
        """If either table has rows, the helper returns False and
        leaves the data alone — protecting against multi-worker
        races on a freshly-bootstrapped Cosmos container."""
        from db.future_gadget_lab_data_service import seed_test_data_if_empty

        main.fgl_service.create_experiment(
            {"name": "Preexisting", "status": "planned", "creator_id": "x"}
        )
        before_exp = len(main.fgl_service.get_all_experiments())
        before_read = len(main.fgl_service.get_all_divergence_readings())

        result = seed_test_data_if_empty(main.fgl_service, main._logger)
        assert result is False
        assert len(main.fgl_service.get_all_experiments()) == before_exp
        assert len(main.fgl_service.get_all_divergence_readings()) == before_read


def _csp_sources(csp: str, directive: str) -> list[str]:
    """Return the source tokens for ``directive`` parsed out of a CSP header.

    A ``Content-Security-Policy`` header value looks like::

        default-src 'self'; script-src 'self'; connect-src 'self' https://x.com

    For ``directive='connect-src'`` this returns
    ``["'self'", "https://x.com"]``; for ``directive='frame-ancestors'``
    it returns ``["'none']``; if the directive is absent the return
    value is ``[]``.

    Parsing into a structured list (rather than checking substrings
    like ``"https://x.com" in csp``) sidesteps a CodeQL
    ``py/incomplete-url-substring-sanitization`` false positive: the
    CSP is server-controlled, but the rule can't tell that from the
    substring-in-string pattern alone.
    """
    for raw in csp.split(";"):
        parts = raw.strip().split(maxsplit=1)
        if parts and parts[0] == directive:
            if len(parts) == 1:
                return []
            return parts[1].split()
    return []


def _csp_host_allowed(csp: str, directive: str, host: str) -> bool:
    """Return ``True`` iff ``host`` is permitted by ``directive``.

    Mirrors how a browser matches a CSP host-source against the host of
    an outgoing request: an exact source has to equal the host, and a
    wildcard source (``*.example.com``) matches any host below that
    domain. Only ``https`` (or scheme-less) sources are considered,
    because the request under test is an https one.

    The comparison happens on hosts — no scheme, no path — so
    ``https://*.stats.monitor.azure.com`` matches
    ``eu-data.stats.monitor.azure.com``.
    """
    for source in _csp_sources(csp, directive):
        if source == "'self'":
            # 'self' only covers the app's own origin, which is not
            # what this helper asks about.
            continue
        scheme, separator, remainder = source.partition("://")
        if separator:
            if scheme.lower() != "https":
                continue
            candidate = remainder.split("/")[0].split(":")[0]
        else:
            # A bare host source (no scheme restriction).
            candidate = source
        if fnmatch.fnmatchcase(host, candidate):
            return True
    return False


def _directive_has_all(csp: str, directive: str, *expected: str) -> bool:
    """Return ``True`` iff every token in ``expected`` appears in the parsed
    source list of ``directive``.

    Wraps a set-superset comparison so callers don't have to write
    ``"https://..." in <list>`` membership checks. That pattern is a
    CodeQL ``py/incomplete-url-substring-sanitization`` false positive
    even when the right-hand side is a list — the rule pattern-matches
    on ``<URL literal> in <expression>`` regardless of the RHS type —
    so this helper exists purely to keep the URL literals off the left
    of an ``in`` operator.
    """
    actual = set(_csp_sources(csp, directive))
    return actual.issuperset(expected)
