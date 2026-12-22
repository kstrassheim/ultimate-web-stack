import fs from 'node:fs';
import path from 'node:path';

import telemetryOrigins from '../../scripts/telemetry-origins.cjs';

/**
 * Frontend unit coverage for the telemetry origins the Application
 * Insights browser SDK contacts — issue #166.
 *
 * The app's Content-Security-Policy (backend/main.py) blocked the SDK's
 * own configuration fetch on every page load because `connect-src` did
 * not list the host the SDK requests. A regression test that hard-codes
 * the same host list only fails when somebody remembers to update it, so
 * this suite derives the origins from the *installed* SDK package instead
 * (frontend/scripts/telemetry-origins.cjs) and checks them against the
 * CSP the backend actually serves.
 *
 * Where the derived origins come from is documented in that module: one
 * host is a literal in the SDK's runtime code (the CDN it loads its
 * dynamic configuration from), the SDK-Stats configuration host is
 * documented in the package's TypeScript declarations, and the exact URL
 * used at run time comes from the CDN. A CDN-side change is therefore
 * invisible to this suite — the e2e spec checks the CSP against the
 * header the real backend serves, and backend/main.py records the rule
 * next to the CSP for a human to re-check.
 *
 * The layers below cover the rest:
 *   - backend/main_test.py pins the CSP's source list itself,
 *   - frontend/cypress/e2e/securityHeaders.cy.js checks the header the
 *     real backend actually serves.
 *
 * When this suite fails, the SDK started contacting a new host (or
 * stopped contacting an old one): re-check `connect-src` in
 * backend/main.py before relaxing the expectation here.
 */

const { deriveTelemetryOrigins, SDK_PACKAGE } = telemetryOrigins;

const frontendRoot = path.resolve(__dirname, '..', '..');

/**
 * Read the CSP the backend serves, straight out of its source.
 *
 * The backend builds the policy as a Python string concatenation
 * (`_SECURITY_HEADERS_CSP = (...)`), so the literals of that expression
 * are the policy the server sends. Reading it here keeps this suite free
 * of a hand-written host list: the expectation is derived from the SDK
 * package, and the policy comes from the code that serves it.
 *
 * @returns {string|null} the CSP, or null when the backend is not part of
 *   this checkout.
 */
function readBackendCsp() {
  const mainPath = path.resolve(frontendRoot, '..', 'backend', 'main.py');
  if (!fs.existsSync(mainPath)) return null;

  const source = fs.readFileSync(mainPath, 'utf8');
  const start = source.indexOf('_SECURITY_HEADERS_CSP');
  if (start === -1) return null;

  const end = source.indexOf('\n)', start);
  const block = source.slice(start, end === -1 ? undefined : end);
  const literals = [...block.matchAll(/"([^"]*)"/g)].map((match) => match[1]);
  return literals.join('');
}

/**
 * Return the source tokens of one CSP directive.
 *
 * Mirrors the backend's own `_csp_sources` helper: the header looks like
 * `default-src 'self'; script-src 'self'; connect-src 'self' ...`.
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
    const suffix = sourceHost.slice(1);
    return host.endsWith(suffix) && host.length > suffix.length;
  });
}

/**
 * Parse a `major.minor.patch` version string.
 */
function parseVersion(version) {
  const [major, minor, patch] = version.split('.').map((part) => Number.parseInt(part, 10));
  return { major, minor, patch };
}

/**
 * Return true iff `version` is at least `minimum`.
 */
function atLeast(version, minimum) {
  const actual = parseVersion(version);
  const wanted = parseVersion(minimum);
  if (actual.major !== wanted.major) return actual.major > wanted.major;
  if (actual.minor !== wanted.minor) return actual.minor > wanted.minor;
  return actual.patch >= wanted.patch;
}

/**
 * Return true iff `version` satisfies the caret range `^M.m.p`.
 *
 * A caret range allows any patch and any minor release of the same
 * major version, but no newer major version.
 */
function satisfiesCaretRange(version, range) {
  const wanted = parseVersion(range.replace(/^\^/, ''));
  const actual = parseVersion(version);
  if (actual.major !== wanted.major) return false;
  if (actual.minor !== wanted.minor) return actual.minor > wanted.minor;
  return actual.patch >= wanted.patch;
}

describe('Application Insights telemetry origins', () => {
  let derived;
  let pinnedRange;
  let backendCsp;

  beforeAll(async () => {
    derived = await deriveTelemetryOrigins(frontendRoot);
    const manifest = JSON.parse(
      fs.readFileSync(path.join(frontendRoot, 'package.json'), 'utf8'),
    );
    pinnedRange = manifest.dependencies[SDK_PACKAGE];
    backendCsp = readBackendCsp();
  });

  it('derives the origins from the installed SDK package', () => {
    // The runtime code of the SDK hard-codes the CDN it loads its
    // dynamic configuration from; the SDK-Stats configuration host is
    // documented in the package's declarations. Both are derived — the
    // point of this suite is that no host list is written by hand here.
    expect(derived.runtimeOrigins.length).toBeGreaterThan(0);
    expect(derived.documentedOrigins.length).toBeGreaterThan(0);

    // The SDK-Stats configuration host — the request the CSP used to
    // block on every page load — has to be there, together with the
    // regional variants the SDK derives from it.
    expect(derived.configHost).not.toBeNull();
    expect(derived.configHost).toMatch(/\.stats\.monitor\.azure\.com$/);
    expect(derived.prefixedConfigHosts.length).toBeGreaterThan(0);

    // A prefixed variant is the same host with a regional prefix in
    // front of it ("eu-data.stats.monitor.azure.com").
    const domain = `.${derived.configHost.split('.').slice(1).join('.')}`;
    derived.prefixedConfigHosts.forEach((host) => {
      expect(host.endsWith(domain)).toBe(true);
      expect(host.length).toBeGreaterThan(derived.configHost.length);
    });
  });

  it('permits every origin the SDK contacts in the CSP the backend serves', () => {
    // The expectation is derived from the SDK package and the policy is
    // read from the backend's source — no host list is written by hand.
    expect(backendCsp).not.toBeNull();

    // Every origin the SDK contacts has to be permitted by connect-src.
    // The diff of an empty expectation names the offending hosts.
    const notPermitted = derived.origins.filter(
      (host) => !hostAllowed(backendCsp, 'connect-src', host),
    );
    expect(notPermitted).toEqual([]);
  });

  it('installs an SDK version that satisfies the pinned dependency range', () => {
    // The installed SDK is what the production bundle ships, so the
    // origins above are the ones the browser really uses.
    expect(satisfiesCaretRange(derived.sdkVersion, pinnedRange)).toBe(true);
  });

  it('installs an SDK that fetches the SDK-Stats configuration', () => {
    // The SDK-Stats configuration fetch — the request the CSP used to
    // block on every page load — was introduced in SDK 3.4.4. An older
    // SDK does not contact the config host at all, so the origins the
    // CSP has to allow would not be derived at all.
    expect(atLeast(derived.sdkVersion, '3.4.4')).toBe(true);
  });

  it('pins an SDK range whose floor already fetches the SDK-Stats configuration', () => {
    // The range floor matters: a range starting below 3.4.4 permits a
    // version that never contacts the config host, and the CSP would
    // then allow an origin no shipped version uses.
    const floor = pinnedRange.replace(/^\^/, '');
    expect(atLeast(floor, '3.4.4')).toBe(true);
  });
});
