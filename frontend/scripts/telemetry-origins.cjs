#!/usr/bin/env node
/**
 * Derive the telemetry origins the Application Insights browser SDK
 * contacts, from the *installed* package.
 *
 * Issue #166: the app's Content-Security-Policy blocked the SDK's own
 * configuration fetch (`https://eu-data.stats.monitor.azure.com/cfg/v1.json`)
 * on every page load, because `connect-src` listed only the hosts the
 * author knew about. A regression test that hard-codes the same host list
 * does not help: it fails only when somebody remembers to update it.
 *
 * This module reads the *installed* SDK package
 * (`@microsoft/applicationinsights-web`) and extracts the telemetry hosts
 * it references, split by where the reference was found:
 *
 *   - `runtimeOrigins` — hosts that appear as literals in the package's
 *     JavaScript. There is exactly one: the CDN the SDK loads its
 *     dynamic configuration from
 *     (`https://js.monitor.azure.com/scripts/b/ai.config.1.cfg.json`).
 *   - `documentedOrigins` — hosts that appear in the package's TypeScript
 *     declarations: the SDK-Stats configuration host
 *     (`https://data.stats.monitor.azure.com/cfg/v1.json`) and the
 *     EU-prefixed variant the SDK requests for an EU data-boundary
 *     region (`https://eu-data.stats.monitor.azure.com/cfg/v1.json`).
 *
 * Why the config host is not a runtime literal: at run time the SDK does
 * not hard-code it. It takes the stats configuration URL from the CDN's
 * dynamic configuration (`stats.cfgUrl`) and inserts the `eu-` prefix in
 * front of the host itself when the App Insights endpoint sits in an EU
 * data-boundary region (`getStatsCfgUrl` in the SDK's core package). The
 * host is therefore documented in the package's typings, and the exact
 * URL used at run time comes from the CDN.
 *
 * The honest limitation, stated here so nobody over-trusts this module:
 * it detects an SDK bump and any host change that shows up in the
 * installed package — it can NOT see a CDN-side change of the dynamic
 * configuration, because that file is fetched at run time and is not part
 * of the package. The e2e spec checks the CSP against the header the real
 * backend serves, and the comment next to the CSP in backend/main.py
 * records the rule for a human to re-check.
 *
 * The telemetry ingest host (`<region>.in.applicationinsights.azure.com`)
 * is NOT derived here: it comes from the App Insights connection string,
 * not from the package.
 *
 * This file is CommonJS on purpose: the Jest runner evaluates modules as
 * CJS, and an ESM file that reads its own location with `import.meta.url`
 * cannot be loaded there at all (the repo's Jest transformer only
 * allow-lists two specific `import.meta` accesses). `__dirname` works in
 * both runners.
 *
 * Usage:
 *   node scripts/telemetry-origins.cjs           # print the derived origins
 *   const { deriveTelemetryOrigins } = require('./scripts/telemetry-origins.cjs');
 */

'use strict';

const { readdir, readFile, stat } = require('node:fs/promises');
const { join, resolve } = require('node:path');

/** The SDK package the frontend depends on (see frontend/package.json). */
const SDK_PACKAGE = '@microsoft/applicationinsights-web';

/** Files larger than this are skipped — they are bundles, not sources. */
const MAX_FILE_BYTES = 4 * 1024 * 1024;

/** Suffixes worth scanning for endpoint literals. */
const SCANNED_SUFFIXES = ['.js', '.mjs', '.d.ts', '.ts'];

/** Suffixes of files that carry runnable code (as opposed to typings). */
const RUNTIME_SUFFIXES = ['.js', '.mjs'];

/**
 * A telemetry host the SDK references.
 *
 * Only `*.monitor.azure.com` hosts are picked up: that is where the SDK
 * loads its dynamic configuration from and where it fetches the SDK-Stats
 * configuration. The telemetry ingest host lives on a different domain and
 * comes from the connection string.
 */
const HOST_PATTERN = /https:\/\/([a-zA-Z0-9*._-]+\.monitor\.azure\.com)/g;

/** The frontend directory (the parent of `scripts/`). */
const frontendRoot = resolve(__dirname, '..');

/**
 * Return the path of the installed SDK package.
 */
function sdkPackagePath(root) {
  return join(root, 'node_modules', ...SDK_PACKAGE.split('/'));
}

/**
 * Return every telemetry host the installed SDK package references.
 *
 * @param {string} [root] the frontend directory (defaults to this file's
 *   parent directory).
 * @returns {Promise<{sdkVersion: string, origins: string[],
 *   runtimeOrigins: string[], documentedOrigins: string[],
 *   configHost: string|null, prefixedConfigHosts: string[]}>}
 */
async function deriveTelemetryOrigins(root = frontendRoot) {
  const packagePath = sdkPackagePath(root);

  let manifest;
  try {
    manifest = JSON.parse(await readFile(join(packagePath, 'package.json'), 'utf8'));
  } catch (error) {
    throw new Error(
      `cannot read the installed ${SDK_PACKAGE} package at ${packagePath} ` +
        `(run "npm ci" in frontend/ first): ${error.message}`,
    );
  }

  const runtimeHosts = new Set();
  const documentedHosts = new Set();
  for (const file of await collectSourceFiles(packagePath)) {
    const contents = await readFile(file, 'utf8');
    const isRuntime = RUNTIME_SUFFIXES.some((suffix) => file.endsWith(suffix));
    for (const match of contents.matchAll(HOST_PATTERN)) {
      const host = match[1].toLowerCase();
      (isRuntime ? runtimeHosts : documentedHosts).add(host);
    }
  }

  const origins = [...new Set([...runtimeHosts, ...documentedHosts])].sort();
  const configHosts = origins.filter((host) => host.endsWith('.stats.monitor.azure.com'));

  // The SDK requests the un-prefixed host and inserts a regional prefix in
  // front of it for EU data-boundary regions. The un-prefixed form is the
  // one with the fewest labels; every longer form is a prefixed variant.
  const configHost =
    configHosts.length === 0
      ? null
      : configHosts.reduce((shortest, host) =>
          host.split('.').length < shortest.split('.').length ? host : shortest,
        );
  const prefixedConfigHosts = configHosts.filter((host) => host !== configHost);

  return {
    sdkVersion: manifest.version,
    origins,
    runtimeOrigins: [...runtimeHosts].sort(),
    documentedOrigins: [...documentedHosts].sort(),
    configHost,
    prefixedConfigHosts,
  };
}

/**
 * Return the source files of a package directory, recursively.
 *
 * Source maps and oversized bundles are skipped: they repeat the literals
 * of the files they were generated from.
 */
async function collectSourceFiles(directory) {
  const files = [];
  const entries = await readdir(directory, { withFileTypes: true });
  for (const entry of entries) {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) {
      files.push(...(await collectSourceFiles(path)));
      continue;
    }
    if (!entry.isFile()) continue;
    if (entry.name.endsWith('.map')) continue;
    if (!SCANNED_SUFFIXES.some((suffix) => entry.name.endsWith(suffix))) continue;
    const info = await stat(path);
    if (info.size > MAX_FILE_BYTES) continue;
    files.push(path);
  }
  return files;
}

module.exports = {
  SDK_PACKAGE,
  deriveTelemetryOrigins,
  sdkPackagePath,
};

// Allow `node scripts/telemetry-origins.cjs` to print the result.
if (require.main === module) {
  deriveTelemetryOrigins()
    .then((result) => {
      process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
    })
    .catch((error) => {
      process.stderr.write(`${error.message}\n`);
      process.exitCode = 1;
    });
}
