#!/usr/bin/env node
/**
 * Browser-level check of the API documentation page (issue #172).
 *
 * The unit tests and the Cypress spec of issue #172 only look at the
 * HTML the app serves. That is not enough: a bundle that fetches a
 * third-party asset at *runtime*, or a policy that blocks one of the
 * app's own assets, is invisible to a string check on the HTML - and
 * both are exactly what made the page render blank in the first place.
 * The first version of this PR shipped a `/redoc` page whose ReDoc
 * bundle did both, and only a real browser showed it.
 *
 * This script drives a real browser over the Chrome DevTools Protocol
 * and reports what the browser actually did:
 *
 *   - every request the page made, so a third-party asset shows up;
 *   - every Content-Security-Policy violation the browser reported
 *     (through the `securitypolicyviolation` event and the browser's
 *     own security log);
 *   - every error-level console message and uncaught exception;
 *   - what the page rendered (the Swagger UI operation blocks).
 *
 * No extra dependency is needed: Node's built-in WebSocket client talks
 * to Chrome's debugging port directly.
 *
 * Usage:
 *   node scripts/api-docs-browser-check.mjs --url http://localhost:8000/docs
 *
 * The report is printed as JSON. The exit code is non-zero when the
 * page produced a CSP violation, an error, or a request to another
 * origin - or when the documentation did not render at all.
 */

import { spawn, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

/** Browsers we know how to drive, in the order we prefer them. */
const BROWSER_BINARIES = [
  'google-chrome',
  'google-chrome-stable',
  'chromium',
  'chromium-browser',
  'chrome',
];

/** Absolute fallbacks for systems without `which` on the PATH. */
const BROWSER_PATHS = [
  '/usr/bin/google-chrome',
  '/usr/bin/google-chrome-stable',
  '/usr/bin/chromium',
  '/usr/bin/chromium-browser',
  '/snap/bin/chromium',
];

/**
 * Collect the CSP violations of the page.
 *
 * The browser fires a `securitypolicyviolation` event on the document
 * for every blocked resource - inline scripts, third-party origins, a
 * blob worker. The event carries the directive that was violated and
 * the URI that was blocked, which is exactly the evidence a status
 * comment needs.
 */
const VIOLATION_COLLECTOR = `(() => {
  window.__cspViolations = [];
  document.addEventListener('securitypolicyviolation', (event) => {
    window.__cspViolations.push({
      violatedDirective: event.violatedDirective,
      blockedURI: event.blockedURI,
      sourceFile: event.sourceFile,
    });
  });
})();`;

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Return the path of a browser we can drive, or null.
 */
function findBrowser() {
  const configured = process.env.CHROME_PATH;
  if (configured && existsSync(configured)) return configured;

  for (const binary of BROWSER_BINARIES) {
    const probe = spawnSync('which', [binary], { encoding: 'utf8' });
    if (probe.status === 0) {
      const found = probe.stdout.trim().split('\n')[0];
      if (found) return found;
    }
  }

  for (const candidate of BROWSER_PATHS) {
    if (existsSync(candidate)) return candidate;
  }

  return null;
}

/**
 * A minimal Chrome DevTools Protocol client.
 *
 * Only what this check needs: send a command, wait for its answer, and
 * subscribe to the events we care about.
 */
class CdpSession {
  constructor(socket) {
    this.socket = socket;
    this.nextId = 1;
    this.pending = new Map();
    this.eventHandlers = new Map();
    socket.addEventListener('message', (event) => this.handleMessage(event.data));
  }

  static async connect(webSocketUrl) {
    const socket = new WebSocket(webSocketUrl);
    await new Promise((resolve, reject) => {
      socket.addEventListener('open', resolve, { once: true });
      socket.addEventListener(
        'error',
        () => reject(new Error(`could not connect to ${webSocketUrl}`)),
        { once: true },
      );
    });
    return new CdpSession(socket);
  }

  handleMessage(raw) {
    const message = JSON.parse(raw);
    if (message.id && this.pending.has(message.id)) {
      const { resolve, reject } = this.pending.get(message.id);
      this.pending.delete(message.id);
      if (message.error) {
        reject(new Error(`${message.error.message} (${message.error.code})`));
      } else {
        resolve(message.result);
      }
      return;
    }
    const handlers = this.eventHandlers.get(message.method);
    if (handlers) handlers.forEach((handler) => handler(message.params));
  }

  on(method, handler) {
    if (!this.eventHandlers.has(method)) this.eventHandlers.set(method, []);
    this.eventHandlers.get(method).push(handler);
  }

  send(method, params = {}) {
    const id = this.nextId;
    this.nextId += 1;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }

  close() {
    try {
      this.socket.close();
    } catch {
      // The socket may already be gone - nothing to clean up then.
    }
  }
}

/**
 * Start the browser in headless mode and return it with the port its
 * debugging server listens on.
 */
async function launchBrowser(browserPath, userDataDir) {
  const child = spawn(
    browserPath,
    [
      '--headless=new',
      '--no-sandbox',
      '--disable-gpu',
      '--disable-dev-shm-usage',
      '--no-first-run',
      '--no-default-browser-check',
      '--disable-extensions',
      '--disable-background-networking',
      '--remote-debugging-port=0',
      `--user-data-dir=${userDataDir}`,
      'about:blank',
    ],
    { stdio: ['ignore', 'pipe', 'pipe'] },
  );

  const port = await new Promise((resolve, reject) => {
    let buffer = '';
    const timer = setTimeout(
      () => reject(new Error('the browser did not report a debugging port')),
      30000,
    );
    child.stderr.on('data', (chunk) => {
      buffer += chunk.toString();
      const match = buffer.match(/DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)\//);
      if (match) {
        clearTimeout(timer);
        resolve(Number(match[1]));
      }
    });
    child.on('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`the browser exited with code ${code}`));
    });
  });

  return { child, port };
}

/**
 * Return the debugging target of a page (the browser starts with one).
 */
async function pageTarget(port) {
  const listed = await fetch(`http://127.0.0.1:${port}/json/list`);
  const targets = await listed.json();
  const page = targets.find((target) => target.type === 'page');
  if (page) return page;

  const created = await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, {
    method: 'PUT',
  });
  return created.json();
}

/**
 * Read what the page looks like right now.
 */
async function readPageState(session) {
  const expression = `JSON.stringify({
    title: document.title,
    operationBlocks: document.querySelectorAll('.swagger-ui .opblock').length,
    tagSections: document.querySelectorAll('.swagger-ui .opblock-tag').length,
    infoTitle: (document.querySelector('.swagger-ui .info .title') || {}).textContent || '',
    swaggerUiLoaded: typeof window.SwaggerUIBundle !== 'undefined',
    cspViolations: window.__cspViolations || [],
    scriptSources: Array.from(document.querySelectorAll('script[src]')).map(
      (script) => script.getAttribute('src'),
    ),
  })`;
  const evaluated = await session.send('Runtime.evaluate', {
    expression,
    returnByValue: true,
  });
  return JSON.parse(evaluated.result.value);
}

/**
 * Load `url` in a real browser and report what the browser did.
 *
 * Returns the report; the caller decides what is a failure.
 */
export async function checkPageInBrowser({
  url,
  timeoutMs = 30000,
  settleMs = 2000,
} = {}) {
  if (!url) throw new Error('a URL to check is required');

  const browserPath = findBrowser();
  if (!browserPath) {
    throw new Error(
      'no Chrome or Chromium binary found - install one or point CHROME_PATH ' +
        'at the browser to use',
    );
  }

  const userDataDir = await mkdtemp(join(tmpdir(), 'api-docs-browser-'));
  let child;
  let session;

  try {
    const launched = await launchBrowser(browserPath, userDataDir);
    child = launched.child;

    const target = await pageTarget(launched.port);
    session = await CdpSession.connect(target.webSocketDebuggerUrl);

    const requests = [];
    const consoleErrors = [];
    const securityLogEntries = [];
    const exceptions = [];

    session.on('Network.requestWillBeSent', (params) => {
      const request = params.request.url;
      // `data:` and `blob:` URLs are not requests to another origin -
      // they carry the payload in the page itself. They are left out
      // of the report to keep it readable.
      if (request.startsWith('http://') || request.startsWith('https://')) {
        requests.push(request);
      }
    });
    session.on('Runtime.consoleAPICalled', (params) => {
      if (params.type !== 'error') return;
      const text = (params.args || [])
        .map((arg) => arg.value ?? arg.description ?? '')
        .join(' ');
      consoleErrors.push(text || params.type);
    });
    session.on('Runtime.exceptionThrown', (params) => {
      exceptions.push(
        params.exceptionDetails?.exception?.description ||
          params.exceptionDetails?.text ||
          'uncaught exception',
      );
    });
    session.on('Log.entryAdded', (params) => {
      const entry = params.entry;
      if (entry.source !== 'security' && entry.level !== 'error') return;
      securityLogEntries.push({
        source: entry.source,
        level: entry.level,
        text: entry.text,
        url: entry.url,
      });
    });

    await session.send('Page.enable');
    await session.send('Runtime.enable');
    await session.send('Network.enable');
    await session.send('Log.enable');
    await session.send('Page.addScriptToEvaluateOnNewDocument', {
      source: VIOLATION_COLLECTOR,
    });

    const loaded = new Promise((resolve) => {
      session.on('Page.loadEventFired', resolve);
    });
    await session.send('Page.navigate', { url });
    await loaded;

    // The Swagger UI renders its operation list after the bundle has
    // run, so wait for it - a page whose assets were blocked by the CSP
    // never gets there.
    const deadline = Date.now() + timeoutMs;
    let state = await readPageState(session);
    while (Date.now() < deadline && state.operationBlocks === 0) {
      await delay(250);
      state = await readPageState(session);
    }
    // Give the page a moment to make the requests it wants to make, so
    // a late third-party request is caught as well.
    await delay(settleMs);
    state = await readPageState(session);

    const origin = new URL(url).origin;
    const externalRequests = requests.filter(
      (request) => new URL(request).origin !== origin,
    );

    return {
      url,
      browser: browserPath,
      title: state.title,
      operationBlocks: state.operationBlocks,
      tagSections: state.tagSections,
      infoTitle: state.infoTitle,
      swaggerUiLoaded: state.swaggerUiLoaded,
      scriptSources: state.scriptSources,
      cspViolations: state.cspViolations,
      consoleErrors,
      securityLogEntries,
      exceptions,
      requests,
      externalRequests,
    };
  } finally {
    if (session) session.close();
    if (child) child.kill('SIGKILL');
    // The browser may still be writing to its profile directory when it
    // is killed, so the clean-up can race - it must never mask the
    // result of the check.
    await rm(userDataDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 })
      .catch(() => {});
  }
}

/**
 * Run the check and report whether the page was clean.
 */
export function reportFailures(report) {
  const failures = [];
  if (report.cspViolations.length > 0) {
    failures.push(
      `the page violated the CSP ${report.cspViolations.length} time(s): ` +
        report.cspViolations
          .map(
            (violation) =>
              `${violation.violatedDirective} blocked ${violation.blockedURI}`,
          )
          .join('; '),
    );
  }
  if (report.securityLogEntries.length > 0) {
    failures.push(
      `the browser logged ${report.securityLogEntries.length} security/error ` +
        `entr(y|ies): ${report.securityLogEntries
          .map((entry) => entry.text)
          .join('; ')}`,
    );
  }
  if (report.consoleErrors.length > 0) {
    failures.push(
      `the page logged ${report.consoleErrors.length} console error(s): ` +
        report.consoleErrors.join('; '),
    );
  }
  if (report.exceptions.length > 0) {
    failures.push(
      `the page raised ${report.exceptions.length} exception(s): ` +
        report.exceptions.join('; '),
    );
  }
  if (report.externalRequests.length > 0) {
    failures.push(
      `the page requested ${report.externalRequests.length} resource(s) from ` +
        `another origin: ${report.externalRequests.join('; ')}`,
    );
  }
  if (report.operationBlocks === 0) {
    failures.push('the documentation did not render - no operation was shown');
  }
  return failures;
}

function parseArgs(argv) {
  const args = { url: 'http://localhost:8000/docs' };
  for (let i = 2; i < argv.length; i += 1) {
    if (argv[i] === '--url' && argv[i + 1]) {
      args.url = argv[i + 1];
      i += 1;
    } else if (argv[i] === '--help' || argv[i] === '-h') {
      args.help = true;
    }
  }
  return args;
}

const isMain =
  process.argv[1] && import.meta.url === `file://${process.argv[1]}`;

if (isMain) {
  const args = parseArgs(process.argv);
  if (args.help) {
    // eslint-disable-next-line no-console -- this is the CLI output
    console.log(
      'Usage: node scripts/api-docs-browser-check.mjs [--url <url>]\n' +
        '\n' +
        'Loads the URL in a headless browser and reports the requests, the\n' +
        'CSP violations and what the page rendered.',
    );
  } else {
    const report = await checkPageInBrowser({ url: args.url });
    // eslint-disable-next-line no-console -- this is the CLI output
    console.log(JSON.stringify(report, null, 2));
    const failures = reportFailures(report);
    if (failures.length > 0) {
      // eslint-disable-next-line no-console -- this is the CLI output
      console.error(`FAILED:\n- ${failures.join('\n- ')}`);
      process.exitCode = 1;
    }
  }
}
