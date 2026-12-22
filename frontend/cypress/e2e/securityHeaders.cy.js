/// <reference types="cypress" />

/**
 * End-to-end coverage of the security headers the backend puts on every
 * response — issue #160.
 *
 * Issue #160: the Content-Security-Policy did not list the Application
 * Insights browser SDK's regional configuration endpoint
 * (`https://<region>-data.stats.monitor.azure.com`, e.g.
 * `https://eu-data.stats.monitor.azure.com`). The browser therefore
 * refused the SDK's config fetch and logged two error-level console
 * messages on EVERY route of the deployed app, burying the real errors.
 *
 * Issue #166: the host the SDK requests is named by the CDN's dynamic
 * configuration (the un-prefixed `https://data.stats.monitor.azure.com`)
 * and the SDK inserts the regional prefix in front of it for an EU
 * data-boundary region — so the policy lists both forms.
 *
 * The assertion is made against the real backend — no stubbing. Per
 * docs/testing-and-mocking.md the E2E stack is the real FastAPI app
 * with only the external boundaries faked, and this spec observes a real
 * response instead of replacing one.
 *
 * Why the request goes straight to the backend instead of through
 * `cy.visit`: in E2E the SPA shell is served by the Vite dev server
 * (`npm run test:frontend`), which adds no security headers. In a
 * deployment the very same header comes from the backend, which serves
 * the built frontend from `backend/dist` — so the backend's response is
 * the production source of the header under test.
 */

/** The host the App Insights SDK fetches its regional config from. */
const APP_INSIGHTS_CONFIG_HOST = 'eu-data.stats.monitor.azure.com';

/** The same host without the regional prefix (issue #166). */
const APP_INSIGHTS_CONFIG_HOST_UNPREFIXED = 'data.stats.monitor.azure.com';

/** The host the App Insights SDK POSTs telemetry to. */
const APP_INSIGHTS_INGEST_HOST = 'westeurope-5.in.applicationinsights.azure.com';

const BACKEND_URL = 'http://localhost:8000';

/**
 * Return the source tokens of one CSP directive.
 *
 * Mirrors the backend's own `_csp_sources` helper: the header looks
 * like `default-src 'self'; script-src 'self'; connect-src 'self' ...`.
 */
function cspSources(csp, directive) {
  const raw = csp
    .split(';')
    .map((part) => part.trim())
    .find((part) => part.split(/\s+/)[0] === directive);
  if (!raw) return [];
  return raw.split(/\s+/).slice(1);
}

/**
 * Return the CSP header of a response, whatever case the server sent it in.
 */
function cspHeader(response) {
  const key = Object.keys(response.headers || {}).find(
    (name) => name.toLowerCase() === 'content-security-policy',
  );
  return key ? response.headers[key] : undefined;
}

/**
 * Return true iff `host` is permitted by the given CSP directive.
 *
 * Mirrors the browser's own host matching: an exact source has to equal
 * the host, and a wildcard source (`*.example.com`) matches every host
 * BELOW that domain — not the bare apex. Only `https` sources are
 * considered — the request under test is an https one.
 */
function hostAllowed(csp, directive, host) {
  return cspSources(csp, directive).some((source) => {
    if (!source.startsWith('https://')) return false;
    const sourceHost = source.slice('https://'.length).split('/')[0].split(':')[0];
    if (!sourceHost.includes('*')) return sourceHost === host;
    // CSP wildcard: '*.example.com' matches any host ending in
    // '.example.com' (and only those).
    const suffix = sourceHost.slice(1);
    return host.endsWith(suffix) && host.length > suffix.length;
  });
}

/**
 * Return true iff `source` is listed in the given CSP directive.
 *
 * `hostAllowed` answers "may the browser talk to this host?"; this one
 * answers "is this source written down in the policy?". The two are not
 * the same thing: the wildcard source `https://*.stats.monitor.azure.com`
 * already permits `data.stats.monitor.azure.com`, so a check on the
 * effect alone would stay green if the explicit entry were dropped.
 */
function hasSource(csp, directive, source) {
  return cspSources(csp, directive).includes(source);
}

describe('Security headers — Content-Security-Policy (issues #160 / #166)', () => {
  it('permits the App Insights SDK config origin in connect-src', () => {
    cy.request(`${BACKEND_URL}/health`).then((response) => {
      expect(response.status).to.equal(200);

      const csp = cspHeader(response);
      expect(csp, 'the backend must send a Content-Security-Policy').to.be.a('string');

      // The SDK's config fetch must not be blocked (issue #160).
      expect(
        hostAllowed(csp, 'connect-src', APP_INSIGHTS_CONFIG_HOST),
        `connect-src must permit ${APP_INSIGHTS_CONFIG_HOST}`,
      ).to.equal(true);

      // ... and the sources that make that true have to be written down
      // in the policy: the wildcard covers every regional variant of the
      // config host, the explicit entry names the exact host the SDK
      // requests. Checking the effect alone would stay green if the
      // explicit entry were dropped (issue #166).
      expect(
        hasSource(csp, 'connect-src', 'https://*.stats.monitor.azure.com'),
        'connect-src must list the wildcard that covers the SDK config host',
      ).to.equal(true);
      expect(
        hasSource(csp, 'connect-src', 'https://data.stats.monitor.azure.com'),
        'connect-src must list the App Insights SDK config host explicitly',
      ).to.equal(true);

      // The other App Insights origins must keep working.
      expect(
        hostAllowed(csp, 'connect-src', APP_INSIGHTS_INGEST_HOST),
      ).to.equal(true);
      expect(
        hostAllowed(csp, 'connect-src', 'js.monitor.azure.com'),
      ).to.equal(true);

      // connect-src stays an allow-list — the fix must not have widened
      // it into a blanket allow.
      expect(hostAllowed(csp, 'connect-src', 'evil.example.com')).to.equal(false);
    });
  });

  it('sends the CSP on API responses too, not just on /health', () => {
    cy.request({
      url: `${BACKEND_URL}/api/this-route-does-not-exist`,
      failOnStatusCode: false,
    }).then((response) => {
      expect(response.status).to.equal(404);

      const csp = cspHeader(response);
      expect(csp, 'every backend response must carry the CSP').to.be.a('string');
      expect(
        hostAllowed(csp, 'connect-src', APP_INSIGHTS_CONFIG_HOST),
      ).to.equal(true);
    });
  });

  it('permits the SDK config host with and without the regional prefix', () => {
    // The host the SDK requests comes from the CDN's dynamic
    // configuration and names the UN-prefixed host; the SDK inserts the
    // regional prefix in front of it for an EU data-boundary region. The
    // policy lists both forms, so the request works whether or not the
    // prefix is inserted (issue #166).
    cy.request(`${BACKEND_URL}/health`).then((response) => {
      const csp = cspHeader(response);

      expect(
        hostAllowed(csp, 'connect-src', APP_INSIGHTS_CONFIG_HOST_UNPREFIXED),
        `connect-src must permit ${APP_INSIGHTS_CONFIG_HOST_UNPREFIXED}`,
      ).to.equal(true);

      expect(
        hostAllowed(csp, 'connect-src', APP_INSIGHTS_CONFIG_HOST),
        `connect-src must permit ${APP_INSIGHTS_CONFIG_HOST}`,
      ).to.equal(true);
    });
  });

  it('permits every telemetry origin the installed App Insights SDK contacts', () => {
    // The origins are derived from the installed SDK package instead of
    // from a hand-written list, so an SDK bump that changes the hosts
    // the package mentions fails here until the CSP is re-checked
    // (issue #166). A change on the CDN side of the dynamic
    // configuration is not visible here — the CSP comment in
    // backend/main.py records that rule for a human.
    cy.task('telemetryOrigins').then((telemetry) => {
      expect(
        telemetry.origins,
        'the installed SDK must contact some telemetry origins',
      ).to.not.be.empty;

      cy.request(`${BACKEND_URL}/health`).then((response) => {
        const csp = cspHeader(response);

        telemetry.origins.forEach((host) => {
          expect(
            hostAllowed(csp, 'connect-src', host),
            `connect-src must permit ${host} — the installed App Insights ` +
              'SDK contacts it, so the CSP has to allow it',
          ).to.equal(true);
        });
      });
    });
  });
});
