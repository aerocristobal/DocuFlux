/**
 * Runs the background scripts against a fake DocuFlux server, and can stop and restart
 * them the way a browser does.
 */

const fs = require('fs');
const path = require('path');
const chrome = require('./chrome-mock');

const json = (status, body) => ({ ok: status < 400, status, json: async () => body });

/** Follows the real server's rules: pages are deduplicated by page_sequence, and so on. */
function fakeServer() {
  const server = {
    pages: [], removed: [], uploads: [], sessions: 0, finished: 0, requests: [], down: false, loseResponses: 0,
    refuse: null, job: { job_status: 'processing', progress: 40 }, onRequest: null,
    async fetch(url, options = {}) {
      if (url.startsWith('data:')) return { blob: async () => url };
      const { pathname } = new URL(url);
      server.requests.push(pathname);
      await server.onRequest?.(pathname);
      if (server.down) throw new TypeError('Failed to fetch');
      const reply = server.handle(pathname, options);
      if (server.loseResponses > 0) { server.loseResponses--; throw new TypeError('Connection reset'); }
      return reply;
    },
    handle(pathname, options) {
      if (pathname.endsWith('/sessions')) {
        return json(201, { session_id: `s${++server.sessions}`, job_id: 'job', max_pages: 500 });
      }
      const removal = pathname.match(/\/pages\/(\d+)$/);
      if (removal) {
        const at = server.pages.findIndex(p => p.page_sequence === Number(removal[1]));
        if (at >= 0) server.pages.splice(at, 1);
        server.removed.push(Number(removal[1]));
        return json(200, { status: at >= 0 ? 'removed' : 'absent', page_count: server.pages.length });
      }
      if (server.refuse) return json(server.refuse, { error: 'Refused' });
      if (pathname.endsWith('/images')) {
        server.uploads.push(options.body);
        return json(200, { image_ref: `ref${server.uploads.length}` });
      }
      if (pathname.endsWith('/pages')) {
        const page = JSON.parse(options.body);
        if (server.pages.some(p => p.page_sequence === page.page_sequence)) {
          return json(200, { status: 'duplicate', page_count: server.pages.length });
        }
        server.pages.push(page);
        return json(200, { page_count: server.pages.length });
      }
      if (pathname.endsWith('/finish')) {
        if (server.finished) return json(409, { error: 'Already finished' });
        server.finished++;
        return json(202, { job_id: 'job' });
      }
      return json(200, server.job);
    },
  };
  globalThis.fetch = server.fetch;
  return server;
}

const FILES = ['delivery.js', 'site-profiles.js', 'auto-capture.js', 'background.js'];
const SOURCE = FILES.map(f => fs.readFileSync(path.join(__dirname, '../..', f), 'utf8')).join('\n');

let nextTab = 100;
const tabPages = new Map();
chrome.tabs.sendMessage = async tabId => tabPages.get(tabId) ?? {};

/** The extension APIs as one run of the scripts sees them: once stopped, no call returns. */
function apisFor(run) {
  const wrap = target => new Proxy(target, {
    get(t, key) {
      const value = t[key];
      if (typeof value === 'function') {
        return (...args) => (run.stopped ? new Promise(() => {}) : value.apply(t, args));
      }
      return value && typeof value === 'object' ? wrap(value) : value;
    },
  });
  return wrap(chrome);
}

let currentRun = null;

/** What the browser does to an idle or updated extension. Nothing it was doing continues. */
function stopExtension() {
  if (currentRun) currentRun.stopped = true;
}

/**
 * Start the background scripts afresh, with nothing kept but what the browser keeps. They
 * share one scope of their own, as in a browser, so a stopped copy cannot reach a new one.
 */
function startExtension() {
  stopExtension();
  const run = currentRun = { stopped: false };
  const fetchFor = (...args) => (run.stopped ? new Promise(() => {}) : globalThis.fetch(...args));
  const scope = { browser: apisFor(run), fetch: fetchFor, importScripts() {}, module: undefined, require: undefined };
  const load = new Function(...Object.keys(scope),
    `const globalThis = { browser }; ${SOURCE}\nreturn { handleMessage, AUTO_TIMING, SITE_PROFILES };`);
  const { handleMessage, ...internals } = load(...Object.values(scope));
  const send = (type, data = {}, tabId = 7) => handleMessage({ type, ...data }, { tab: { id: tabId } });
  return {
    ...internals,
    send,
    session: () => send('GET_SESSION'),
    start: (extra = {}) => send('CREATE_SESSION', { title: 'T', toFormat: 'markdown', ...extra }),
    /** Capture a page with this content. Each comes from its own tab, so calls can overlap. */
    page(text, extra = {}) {
      const tabId = nextTab++;
      tabPages.set(tabId, { text, images: [], ...extra });
      return send('CAPTURE_TAB', { tabId });
    },
  };
}

function resetBrowser() {
  stopExtension();
  for (const e of [chrome.runtime.onMessage, chrome.runtime.onConnect, chrome.alarms.onAlarm,
    chrome.tabs.onRemoved, chrome.permissions.onAdded, chrome.storage.onChanged,
    chrome.commands.onCommand, chrome.contextMenus.onClicked]) e._clear();
  chrome.storage.local._clear();
  chrome.storage.session._clear();
  chrome.alarms._set.clear();
  const { IDBFactory } = require('fake-indexeddb');
  globalThis.indexedDB = new IDBFactory();
}

module.exports = { chrome, fakeServer, startExtension, stopExtension, resetBrowser };
