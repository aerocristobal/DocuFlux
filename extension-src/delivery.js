/**
 * DocuFlux Capture - Session state and page delivery
 *
 * Every captured page is written to IndexedDB before anything else happens to it, and
 * stays there until the server has it. One sender delivers pages strictly in capture
 * order. A page keeps its sequence number however often it is sent, so the server can
 * tell a retry from a new page.
 *
 * Loaded before background.js: by importScripts() in Chrome's service worker, and by
 * background.scripts in Firefox. Both contexts can be stopped at any moment, so nothing
 * here relies on memory surviving.
 */

// Firefox only guarantees promises on `browser`; Chrome before 148 only has `chrome`.
const ext = globalThis.browser ?? chrome;

const DEFAULT_SERVER_URL = 'http://localhost:5000';
const MAC_SERVER_URL = 'http://localhost:5080';   // run-mac.sh, as macOS AirPlay takes 5000
const FIND_SERVER_TIMEOUT_MS = 3000;
const OUTBOX_DB_NAME = 'docuflux_outbox';
const OUTBOX_DB_VERSION = 3;
const OUTBOX_STORE = 'pending_pages';
const SEPARATE_UPLOAD_THRESHOLD_KB = 500;
const DELIVERY_ALARM = 'docuflux-deliver';
const REQUEST_TIMEOUT_MS = 25000;   // under the 30 s after which Chrome stops an idle worker
const RETRY_MIN_MS = 1000;
const RETRY_MAX_MS = 30000;
const RECENT_PAGES = 5;

// ─── Storage ─────────────────────────────────────────────────────────────────

const storageGet = keys => ext.storage.local.get(keys);
const storageSet = items => ext.storage.local.set(items);

let _storageChain = Promise.resolve();

/** Run fn after every earlier exclusive call; read-modify-write of storage needs this. */
function exclusive(fn) {
  const result = _storageChain.then(fn);
  _storageChain = result.catch(() => {});
  return result;
}

async function getSession() {
  return (await storageGet('activeSession')).activeSession || null;
}

/**
 * Apply changes to a session, but only if it is still the current one. A response that
 * arrives after the user cleared or replaced the session must not bring it back.
 */
function updateSession(sessionId, changes) {
  return exclusive(async () => {
    const session = await getSession();
    if (session?.sessionId !== sessionId) return null;
    Object.assign(session, typeof changes === 'function' ? changes(session) : changes);
    await storageSet({ activeSession: session });
    return session;
  });
}

function generateId() {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
}

/**
 * This browser's stable capture identity, generated on first use and persisted.
 *
 * Sent as X-Client-ID on every capture request. The server indexes captures by it, and
 * GET /api/captures returns only the captures belonging to the calling identity — so the
 * DocuFlux web UI needs this same value to list captures this extension created.
 */
function getClientId() {
  return exclusive(async () => {
    const { clientId } = await storageGet('clientId');
    if (clientId) return clientId;
    const created = generateId();
    await storageSet({ clientId: created });
    return created;
  });
}

async function isDocuFlux(base) {
  try {
    const response = await fetch(`${base}/api/v1/capture/health`,
      { signal: AbortSignal.timeout(FIND_SERVER_TIMEOUT_MS) });
    return response.ok && (await response.json()).max_pages > 0;
  } catch {
    return false;
  }
}

let _foundServerUrl = null;
const forgetFoundServer = () => { _foundServerUrl = null; };

/** The saved address, or, when none is saved, whichever usual address has DocuFlux on it. */
async function getServerUrl() {
  const { serverUrl } = await storageGet('serverUrl');
  if (serverUrl) return serverUrl.replace(/\/+$/, '');
  for (const url of [DEFAULT_SERVER_URL, MAC_SERVER_URL]) {
    if (!_foundServerUrl && await isDocuFlux(url)) _foundServerUrl = url;
  }
  return _foundServerUrl || DEFAULT_SERVER_URL;
}

// ─── Outbox ──────────────────────────────────────────────────────────────────

let _outboxDb = null;

function openOutboxDB() {
  if (_outboxDb) return Promise.resolve(_outboxDb);
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(OUTBOX_DB_NAME, OUTBOX_DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(OUTBOX_STORE)) {
        const store = db.createObjectStore(OUTBOX_STORE, { keyPath: 'sequence', autoIncrement: true });
        store.createIndex('sessionId', 'sessionId', { unique: false });
      }
      // v2 parked large images here only to read them straight back.
      if (db.objectStoreNames.contains('image_blobs')) db.deleteObjectStore('image_blobs');
    };
    req.onsuccess = () => {
      _outboxDb = req.result;
      _outboxDb.onversionchange = () => { _outboxDb.close(); _outboxDb = null; };
      resolve(_outboxDb);
    };
    req.onerror = () => reject(req.error);
  });
}

/** Run one request in its own transaction; resolves once the transaction is durable. */
async function outboxRequest(mode, makeRequest) {
  const db = await openOutboxDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(OUTBOX_STORE, mode);
    const req = makeRequest(tx.objectStore(OUTBOX_STORE));
    tx.oncomplete = () => resolve(req?.result);
    tx.onabort = tx.onerror = () => reject(tx.error);
  });
}

const addToOutbox = row => outboxRequest('readwrite', s => s.add(row));
const removeFromOutbox = sequence => outboxRequest('readwrite', s => s.delete(sequence));
const pendingCount = sessionId =>
  outboxRequest('readonly', s => s.index('sessionId').count(sessionId));

/** The oldest waiting page. Index entries are ordered by sequence within a session. */
const nextPending = sessionId =>
  outboxRequest('readonly', s => s.index('sessionId').get(sessionId));

async function clearOutboxForSession(sessionId) {
  await outboxRequest('readwrite', store => {
    const req = store.index('sessionId').openKeyCursor(sessionId);
    req.onsuccess = () => {
      const cursor = req.result;
      if (cursor) { store.delete(cursor.primaryKey); cursor.continue(); }
    };
    return req;
  });
}

// ─── API client ──────────────────────────────────────────────────────────────

/** status is 0 when the server could not be reached. */
class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }

  /** Worth trying again unchanged. Other 4xx mean the server understood and refused. */
  get transient() {
    return this.status === 0 || this.status === 408 || this.status === 429 || this.status >= 500;
  }
}

async function apiRequest(base, path, options = {}) {
  let response;
  try {
    response = await fetch(`${base}${path}`, {
      ...options,
      headers: { ...options.headers, 'X-Client-ID': await getClientId() },
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
  } catch {
    throw new ApiError(`Can't reach the DocuFlux server at ${base}`, 0);
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new ApiError(body.error || `Server error (HTTP ${response.status})`, response.status);
  }
  return response.json();
}

const apiPost = (base, path, body) => apiRequest(base, path, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
});

function base64SizeKB(b64DataUrl) {
  // data:image/jpeg;base64,.... — the actual data starts after the comma
  return ((b64DataUrl.length - b64DataUrl.indexOf(',') - 1) * 0.75) / 1024;
}

function dataUrlToBlob(dataUrl) {
  const comma = dataUrl.indexOf(',');
  const mime = dataUrl.slice(0, comma).match(/data:([^;]+)/)?.[1] || 'image/jpeg';
  return new Blob([Uint8Array.from(atob(dataUrl.slice(comma + 1)), c => c.charCodeAt(0))], { type: mime });
}

/** Large images go up on their own, as binary; the page then refers to them. */
async function uploadLargeImages(base, sessionId, images) {
  const result = [];
  for (const img of images || []) {
    if (!img.b64 || base64SizeKB(img.b64) <= SEPARATE_UPLOAD_THRESHOLD_KB) {
      result.push(img);
      continue;
    }
    const form = new FormData();
    form.append('image', dataUrlToBlob(img.b64), img.filename);
    form.append('alt', img.alt || '');
    if (img.is_screenshot) form.append('is_screenshot', 'true');
    const { image_ref } = await apiRequest(
      base, `/api/v1/capture/sessions/${sessionId}/images`, { method: 'POST', body: form });
    result.push({
      filename: img.filename, alt: img.alt || '', is_screenshot: !!img.is_screenshot, ref: image_ref,
    });
  }
  return result;
}

// ─── Sessions ────────────────────────────────────────────────────────────────

async function createSession({ title, toFormat, sourceUrl, forceOcr, ocrEngine }) {
  const serverUrl = await getServerUrl();
  const data = await apiPost(serverUrl, '/api/v1/capture/sessions', {
    title, to_format: toFormat, source_url: sourceUrl, force_ocr: !!forceOcr, ocr_engine: ocrEngine || 'auto',
  });
  const session = {
    sessionId: data.session_id,
    jobId: data.job_id || null,
    serverUrl,                 // pages follow their session even if the setting changes
    title,
    toFormat,
    forceOcr: !!forceOcr,
    maxPages: data.max_pages || null,
    status: 'active',          // active | paused | finishing | assembling | done | failed
    pageCount: 0,              // captured so far, delivered or not
    pending: 0,                // of those, still waiting to be delivered
    deliveryError: null,       // { message, blocked }: why pages are waiting
    recent: [],                // the latest pages, newest first, to show the user
    lastSeen: null,            // what the last page captured by hand looked like
  };
  await exclusive(() => storageSet({ activeSession: session }));
  return session;
}

/**
 * Store a page and return at once; delivery happens in the background. alsoChange(session)
 * returns further changes to save in the same write as the page count.
 */
async function enqueuePage({ thumbnail, ...pageData }, alsoChange = () => ({})) {
  const session = await exclusive(async () => {
    const current = await getSession();
    if (!current) throw new Error('Start a capture first');
    if (current.status === 'paused') throw new Error('Capture is paused');
    if (current.status !== 'active') throw new Error('This capture has already been finished');
    if (current.maxPages && current.pageCount >= current.maxPages) {
      throw new Error(`This capture has reached the server's limit of ${current.maxPages} pages`);
    }
    Object.assign(current, alsoChange(current));   // may throw, to call the whole thing off
    const sequence = await addToOutbox({
      sessionId: current.sessionId, serverUrl: current.serverUrl, pageData, addedAt: Date.now(),
    });
    current.pageCount += 1;
    current.recent = [
      { sequence, snippet: snippetOf(pageData.text), thumbnail: thumbnail || null },
      ...(current.recent || []),
    ].slice(0, RECENT_PAGES);
    current.pending = await pendingCount(current.sessionId);
    await storageSet({ activeSession: current });
    return current;
  });
  deliver();
  return { page_count: session.pageCount, pending: session.pending };
}

/** The opening words of a page, without its Markdown. */
function snippetOf(markdown) {
  return (markdown || '')
    .replace(/!\[[^\]]*\]\([^)]*\)/g, '').replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/[#*_`>|~]+|^[-\s]+$/gm, '').replace(/\s+/g, ' ').trim().slice(0, 100);
}

/**
 * Remove a captured page. Takes its turn with delivery, so the page is never on its way to
 * the server at the time.
 */
function removePage(sequence) {
  const removal = (_delivering || Promise.resolve()).then(async () => {
    const session = await getSession();
    if (!session) throw new Error('No capture in progress');
    const { sessionId } = session;
    const row = await outboxRequest('readonly', s => s.get(sequence));
    // Once sending has been tried the server may have the page, whatever the reply was.
    if (!row || sequence <= (session.lastTried || 0)) {
      const base = session.serverUrl || await getServerUrl();
      try {
        await apiRequest(base, `/api/v1/capture/sessions/${sessionId}/pages/${sequence}`, { method: 'DELETE' });
      } catch (e) {
        if (!row || e.transient) throw e;
      }
    }
    if (row) await removeFromOutbox(sequence);
    return updateWithCount(sessionId, s => ({
      pageCount: s.pageCount - 1,
      recent: s.recent.filter(p => p.sequence !== sequence),
      deliveryError: null,
      // It may be wanted again, so forget having seen the page that was last.
      ...(s.recent[0]?.sequence === sequence
        ? { lastSeen: null, auto: s.auto && { ...s.auto, lastPage: null } } : {}),
    }));
  });
  _delivering = removal.catch(() => {});
  deliver();
  return removal;
}

/**
 * Finish now if everything is delivered, otherwise as soon as it is. skipWaiting gives up
 * on pages the server will not take; only ever set by an explicit choice in the UI.
 */
async function finishSession({ skipWaiting = false } = {}) {
  const session = await getSession();
  if (!session) throw new Error('No capture to finish');
  if (!session.pageCount) throw new Error('Capture at least one page first');
  if (skipWaiting) await clearOutboxForSession(session.sessionId);
  const pending = await pendingCount(session.sessionId);
  const updated = await updateSession(session.sessionId, s => ({
    status: 'finishing',
    error: null,
    pending,
    pageCount: skipWaiting ? s.pageCount - s.pending + pending : s.pageCount,
    deliveryError: pending ? s.deliveryError : null,
  }));
  deliver({ retryBlocked: true });
  return updated;
}

/** Forget the current capture, including any pages still waiting. */
async function clearSession() {
  await exclusive(async () => {
    const session = await getSession();
    await ext.storage.local.remove('activeSession');
    if (session) await clearOutboxForSession(session.sessionId);
  });
}

// ─── Delivery ────────────────────────────────────────────────────────────────

let _delivering = null;
let _retryTimer = null;
let _failingSince = null;

/** Start delivering unless already under way. Safe to call at any time, from anywhere. */
function deliver({ retryBlocked = false } = {}) {
  clearTimeout(_retryTimer);
  _delivering = (_delivering || Promise.resolve())
    .then(() => deliverPending(retryBlocked))
    .catch(e => console.warn('[DocuFlux] Delivery stopped:', e.message));
  return _delivering;
}

async function deliverPending(retryBlocked) {
  let session = await getSession();
  if (!session || (session.deliveryError?.blocked && !retryBlocked)) return;
  const { sessionId, serverUrl } = session;
  // Older versions did not record these on the session.
  const base = serverUrl || await getServerUrl();
  const path = `/api/v1/capture/sessions/${sessionId}`;

  try {
    let row;
    while ((row = await nextPending(sessionId))) {
      // Set before sending: if the browser stops this script mid-request, this restarts it.
      await ext.alarms.create(DELIVERY_ALARM, { delayInMinutes: 0.5 });
      await updateSession(sessionId, { lastTried: row.sequence });
      const page = { ...row.pageData };
      page.images = await uploadLargeImages(base, sessionId, page.images);
      await apiPost(base, `${path}/pages`, { ...page, page_sequence: row.sequence });
      await removeFromOutbox(row.sequence);
      _failingSince = null;
      session = await updateWithCount(sessionId, { deliveryError: null });
      if (!session) return;   // cleared meanwhile
    }

    session = await getSession();
    if (session?.sessionId === sessionId && session.status === 'finishing') {
      // A page may have been stored just before finishing began. None can be from here on.
      if (await pendingCount(sessionId)) return deliverPending(retryBlocked);
      await finishOnServer(session, base, path);
    }
    _failingSince = null;
    await ext.alarms.clear(DELIVERY_ALARM);
  } catch (e) {
    const transient = !(e instanceof ApiError) || e.transient;
    await updateWithCount(sessionId, { deliveryError: { message: e.message, blocked: !transient } });
    if (transient) scheduleRetry(); else await ext.alarms.clear(DELIVERY_ALARM);
  }
}

/** updateSession, plus a fresh count of what is still waiting. */
function updateWithCount(sessionId, changes) {
  return exclusive(async () => {
    const session = await getSession();
    if (session?.sessionId !== sessionId) return null;
    Object.assign(session, typeof changes === 'function' ? changes(session) : changes, { pending: await pendingCount(sessionId) });
    await storageSet({ activeSession: session });
    return session;
  });
}

async function finishOnServer(session, base, path) {
  try {
    const { job_id } = await apiPost(base, `${path}/finish`, {});
    await updateSession(session.sessionId, { status: 'assembling', jobId: job_id, deliveryError: null });
  } catch (e) {
    // 409: an earlier finish got through but its response did not.
    if (e.status !== 409) throw e;
    await updateSession(session.sessionId, { status: 'assembling', deliveryError: null });
  }
}

function scheduleRetry() {
  // By how long it has been failing, not how often: each page captured meanwhile also tries.
  _failingSince ??= Date.now();
  const delay = Math.min(RETRY_MAX_MS, Math.max(RETRY_MIN_MS, (Date.now() - _failingSince) / 2));
  _retryTimer = setTimeout(deliver, delay);
  // The timer dies with the worker; the alarm wakes it again. 30 s is Chrome's minimum.
  ext.alarms.create(DELIVERY_ALARM, { delayInMinutes: Math.max(0.5, delay / 60000) });
}

/**
 * Ask the server how assembly is going and record it on the session. Returns the session,
 * with progress added, or null when there is none.
 */
async function refreshAssembly() {
  const session = await getSession();
  if (session?.status !== 'assembling') return session;
  const base = session.serverUrl || await getServerUrl();
  let status;
  try {
    status = await apiRequest(base, `/api/v1/capture/sessions/${session.sessionId}/status`);
  } catch (e) {
    if (e.transient) return { ...session, progressError: e.message };
    return updateSession(session.sessionId, { status: 'failed', error: e.message });
  }
  if (status.job_status === 'success') {
    return updateSession(session.sessionId, {
      status: 'done', error: null,
      downloadUrl: base + status.download_url, warning: status.batch_warnings || null,
    });
  }
  if (status.job_status === 'failure' || status.job_status === 'expired') {
    return updateSession(session.sessionId, {
      status: 'failed', error: status.error || 'The document is no longer on the server',
    });
  }
  return { ...session, progress: status.progress || 0 };
}

if (typeof module !== 'undefined') {
  module.exports = {
    ext, DEFAULT_SERVER_URL, OUTBOX_DB_NAME, OUTBOX_DB_VERSION, OUTBOX_STORE, SEPARATE_UPLOAD_THRESHOLD_KB,
    DELIVERY_ALARM, storageGet, storageSet, exclusive, getSession, updateSession, generateId,
    getClientId, getServerUrl, forgetFoundServer, openOutboxDB, addToOutbox, pendingCount, ApiError, base64SizeKB,
    createSession, enqueuePage, removePage, finishSession, clearSession, deliver, refreshAssembly, apiRequest,
  };
}
