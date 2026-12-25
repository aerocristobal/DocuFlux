/**
 * Runs the background scripts against a fake DocuFlux server, and can stop and restart
 * them the way a browser does.
 */

const chrome = require('./chrome-mock');

const json = (status, body) => ({ ok: status < 400, status, json: async () => body });

/** Follows the real server's rules: pages are deduplicated by page_sequence, and so on. */
function fakeServer() {
  const server = {
    pages: [], uploads: [], sessions: 0, finished: 0, requests: [], down: false, loseResponses: 0,
    refuse: null, job: { job_status: 'processing', progress: 40 }, onRequest: null,
    async fetch(url, options = {}) {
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

const FILES = ['../../delivery.js', '../../background.js'].map(f => require.resolve(f));

/** Load the background scripts afresh, with nothing kept but what the browser keeps. */
function startExtension() {
  for (const e of [chrome.runtime.onMessage, chrome.alarms.onAlarm, chrome.tabs.onRemoved]) e._clear();
  for (const f of FILES) delete require.cache[f];
  const { handleMessage } = require('../../background.js');
  const send = (type, data = {}, tabId = 7) => handleMessage({ type, ...data }, { tab: { id: tabId } });
  return {
    send,
    session: () => send('GET_SESSION'),
    start: (extra = {}) => send('CREATE_SESSION', { title: 'T', toFormat: 'markdown', ...extra }),
    page: (text, extra = {}) => send('SUBMIT_PAGE', { pageData: { text, images: [], ...extra } }),
  };
}

function resetBrowser() {
  chrome.storage.local._clear();
  chrome.storage.session._clear();
  chrome.alarms._set.clear();
  const { IDBFactory } = require('fake-indexeddb');
  globalThis.indexedDB = new IDBFactory();
}

module.exports = { chrome, fakeServer, startExtension, resetBrowser };
