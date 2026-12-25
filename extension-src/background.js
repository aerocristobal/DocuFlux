/**
 * DocuFlux Capture - Background script
 *
 * Coordinates capture: talks to tabs, takes screenshots, and hands finished pages to
 * delivery.js. Runs as a service worker in Chrome and an event page in Firefox.
 */

/* global ext, DEFAULT_SERVER_URL, DELIVERY_ALARM, storageGet, storageSet, getSession, updateSession,
   getClientId, getServerUrl, createSession, enqueuePage, finishSession, clearSession, deliver,
   refreshAssembly, importScripts */

if (typeof importScripts === 'function') importScripts('delivery.js');
else if (typeof require === 'function') Object.assign(globalThis, require('./delivery.js'));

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

/**
 * Screenshot a specific tab. The browser can only photograph whatever is showing in a
 * window, so check before and after: capturing the page the user switched to would put
 * something private into the document.
 */
async function captureScreenshot(tabId) {
  const requireVisible = async () => {
    const tab = await ext.tabs.get(tabId);
    if (!tab.active) throw new Error('Return to the tab being captured, then resume');
    return tab;
  };
  const { windowId } = await requireVisible();
  const shoot = () => ext.tabs.captureVisibleTab(windowId, { format: 'jpeg', quality: 85 });
  let dataUrl;
  try {
    dataUrl = await shoot();
  } catch (e) {
    // Chrome allows two screenshots a second.
    if (!/MAX_CAPTURE_VISIBLE_TAB_CALLS_PER_SECOND/.test(e.message)) throw e;
    await new Promise(r => setTimeout(r, 1000));
    await requireVisible();
    dataUrl = await shoot();
  }
  await requireVisible();
  return dataUrl;
}

/** Complete a page extracted from tabId and store it for delivery. */
async function storePage(tabId, pageData) {
  const session = await getSession();
  const { needs_screenshot: needsScreenshot, ...page } = pageData;
  // Taken now, never at delivery time, when the tab may show something else.
  if ((needsScreenshot || session?.forceOcr) && !page.images?.some(i => i.is_screenshot)) {
    page.images = [
      { filename: 'screenshot.jpg', b64: await captureScreenshot(tabId), alt: '', is_screenshot: true },
      ...(page.images || []),
    ];
  }
  const result = await enqueuePage(page);
  return { ...result, skipped_image_count: page.skipped_image_count || 0 };
}

/** Clear the record of a running auto-capture, if it is the one in tabId. */
async function forgetAutoTab(tabId) {
  const session = await getSession();
  if (session?.autoTabId === tabId) await updateSession(session.sessionId, { autoTabId: null });
}

async function stopAutoCapture() {
  const session = await getSession();
  if (!session?.autoTabId) return;
  // The tab may be closed or have navigated, in which case it has already stopped.
  await ext.tabs.sendMessage(session.autoTabId, { type: 'STOP_AUTO_CAPTURE' }).catch(() => {});
  await forgetAutoTab(session.autoTabId);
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
      // From the extension's own UI, naming the tab it is showing controls for.
      return storePage(message.tabId, await sendToTab(message.tabId, { type: 'CAPTURE_PAGE' }));

    case 'START_AUTO_CAPTURE': {
      const session = await getSession();
      if (session?.status !== 'active') throw new Error('Start a capture first');
      // Recorded first, so that a failure reported straight away finds it to clear.
      await updateSession(session.sessionId, { autoTabId: message.tabId });
      try {
        await sendToTab(message.tabId, { type: 'START_AUTO_CAPTURE', config: message.config });
      } catch (e) {
        await forgetAutoTab(message.tabId);
        throw e;
      }
      return getSession();
    }

    case 'STOP_AUTO_CAPTURE':
      await stopAutoCapture();
      return getSession();

    case 'SUBMIT_PAGE':
      return storePage(tabId, message.pageData);

    case 'REQUEST_SCREENSHOT':
      return { dataUrl: await captureScreenshot(tabId) };

    case 'FETCH_IMAGE':
      return { dataUrl: await fetchImage(message.url) };

    case 'SET_PAUSED': {
      const session = await getSession();
      if (!session) throw new Error('No capture in progress');
      if (message.paused) await stopAutoCapture();
      return updateSession(session.sessionId, { status: message.paused ? 'paused' : 'active' });
    }

    case 'FINISH_SESSION':
      await stopAutoCapture();
      return finishSession({ skipWaiting: message.skipWaiting });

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

    case 'AUTO_CAPTURE_ERROR':
    case 'AUTO_CAPTURE_DONE':
      // Content scripts broadcast these; an open popup receives them directly.
      await forgetAutoTab(tabId);
      return { ok: true };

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

// ─── Wake-up ──────────────────────────────────────────────────────────────────

ext.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === DELIVERY_ALARM) deliver();
});
// Registered so the browser starts this script at all; deliver() below does the work.
ext.runtime.onStartup.addListener(() => {});
ext.runtime.onInstalled.addListener(() => {});
ext.tabs.onRemoved.addListener(id => {
  ext.storage.session.remove(percipioCacheKey(id));
  forgetAutoTab(id);
});

// Every start, whatever the cause: a previous run may have been stopped mid-delivery.
deliver();

// ─── Test Exports ────────────────────────────────────────────────────────────

if (typeof module !== 'undefined') {
  module.exports = { handleMessage, captureScreenshot, fetchImage, DEFAULT_SERVER_URL, storageGet };
}
