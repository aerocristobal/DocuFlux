/**
 * DocuFlux Capture - Auto-capture
 *
 * Captures a page, turns to the next, and repeats until there is no next page. Runs in the
 * background script so that it survives page loads. Its place is saved in the session
 * (session.auto), in the same write that records each page, so it also survives the
 * browser stopping the extension.
 *
 *   phase 'capture'  the page showing has not been saved yet
 *   phase 'turn'     it has been saved; get the next one to appear
 *
 *   state 'running' | 'done' | 'attention' | 'stopped'
 *
 * One loop runs at a time, so a page can never be captured twice or turned twice at once.
 */

/* global ext, generateId, getSession, updateSession, enqueuePage, finishSession, storageGet, storageSet, sendToTab,
   captureScreenshot, requireVisible, TabHiddenError, capturePage, blobToDataUrl, siteProfile, clickNextInFrame, pressRightInFrame, readFrameText */

const AUTO_ALARM = 'docuflux-auto';
const TURN_ATTEMPTS = 3;

/** Milliseconds. An object so that tests can shorten them. */
const AUTO_TIMING = { minDelay: 300, poll: 500, manualPoll: 1000, settleLimit: 10000, loadLimit: 15000 };

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

/** Ends the run; the message is for the user. */
class NeedsAttention extends Error {}

// ─── Starting and stopping ────────────────────────────────────────────────────

async function startAutoCapture(tabId, url, settings) {
  const session = await getSession();
  if (session?.status !== 'active') throw new Error('Start a capture first');
  if (session.auto?.state === 'running') return session;
  const { hostname, origin } = new URL(url);

  await saveSiteSettings(hostname, settings);
  // Starting again after a stop: the page still showing may already be saved.
  const last = session.auto?.origin === origin ? session.auto : null;
  const lastPage = session.lastSeen || last?.lastPage || null;
  const auto = {
    id: generateId(),
    tabId,
    origin,
    method: settings.method,
    selector: settings.selector || null,
    delayMs: Math.max(AUTO_TIMING.minDelay, settings.delayMs || 0),
    maxPages: settings.maxPages,
    finishWhenDone: !!settings.finishWhenDone,
    turnTimeoutMs: siteProfile(url).turnTimeoutMs,
    state: 'running',
    phase: 'capture',
    pages: 0,           // saved by this run
    attempts: 0,        // at turning the current page
    lastPage,           // what the last saved page looked like
    visited: [...new Set([...last?.visited || [], ...lastPage ? [lastPage.url.split('#')[0]] : []])],
    byLink: false,      // the page is being turned by loading another address
    message: null,
  };
  const updated = await updateSession(session.sessionId, s => (
    s.auto?.state === 'running' ? {} : { auto }));
  await ext.alarms.create(AUTO_ALARM, { periodInMinutes: 0.5 });
  runAuto();
  return updated;
}

async function saveSiteSettings(hostname, settings) {
  const { siteSettings = {} } = await storageGet({ siteSettings: {} });
  const { method, selector, delayMs, maxPages, finishWhenDone } = settings;
  siteSettings[hostname] = { method, selector, delayMs, maxPages, finishWhenDone };
  await storageSet({ siteSettings });
}

async function stopAutoCapture() {
  const session = await getSession();
  if (session?.auto) await endAuto(session, 'stopped', null);
}

/** Whether a session read just now still holds the run that auto was read from. */
const isCurrent = (session, auto) => session?.auto?.state === 'running' && session.auto.id === auto.id;

/** Change the saved place, unless that run has ended meanwhile. */
function updateAuto({ sessionId, auto }, changes) {
  return updateSession(sessionId, s => (isCurrent(s, auto) ? { auto: { ...s.auto, ...changes } } : {}));
}

/** Record how a run ended. The first reason given wins. The message is for the user. */
async function endAuto(session, state, message) {
  await ext.alarms.clear(AUTO_ALARM);
  return updateAuto(session, { state, message });
}

// ─── The loop ─────────────────────────────────────────────────────────────────

let _autoRun = null;

/** Continue a run from its saved place. Safe to call at any time. */
function runAuto() {
  _autoRun ??= autoLoop()
    .catch(e => console.warn('[DocuFlux] Auto-capture:', e))
    .finally(() => { _autoRun = null; });
  return _autoRun;
}

/** The session, if there is a run to continue. A paused session keeps its place. */
async function runningSession() {
  const session = await getSession();
  return session?.status === 'active' && session.auto?.state === 'running' ? session : null;
}

async function autoLoop() {
  let session;
  while ((session = await runningSession())) {
    const { auto } = session;
    try {
      if (session.deliveryError?.blocked) {
        throw new NeedsAttention(`The server refused a page: ${session.deliveryError.message}`);
      }
      const end = auto.phase === 'capture'
        ? await captureStep(session)
        : await turnStep(session);
      if (end) {
        await endAuto(session, 'done', end);
        if (auto.finishWhenDone) await finishSession();
      } else if (auto.message) {
        await updateAuto(session, { message: null });
      }
    } catch (e) {
      // Paused or stopped part-way through a step. Another run may have begun.
      if (!isCurrent(await runningSession(), auto)) continue;
      if (e instanceof TabHiddenError) {
        // Nothing is wrong: carry on when the tab is showing again.
        if (auto.message !== e.message) await updateAuto(session, { message: e.message });
        await sleep(AUTO_TIMING.manualPoll);
        continue;
      }
      await endAuto(session, 'attention', e.message);
    }
  }
}

/** Save the page now showing. Returns the reason if this was the last one. */
async function captureStep(session) {
  const { auto, pageCount, maxPages, forceOcr } = session;
  const page = await readWhenSettled(auto);
  const url = page.url.split('#')[0];
  if (auto.pages && url !== auto.lastPage?.url.split('#')[0] && auto.visited.includes(url)) return reachedEnd(pageCount);
  if (samePage(page, auto.lastPage)) {
    await updateAuto(session, { phase: 'turn' });
    return null;
  }

  // For a page that is only pixels, keep the very image that was compared.
  const pageData = page.screenshot
    ? {
      url: page.url, title: page.title, text: '', extraction_method: 'screenshot',
      images: [{ filename: 'screenshot.jpg', b64: page.screenshot, alt: '', is_screenshot: true }],
      thumbnail: await thumbnailOf(page.screenshot),
    }
    : await capturePage(auto.tabId, forceOcr);
  const place = {
    ...auto,
    phase: 'turn',
    attempts: 0,
    byLink: false,
    pages: auto.pages + 1,
    lastPage: { url: page.url, text: page.text, pixels: page.pixels },
    visited: auto.method === 'next-link' ? [...auto.visited, url] : [],
    message: null,
  };
  await enqueuePage(pageData, s => {
    if (!isCurrent(s, auto)) throw new Error('Stopped');
    return { auto: place, lastSeen: null };
  });

  if (place.pages >= auto.maxPages) return `Stopped at your limit of ${auto.maxPages} pages`;
  if (maxPages && pageCount + 1 >= maxPages) return `Reached the server's limit of ${maxPages} pages`;
  return null;
}

const reachedEnd = count => `Reached the end: ${count} page${count === 1 ? '' : 's'}`;

/** Turn the page and wait for a different one. Returns the reason if there is none. */
async function turnStep(session) {
  const { auto, pageCount } = session;
  if (auto.method === 'manual') {
    await sleep(AUTO_TIMING.manualPoll);
    if (await hasTurned(auto)) await updateAuto(session, { phase: 'capture' });
    return null;
  }

  // After an interruption the page may already have turned.
  if (auto.attempts > 0 && await hasTurned(auto)) {
    await updateAuto(session, { phase: 'capture' });
    return null;
  }
  if (auto.attempts >= TURN_ATTEMPTS) {
    if (auto.pages > 1) return reachedEnd(pageCount);
    return cannotTurn(session, 'The page did not turn.');
  }

  // Counted before trying, so that an interruption cannot turn two pages.
  await updateAuto(session, { attempts: auto.attempts + 1 });
  const outcome = await turnPage(auto);
  if (outcome === 'link') await updateAuto(session, { byLink: true });
  if (outcome === 'end') return reachedEnd(pageCount);
  if (outcome === 'none') {
    if (auto.pages > 1) return reachedEnd(pageCount);
    return cannotTurn(session, 'No Next button was found.');
  }

  const deadline = Date.now() + auto.turnTimeoutMs;
  while (Date.now() < deadline) {
    await sleep(AUTO_TIMING.poll);
    if (!isCurrent(await runningSession(), auto)) return null;
    if (await hasTurned({ ...auto, byLink: outcome === 'link' })) {
      await updateAuto(session, { phase: 'capture' });
      return null;
    }
  }
  return null;    // round again, for the next attempt
}

/** The first page would not turn. In a reader, let the user turn pages; elsewhere, ask. */
async function cannotTurn(session, problem) {
  const { auto } = session;
  if (auto.method === 'frame-next') {
    await updateAuto(session, { method: 'manual' });
    return null;
  }
  throw new NeedsAttention(`${problem} Choose the Next button, or turn the pages yourself.`);
}

/**
 * Returns 'turned' if something was pressed, 'link' if another address is loading, 'end' if
 * there is a Next button but it is disabled, or 'none' if there is not one.
 */
async function turnPage(auto) {
  if (auto.method === 'frame-next') {
    const inFrames = async func => {
      const results = await ext.scripting.executeScript({ target: { tabId: auto.tabId, allFrames: true }, func });
      const outcomes = results.map(r => r.result);
      return ['turned', 'end'].find(o => outcomes.includes(o));
    };
    // Never both: a reader that answers to each would turn two pages.
    return await inFrames(clickNextInFrame) || await inFrames(pressRightInFrame) || 'none';
  }
  const next = await sendToTab(auto.tabId, { type: 'TURN_PAGE', method: auto.method, selector: auto.selector });
  if (next.outcome !== 'link') return next.outcome;
  if (auto.visited.includes(next.url.split('#')[0])) return 'end';
  await ext.tabs.update(auto.tabId, { url: next.url });
  return 'link';
}

// ─── Reading the page ─────────────────────────────────────────────────────────

/**
 * What the page looks like now: { url, title, text } where it has readable text, otherwise
 * { url, title, screenshot, pixels }. text is a digest, only good for comparing.
 */
async function readPage(auto) {
  const page = await sendToTab(auto.tabId, { type: 'DESCRIBE_PAGE' });
  if (auto.origin && new URL(page.url).origin !== auto.origin) {
    throw new NeedsAttention(`The tab left ${new URL(auto.origin).hostname}, so capturing stopped.`);
  }
  if (siteProfile(page.url).id === 'percipio') {
    const frames = await ext.scripting.executeScript({
      target: { tabId: auto.tabId, allFrames: true }, func: readFrameText,
    });
    const text = frames.map(f => f.result).filter(Boolean).join('\n');
    page.text = text.length >= 50 ? text : null;
  }
  if (page.text) return page;
  // A hidden reader may not turn its pages, which would look like the end of the book.
  if (page.screenshot) await requireVisible(auto.tabId);
  const screenshot = page.screenshot || await captureScreenshot(auto.tabId);
  return { ...page, screenshot, pixels: await shrink(screenshot) };
}

/** Wait for the page to load, then for two readings in a row to match. */
async function readWhenSettled(auto) {
  const loadDeadline = Date.now() + AUTO_TIMING.loadLimit;
  while ((await ext.tabs.get(auto.tabId)).status === 'loading' && Date.now() < loadDeadline) {
    await sleep(AUTO_TIMING.poll);
  }
  const deadline = Date.now() + AUTO_TIMING.settleLimit;
  let page = null;
  for (;;) {
    const expired = Date.now() > deadline;
    let again = null;
    try {
      again = await readPage(auto);
    } catch (e) {
      // Just after a page turn there may be nothing to talk to yet.
      if (expired || e instanceof NeedsAttention || e instanceof TabHiddenError) throw e;
    }
    // Some pages never keep still. Take them as they are rather than wait for ever.
    if (again && (expired || samePage(page, again))) return again;
    page = again;
    await sleep(auto.delayMs);
  }
}

async function hasTurned(auto) {
  let page;
  try {
    page = await readPage(auto);
  } catch (e) {
    if (e instanceof NeedsAttention || e instanceof TabHiddenError) throw e;
    return false;    // between pages; if it lasts, the next attempt to turn reports why
  }
  // While a link loads, nothing else moving on the old page counts.
  if (auto.byLink) return page.url !== auto.lastPage.url;
  return !samePage(page, auto.lastPage);
}

function samePage(a, b) {
  if (!a || !b) return false;
  if (a.text || b.text) return a.text === b.text && a.url.split('#')[0] === b.url.split('#')[0];
  return samePixels(a.pixels, b.pixels);
}

// ─── Comparing screenshots ────────────────────────────────────────────────────

const SHRUNK_WIDTH = 320;
const PIXEL_TOLERANCE = 32;     // of 255; ignores smoothing and compression
const CHANGED_PIXELS = 12;      // about one changed character; less than that is a cursor

async function drawSmall(dataUrl, width) {
  const bitmap = await createImageBitmap(await (await fetch(dataUrl)).blob());
  const canvas = new OffscreenCanvas(width, Math.max(1, Math.round((bitmap.height / bitmap.width) * width)));
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  ctx.imageSmoothingQuality = 'high';
  ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  bitmap.close();
  return { canvas, ctx };
}

/** A small picture of a page for the list of recent pages, or null: never worth losing the page for. */
async function thumbnailOf(dataUrl) {
  try {
    const { canvas } = await drawSmall(dataUrl, 160);
    return await blobToDataUrl(await canvas.convertToBlob({ type: 'image/jpeg', quality: 0.7 }));
  } catch {
    return null;
  }
}

/** A small greyscale copy, as a base64 string so that it can be saved with the session. */
async function shrink(dataUrl) {
  const { canvas, ctx } = await drawSmall(dataUrl, SHRUNK_WIDTH);
  const { data } = ctx.getImageData(0, 0, canvas.width, canvas.height);
  let grey = '';
  for (let i = 0; i < data.length; i += 4) {
    grey += String.fromCharCode((data[i] * 299 + data[i + 1] * 587 + data[i + 2] * 114) / 1000);
  }
  return btoa(grey);
}

function samePixels(a, b) {
  if (!a || !b) return false;
  const [x, y] = [atob(a), atob(b)];
  if (x.length !== y.length) return false;
  let changed = 0;
  for (let i = 0; i < x.length; i++) {
    if (Math.abs(x.charCodeAt(i) - y.charCodeAt(i)) > PIXEL_TOLERANCE && ++changed >= CHANGED_PIXELS) return false;
  }
  return true;
}

if (typeof module !== 'undefined') {
  module.exports = {
    AUTO_ALARM, AUTO_TIMING, startAutoCapture, stopAutoCapture, endAuto, runAuto, samePixels, saveSiteSettings,
  };
}
