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
 * (frontend/scripts/telemetry-origins.cjs) and asserts that the set of
 * hosts the SDK contacts is exactly the one the CSP is built around.
 *
 * The layers below cover the rest:
 *   - backend/main_test.py asserts that the CSP permits those hosts,
 *   - frontend/cypress/e2e/securityHeaders.cy.js asserts it against the
 *     header the real backend actually serves.
 *
 * When this suite fails, the SDK started contacting a new host (or
 * stopped contacting an old one): re-check `connect-src` in
 * backend/main.py before relaxing the expectation here.
 */

const { deriveTelemetryOrigins, SDK_PACKAGE } = telemetryOrigins;

const frontendRoot = path.resolve(__dirname, '..', '..');

/**
 * The telemetry origins the App Insights SDK is expected to contact.
 *
 * These are the hosts backend/main.py lists in `connect-src`:
 *   - the CDN the SDK loads its dynamic configuration from,
 *   - the SDK-Stats configuration host, un-prefixed (the host the CDN
 *     configuration names),
 *   - the same host with the regional prefix the SDK inserts for an EU
 *     data-boundary region.
 */
const EXPECTED_ORIGINS = [
  'data.stats.monitor.azure.com',
  'eu-data.stats.monitor.azure.com',
  'js.monitor.azure.com',
];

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

  beforeAll(async () => {
    derived = await deriveTelemetryOrigins(frontendRoot);
    const manifest = JSON.parse(
      fs.readFileSync(path.join(frontendRoot, 'package.json'), 'utf8'),
    );
    pinnedRange = manifest.dependencies[SDK_PACKAGE];
  });

  it('derives the origins from the installed SDK package', () => {
    expect(derived.origins).toEqual(EXPECTED_ORIGINS);
    expect(derived.configHost).toBe('data.stats.monitor.azure.com');
    expect(derived.prefixedConfigHosts).toContain('eu-data.stats.monitor.azure.com');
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
});
