/// <reference types="cypress" />

/**
 * End-to-end coverage of the API documentation pages — issue #172.
 *
 * Issue #172: FastAPI's built-in /docs page loads Swagger UI from
 * `cdn.jsdelivr.net`, inlines its bootstrap script and points the
 * favicon at `fastapi.tiangolo.com`. The app's own Content-Security-
 * Policy (issue #98) allows `script-src 'self'` and nothing else, so
 * the browser blocked all three and the page rendered as a blank white
 * page.
 *
 * The fix serves the documentation from the app itself: the Swagger UI
 * and ReDoc bundles are mounted under `/docs-static` and every script
 * is an external same-origin file. The CSP therefore does not have to
 * be weakened.
 *
 * The assertions are made against the real backend — no stubbing. Per
 * docs/testing-and-mocking.md the E2E stack is the real FastAPI app
 * with only the external boundaries faked, and this spec observes real
 * responses instead of replacing them.
 *
 * Why the requests go straight to the backend instead of through
 * `cy.visit`: the documentation pages are served by FastAPI (the Vite
 * dev server only serves the SPA), and a cross-origin `cy.visit` would
 * replace the application under test for the whole spec.
 */

/** The backend the E2E stack runs (see frontend/start-backend.js). */
const BACKEND_URL = 'http://localhost:8000';

/** The origins the built-in documentation pages used (issue #172). */
const THIRD_PARTY_ORIGINS = ['cdn.jsdelivr.net', 'fastapi.tiangolo.com'];

/**
 * Parse an HTML document with the browser's own parser.
 *
 * The DOM parser is used instead of a regular expression: browsers
 * accept sloppy markup (upper case tag names, whitespace before the
 * closing bracket), and a regex that tries to cope with that is what
 * CodeQL flags as an unsafe HTML filter.
 */
function parseHtml(html) {
  return new DOMParser().parseFromString(html, 'text/html');
}

/**
 * Return the `src` of every <script> tag in an HTML document.
 */
function scriptSources(html) {
  return [...parseHtml(html).querySelectorAll('script[src]')].map(
    (script) => script.getAttribute('src'),
  );
}

/**
 * Return the body of every <script> tag that has no `src`.
 *
 * An inline script is exactly what `script-src 'self'` blocks.
 */
function inlineScripts(html) {
  return [...parseHtml(html).querySelectorAll('script:not([src])')].map(
    (script) => script.textContent,
  );
}

/**
 * Return the source tokens of one CSP directive.
 */
function cspSources(csp, directive) {
  const raw = (csp || '')
    .split(';')
    .map((part) => part.trim())
    .find((part) => part.split(/\s+/)[0] === directive);
  if (!raw) return [];
  return raw.split(/\s+/).slice(1);
}

/**
 * Assert that every URL is served by the backend with HTTP 200.
 *
 * The requests are chained instead of fired in a loop, so Cypress runs
 * them one after the other.
 */
function expectAllServed(urls) {
  const [url, ...rest] = urls;
  if (!url) return;
  cy.request(`${BACKEND_URL}${url}`).then((response) => {
    expect(response.status, `${url} must be served by the app`).to.equal(200);
    expectAllServed(rest);
  });
}

/**
 * Assert that a documentation page loads same-origin scripts only, and
 * that the app serves every one of them.
 */
function expectSelfContainedPage(html, label) {
  const inline = inlineScripts(html);
  expect(
    inline,
    `${label} must not contain an inline <script> — the CSP allows ` +
      "`script-src 'self'` only, so it would be blocked",
  ).to.be.empty;

  THIRD_PARTY_ORIGINS.forEach((origin) => {
    expect(
      html,
      `${label} must not reference ${origin} — the CSP does not allow that ` +
        'origin, so the asset would be blocked',
    ).not.to.contain(origin);
  });

  const sources = scriptSources(html);
  expect(sources, `${label} must load at least one script`).to.not.be.empty;
  sources.forEach((source) => {
    expect(
      source,
      `${source} is not a same-origin path — the CSP would block it`,
    ).to.match(/^\//);
  });

  expectAllServed(sources);
}

describe('API documentation pages (issue #172)', () => {
  it('serves /docs without an inline script or a third-party origin', () => {
    cy.request(`${BACKEND_URL}/docs`).then((response) => {
      expect(response.status).to.equal(200);
      expect(response.body).to.be.a('string');
      expectSelfContainedPage(response.body, '/docs');
    });
  });

  it('serves the Swagger UI bundle and its stylesheet from the app', () => {
    cy.request(`${BACKEND_URL}/docs-static/swagger-ui-bundle.js`).then((response) => {
      expect(response.status).to.equal(200);
      expect(response.headers['content-type']).to.contain('javascript');
    });

    cy.request(`${BACKEND_URL}/docs-static/swagger-ui.css`).then((response) => {
      expect(response.status).to.equal(200);
      expect(response.headers['content-type']).to.contain('text/css');
    });
  });

  it('keeps the strict CSP on the documentation responses', () => {
    cy.request(`${BACKEND_URL}/docs`).then((response) => {
      const csp = response.headers['content-security-policy'];
      expect(csp, 'the documentation page must carry the CSP').to.be.a('string');
      expect(
        cspSources(csp, 'script-src'),
        "script-src must stay 'self' — the fix serves the assets from the " +
          'app, so the policy does not have to be weakened',
      ).to.deep.equal(["'self'"]);
    });
  });

  it('serves /redoc the same way', () => {
    cy.request(`${BACKEND_URL}/redoc`).then((response) => {
      expect(response.status).to.equal(200);
      expectSelfContainedPage(response.body, '/redoc');
    });
  });

  it('serves the OAuth2 redirect page Swagger UI needs for the code flow', () => {
    cy.request(`${BACKEND_URL}/docs/oauth2-redirect`).then((response) => {
      expect(response.status).to.equal(200);
      expectSelfContainedPage(response.body, '/docs/oauth2-redirect');
    });
  });
});
