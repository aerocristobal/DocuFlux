import { describe, it, expect, beforeEach, vi } from 'vitest';

const fs = require('fs');
const path = require('path');
const chrome = require('./helpers/chrome-mock');

const read = f => fs.readFileSync(path.join(__dirname, '..', f), 'utf8');
const settled = check => vi.waitFor(check, { timeout: 1000, interval: 5 });
const $ = id => document.getElementById(id);
const visible = () => [...document.querySelectorAll('.actions > *, #discard, #new-document, #recent, #turning')]
  .filter(e => !e.hidden).map(e => e.id);

let sent, session, tab;

const SESSION = {
  sessionId: 's1', title: 'My book', status: 'active', pageCount: 3, pending: 0, deliveryError: null,
  recent: [{ sequence: 9, snippet: 'Latest words' }, { sequence: 8, snippet: '', thumbnail: 'data:image/jpeg;base64,AA==' }],
};

async function open(page, state = {}) {
  session = state.session ?? null;
  tab = 'tab' in state ? state.tab : { id: 4, windowId: 1, url: 'https://docs.test/1', title: 'Page title' };
  document.documentElement.innerHTML = read(page).replace(/<script.*<\/script>/g, '');
  chrome.storage.onChanged._clear();
  sent = [];
  chrome.tabs.query = async () => [tab];
  chrome.tabs.onActivated = chrome.tabs.onUpdated = { addListener() {} };
  chrome.runtime.connect = () => {};
  chrome.permissions.request = async o => { sent.push(['permission', o.origins]); return true; };
  chrome.runtime.sendMessage = async ({ type, ...data }) => {
    if (type === 'GET_SESSION') return session;
    if (type === 'GET_CONFIG') return { serverUrl: 'http://localhost:5000', clientId: 'c' };
    if (type === 'CHECK_SERVER') return { serverUrl: 'http://localhost:5000', ok: state.online ?? true, gpuOcr: !!state.gpu };
    sent.push([type, data]);
    return state.reply?.(type) ?? {};
  };
  delete globalThis.browser;
  new Function(`${read('site-profiles.js').split('if (typeof module')[0]}\n${read('ui.js')}`)();
  await settled(() => expect($('server').textContent).not.toBe(''));
}

function change(next) {
  session = next && { ...session, ...next };
  chrome.storage.onChanged.emit({ activeSession: { newValue: session } }, 'local');
}

beforeEach(async () => { chrome.storage.local._clear(); vi.useRealTimers(); });

describe('what each state offers', () => {
  const at = changes => ({ session: { ...SESSION, ...changes } });
  const running = { state: 'running', method: 'next-link', pages: 3 };
  it.each([
    ['nothing yet', {}, ['new-document', 'capture', 'auto', 'turning'], 'Ready to capture'],
    ['capturing', at({}), ['capture', 'auto', 'pause', 'finish', 'recent', 'turning', 'discard'], '3 pages captured'],
    ['waiting pages', at({ pending: 2 }), ['capture', 'auto', 'pause', 'finish', 'recent', 'turning', 'discard'], '3 pages captured, 2 waiting to be sent'],
    ['auto-capturing', at({ auto: running }), ['auto', 'pause', 'finish', 'recent', 'discard'], 'Capturing automatically: 3 pages'],
    ['auto-capture done', at({ auto: { state: 'done', message: 'Reached the end: 3 pages' } }), ['capture', 'auto', 'pause', 'finish', 'recent', 'turning', 'discard'], 'Reached the end: 3 pages'],
    ['paused', at({ status: 'paused' }), ['resume', 'finish', 'recent', 'discard'], 'Paused at 3 pages'],
    ['sending the rest', at({ status: 'finishing', pending: 2 }), ['discard'], 'Sending 2 remaining pages'],
    ['creating', at({ status: 'assembling' }), ['discard'], 'Creating a document from 3 pages'],
    ['done', at({ status: 'done', downloadUrl: 'http://localhost:5000/download/j' }), ['download', 'new'], 'Your document is ready: 3 pages'],
  ])('%s', async (_name, state, offered, says) => {
    await open('panel.html', state);
    expect(visible().sort()).toEqual([...offered].sort());
    expect($('state').textContent).toBe(says);
    expect(document.querySelectorAll('.actions .primary:not([hidden])').length).toBeLessThanOrEqual(1);
  });
});

describe('capturing', () => {
  it('names a new document after the page, with the choices made in the panel', async () => {
    await open('panel.html', { reply: () => ({ page_count: 1, skipped_image_count: 2 }) });
    expect($('doc-title').value).toBe('Page title');
    $('doc-format').value = 'epub3';
    $('doc-ocr').value = 'always';
    $('capture').click();
    await settled(() => expect($('notice').textContent).toBe('Page 1 captured, without 2 pictures from other sites'));
    change({ ...SESSION, pageCount: 2 });
    expect($('notice').textContent).toBe('');
    expect(sent[0]).toEqual(['CAPTURE_TAB', { tabId: 4, details: { title: 'Page title', toFormat: 'epub3', forceOcr: true, ocrEngine: 'auto' } }]);
  });

  it('leaves naming a Kindle book to the reader, whose tab is only called Kindle', async () => {
    await open('panel.html', { tab: { id: 4, url: 'https://read.amazon.com/?asin=B0', title: 'Kindle' } });
    expect($('doc-title').value).toBe('');
    expect($('doc-title').placeholder).toBe('Taken from the book');
  });

  it('keeps page-turning settings as soon as they are changed', async () => {
    await open('panel.html');
    $('max-pages').value = '5';
    $('max-pages').dispatchEvent(new Event('change', { bubbles: true }));
    await settled(() => expect(sent[0]?.[0]).toBe('SAVE_SITE_SETTINGS'));
    expect(sent[0][1]).toMatchObject({ url: 'https://docs.test/1', settings: { maxPages: 5 } });
  });

  it('cannot be pressed twice at once', async () => {
    let release;
    await open('popup.html', { session: SESSION, reply: () => new Promise(r => { release = r; }) });
    $('capture').click();
    change({ pageCount: 4 });
    expect($('capture').disabled).toBe(true);
    release({ page_count: 4 });
    await settled(() => expect($('capture').disabled).toBe(false));
  });

  it('asks for access before starting on a multi-page site, but not on Kindle', async () => {
    await open('popup.html', { session: SESSION });
    $('auto').click();
    await settled(() => expect(sent.map(s => s[0])).toEqual(['PREPARE_AUTO_CAPTURE', 'permission', 'START_AUTO_CAPTURE']));
    expect(sent[1][1]).toEqual(['https://docs.test/*']);
    await open('popup.html', { session: SESSION, tab: { id: 4, url: 'https://read.amazon.com/x' } });
    $('auto').click();
    await settled(() => expect(sent.map(s => s[0])).toEqual(['START_AUTO_CAPTURE']));
    expect(sent[0][1].settings.method).toBe('key-right');
  });

  it('removes a page, and does not offer to during auto-capture', async () => {
    await open('panel.html', { session: SESSION });
    document.querySelector('[aria-label="Remove page 2"]').click();
    await settled(() => expect(sent).toEqual([['REMOVE_PAGE', { sequence: 8 }]]));
    change({ auto: { state: 'running', method: 'manual' } });
    expect(document.querySelector('[aria-label^="Remove"]')).toBe(null);
  });

  it('discards only on a second click', async () => {
    await open('panel.html', { session: SESSION });
    $('discard').click();
    await settled(() => expect($('discard').textContent).toMatch(/Click again/));
    expect(sent).toEqual([]);
    await settled(() => expect($('discard').disabled).toBe(false));
    $('discard').click();
    await settled(() => expect(sent).toEqual([['CLEAR_SESSION', {}]]));
  });
});

describe('the OCR engine', () => {
  const gpu = () => [...$('doc-engine').options].find(o => o.value === 'gpu');

  it('can be the GPU where the server has one', async () => {
    await open('panel.html', { gpu: true });
    expect(gpu().disabled).toBe(false);
    expect(gpu().textContent).not.toMatch(/not available/);
    $('doc-engine').value = 'gpu';
    $('capture').click();
    await settled(() => expect(sent[0]?.[1].details.ocrEngine).toBe('gpu'));
  });

  it('says so where the server has none', async () => {
    await open('panel.html');
    expect(gpu().disabled).toBe(true);
    expect(gpu().textContent).toMatch(/not available on this server/);
  });

  it('starts as last chosen', async () => {
    await chrome.storage.local.set({ preferences: { toFormat: 'epub3', forceOcr: false, ocrEngine: 'basic' } });
    await open('panel.html');
    expect($('doc-engine').value).toBe('basic');
  });
});

describe('problems', () => {
  it('show what may be missing from a finished document', async () => {
    await open('popup.html', { session: { ...SESSION, status: 'done', downloadUrl: 'http://x/d', warning: '1 batch(es) had failures' } });
    expect($('problem-text').textContent).toMatch(/1 batch/);
    expect($('download').hidden).toBe(false);
  });

  const buttons = () => [...$('problem-actions').children].map(b => b.textContent);

  it('stay until dismissed, and return if something else goes wrong', async () => {
    await open('popup.html', { session: { ...SESSION, deliveryError: { message: 'Down', blocked: false }, pending: 1 } });
    expect($('problem').hidden).toBe(false);
    expect(buttons()).toEqual(['Try now', 'Dismiss']);
    $('problem-actions').lastChild.click();
    await settled(() => expect($('problem').hidden).toBe(true));
    change({ pending: 2 });
    expect($('problem').hidden).toBe(true);
    change({ deliveryError: { message: 'No room', blocked: true } });
    expect(buttons()).toEqual(['Try again', 'Finish without 2 unsent pages', 'Dismiss']);
  });

  it('show what failed when a button is pressed', async () => {
    await open('popup.html', { session: SESSION, reply: () => ({ error: "This page can't be captured" }) });
    $('capture').click();
    await settled(() => expect($('problem-text').textContent).toBe("This page can't be captured"));
  });

  it('offer a way on when there is no Next button', async () => {
    await open('panel.html', { session: { ...SESSION, auto: { state: 'attention', message: 'No Next button was found.' } } });
    expect(buttons()).toEqual(['Choose the Next button', "I'll turn the pages", 'Dismiss']);
    $('problem-actions').children[1].click();
    await settled(() => expect(sent[0]?.[1].settings.method).toBe('manual'));
  });

  it('explain a page that cannot be captured', async () => {
    await open('popup.html', { tab: { id: 1, url: 'chrome://settings' } });
    expect($('problem-text').textContent).toMatch(/Browser pages/);
    expect($('capture').disabled).toBe(true);
    await open('panel.html', { tab: { id: 1 } });
    expect(buttons()).toContain('Allow every site');
  });

  it('lead to the server address when the server cannot be reached', async () => {
    for (const page of ['popup.html', 'panel.html']) {
      await open(page, { online: false, reply: () => ({ error: "Can't reach the DocuFlux server at http://localhost:5000" }) });
      $('capture').click();
      await settled(() => expect(buttons()).toEqual(['Change server address', 'Dismiss']));
      $('problem-actions').firstChild.click();
      await settled(() => expect(document.activeElement).toBe($('server-url')));
      expect($('server').closest('details').open).toBe(true);
    }
  });

  it('say when the server cannot be reached', async () => {
    await open('panel.html', { online: false });
    expect($('server').textContent).toBe("Can't reach localhost:5000");
  });
});

describe('contrast', () => {
  const css = read('ui.css');
  const blocks = [...css.matchAll(/:root \{([^}]*)\}/g)].map(m => Object.fromEntries([...m[1].matchAll(/--([\w-]+): (#\w{6})/g)].map(v => [v[1], v[2]])));
  const luminance = hex => [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map(c => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4))
    .reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);
  const ratio = (a, b) => { const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
  it.each([['light', 0], ['dark', 1]])('meets AA in %s mode', (_n, i) => {
    const c = blocks[i];
    for (const [fg, bg] of [['text', 'page'], ['text', 'raised'], ['quiet', 'page'], ['brand', 'page'], ['on-brand', 'brand'],
      ['on-brand', 'brand-hover'], ['alert-text', 'alert'], ['alert-text', 'page'], ['good', 'page']]) {
      expect(ratio(c[fg], c[bg]), `${fg} on ${bg}`).toBeGreaterThanOrEqual(4.5);
    }
    expect(ratio(c.edge, c.page), 'control edges').toBeGreaterThanOrEqual(3);
  });
});
