/**
 * DocuFlux Capture - Background script
 *
 * Coordinates capture: talks to tabs, takes screenshots, and hands finished pages to
 * delivery.js. Runs as a service worker in Chrome and an event page in Firefox.
 */

/* global ext, DELIVERY_ALARM, AUTO_ALARM, storageGet, storageSet, getSession, updateSession,
   getClientId, getServerUrl, forgetFoundServer, createSession, enqueuePage, finishSession, clearSession, deliver,
   refreshAssembly, removePage, apiRequest, readPage, thumbnailOf, startAutoCapture, stopAutoCapture, endAuto, runAuto, accessNeeded, autoSettingsFor, saveSiteSettings, importScripts */

// Firefox loads these from the manifest instead.
if (typeof importScripts === 'function') {
  importScripts('delivery.js', 'site-profiles.js', 'auto-capture.js');
}

const MAX_REMOTE_IMAGE_BYTES = 20 * 1024 * 1024;

// ─── Tabs ─────────────────────────────────────────────────────────────────────

/** Send to a tab's content script, injecting it first. Injecting twice is harmless. */
async function sendToTab(tabId, message) {
  try {
    await ext.scripting.executeScript({
      target: { tabId }, files: ['purify.min.js', 'turndown.js', 'content.js'],
    });
  } catch (e) {
    console.warn('[DocuFlux] Injection failed:', e.message);
    throw new Error("This page can't be captured. Browser pages, the extension store and some "
      + 'protected sites do not allow extensions.');
  }
  const response = await ext.tabs.sendMessage(tabId, message);
  if (response?.error) throw new Error(response.error);
  return response;
}

class TabHiddenError extends Error {
  constructor() { super('Return to the tab being captured to continue'); }
}

async function requireVisible(tabId) {
  const tab = await ext.tabs.get(tabId);
  if (!tab.active) throw new TabHiddenError();
  return tab;
}

/**
 * Screenshot a specific tab. The browser can only photograph whatever is showing in a
 * window, so check before and after: capturing the page the user switched to would put
 * something private into the document.
 */
async function captureScreenshot(tabId) {
  const { windowId } = await requireVisible(tabId);
  const shoot = () => ext.tabs.captureVisibleTab(windowId, { format: 'jpeg', quality: 85 });
  let dataUrl;
  try {
    dataUrl = await shoot();
  } catch (e) {
    // Chrome allows two screenshots a second.
    if (!/MAX_CAPTURE_VISIBLE_TAB_CALLS_PER_SECOND/.test(e.message)) throw e;
    await new Promise(r => setTimeout(r, 1000));
    await requireVisible(tabId);
    dataUrl = await shoot();
  }
  await requireVisible(tabId);
  return dataUrl;
}

/** Read the page showing in a tab, with a screenshot when its text cannot be read. */
async function capturePage(tabId, forceOcr) {
  const { needs_screenshot: needsScreenshot, ...page } = await sendToTab(tabId, { type: 'CAPTURE_PAGE' });
  const supplied = page.images?.find(i => i.is_screenshot);
  if (supplied) {
    page.thumbnail = await thumbnailOf(supplied.b64);
  } else if (needsScreenshot || forceOcr) {
    // Taken now, never at delivery time, when the tab may show something else.
    const screenshot = await captureScreenshot(tabId);
    page.images = [
      { filename: 'screenshot.jpg', b64: screenshot, alt: '', is_screenshot: true },
      ...(page.images || []),
    ];
    if (needsScreenshot) page.thumbnail = await thumbnailOf(screenshot);
  }
  return page;
}

/** Capture the page in a tab, starting a new document if there is none under way. */
async function captureTab(tabId, details = {}) {
  let session = await getSession();
  if (!session || session.status === 'done') session = await startDocument(tabId, details);
  const page = await capturePage(tabId, session.forceOcr);
  // So that auto-capture, if started here next, does not save this page again.
  const seen = await readPage({ tabId }).catch(() => null);
  const lastSeen = seen && { url: seen.url, text: seen.text, pixels: seen.pixels };
  return { ...await enqueuePage(page, () => ({ lastSeen })), skipped_image_count: page.skipped_image_count || 0 };
}

/** Begin a document, named after the page and in the format last used unless told otherwise. */
async function startDocument(tabId, { title, toFormat, forceOcr, ocrEngine } = {}) {
  const page = await sendToTab(tabId, { type: 'DESCRIBE_PAGE' });
  const { preferences } = await storageGet({ preferences: { toFormat: 'markdown', forceOcr: false } });
  const choice = {
    toFormat: toFormat ?? preferences.toFormat,
    forceOcr: forceOcr ?? preferences.forceOcr,
    ocrEngine: ocrEngine ?? preferences.ocrEngine ?? 'auto',
  };
  await storageSet({ preferences: choice });
  return createSession({ title: title || page.title || 'Captured document', sourceUrl: page.url, ...choice });
}

/** Start auto-capture, along with a document to put the pages in if need be. */
async function beginAuto({ tabId, url, settings, details }) {
  const session = await getSession();
  if (!session || session.status === 'done') await startDocument(tabId, details);
  return startAutoCapture(tabId, url, settings);
}

// ─── Images from other origins ────────────────────────────────────────────────

async function blobToDataUrl(blob) {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return `data:${blob.type};base64,${btoa(binary)}`;
}

/** Fetch an image the page itself may not read. Null when there is no access to its site. */
async function fetchImage(url) {
  const { protocol, origin } = new URL(url);
  if (protocol !== 'http:' && protocol !== 'https:') return null;
  if (!await ext.permissions.contains({ origins: [`${origin}/*`] })) return null;
  const response = await fetch(url, { credentials: 'include', signal: AbortSignal.timeout(15000) });
  if (!response.ok) return null;
  const blob = await response.blob();
  if (!blob.type.startsWith('image/') || blob.size > MAX_REMOTE_IMAGE_BYTES) return null;
  return blobToDataUrl(blob);
}

// ─── Percipio ─────────────────────────────────────────────────────────────────

const percipioCacheKey = tabId => `percipio_${tabId}`;

/**
 * Read the page out of Percipio's EPUB reader. It renders into srcdoc iframes, on the main
 * page or inside a cdn2.percipio.com frame, so every frame of the tab is examined.
 */
async function capturePercipio(tabId) {
  let results;
  try {
    results = await ext.scripting.executeScript({
      target: { tabId, allFrames: true }, func: extractPercipioFrame,
    });
  } catch (e) {
    console.warn('[DocuFlux] Percipio executeScript failed:', e.message);
    return { text: null, images: [] };
  }
  const frames = results.map(r => r.result).filter(Boolean);
  const withText = frames.filter(f => f.text?.length > 50);
  const best = withText.find(f => f.isCdn2) || withText.find(f => f.isPercipio) || withText[0];

  // Images come from every frame, not just the best one: srcdoc frames can read their own
  // images even when the sandbox stops their parent from doing so.
  const images = new Map();   // keyed by content, to drop the overlap between frames
  for (const frame of frames) {
    for (const img of frame.images || []) if (img.b64) images.set(img.b64, img);
  }
  const wanted = new Map(frames.flatMap(f => f.needsFetch || []).map(item => [item.url, item]));
  await Promise.all([...wanted.values()].map(async item => {
    const b64 = await fetchImage(item.url).catch(() => null);
    if (b64) images.set(b64, { b64, alt: item.alt || '' });
  }));
  return {
    text: best?.text || null,
    images: [...images.values()].map((img, i) => ({
      ...img, filename: `percipio_img_${i}.${/^data:image\/svg/.test(img.b64) ? 'svg' : 'png'}`,
    })),
    imageDiag: best?.imageDiag || null,
  };
}

/** Runs inside each frame of the page, so it must not refer to anything outside itself. */
function extractPercipioFrame() {
  var diag = {
    hostname: location.hostname,
    isCdn2: location.hostname === 'cdn2.percipio.com' || location.hostname.endsWith('.cdn2.percipio.com'),
    isPercipio: location.hostname === 'percipio.com' || location.hostname.endsWith('.percipio.com'),
  };

  // Skip frames that aren't part of Percipio (e.g. ads)
  if (!diag.isPercipio && !diag.isCdn2 && location.hostname !== '') return diag;

  /**
   * Extract images from a DOM root. Tries multiple methods:
   * 1. data: URL src — pass through directly
   * 2. Canvas capture — works for same-origin images
   * 3. blob: URL — fetch via sync XHR and convert to data URL
   * Also scans for <svg>, <canvas>, and CSS background images.
   * Returns { images: [...], imageDiag: {...} }
   */
  function extractImages(imgRoot) {
    var result = [];
    var needsFetch = [];
    var diag = { imgCount: 0, svgCount: 0, canvasCount: 0, bgImgCount: 0, skipped: [] };

    // Scan <img> elements
    var imgEls = imgRoot.querySelectorAll('img');
    diag.imgCount = imgEls.length;
    for (var j = 0; j < imgEls.length; j++) {
      var img = imgEls[j];
      var srcPrefix = (img.src || '').substring(0, 40);
      if (img.naturalWidth < 50 || img.naturalHeight < 50) {
        diag.skipped.push({ src: srcPrefix, w: img.naturalWidth, h: img.naturalHeight, reason: 'small' });
        continue;
      }

      // Method 1: data: URL — use directly (already base64)
      if (img.src && img.src.startsWith('data:')) {
        result.push({
          filename: 'percipio_img_' + result.length + '.png',
          b64: img.src,
          alt: img.alt || '',
        });
        continue;
      }

      // Method 2: canvas capture (same-origin images)
      try {
        var c = imgRoot.ownerDocument.createElement('canvas');
        c.width = img.naturalWidth;
        c.height = img.naturalHeight;
        c.getContext('2d').drawImage(img, 0, 0);
        var b64 = c.toDataURL('image/png');
        result.push({
          filename: 'percipio_img_' + result.length + '.png',
          b64: b64,
          alt: img.alt || '',
        });
        continue;
      } catch (e) {
        // Canvas tainted by CORS — queue for background fetch
        if (e.name === 'SecurityError' && img.src && (img.src.startsWith('http:') || img.src.startsWith('https:'))) {
          needsFetch.push({ url: img.src, w: img.naturalWidth, h: img.naturalHeight, alt: img.alt || '' });
        }
        diag.skipped.push({ src: srcPrefix, w: img.naturalWidth, h: img.naturalHeight, reason: 'canvas_' + e.name });
      }

      // Method 3: blob: URL — fetch via sync XHR in page context
      if (img.src && img.src.startsWith('blob:')) {
        try {
          var xhr = new XMLHttpRequest();
          xhr.open('GET', img.src, false); // synchronous
          xhr.responseType = 'blob';
          xhr.send();
          if (xhr.status === 200 && xhr.response) {
            // Read blob as data URL synchronously via FileReaderSync (Workers only)
            // or fall back to canvas with the fetched blob
            var blobUrl = URL.createObjectURL(xhr.response);
            var tempImg = new Image();
            tempImg.src = blobUrl;
            // sync XHR gave us the blob; try canvas again with a fresh element
            var c2 = imgRoot.ownerDocument.createElement('canvas');
            c2.width = img.naturalWidth;
            c2.height = img.naturalHeight;
            c2.getContext('2d').drawImage(img, 0, 0);
            result.push({
              filename: 'percipio_img_' + result.length + '.png',
              b64: c2.toDataURL('image/png'),
              alt: img.alt || '',
            });
            URL.revokeObjectURL(blobUrl);
            continue;
          }
        } catch (e2) {
          diag.skipped.push({ src: srcPrefix, reason: 'blob_fetch_' + e2.name });
        }
      }
    }

    // Scan <svg> elements (EPUB readers often render pages as SVG)
    var svgEls = imgRoot.querySelectorAll('svg');
    diag.svgCount = svgEls.length;
    for (var s = 0; s < svgEls.length; s++) {
      var svg = svgEls[s];
      var rect = svg.getBoundingClientRect();
      if (rect.width < 50 || rect.height < 50) continue;
      try {
        var svgData = new XMLSerializer().serializeToString(svg);
        var svgBlob = new Blob([svgData], { type: 'image/svg+xml;charset=utf-8' });
        var svgUrl = URL.createObjectURL(svgBlob);
        // Convert SVG to PNG via canvas
        var svgImg = new Image();
        svgImg.width = Math.round(rect.width);
        svgImg.height = Math.round(rect.height);
        // We can't wait for onload synchronously, so serialize as SVG data URL
        var svgB64 = 'data:image/svg+xml;base64,' + btoa(unescape(encodeURIComponent(svgData)));
        result.push({
          filename: 'percipio_img_' + result.length + '.svg',
          b64: svgB64,
          alt: '',
        });
        URL.revokeObjectURL(svgUrl);
      } catch (e) {
        diag.skipped.push({ type: 'svg', reason: e.name });
      }
    }

    // Count <canvas> elements and CSS background images for diagnostics
    diag.canvasCount = imgRoot.querySelectorAll('canvas').length;
    var allEls = imgRoot.querySelectorAll('*');
    for (var b = 0; b < allEls.length && b < 200; b++) {
      var bgImg = getComputedStyle(allEls[b]).backgroundImage;
      if (bgImg && bgImg !== 'none' && bgImg.startsWith('url(')) diag.bgImgCount++;
    }

    return { images: result, imageDiag: diag, needsFetch: needsFetch };
  }

  // For about:srcdoc frames: return own body text and images directly
  if (location.hostname === '' && document.body) {
    var bodyText = (document.body.innerText || '').trim();
    if (bodyText.length > 20) {
      diag.text = bodyText;
      diag.textLen = bodyText.length;
      diag.source = 'self_body';
      var extracted = extractImages(document.body);
      diag.images = extracted.images;
      diag.imageDiag = extracted.imageDiag;
      diag.needsFetch = extracted.needsFetch;
    }
    return diag;
  }

  // For Percipio / cdn2 frames: scan child iframes for srcdoc content
  var frames = document.querySelectorAll('iframe');
  diag.iframeCount = frames.length;
  diag.frames = [];
  var text = '';
  var images = [];
  var allNeedsFetch = [];

  for (var i = 0; i < frames.length; i++) {
    var frame = frames[i];
    var fd = {
      i: i,
      sandbox: frame.getAttribute('sandbox'),
      hasSrcdoc: frame.hasAttribute('srcdoc'),
      srcdocLen: (frame.getAttribute('srcdoc') || '').length,
      src: (frame.src || '').substring(0, 60),
      w: Math.round(frame.getBoundingClientRect().width),
      h: Math.round(frame.getBoundingClientRect().height),
    };

    // Skip invisible frames
    if (fd.w === 0 || fd.h === 0) { fd.skip = 'zero-size'; diag.frames.push(fd); continue; }
    var style = getComputedStyle(frame);
    if (style.display === 'none' || style.visibility === 'hidden') {
      fd.skip = 'hidden'; diag.frames.push(fd); continue;
    }

    // Method 1: contentDocument (live DOM — can extract text + images)
    try {
      var doc = frame.contentDocument;
      fd.cdAccess = true;
      fd.cdHasBody = !!(doc && doc.body);
      if (doc && doc.body) {
        fd.cdTextLen = (doc.body.innerText || '').length;
        if (fd.cdTextLen > 20) {
          text += (doc.body.innerText || '') + '\n';
          var extracted = extractImages(doc.body);
          fd.imageDiag = extracted.imageDiag;
          for (var k = 0; k < extracted.images.length; k++) {
            extracted.images[k].filename = 'percipio_img_' + images.length + '.png';
            images.push(extracted.images[k]);
          }
          for (var nf = 0; nf < extracted.needsFetch.length; nf++) {
            allNeedsFetch.push(extracted.needsFetch[nf]);
          }
        }
      }
    } catch (e) {
      fd.cdAccess = false;
      fd.cdErr = e.name;
    }

    // Method 2: srcdoc attribute (parsed DOM — text only, images not rendered)
    if (fd.srcdocLen > 50) {
      try {
        var parser = new DOMParser();
        var parsed = parser.parseFromString(frame.getAttribute('srcdoc'), 'text/html');
        fd.srcdocTextLen = parsed.body ? (parsed.body.innerText || '').length : 0;
        if (fd.srcdocTextLen > 20 && !(fd.cdAccess && fd.cdTextLen > 20)) {
          text += (parsed.body.innerText || '') + '\n';
        }
      } catch (e) {
        fd.srcdocErr = e.name;
      }
    }

    diag.frames.push(fd);
  }

  diag.textLen = text.trim().length;
  diag.text = text.trim() || null;
  diag.images = images;
  diag.needsFetch = allNeedsFetch;
  diag.source = diag.isCdn2 ? 'cdn2_iframes' : 'main_iframes';

  // Aggregate imageDiag from all child frames
  var aggDiag = { imgCount: 0, svgCount: 0, canvasCount: 0, bgImgCount: 0, skipped: [] };
  for (var ai = 0; ai < diag.frames.length; ai++) {
    var fid = diag.frames[ai].imageDiag;
    if (fid) {
      aggDiag.imgCount += fid.imgCount || 0;
      aggDiag.svgCount += fid.svgCount || 0;
      aggDiag.canvasCount += fid.canvasCount || 0;
      aggDiag.bgImgCount += fid.bgImgCount || 0;
      if (fid.skipped) aggDiag.skipped = aggDiag.skipped.concat(fid.skipped);
    }
  }
  diag.imageDiag = aggDiag;
  return diag;
}

// ─── Message Handler ──────────────────────────────────────────────────────────

ext.runtime.onMessage.addListener((message, sender, sendResponse) => {
  handleMessage(message, sender).then(sendResponse).catch(err => sendResponse({ error: err.message }));
  return true; // Keep channel open for async response
});

async function handleMessage(message, sender) {
  const tabId = sender?.tab?.id;
  switch (message.type) {
    case 'CREATE_SESSION':
      return createSession(message);

    case 'CAPTURE_TAB':
      return captureTab(message.tabId, message.details);

    case 'REMOVE_PAGE':
      return removePage(message.sequence);

    case 'SAVE_SITE_SETTINGS':
      return saveSiteSettings(new URL(message.url).hostname, message.settings);

    case 'FIND_NEXT':
      return sendToTab(message.tabId, { type: 'FIND_NEXT' });

    case 'PREPARE_AUTO_CAPTURE':
      // Asking for site access can close the popup, so what to start is kept here.
      await ext.storage.session.set({ preparedAuto: { ...message, at: Date.now() } });
      return { ok: true };

    case 'START_AUTO_CAPTURE':
      await ext.storage.session.remove('preparedAuto');
      return beginAuto(message);

    case 'STOP_AUTO_CAPTURE':
      await stopAutoCapture();
      return getSession();

    case 'PICK_NEXT_BUTTON':
      return sendToTab(message.tabId, { type: 'PICK_NEXT_BUTTON' });

    case 'NEXT_BUTTON_PICKED': {
      const { url } = sender.tab;
      const { siteSettings } = await storageGet({ siteSettings: {} });
      await saveSiteSettings(new URL(url).hostname, {
        ...autoSettingsFor(url, siteSettings), method: 'selector', selector: message.selector,
      });
      return { ok: true };
    }

    case 'FETCH_IMAGE':
      return { dataUrl: await fetchImage(message.url) };

    case 'SET_PAUSED': {
      const session = await getSession();
      if (!session) throw new Error('No capture in progress');
      const updated = await updateSession(session.sessionId, { status: message.paused ? 'paused' : 'active' });
      if (!message.paused) runAuto();   // carries on from where it was, if it was running
      return updated;
    }

    case 'FINISH_SESSION':
      await stopAutoCapture();
      return finishSession({ skipWaiting: message.skipWaiting });

    case 'RETRY_DELIVERY':
      await deliver({ retryBlocked: true });
      return getSession();

    case 'CHECK_SERVER': {
      const serverUrl = await getServerUrl();
      const health = await apiRequest(serverUrl, '/api/v1/capture/health').catch(() => null);
      const ok = !!health;
      if (!ok) forgetFoundServer();
      if (ok && (await getSession())?.deliveryError) deliver();
      return { serverUrl, ok, gpuOcr: !!health?.gpu_ocr };
    }

    case 'GET_SESSION':
      return getSession();

    case 'REFRESH_ASSEMBLY':
      return refreshAssembly();

    case 'CLEAR_SESSION':
      await stopAutoCapture();
      await clearSession();
      return { ok: true };

    case 'GET_CONFIG':
      return { serverUrl: await getServerUrl(), clientId: await getClientId() };

    case 'SET_CONFIG': {
      const url = URL.canParse(message.serverUrl) ? new URL(message.serverUrl) : null;
      if (!url || (url.protocol !== 'http:' && url.protocol !== 'https:')) {
        throw new Error('Invalid server URL');
      }
      if (url.protocol === 'http:' && url.hostname !== 'localhost' && url.hostname !== '127.0.0.1') {
        throw new Error('HTTPS required for remote servers');
      }
      await storageSet({ serverUrl: message.serverUrl });
      return { ok: true };
    }

    case 'PERCIPIO_CONTENT':
      // Latest page from the EPUB reader frame (percipio-frame.js), kept per tab.
      await ext.storage.session.set({
        [percipioCacheKey(tabId)]: { text: message.text, timestamp: Date.now() },
      });
      return { ok: true };

    case 'GET_PERCIPIO_CONTENT': {
      const key = percipioCacheKey(tabId);
      const content = (await ext.storage.session.get(key))[key];
      return content && Date.now() - content.timestamp < 120000 ? content : null;
    }

    case 'CAPTURE_PERCIPIO_CONTENT':
      return capturePercipio(tabId);

    default:
      throw new Error(`Unknown message type: ${message.type}`);
  }
}

/** Runs inside each frame: press the reader's Next button, if it is in this one. */
// eslint-disable-next-line no-unused-vars -- used by auto-capture.js
function clickNextInFrame() {
  const label = el => [el.getAttribute('aria-label'), el.title, el.innerText]
    .map(s => (s || '').trim()).filter(Boolean);
  const buttons = [...document.querySelectorAll('button, a, [role="button"]')].filter(el => {
    const { width, height } = el.getBoundingClientRect();
    return width && height && label(el).some(s => /^next( page| chapter| section)?$/i.test(s));
  });
  if (!buttons.length) return null;
  const enabled = buttons.find(b => !b.disabled && b.getAttribute('aria-disabled') !== 'true');
  enabled?.click();
  return enabled ? 'turned' : 'end';
}

/** Runs inside each frame: press the right arrow key, if this frame shows the book. */
// eslint-disable-next-line no-unused-vars -- used by auto-capture.js
function pressRightInFrame() {
  // The EPUB itself is in srcdoc frames, where a key pressed on the outer page never arrives.
  if (location.href !== 'about:srcdoc' || !innerWidth) return null;
  document.dispatchEvent(new KeyboardEvent('keydown', {
    key: 'ArrowRight', code: 'ArrowRight', keyCode: 39, which: 39, bubbles: true, cancelable: true,
  }));
  return 'turned';
}

/** Runs inside each frame: the text of the page showing there, if it is one of the EPUB's. */
// eslint-disable-next-line no-unused-vars -- used by auto-capture.js
function readFrameText() {
  return location.href === 'about:srcdoc' && innerWidth && innerHeight
    ? document.body?.innerText.trim() || null : null;
}

// ─── Telling the user ─────────────────────────────────────────────────────────

const ASSEMBLY_ALARM = 'docuflux-assembly';
let openViews = 0;    // popups and panels, which show everything themselves

ext.runtime.onConnect.addListener(port => {
  openViews++;
  port.onDisconnect.addListener(() => { openViews--; });
});

function updateBadge(session) {
  const problem = session?.status === 'failed' || session?.auto?.state === 'attention'
    || session?.deliveryError?.blocked;
  const text = !session ? '' : problem ? '!' : session.status === 'done' ? '\u2713' : `${session.pageCount || ''}`;
  ext.action.setBadgeText({ text });
  ext.action.setBadgeBackgroundColor({ color: problem ? '#b3261e' : '#1b5e35' });
}

function notify(title, message) {
  if (openViews) return;
  ext.notifications.create('docuflux', { type: 'basic', iconUrl: 'icons/icon-128.png', title, message });
}

ext.storage.onChanged.addListener((changes, area) => {
  if (area !== 'local' || !changes.activeSession) return;
  const { oldValue: before, newValue: now } = changes.activeSession;
  updateBadge(now);
  if (!now || before?.sessionId !== now.sessionId) return;

  if (now.status !== before.status) {
    if (now.status === 'assembling') ext.alarms.create(ASSEMBLY_ALARM, { periodInMinutes: 0.5 });
    if (before.status === 'assembling') ext.alarms.clear(ASSEMBLY_ALARM);
    if (now.status === 'done') notify('Your document is ready', `${now.title}: open DocuFlux Capture to download it.`);
    if (now.status === 'failed') notify('The document could not be created', now.error || now.title);
  }
  if (now.auto?.state !== before.auto?.state) {
    if (now.auto?.state === 'attention') notify('Auto-capture needs your help', now.auto.message);
    if (now.auto?.state === 'done' && !now.auto.finishWhenDone) notify('Auto-capture finished', now.auto.message);
  }
  if (now.deliveryError?.blocked && !before.deliveryError?.blocked) {
    notify('The server refused a page', now.deliveryError.message);
  }
});

// ─── Shortcuts and the right-click menu ───────────────────────────────────────

/** Do something asked for without the extension's own pages, and report any problem. */
async function runCommand(command, tab) {
  try {
    if (command === 'capture-page') await captureTab(tab.id);
    if (command === 'toggle-auto') {
      if ((await getSession())?.auto?.state === 'running') {
        await stopAutoCapture();
        return;
      }
      const { siteSettings } = await storageGet({ siteSettings: {} });
      const settings = autoSettingsFor(tab.url, siteSettings);
      const origins = accessNeeded(tab.url, settings.method);
      if (origins.length && !await ext.permissions.contains({ origins })) {
        throw new Error('The first time on a site, start auto-capture from the DocuFlux button so that it can ask for access.');
      }
      await beginAuto({ tabId: tab.id, url: tab.url, settings });
    }
  } catch (e) {
    notify('Nothing was captured', e.message);
  }
}

ext.commands.onCommand.addListener(runCommand);
ext.contextMenus.onClicked.addListener((info, tab) => runCommand(info.menuItemId, tab));

// ─── Wake-up ──────────────────────────────────────────────────────────────────

ext.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === DELIVERY_ALARM) deliver();
  if (alarm.name === AUTO_ALARM) runAuto();
  if (alarm.name === ASSEMBLY_ALARM) refreshAssembly();
});
ext.permissions.onAdded.addListener(async () => {
  const { preparedAuto } = await ext.storage.session.get('preparedAuto');
  if (preparedAuto && Date.now() - preparedAuto.at < 120000) {
    await handleMessage({ ...preparedAuto, type: 'START_AUTO_CAPTURE' });
  }
});
// Registered so the browser starts this script at all; deliver() below does the work.
ext.runtime.onStartup.addListener(() => {});
ext.runtime.onInstalled.addListener(async () => {
  await ext.contextMenus.removeAll();
  ext.contextMenus.create({ id: 'capture-page', title: 'Capture this page', contexts: ['page', 'selection', 'image', 'link'] });
});
ext.tabs.onRemoved.addListener(id => {
  ext.storage.session.remove(percipioCacheKey(id));
  getSession().then(session => {
    if (session?.auto?.tabId === id) endAuto(session, 'attention', 'The tab being captured was closed.');
  });
});

// Every start, whatever the cause: a previous run may have been stopped part-way.
deliver();
runAuto();
getSession().then(session => {
  updateBadge(session);
  // Not every browser keeps alarms across a restart.
  if (session?.status === 'assembling') ext.alarms.create(ASSEMBLY_ALARM, { periodInMinutes: 0.5 });
  if (session?.auto?.state === 'running') ext.alarms.create(AUTO_ALARM, { periodInMinutes: 0.5 });
});
