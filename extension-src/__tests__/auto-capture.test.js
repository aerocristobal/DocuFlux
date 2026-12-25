// @vitest-environment node
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import 'fake-indexeddb/auto';

const { chrome, fakeServer, startExtension, stopExtension, resetBrowser } = require('./helpers/extension');

const TAB = 7;
let server, ext, site;
const settled = check => vi.waitFor(check, { timeout: 4000, interval: 5 });
const auto = async () => (await ext.session()).auto;
const ended = state => settled(async () => {
  const session = await ext.session();
  expect(session.auto.state).toBe(state);
  if (!server.down) expect(session.pending).toBe(0);
});
const texts = () => server.pages.map(p => p.text || p.images[0].b64.split(',')[1]);
const pagesTo = n => Array.from({ length: n }, (_, i) => `page ${i + 1}`);

/** A site shown in TAB, played by the messages a real content script would answer. */
function showSite(options) {
  site = {
    origin: 'https://docs.test', page: 1, count: 5, turns: 0, canvas: false, sameUrl: false,
    turnDelay: 0, ignoreTurns: 0, active: true, ticker: false, tick: 0, next: null, ...options,
  };
  const url = n => (site.sameUrl ? `${site.origin}/book` : `${site.origin}/${n}`);
  const go = n => setTimeout(() => { site.page = n; }, site.turnDelay);
  vi.spyOn(chrome.tabs, 'get').mockImplementation(async id => ({ id, windowId: 1, active: site.active, status: 'complete' }));
  vi.spyOn(chrome.tabs, 'captureVisibleTab').mockImplementation(async () => `data:image/jpeg;base64,${site.page}`);
  vi.spyOn(chrome.tabs, 'update').mockImplementation(async (id, { url: to }) => go(Number(to.split('/').at(-1))));
  vi.spyOn(chrome.tabs, 'sendMessage').mockImplementation(async (id, m) => {
    const text = `page ${site.page}`;
    if (m.type === 'DESCRIBE_PAGE') {
      return {
        url: url(site.page), title: 'T', text: site.canvas ? null : text + (site.ticker ? site.tick++ : ''),
        ...(site.picture ? { screenshot: `data:image/jpeg;base64,${site.page}` } : {}),
      };
    }
    if (m.type === 'CAPTURE_PAGE') return { url: url(site.page), text, images: [] };
    if (m.type === 'TURN_PAGE') {
      site.turns++;
      if (site.next) return site.next(site);
      if (site.ignoreTurns > 0) { site.ignoreTurns--; return { outcome: 'turned' }; }
      if (m.method === 'next-link') {
        return site.page < site.count ? { outcome: 'link', url: url(site.page + 1) } : { outcome: 'none' };
      }
      if (site.page < site.count) go(site.page + 1);
      return { outcome: 'turned' };
    }
  });
}

const begin = (settings = {}) => ext.send('START_AUTO_CAPTURE', {
  tabId: TAB, url: `${site.origin}/1`, settings: { method: 'next-link', delayMs: 1, maxPages: 500, ...settings },
});

/** Load the extension with waits short enough for tests. */
function load() {
  ext = startExtension();
  Object.assign(ext.AUTO_TIMING, { minDelay: 1, poll: 2, manualPoll: 5, settleLimit: 100, loadLimit: 100 });
  for (const p of ext.SITE_PROFILES) p.turnTimeoutMs = 120;
}

beforeEach(async () => {
  resetBrowser();
  server = fakeServer();
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  globalThis.createImageBitmap = async dataUrl => ({ width: 32, height: 4, shade: Number(dataUrl.split(',')[1]) * 40, close() {} });
  globalThis.OffscreenCanvas = class {
    constructor(w, h) { Object.assign(this, { width: w, height: h, size: w * h * 4 }); }
    async convertToBlob() { return new Blob(['small'], { type: 'image/jpeg' }); }
    getContext() {
      return { drawImage: b => { this.shade = b.shade; }, getImageData: () => ({ data: new Uint8Array(this.size).fill(this.shade) }) };
    }
  };
  load();
  await ext.start();
});
afterEach(async () => {
  stopExtension();
  vi.restoreAllMocks();
});

describe('auto-capture', () => {
  it('follows Next links to the end, then says so', async () => {
    showSite({ count: 6 });
    await begin();
    await ended('done');
    expect(texts()).toEqual(pagesTo(6));
    expect((await auto()).message).toBe('Reached the end: 6 pages');
    expect((await ext.session()).status).toBe('active');
  });

  it('stops when the Next links go round in a circle', async () => {
    showSite({ count: 3, next: s => ({ outcome: 'link', url: `https://docs.test/${(s.page % 3) + 1}` }) });
    await begin();
    await ended('done');
    expect(texts()).toEqual(pagesTo(3));
  });

  it('waits for a slow page rather than capturing the old one again', async () => {
    showSite({ count: 4, turnDelay: 25, ticker: true });
    await begin();
    await ended('done');
    expect(server.pages.map(p => p.text)).toEqual(pagesTo(4));
  });

  it('captures a canvas reader and knows the last page by its not changing', async () => {
    showSite({ count: 4, canvas: true, sameUrl: true });
    await begin({ method: 'key-right' });
    await ended('done');
    expect(texts()).toEqual(['1', '2', '3', '4']);
    expect(server.pages[0].images[0].is_screenshot).toBe(true);
    expect(site.turns).toBe(3 + 3);                     // three real turns, then three tries
  });

  it('uses the picture a reader supplies, but only while its tab is showing', async () => {
    showSite({ count: 3, canvas: true, sameUrl: true, picture: true, active: false });
    await begin({ method: 'key-right' });
    await settled(async () => expect((await auto()).message).toMatch(/Return to the tab/));
    expect(server.pages).toHaveLength(0);
    site.active = true;
    await ended('done');
    expect(texts()).toEqual(['1', '2', '3']);
    expect(chrome.tabs.captureVisibleTab).not.toHaveBeenCalled();
  });

  it('tries again when a page turn is ignored, without skipping a page', async () => {
    showSite({ count: 4, sameUrl: true, ignoreTurns: 2 });
    await begin({ method: 'key-right' });
    await ended('done');
    expect(texts()).toEqual(pagesTo(4));
  });

  it('asks for help when the first page has no Next button', async () => {
    const notified = vi.spyOn(chrome.notifications, 'create');
    showSite({ next: () => ({ outcome: 'none' }) });
    await begin();
    await ended('attention');
    expect((await auto()).message).toMatch(/Choose the Next button/);
    expect(notified.mock.calls[0][1].title).toMatch(/needs your help/);
  });

  it('does not capture the same page again when restarted after that', async () => {
    showSite({ next: () => ({ outcome: 'none' }) });
    await begin();
    await ended('attention');
    site.next = null;
    await begin();
    await ended('done');
    expect(texts()).toEqual(pagesTo(5));
  });

  it('captures pages the user turns', async () => {
    showSite({ sameUrl: true });
    await begin({ method: 'manual' });
    for (let n = 1; n <= 3; n++) {
      site.page = n;
      await settled(() => expect(server.pages).toHaveLength(n));
    }
    expect(site.turns).toBe(0);
    expect((await auto()).state).toBe('running');
  });

  it('waits while another tab is showing, then carries on', async () => {
    showSite({ count: 3, canvas: true, sameUrl: true });
    site.active = false;
    await begin({ method: 'key-right' });
    await settled(async () => expect((await auto()).message).toMatch(/Return to the tab/));
    expect(server.pages).toHaveLength(0);
    site.active = true;
    await ended('done');
    expect(texts()).toEqual(['1', '2', '3']);
  });

  it('stops rather than follow the tab to another site', async () => {
    showSite({ count: 5 });
    await begin({ method: 'manual' });
    await settled(() => expect(server.pages).toHaveLength(1));
    site.origin = 'https://mail.test';
    await ended('attention');
    expect((await auto()).message).toMatch(/left docs\.test/);
    expect(server.pages).toHaveLength(1);
  });

  it('keeps its place while paused', async () => {
    showSite({ count: 8 });
    await begin();
    await settled(() => expect(server.pages.length).toBeGreaterThan(2));
    await ext.send('SET_PAUSED', { paused: true });
    await new Promise(r => setTimeout(r, 40));
    const { pageCount } = await ext.session();
    await new Promise(r => setTimeout(r, 40));
    expect((await ext.session()).pageCount).toBe(pageCount);
    await ext.send('SET_PAUSED', { paused: false });
    await ended('done');
    expect(texts()).toEqual(pagesTo(8));
  });

  it('stops when told, and mixes nothing up if started again at once', async () => {
    showSite({ count: 8 });
    await begin();
    await settled(() => expect(server.pages.length).toBeGreaterThan(1));
    await ext.send('STOP_AUTO_CAPTURE');
    expect((await auto()).state).toBe('stopped');
    await begin();
    await ended('done');
    expect(texts()).toEqual(pagesTo(8));
  });

  it('resumes where it was each time the browser stops the extension', async () => {
    showSite({ count: 12, sameUrl: true, turnDelay: 3 });
    // Stop it at each kind of moment: about to turn, turned, and just after saving a page.
    const moments = [
      a => a.phase === 'turn' && a.attempts === 1,
      a => a.phase === 'capture' && a.pages > 0,
      a => a.phase === 'turn' && a.attempts === 0,
    ];
    await begin({ method: 'key-right' });
    for (let kill = 0; kill < 9; kill++) {
      await new Promise(resolve => {
        let waiting = true;
        chrome.storage.onChanged.addListener(({ activeSession }) => {
          if (!waiting || !activeSession || !moments[kill % 3](activeSession.newValue.auto)) return;
          waiting = false;
          stopExtension();
          resolve();
        });
      });
      expect(chrome.alarms._set.has('docuflux-auto')).toBe(true);    // something will wake it
      load();
    }
    await ended('done');
    await settled(async () => expect((await ext.session()).pending).toBe(0));
    expect(texts()).toEqual(pagesTo(12));
  });

  it('does not save again a page just captured by hand', async () => {
    for (const canvas of [false, true]) {
      await ext.send('CLEAR_SESSION');
      server.pages.length = 0;
      await ext.start();
      showSite({ count: 3, sameUrl: canvas, canvas });
      await ext.send('CAPTURE_TAB', { tabId: TAB });
      await begin({ method: canvas ? 'key-right' : 'next-link' });
      await ended('done');
      expect(server.pages).toHaveLength(3);
    }
  });

  it('captures the page again if it was removed', async () => {
    showSite({ count: 1 });
    await ext.send('CAPTURE_TAB', { tabId: TAB });
    const [{ sequence }] = (await ext.session()).recent;
    await ext.send('REMOVE_PAGE', { sequence });
    await begin({ maxPages: 1 });
    await ended('done');
    expect(texts()).toEqual(['page 1']);
  });

  it('keeps going while the server is down', async () => {
    showSite({ count: 5 });
    server.down = true;
    await begin();
    await ended('done');
    expect(await ext.session()).toMatchObject({ pageCount: 5, pending: 5 });
    server.down = false;
    chrome.alarms.onAlarm.emit({ name: 'docuflux-deliver' });
    await settled(() => expect(server.pages).toHaveLength(5));
    expect(texts()).toEqual(pagesTo(5));
  });

  it('stops at the page limit and can create the document itself', async () => {
    showSite({ count: 9 });
    await begin({ maxPages: 3, finishWhenDone: true });
    await settled(async () => expect((await ext.session()).status).toBe('assembling'));
    expect(texts()).toEqual(pagesTo(3));
    expect((await auto()).message).toBe('Stopped at your limit of 3 pages');
  });

  it('starts once access is granted, even if the popup has closed', async () => {
    showSite({ count: 2 });
    await ext.send('PREPARE_AUTO_CAPTURE', { tabId: TAB, url: 'https://docs.test/1', settings: { method: 'next-link', delayMs: 1, maxPages: 9 } });
    chrome.permissions.onAdded.emit({});
    await settled(async () => expect((await auto())?.state).toBe('done'));
    expect(texts()).toEqual(pagesTo(2));
  });

  it('falls back to capturing hand-turned pages when Percipio ignores it', async () => {
    showSite({ origin: 'https://share.percipio.com', sameUrl: true });
    const frames = vi.spyOn(chrome.scripting, 'executeScript').mockImplementation(async ({ func }) => {
      if (func?.name === 'readFrameText') return [{ result: `page ${site.page} `.repeat(20) }];
      if (func?.name === 'clickNextInFrame') return [{ result: null }, { result: site.button ?? null }];
      if (func?.name === 'pressRightInFrame') return [{ result: null }, { result: 'turned' }];
      return [{}];
    });
    await begin({ method: 'frame-next' });
    await settled(async () => expect((await auto()).method).toBe('manual'));
    expect(frames.mock.calls.filter(([o]) => o.func?.name === 'pressRightInFrame')).toHaveLength(3);
    site.page = 2;
    await settled(() => expect(server.pages).toHaveLength(2));
  });

  it('never presses a key in a reader that has a Next button', async () => {
    showSite({ origin: 'https://share.percipio.com', sameUrl: true, count: 3 });
    const frames = vi.spyOn(chrome.scripting, 'executeScript').mockImplementation(async ({ func }) => {
      if (func?.name === 'readFrameText') return [{ result: `page ${site.page} `.repeat(20) }];
      if (func?.name !== 'clickNextInFrame') return [{}];
      if (site.page === site.count) return [{ result: 'end' }, { result: null }];
      site.page++;
      return [{ result: 'turned' }, { result: null }];
    });
    await begin({ method: 'frame-next' });
    await ended('done');
    expect(texts()).toEqual(pagesTo(3));
    expect(frames.mock.calls.some(([o]) => o.func?.name === 'pressRightInFrame')).toBe(false);
  });

  it('saves settings before anything is started', async () => {
    await ext.send('SAVE_SITE_SETTINGS', { url: 'https://docs.test/1', settings: { method: 'next-link', maxPages: 5 } });
    const { siteSettings } = await chrome.storage.local.get('siteSettings');
    expect(siteSettings['docs.test']).toMatchObject({ method: 'next-link', maxPages: 5 });
  });

  it('remembers the settings for each site', async () => {
    showSite({ count: 1, next: () => ({ outcome: 'none' }) });
    await begin({ method: 'selector', selector: '#go', delayMs: 500 });
    const { siteSettings } = await chrome.storage.local.get('siteSettings');
    const { autoSettingsFor } = require('../site-profiles.js');
    expect(autoSettingsFor('https://docs.test/x', siteSettings)).toMatchObject({ method: 'selector', selector: '#go', delayMs: 500 });
    expect(autoSettingsFor('https://read.amazon.co.uk/x', siteSettings).method).toBe('key-right');
  });
});

describe('without the popup', () => {
  const press = command => chrome.commands.onCommand.emit(command, { id: TAB, url: 'https://docs.test/1' });

  it('captures from the keyboard, starting a document named after the page', async () => {
    await ext.send('CLEAR_SESSION');
    await chrome.storage.local.set({ preferences: { toFormat: 'epub3', forceOcr: false } });
    showSite();
    press('capture-page');
    await settled(() => expect(server.pages).toHaveLength(1));
    expect(await ext.session()).toMatchObject({ title: 'T', toFormat: 'epub3', pageCount: 1 });
  });

  it('starts and stops auto-capture where access was already given', async () => {
    showSite({ count: 400 });
    const notified = vi.spyOn(chrome.notifications, 'create');
    press('toggle-auto');
    await settled(() => expect(notified).toHaveBeenCalled());
    expect(await auto()).toBeUndefined();
    vi.spyOn(chrome.permissions, 'contains').mockResolvedValue(true);
    press('toggle-auto');
    await settled(async () => expect((await auto())?.state).toBe('running'));
    press('toggle-auto');
    await settled(async () => expect((await auto()).state).toBe('stopped'));
  });
});

describe('samePixels', () => {
  const { samePixels } = require('../auto-capture.js');
  const image = changed => btoa(String.fromCharCode(...new Array(1000).fill(200).map((v, i) => (i < changed ? 0 : v))));
  it('ignores a cursor but notices a changed character', () => {
    expect(samePixels(image(0), image(6))).toBe(true);
    expect(samePixels(image(0), image(20))).toBe(false);
  });
});
