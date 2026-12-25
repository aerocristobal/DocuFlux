// @vitest-environment node
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import 'fake-indexeddb/auto';

const { chrome, fakeServer, startExtension, stopExtension, resetBrowser } = require('./helpers/extension');

const texts = server => server.pages.map(p => p.text);
const big = 'data:image/png;base64,' + 'A'.repeat(800 * 1024);
let server, ext;
const settled = check => vi.waitFor(check, { timeout: 4000, interval: 5 });

beforeEach(() => {
  resetBrowser();
  server = fakeServer();
  ext = startExtension();
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});
afterEach(() => { stopExtension(); server.down = false; server.onRequest = null; vi.restoreAllMocks(); });

describe('page delivery', () => {
  it('delivers pages in capture order', async () => {
    await ext.start();
    for (let i = 1; i <= 10; i++) await ext.page(`p${i}`);
    await settled(() => expect(server.pages).toHaveLength(10));
    expect(texts(server)).toEqual(Array.from({ length: 10 }, (_, i) => `p${i + 1}`));
  });

  it('acknowledges a page without waiting for the network', async () => {
    await ext.start();
    let release;
    server.onRequest = () => new Promise(r => { release = r; });
    expect(await ext.page('p1')).toMatchObject({ page_count: 1, pending: 1 });
    await settled(() => expect(release).toBeTruthy());
    expect(server.pages).toHaveLength(0);
    server.onRequest = null;
    release();
    await settled(() => expect(server.pages).toHaveLength(1));
  });

  it('keeps pages while the server is down, then delivers each once and in order', async () => {
    await ext.start();
    await ext.page('p1');
    await settled(() => expect(server.pages).toHaveLength(1));
    server.down = true;
    await ext.page('p2');
    await ext.page('p3');
    await settled(async () => expect((await ext.session()).deliveryError).toMatchObject({ blocked: false }));
    expect((await ext.session()).pending).toBe(2);
    expect(chrome.alarms._set.size).toBe(1);

    server.down = false;
    chrome.alarms.onAlarm.emit({ name: 'docuflux-deliver' });
    await settled(async () => expect((await ext.session()).pending).toBe(0));
    expect(texts(server)).toEqual(['p1', 'p2', 'p3']);
    expect((await ext.session()).deliveryError).toBe(null);
    await settled(() => expect(chrome.alarms._set.size).toBe(0));
  });

  it('notices soon that the server is back, however many pages were captured meanwhile', async () => {
    await ext.start();
    server.down = true;
    for (let i = 1; i <= 12; i++) {
      await ext.page(`p${i}`);
      await settled(async () => expect((await ext.session()).deliveryError).toBeTruthy());
    }
    await new Promise(r => setTimeout(r, 100));    // let every attempt made so far fail
    server.down = false;
    await settled(() => expect(server.pages).toHaveLength(12));    // without waiting for the alarm
  });

  it('resumes as soon as an open popup finds the server again', async () => {
    await ext.start();
    server.down = true;
    await ext.page('p1');
    await settled(async () => expect((await ext.session()).deliveryError).toBeTruthy());
    server.down = false;
    const before = Date.now();
    await ext.send('CHECK_SERVER');
    await settled(() => expect(server.pages).toHaveLength(1));
    expect(Date.now() - before).toBeLessThan(500);
  });

  it('does not duplicate a page whose response was lost', async () => {
    await ext.start();
    server.loseResponses = 1;
    await ext.page('p1');
    await ext.page('p2');
    await settled(async () => expect((await ext.session()).pending).toBe(0));
    expect(texts(server)).toEqual(['p1', 'p2']);
  });

  it('resumes after the browser stops the extension mid-send', async () => {
    await ext.start();
    server.onRequest = () => new Promise(() => {});   // the request never completes
    await ext.page('p1');
    await ext.page('p2');
    await settled(() => expect(server.requests.at(-1)).toMatch(/pages$/));
    expect(chrome.alarms._set.size).toBe(1);           // something will wake it

    server.onRequest = null;
    ext = startExtension();
    await settled(async () => expect((await ext.session()).pending).toBe(0));
    expect(texts(server)).toEqual(['p1', 'p2']);
  });

  it('holds a refused page and says why, until the user decides', async () => {
    await ext.start();
    server.refuse = 422;
    await ext.page('p1');
    await settled(async () => expect((await ext.session()).deliveryError)
      .toEqual({ message: 'Refused', blocked: true }));
    const attempts = server.requests.length;
    await ext.page('p2');
    await ext.session();
    expect(server.requests).toHaveLength(attempts);    // not hammering the server
    expect((await ext.session()).pending).toBe(2);

    server.refuse = null;
    await ext.send('FINISH_SESSION');
    await settled(() => expect(server.finished).toBe(1));
    expect(texts(server)).toEqual(['p1', 'p2']);
  });

  it('uploads large images as files and refers to them', async () => {
    await ext.start();
    await ext.page('p', { images: [{ filename: 'a.png', b64: big, alt: 'A' }, { filename: 'b.png', b64: 'data:image/png;base64,AA==' }] });
    await settled(() => expect(server.pages).toHaveLength(1));
    expect(server.uploads).toHaveLength(1);
    expect(server.pages[0].images[0]).toEqual({ filename: 'a.png', alt: 'A', is_screenshot: false, ref: 'ref1' });
    expect(server.pages[0].images[1].b64).toBeTruthy();
  });

  it('sends pages to the server their session was created on', async () => {
    await ext.start();
    await ext.send('SET_CONFIG', { serverUrl: 'https://elsewhere.example' });
    const spy = vi.spyOn(globalThis, 'fetch');
    await ext.page('p1');
    await settled(() => expect(spy).toHaveBeenCalled());
    expect(spy.mock.calls[0][0]).toMatch(/^http:\/\/localhost:5000\//);
  });
});

describe('finding the server when no address is saved', () => {
  const docuflux = { ok: true, status: 200, json: async () => ({ status: 'ok', max_pages: 500 }) };
  const refused = { ok: false, status: 403, json: async () => { throw new SyntaxError('not JSON'); } };

  /** What answers on each port; a port that is missing refuses the connection. */
  function ports(answers) {
    const spy = vi.fn(async url => {
      const answer = answers[new URL(url).port];
      if (!answer) throw new TypeError('Failed to fetch');
      return answer;
    });
    globalThis.fetch = spy;
    return spy;
  }

  it.each([
    ['AirPlay holds 5000', { 5000: refused, 5080: docuflux }, 'http://localhost:5080', true],
    ['nothing is on 5000', { 5080: docuflux }, 'http://localhost:5080', true],
    ['both are DocuFlux', { 5000: docuflux, 5080: docuflux }, 'http://localhost:5000', true],
    ['something else is on 5080', { 5080: { ok: true, status: 200, json: async () => ({ hello: 1 }) } },
      'http://localhost:5000', false],
    ['neither answers', {}, 'http://localhost:5000', false],
  ])('when %s', async (_, answers, serverUrl, ok) => {
    ports(answers);
    expect(await ext.send('CHECK_SERVER')).toMatchObject({ serverUrl, ok });
    expect(await ext.send('GET_CONFIG')).toMatchObject({ serverUrl });
  });

  it('never replaces a saved address', async () => {
    await ext.send('SET_CONFIG', { serverUrl: 'http://localhost:5000' });
    const spy = ports({ 5000: refused, 5080: docuflux });
    expect(await ext.send('CHECK_SERVER')).toMatchObject({ serverUrl: 'http://localhost:5000', ok: false });
    expect(spy.mock.calls.every(([url]) => new URL(url).port === '5000')).toBe(true);
  });

  it('looks once, then again only when that server stops answering', async () => {
    const answers = { 5000: refused, 5080: docuflux };
    const spy = ports(answers);
    for (let i = 0; i < 5; i++) await ext.send('CHECK_SERVER');
    expect(spy).toHaveBeenCalledTimes(2 + 5);    // the server limits health checks per hour
    answers[5000] = docuflux;
    delete answers[5080];
    expect(await ext.send('CHECK_SERVER')).toMatchObject({ ok: false });
    expect(await ext.send('CHECK_SERVER')).toMatchObject({ serverUrl: 'http://localhost:5000', ok: true });
  });

  it('does not send the client ID to whatever is on those ports', async () => {
    const spy = ports({ 5000: refused });
    await ext.send('GET_CONFIG');
    expect(spy).toHaveBeenCalledTimes(2);
    for (const [, options] of spy.mock.calls) expect(options?.headers).toBeUndefined();
  });
});

describe('finishing', () => {
  it('waits for every page to be delivered', async () => {
    await ext.start();
    server.down = true;
    await ext.page('p1');
    expect(await ext.send('FINISH_SESSION')).toMatchObject({ status: 'finishing', pending: 1 });
    await settled(async () => expect((await ext.session()).deliveryError).toBeTruthy());
    expect(server.finished).toBe(0);

    server.down = false;
    chrome.alarms.onAlarm.emit({ name: 'docuflux-deliver' });
    await settled(async () => expect((await ext.session()).status).toBe('assembling'));
    expect(texts(server)).toEqual(['p1']);
  });

  it('never finishes ahead of a page stored at the same moment', async () => {
    for (let round = 0; round < 20; round++) {
      server.finished = 0;
      server.pages = [];
      await ext.start();
      await ext.page('p1');
      const late = ext.page('late').then(() => 1, () => 0);
      await ext.send('FINISH_SESSION');
      const stored = 1 + await late;
      await settled(async () => expect((await ext.session()).status).toBe('assembling'));
      expect(server.pages).toHaveLength(stored);
    }
  });

  it('delivers a page stored between the last send and the finish request', async () => {
    await ext.start();
    // Step in at the exact moment the sender has found nothing left to send.
    const realGet = chrome.storage.local.get;
    let steppedIn = false;
    vi.spyOn(chrome.storage.local, 'get').mockImplementation(async keys => {
      const result = await realGet(keys);
      if (!steppedIn && server.pages.length === 1 && result.activeSession?.pending === 0) {
        steppedIn = true;
        await ext.page('late');
        await ext.send('FINISH_SESSION');
        return realGet(keys);
      }
      return result;
    });
    await ext.page('p1');
    await settled(() => expect(server.finished).toBe(1));
    expect(steppedIn).toBe(true);
    expect(texts(server)).toEqual(['p1', 'late']);
    expect(server.requests.filter(r => /pages|finish/.test(r)).at(-1)).toMatch(/finish$/);
  });

  it('can give up on refused pages when told to', async () => {
    await ext.start();
    await ext.page('p1');
    await settled(() => expect(server.pages).toHaveLength(1));
    server.refuse = 422;
    await ext.page('p2');
    await settled(async () => expect((await ext.session()).deliveryError?.blocked).toBe(true));
    server.refuse = null;
    expect(await ext.send('FINISH_SESSION', { skipWaiting: true })).toMatchObject({ pageCount: 1 });
    await settled(() => expect(server.finished).toBe(1));
    expect(texts(server)).toEqual(['p1']);
  });

  it('copes with a lost response to finish', async () => {
    await ext.start();
    await ext.page('p1');
    await settled(() => expect(server.pages).toHaveLength(1));
    server.loseResponses = 1;
    await ext.send('FINISH_SESSION');
    await settled(async () => expect((await ext.session()).status).toBe('assembling'));
  });

  it('reports the finished document with a working link', async () => {
    await ext.start();
    await ext.page('p1');
    await ext.send('FINISH_SESSION');
    await settled(async () => expect((await ext.session()).status).toBe('assembling'));
    expect(await ext.send('REFRESH_ASSEMBLY')).toMatchObject({ status: 'assembling', progress: 40 });
    server.job = { job_status: 'success', download_url: '/download/job' };
    expect(await ext.send('REFRESH_ASSEMBLY')).toMatchObject({
      status: 'done', downloadUrl: 'http://localhost:5000/download/job',
    });
  });

  it('lets a failed document be tried again', async () => {
    await ext.start();
    await ext.page('p1');
    await ext.send('FINISH_SESSION');
    await settled(async () => expect((await ext.session()).status).toBe('assembling'));
    server.job = { job_status: 'failure', error: 'Pandoc failed' };
    expect(await ext.send('REFRESH_ASSEMBLY')).toMatchObject({ status: 'failed', error: 'Pandoc failed' });
    server.finished = 0;
    await ext.send('FINISH_SESSION');
    await settled(async () => expect((await ext.session()).status).toBe('assembling'));
  });
});

describe('removing pages', () => {
  const sequences = async () => (await ext.session()).recent.map(p => p.sequence);

  it('removes a delivered page from the server', async () => {
    await ext.start();
    for (const p of ['p1', 'p2', 'p3']) await ext.page(p);
    await settled(() => expect(server.pages).toHaveLength(3));
    await ext.send('REMOVE_PAGE', { sequence: (await sequences())[1] });
    expect(texts(server)).toEqual(['p1', 'p3']);
    expect(await ext.session()).toMatchObject({ pageCount: 2, pending: 0 });
  });

  it('removes a page that was never sent, even offline', async () => {
    await ext.start();
    server.down = true;
    await ext.page('p1');
    await ext.page('p2');
    await settled(async () => expect((await ext.session()).deliveryError).toBeTruthy());
    await ext.send('REMOVE_PAGE', { sequence: (await sequences())[0] });
    expect(await ext.session()).toMatchObject({ pageCount: 1, pending: 1 });
    // The first may have got through, so the server has to be asked.
    await expect(ext.send('REMOVE_PAGE', { sequence: (await sequences())[0] })).rejects.toThrow(/Can't reach/);
    expect((await ext.session()).pageCount).toBe(1);
  });

  it('can remove a page the server refuses, letting the rest through', async () => {
    await ext.start();
    server.refuse = 422;
    await ext.page('bad');
    await settled(async () => expect((await ext.session()).deliveryError?.blocked).toBe(true));
    await ext.page('good');
    server.refuse = null;
    await ext.send('REMOVE_PAGE', { sequence: (await sequences())[1] });
    await settled(() => expect(texts(server)).toEqual(['good']));
  });

  it('shows the latest pages by their opening words', async () => {
    await ext.start();
    for (let i = 1; i <= 7; i++) await ext.page(`# Chapter ${i}\n\n![x](y.png) Some **bold** [link](z)`);
    const { recent } = await ext.session();
    expect(recent).toHaveLength(5);
    expect(recent[0].snippet).toBe('Chapter 7 Some bold link');
  });
});

describe('the OCR engine', () => {
  const created = () => JSON.parse(vi.mocked(globalThis.fetch).mock.calls.find(c => c[0].endsWith('/sessions'))[1].body);

  it('is sent with the document and remembered for the next one', async () => {
    vi.spyOn(globalThis, 'fetch');
    await ext.page('x', { title: 'T', url: 'https://a.test/' });     // nothing chosen yet
    expect(created().ocr_engine).toBe('auto');
    await ext.send('CLEAR_SESSION');
    vi.mocked(globalThis.fetch).mockClear();
    await ext.send('CAPTURE_TAB', { tabId: 1, details: { title: 'A', ocrEngine: 'gpu' } });
    expect(created().ocr_engine).toBe('gpu');
    await ext.send('CLEAR_SESSION');
    vi.mocked(globalThis.fetch).mockClear();
    await ext.page('y');
    expect(created().ocr_engine).toBe('gpu');
    vi.restoreAllMocks();
  });
});

describe('session state', () => {
  it('keeps a pause made while a page is being sent', async () => {
    await ext.start();
    let release;
    server.onRequest = () => new Promise(r => { release = r; });
    await ext.page('p1');
    await settled(() => expect(release).toBeTruthy());
    await ext.send('SET_PAUSED', { paused: true });
    server.onRequest = null;
    release();
    await settled(async () => expect((await ext.session()).pending).toBe(0));
    expect((await ext.session()).status).toBe('paused');
    await expect(ext.page('p2')).rejects.toThrow(/paused/);
  });

  it('does not bring back a session cleared while a page is being sent', async () => {
    await ext.start();
    let release;
    server.onRequest = () => new Promise(r => { release = r; });
    await ext.page('p1');
    await settled(() => expect(release).toBeTruthy());
    await ext.send('CLEAR_SESSION');
    server.onRequest = null;
    release();
    await new Promise(r => setTimeout(r, 50));
    expect(await ext.session()).toBe(null);
  });

  it('does not write an old page\'s result into the session that replaced it', async () => {
    await ext.start();
    let release;
    server.onRequest = () => new Promise(r => { release = r; });
    await ext.page('p1');
    await settled(() => expect(release).toBeTruthy());
    await ext.send('CLEAR_SESSION');
    server.onRequest = null;
    const next = await ext.start({ title: 'Second' });
    await chrome.storage.local.set({ activeSession: { ...next, deliveryError: { message: 'mine' } } });
    release();
    await new Promise(r => setTimeout(r, 50));
    expect(await ext.session()).toMatchObject({ title: 'Second', deliveryError: { message: 'mine' } });
  });

  it('stops at the page limit the server gave', async () => {
    await ext.start();
    const { activeSession } = await chrome.storage.local.get('activeSession');
    await chrome.storage.local.set({ activeSession: { ...activeSession, maxPages: 1 } });
    await ext.page('p1');
    await expect(ext.page('p2')).rejects.toThrow(/limit of 1/);
  });
});

describe('screenshots', () => {
  it('are taken when the page is captured, not when it is delivered', async () => {
    const shoot = vi.spyOn(chrome.tabs, 'captureVisibleTab');
    await ext.start();
    server.down = true;
    await ext.page('', { needs_screenshot: true });
    const taken = shoot.mock.calls.length;
    expect(taken).toBeGreaterThan(0);
    server.down = false;
    ext = startExtension();
    await settled(() => expect(server.pages).toHaveLength(1));
    expect(shoot).toHaveBeenCalledTimes(taken);
    expect(server.pages[0].images[0]).toMatchObject({ is_screenshot: true });
    expect(server.pages[0]).not.toHaveProperty('needs_screenshot');
  });

  it('are refused when the capture tab is not the one showing', async () => {
    const shoot = vi.spyOn(chrome.tabs, 'captureVisibleTab');
    vi.spyOn(chrome.tabs, 'get').mockResolvedValue({ id: 7, windowId: 1, active: false });
    await ext.start();
    await expect(ext.page('', { needs_screenshot: true })).rejects.toThrow(/Return to the tab/);
    expect(shoot).not.toHaveBeenCalled();
    expect((await ext.session()).pageCount).toBe(0);
  });

  it('are thrown away if the user switched tabs during one', async () => {
    vi.spyOn(chrome.tabs, 'get')
      .mockResolvedValueOnce({ id: 7, windowId: 1, active: true })
      .mockResolvedValue({ id: 7, windowId: 1, active: false });
    await ext.start();
    await expect(ext.page('', { needs_screenshot: true })).rejects.toThrow(/Return to the tab/);
  });

  it('are not taken when the reader supplied the page as a picture', async () => {
    const shoot = vi.spyOn(chrome.tabs, 'captureVisibleTab');
    shoot.mockClear();
    await ext.start({ forceOcr: true });
    const picture = 'data:image/jpeg;base64,P';
    await ext.page('', {
      screenshot: picture,    // in reply to being asked what the page looks like
      images: [{ filename: 'screenshot.jpg', b64: picture, alt: '', is_screenshot: true }],
    });
    await settled(() => expect(server.pages).toHaveLength(1));
    expect(shoot).not.toHaveBeenCalled();
    expect(server.pages[0].images).toHaveLength(1);
  });

  it('are always included with Force OCR', async () => {
    await ext.start({ forceOcr: true });
    await ext.page('Plenty of ordinary text. '.repeat(10));
    await settled(() => expect(server.pages).toHaveLength(1));
    expect(server.pages[0].images[0].is_screenshot).toBe(true);
  });
});

describe('percipio', () => {
  it('reads the tab being captured, not the active one, and merges images from its frames', async () => {
    const run = vi.spyOn(chrome.scripting, 'executeScript').mockResolvedValue([
      { result: { isPercipio: true, text: 'outer '.repeat(20), images: [{ b64: 'data:image/png;base64,AA==' }] } },
      { result: { isCdn2: true, text: 'reader '.repeat(20), images: [{ b64: 'data:image/png;base64,AA==' }, { b64: 'data:image/svg+xml;base64,BB==' }] } },
    ]);
    const result = await ext.send('CAPTURE_PERCIPIO_CONTENT', {}, 42);
    expect(run.mock.calls[0][0].target).toEqual({ tabId: 42, allFrames: true });
    expect(result.text).toMatch(/^reader/);
    expect(result.images.map(i => i.filename)).toEqual(['percipio_img_0.png', 'percipio_img_1.svg']);
  });

  it('keeps the frame cache separate for each tab', async () => {
    await ext.send('PERCIPIO_CONTENT', { text: 'tab one' }, 1);
    expect(await ext.send('GET_PERCIPIO_CONTENT', {}, 1)).toMatchObject({ text: 'tab one' });
    expect(await ext.send('GET_PERCIPIO_CONTENT', {}, 2)).toBe(null);
  });
});
