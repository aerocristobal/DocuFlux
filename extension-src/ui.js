/**
 * DocuFlux Capture - The popup and the side panel
 *
 * One script draws both. The popup is the panel with most of its elements left out. Neither
 * keeps any state: everything shown comes from the session the background script holds.
 */

/* global TURN_METHODS, siteProfile, autoSettingsFor, accessNeeded */

const ext = globalThis.browser ?? chrome;
const ASSEMBLY_POLL_MS = 2000;
const SERVER_POLL_MS = 15000;

/** An element of this page, or a detached stand-in for one that only the other page has. */
const el = id => document.getElementById(id) || document.createElement('div');
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

const isPopup = document.body.classList.contains('popup');

let session = null;
let tab = null;              // the tab in front; url is missing when we have no access to it
let problem = null;          // the last thing asked for here that failed
let dismissed = null;        // the text of a problem the user has put away
let busy = null;             // the button whose work is under way
let pollTimer = null;
let drawnActions = '';

async function send(type, data = {}) {
  const reply = await ext.runtime.sendMessage({ type, ...data });
  if (reply?.error) throw new Error(reply.error);
  return reply;
}

// ─── What to show ─────────────────────────────────────────────────────────────

/** Where things stand, in a sentence. */
function describe(s) {
  if (!s) return tab?.url ? 'Ready to capture' : '';
  const count = plural(s.pageCount, 'page');
  const waiting = s.pending ? `, ${s.pending} waiting to be sent` : '';
  switch (s.status) {
    case 'paused': return `Paused at ${count}${waiting}`;
    case 'finishing': return s.pending ? `Sending ${plural(s.pending, 'remaining page')}` : 'Finishing';
    case 'assembling': return `Creating a document from ${count}`;
    case 'done': return `Your document is ready: ${count}`;
    case 'failed': return `${count} captured`;
  }
  const { auto } = s;
  if (auto?.state === 'running') {
    if (auto.message) return `${auto.message}. ${count} so far`;
    if (auto.method === 'manual') return `Turn the pages and each is captured. ${count} so far${waiting}`;
    return `Capturing automatically: ${count}${waiting}`;
  }
  if (auto?.state === 'done') return `${auto.message}${waiting}`;
  return `${count} captured${waiting}`;
}

/** What is wrong, and what can be done about it: { text, actions: [[label, function]] }. */
function findProblem(s) {
  if (problem) {
    // A capture under way stays with the server it was begun on.
    const unreachable = !s && /^Can't reach the DocuFlux server/.test(problem.text);
    return unreachable ? { ...problem, actions: [['Change server address', showServerAddress]] } : problem;
  }
  if (s?.status === 'failed') {
    return {
      text: `The document could not be created: ${s.error}`,
      actions: [['Try again', () => send('FINISH_SESSION')]],
    };
  }
  if (s?.status === 'done' && s.warning) return { text: `Check your document. ${s.warning}` };
  if (s?.deliveryError?.blocked) {
    return {
      text: `The server refused a page: ${s.deliveryError.message}`,
      actions: [
        ['Try again', () => send('RETRY_DELIVERY')],
        [`Finish without ${plural(s.pending, 'unsent page')}`, () => send('FINISH_SESSION', { skipWaiting: true })],
      ],
    };
  }
  if (s?.deliveryError) {
    return {
      text: `${s.deliveryError.message}. Captured pages are kept in this browser and sent once it answers.`,
      actions: [['Try now', () => send('RETRY_DELIVERY')]],
    };
  }
  if (s?.status === 'active' && s.auto?.state === 'attention') {
    return {
      text: s.auto.message,
      actions: [['Choose the Next button', pickNext], ["I'll turn the pages", () => startAuto('manual')]],
    };
  }
  if (tab && !tab.url && (!s || s.status === 'active') && s?.auto?.state !== 'running') {
    // Opening the popup gives access to the page, so there it can only be one that has none.
    if (isPopup) return { text: "This page can't be captured. Browser pages and extension stores don't allow it." };
    return {
      text: 'To capture this page, click the DocuFlux button in the toolbar while it is showing, '
        + 'or allow every site. Browser pages can never be captured.',
      actions: [['Allow every site', () => ext.permissions.request({ origins: ['<all_urls>'] })]],
    };
  }
  return null;
}

// ─── Drawing ──────────────────────────────────────────────────────────────────

function setText(id, text) {
  const target = el(id);
  if (target.textContent !== text) target.textContent = text;    // or screen readers repeat it
}

function draw() {
  clearTimeout(pollTimer);
  const status = session?.status;
  const running = status === 'active' && session.auto?.state === 'running';
  const canCapture = !session || status === 'active';
  const shown = {
    'new-document': !session,
    capture: canCapture && !running,
    auto: canCapture,
    pause: status === 'active' && session.pageCount > 0,
    resume: status === 'paused',
    finish: (status === 'active' || status === 'paused') && session.pageCount > 0,
    download: status === 'done',
    new: status === 'done',
    discard: !!session && status !== 'done',
    progress: status === 'finishing' || status === 'assembling',
    turning: canCapture && !running && !!tab?.url,
    recent: (status === 'active' || status === 'paused') && !!session.recent?.length,
  };
  for (const [id, show] of Object.entries(shown)) el(id).hidden = !show;

  setText('title', session?.title || 'DocuFlux Capture');
  setText('state', describe(session));
  setText('auto', running ? 'Stop auto-capture' : 'Auto-capture');
  el('auto').classList.toggle('primary', running);
  for (const id of ['capture', 'auto']) el(id).disabled = busy === el(id) || (!tab?.url && !running);
  if (status === 'done') el('download').href = session.downloadUrl;
  if (session?.progress) el('progress').value = session.progress;
  else el('progress').removeAttribute('value');

  drawProblem();
  if (shown.recent) drawRecent(running);
  if (status === 'assembling') {
    pollTimer = setTimeout(async () => {
      session = await send('REFRESH_ASSEMBLY').catch(() => session);
      draw();
    }, ASSEMBLY_POLL_MS);
  }
}

function drawProblem() {
  const found = findProblem(session);
  if (!found) dismissed = null;
  const show = !!found && found.text !== dismissed;
  setText('problem-text', show ? found.text : '');
  el('problem').hidden = !show;
  if (!show) { drawnActions = ''; return; }

  const actions = [...found.actions || [], ['Dismiss', () => { dismissed = found.text; problem = null; }]];
  const key = found.text + actions.map(([label]) => label);
  if (key === drawnActions) return;      // leave the buttons, and any focus on them, alone
  drawnActions = key;
  el('problem-actions').replaceChildren(...actions.map(([label, run]) => {
    const button = document.createElement('button');
    button.textContent = label;
    button.onclick = () => act(button, run);
    return button;
  }));
}

function drawRecent(running) {
  const pages = session.recent;
  const list = el('recent-list');
  const key = JSON.stringify([session.pageCount, running, pages.map(p => p.sequence)]);
  if (list.dataset.key === key) return;
  list.dataset.key = key;
  list.replaceChildren(...pages.map((page, i) => {
    const number = session.pageCount - i;
    const row = document.createElement('li');
    let lead = document.createElement('span');
    if (page.thumbnail) {
      lead = document.createElement('img');
      lead.src = page.thumbnail;
      lead.alt = '';
    } else {
      lead.className = 'number';
      lead.textContent = `Page ${number}`;
    }
    const words = document.createElement('span');
    words.className = 'snippet';
    words.textContent = page.snippet || `Page ${number}, saved as a picture`;
    row.append(lead, words);
    if (!running) {
      const remove = document.createElement('button');
      remove.className = 'link danger';
      remove.textContent = 'Remove';
      remove.setAttribute('aria-label', `Remove page ${number}`);
      remove.onclick = () => act(remove, async () => {
        await send('REMOVE_PAGE', { sequence: page.sequence });
        return 'Page removed';
      });
      row.append(remove);
    }
    return row;
  }));
}

// ─── Doing things ─────────────────────────────────────────────────────────────

/** Run something the user asked for. What it returns, if a string, is shown as the result. */
async function act(button, run) {
  button.disabled = true;
  busy = button;
  problem = null;
  setText('notice', '');
  try {
    const result = await run();
    if (typeof result === 'string') setText('notice', result);
  } catch (e) {
    problem = { text: e.message };
    dismissed = null;
  }
  session = await send('GET_SESSION').catch(() => session);
  button.disabled = false;
  busy = null;
  draw();
}

const onClick = (id, run) => el(id).addEventListener('click', e => act(e.currentTarget, run));

/** The new document's details, or nothing in the popup, which leaves them to the defaults. */
function documentDetails() {
  if (session || !document.getElementById('new-document')) return undefined;
  return {
    title: el('doc-title').value.trim(),
    toFormat: el('doc-format').value,
    forceOcr: el('doc-ocr').value === 'always',
    ocrEngine: el('doc-engine').value,
  };
}

onClick('capture', async () => {
  const { page_count: count, skipped_image_count: skipped } = await send('CAPTURE_TAB', {
    tabId: tab.id, details: documentDetails(),
  });
  return `Page ${count} captured${skipped ? `, without ${plural(skipped, 'picture')} from other sites` : ''}`;
});

let settings = null;         // how to turn pages on the site in front

function startAuto(method = settings.method) {
  if (method === 'selector' && !settings.selector) throw new Error('First choose the Next button on the page');
  const start = {
    tabId: tab.id, url: tab.url, settings: { ...settings, method }, details: documentDetails(),
  };
  const origins = accessNeeded(tab.url, method, session?.forceOcr ?? start.details?.forceOcr);
  if (!origins.length) return send('START_AUTO_CAPTURE', start);
  // Access must be asked for before anything is awaited. The question can close the popup,
  // in which case the background script starts from what it was told to prepare.
  send('PREPARE_AUTO_CAPTURE', start);
  return ext.permissions.request({ origins }).then(() => send('START_AUTO_CAPTURE', start));
}

onClick('auto', () => (session?.auto?.state === 'running' && session.status === 'active'
  ? send('STOP_AUTO_CAPTURE') : startAuto()));
onClick('pause', () => send('SET_PAUSED', { paused: true }));
onClick('resume', () => send('SET_PAUSED', { paused: false }));
onClick('finish', () => send('FINISH_SESSION'));
onClick('new', () => send('CLEAR_SESSION'));

let discardArmed = null;
onClick('discard', async () => {
  // A second click confirms. A dialog would close the popup, and block the panel.
  if (!discardArmed) {
    setText('discard', `Discard ${plural(session.pageCount, 'page')}? Click again to confirm`);
    discardArmed = setTimeout(disarmDiscard, 5000);
    return;
  }
  disarmDiscard();
  await send('CLEAR_SESSION');
});
function disarmDiscard() {
  clearTimeout(discardArmed);
  discardArmed = null;
  setText('discard', 'Discard this capture');
}

async function pickNext() {
  await send('PICK_NEXT_BUTTON', { tabId: tab.id });
  if (isPopup) window.close();
  return 'Now click the Next button on the page';
}
onClick('pick', pickNext);

el('open-panel').addEventListener('click', () => {
  // Has to happen at once, while the click still counts as the user asking.
  const opening = ext.sidebarAction ? ext.sidebarAction.open() : ext.sidePanel.open({ windowId: tab.windowId });
  opening.then(() => window.close(), e => { problem = { text: e.message }; draw(); });
});

// ─── Page turning ─────────────────────────────────────────────────────────────

async function loadSettings() {
  const { siteSettings } = await ext.storage.local.get('siteSettings');
  settings = autoSettingsFor(tab?.url, siteSettings);
  const inFrames = siteProfile(tab?.url).id === 'percipio';
  el('method').replaceChildren(...Object.entries(TURN_METHODS)
    .filter(([method]) => method === 'manual' || (method === 'frame-next') === inFrames)
    .map(([method, label]) => new Option(label, method)));
  el('method').value = settings.method;
  const delays = [...el('delay').options || []].map(o => Number(o.value));
  el('delay').value = delays.findLast(d => d <= settings.delayMs) ?? delays[0];
  el('max-pages').value = settings.maxPages;
  el('finish-when-done').checked = settings.finishWhenDone;
  drawSettings();
}

function drawSettings() {
  setText('turning-summary', TURN_METHODS[settings.method].toLowerCase().replace(/^i /, 'I '));
  el('pick').hidden = settings.method !== 'selector';
  setText('pick', settings.selector ? 'Choose a different Next button' : 'Choose the Next button on the page');
}

el('turning').addEventListener('change', () => {
  settings = {
    ...settings,
    method: el('method').value,
    delayMs: Number(el('delay').value),
    maxPages: Math.min(500, Math.max(1, Number(el('max-pages').value) || 500)),
    finishWhenDone: el('finish-when-done').checked,
  };
  drawSettings();
  send('SAVE_SITE_SETTINGS', { url: tab.url, settings });    // or closing the panel would lose them
});

el('turning').addEventListener('toggle', async () => {
  setText('turning-found', '');
  if (!el('turning').open || !tab?.url || settings.method !== 'next-link') return;
  const { label } = await send('FIND_NEXT', { tabId: tab.id }).catch(() => ({}));
  setText('turning-found', label ? `Found on this page: "${label}"` : 'No Next link was found on this page.');
});

// ─── The server ───────────────────────────────────────────────────────────────

function showServerAddress() {
  el('server').closest('details').open = true;
  el('server-url').focus();
}

async function checkServer() {
  const { serverUrl, ok, gpuOcr } = await send('CHECK_SERVER');
  const gpu = el('doc-engine').querySelector('[value="gpu"]');
  if (gpu && ok) {
    gpu.disabled = !gpuOcr;
    gpu.textContent = gpuOcr ? 'GPU: slower, keeps figures and tables' : 'GPU (not available on this server)';
  }
  const host = serverUrl.replace(/^https?:\/\//, '');
  setText('server', ok ? `Connected to ${host}` : `Can't reach ${host}`);
  el('server').classList.toggle('offline', !ok);
}

el('server-form').addEventListener('submit', async e => {
  e.preventDefault();
  await act(e.submitter, async () => {
    await send('SET_CONFIG', { serverUrl: el('server-url').value.trim() });
    await checkServer();
    return 'Server address saved';
  });
});

/**
 * Publish this browser's capture identity to the DocuFlux page, when that page is the
 * active tab.
 *
 * GET /api/captures is scoped to the caller's identity. The extension is identified by
 * its X-Client-ID header, but the web UI is a different caller with only a Flask session,
 * so it cannot see extension-created captures unless it sends the same client id. Writing
 * it into the page's localStorage lets main.js do that.
 */
async function publishClientIdToDocuFlux(serverUrl, clientId) {
  if (!tab?.url || new URL(tab.url).origin !== new URL(serverUrl).origin) return;
  await ext.scripting.executeScript({
    target: { tabId: tab.id },
    func: id => { try { localStorage.setItem('docuflux_client_id', id); } catch { /* storage blocked */ } },
    args: [clientId],
  }).catch(() => { /* not scriptable; the web UI falls back to session-scoped captures */ });
}

// ─── Start ────────────────────────────────────────────────────────────────────

async function followTab() {
  const [front] = await ext.tabs.query({ active: true, currentWindow: true });
  const isWeb = /^https?:/.test(front?.url || '');
  const moved = front?.id !== tab?.id || front?.url !== tab?.url;
  tab = front && { id: front.id, windowId: front.windowId, url: isWeb ? front.url : undefined };
  if (moved) {
    const isKindle = siteProfile(tab?.url).id === 'kindle';    // whose tab is only called Kindle
    el('doc-title').placeholder = isKindle ? 'Taken from the book' : '';
    if (document.activeElement !== el('doc-title')) el('doc-title').value = isWeb && !isKindle ? front.title : '';
    await loadSettings();
  }
  draw();
}

ext.storage.onChanged.addListener((changes, area) => {
  if (area !== 'local') return;
  if (changes.activeSession) {
    const now = changes.activeSession.newValue ?? null;
    // What was last done here is old news once something else has happened.
    if (!busy && now?.pageCount !== session?.pageCount) setText('notice', '');
    session = now;
    draw();
  }
  if (changes.siteSettings) loadSettings();
});

async function start() {
  ext.runtime.connect({ name: 'ui' });    // tells the background that messages are shown here
  session = await send('GET_SESSION');
  await followTab();
  const { preferences } = await ext.storage.local.get('preferences');
  if (preferences) {
    el('doc-format').value = preferences.toFormat;
    el('doc-ocr').value = preferences.forceOcr ? 'always' : 'auto';
    el('doc-engine').value = preferences.ocrEngine || 'auto';
  }
  const { serverUrl, clientId } = await send('GET_CONFIG');
  el('server-url').value = serverUrl;
  checkServer();
  setInterval(checkServer, SERVER_POLL_MS);
  await publishClientIdToDocuFlux(serverUrl, clientId);

  if (!isPopup) {
    ext.tabs.onActivated.addListener(followTab);
    ext.tabs.onUpdated.addListener((id, change) => {
      if (id === tab?.id && (change.status === 'complete' || change.url)) followTab();
    });
    ext.permissions.onAdded.addListener(followTab);
  }
}

start().catch(e => { problem = { text: e.message }; draw(); });
