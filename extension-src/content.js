/**
 * DocuFlux Capture - Content Script
 *
 * Extracts page content and images from the DOM.
 * Supports Kindle Cloud Reader and generic article/main content.
 * Provides MutationObserver-based auto-capture mode (DOM readers) and
 * screenshot-comparison polling mode (canvas readers like Kindle Cloud Reader).
 */

(function () {
  'use strict';

  // Guard against double-initialization when dynamically injected
  if (window.__docufluxContentLoaded) return;
  window.__docufluxContentLoaded = true;

  // ─── Constants ───────────────────────────────────────────────────────────────

  const KINDLE_SELECTORS = [
    '.kg-page-text',
    '[data-page-number]',
    '#KindleReaderPage',
    '.kindleReader',
    '#book-reader',
  ];

  const GENERIC_SELECTORS = [
    'article',
    'main',
    '[role="main"]',
    '.content',
    '#content',
    '.post-content',
    '.article-body',
  ];

  const MIN_IMAGE_SIZE = 50;            // px — minimum image dimension to include
  const AUTO_CAPTURE_DEBOUNCE = 1200;   // ms — DOM mutation debounce
  const PAGE_TURN_POLL_MS = 3000;       // ms — screenshot poll interval (canvas mode)
  const PAGE_TURN_TIMEOUT_MS = 8000;    // ms — give up waiting for page turn
  const KINDLE_PAGE_TURN_TIMEOUT_MS = 30000; // ms — Kindle needs longer for buffer reloads
  const MAX_AUTO_RETRIES = 3;           // max submit retries before stopping auto-capture
  const KINDLE_MAX_TURN_RETRIES = 10;   // Kindle buffer reloads recur every ~70-100 pages

  // ─── State ───────────────────────────────────────────────────────────────────

  let lastCapturedContent = '';
  let autoModeActive = false;
  let autoModeObserver = null;
  let debounceTimer = null;
  let pageTurnTimer = null;
  let screenshotPollInterval = null;
  let autoModeConfig = {};
  let autoRetryCount = 0;
  let turnTimeoutRetries = 0;
  let lastScreenshotHash = null;
  let submitting = false;               // one page at a time: a second submit would also advance twice

  /** Returns false when the extension context has been invalidated (e.g. extension reload). */
  function isContextValid() {
    return typeof chrome !== 'undefined' && !!chrome.runtime?.id;
  }

  // ─── Content Extraction ──────────────────────────────────────────────────────

  const textLength = el => el.innerText.trim().length;

  /**
   * The element holding the page's content. Of the candidates, start from the one with the
   * most text and take the tightest one that still holds most of it: that finds the article
   * inside <main>, but not a short teaser that merely comes first.
   */
  function findContentElement() {
    if (isKindleReader()) {
      const el = document.querySelector(KINDLE_SELECTORS.join(','));
      if (el) return { element: el, method: 'kindle' };
    }
    const candidates = [...document.querySelectorAll(GENERIC_SELECTORS.join(','))]
      .map(element => ({ element, length: textLength(element) }))
      .filter(c => c.length > 100)
      .sort((a, b) => a.length - b.length);
    const most = candidates.at(-1)?.length;
    const best = candidates.find(c => c.length >= most * 0.6);
    return best ? { element: best.element, method: 'generic' } : { element: document.body, method: 'body' };
  }

  // ─── Markdown ────────────────────────────────────────────────────────────────

  let turndown = null;

  function getTurndown() {
    if (turndown) return turndown;
    turndown = new TurndownService({
      headingStyle: 'atx', codeBlockStyle: 'fenced', bulletListMarker: '-', emDelimiter: '_',
    });
    turndown.addRule('strikethrough', {
      filter: ['del', 's', 'strike'], replacement: content => `~~${content}~~`,
    });
    // Turndown has no table support. Cells hold one line in a pipe table, so block content
    // inside them is joined; a table used for page layout is unwrapped instead.
    turndown.addRule('table', {
      filter: 'table',
      replacement(content, table) {
        const rows = [...table.rows].map(row => [...row.cells]);
        const columns = Math.max(0, ...rows.map(row => row.length));
        if (columns < 2 || table.querySelector('table')) return `\n\n${content}\n\n`;
        const cell = td => (td ? turndown.turndown(td) : '')
          .replace(/\s*\n\s*/g, ' ').replace(/\|/g, '\\|').trim();
        const line = row => `| ${Array.from({ length: columns }, (_, i) => cell(row[i])).join(' | ')} |`;
        const [head, ...body] = rows.map(line);
        const rule = `|${' --- |'.repeat(columns)}`;
        return `\n\n${[head, rule, ...body].join('\n')}\n\n`;
      },
    });
    return turndown;
  }

  /**
   * Convert an element to Markdown. imageNames maps captured <img> elements to filenames,
   * so each image lands where it was on the page rather than after it.
   */
  function elementToMarkdown(el, imageNames = new Map()) {
    const clone = el.cloneNode(true);
    const cloned = clone.querySelectorAll('img');
    el.querySelectorAll('img').forEach((img, i) => {
      const name = imageNames.get(img);
      // blob: and data: addresses mean nothing outside this tab.
      if (name) cloned[i].setAttribute('src', name);
      else if (/^https?:/.test(img.src)) cloned[i].setAttribute('src', img.src);
      else cloned[i].remove();
    });
    const links = clone.querySelectorAll('a[href]');
    el.querySelectorAll('a[href]').forEach((a, i) => links[i].setAttribute('href', a.href));
    // Turndown only fences <pre> that wraps <code>.
    clone.querySelectorAll('pre').forEach(pre => {
      if (pre.firstElementChild?.tagName === 'CODE') return;
      const code = document.createElement('code');
      code.textContent = pre.textContent;
      pre.replaceChildren(code);
    });
    const clean = DOMPurify.sanitize(clone, {
      RETURN_DOM: true,
      FORBID_TAGS: ['style', 'svg', 'math', 'form', 'input', 'button', 'select', 'textarea', 'iframe'],
    });
    return getTurndown().turndown(clean).replace(/\u00A0/g, ' ').replace(/\n{3,}/g, '\n\n').trim();
  }

  // ─── Images ──────────────────────────────────────────────────────────────────

  function drawToDataUrl(img) {
    const canvas = document.createElement('canvas');
    canvas.width = img.naturalWidth;
    canvas.height = img.naturalHeight;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#fff';   // JPEG has no transparency; without this it turns black
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(img, 0, 0);
    return canvas.toDataURL('image/jpeg', 0.85);
  }

  /** Returns the images, how many could not be read, and the filename given to each <img>. */
  async function captureImages(contentElement) {
    const images = [];
    const names = new Map();
    let skipped = 0;
    const stamp = Date.now();
    for (const img of contentElement.querySelectorAll('img')) {
      if (img.naturalWidth < MIN_IMAGE_SIZE || img.naturalHeight < MIN_IMAGE_SIZE) continue;
      let b64 = null;
      try {
        b64 = drawToDataUrl(img);
      } catch {
        // From another site: the page may not read it, but the extension may.
        const reply = await chrome.runtime.sendMessage({ type: 'FETCH_IMAGE', url: img.currentSrc || img.src })
          .catch(() => null);
        b64 = reply?.dataUrl || null;
      }
      if (!b64) { skipped++; continue; }
      const ext = b64.match(/^data:image\/(\w+)/)?.[1].replace('jpeg', 'jpg') || 'jpg';
      const filename = `img_${stamp}_${images.length}.${ext}`;
      images.push({ filename, b64, alt: img.alt || '' });
      names.set(img, filename);
    }
    return { images, skipped, names };
  }

  // ─── Site Detection ─────────────────────────────────────────────────────────

  function isPercipioReader() {
    return /\.percipio\.com$/.test(location.hostname);
  }

  function isKindleReader() {
    return /^read\.amazon\.[a-z.]+$/.test(location.hostname);
  }

  // ─── Main Capture ─────────────────────────────────────────────────────────────

  async function captureCurrentPage() {
    // On Percipio: request on-demand extraction from the EPUB reader frame via background.
    // We cannot read the cross-origin cdn2.percipio.com iframe directly from here, so the
    // background uses chrome.scripting.executeScript (which can cross the frame boundary).
    // If that returns nothing, we fall back to a screenshot — never to the nav-chrome body.
    if (isPercipioReader()) {
      // Try on-demand extraction via chrome.scripting.executeScript (requires host permissions)
      let percipioText = null;
      let percipioImages = [];
      const result = await new Promise(resolve => {
        chrome.runtime.sendMessage({ type: 'CAPTURE_PERCIPIO_CONTENT' }, response => {
          resolve(chrome.runtime.lastError ? null : response);
        });
      });
      console.log('[DocuFlux] CAPTURE_PERCIPIO_CONTENT result: text=', result?.text?.length || 0,
        'chars, images=', (result?.images || []).length,
        'imageDiag=', JSON.stringify(result?.imageDiag || null));
      if (result?.text?.length > 50) {
        percipioText = result.text;
        percipioImages = result.images || [];
      }

      // Fallback: try cached content from percipio-frame.js content script
      if (!percipioText) {
        const cached = await new Promise(resolve => {
          chrome.runtime.sendMessage({ type: 'GET_PERCIPIO_CONTENT' }, response => {
            resolve(chrome.runtime.lastError ? null : response);
          });
        });
        console.log('[DocuFlux] GET_PERCIPIO_CONTENT cache:', cached?.text?.length || 0, 'chars');
        if (cached?.text?.length > 50) {
          percipioText = cached.text;
        }
      }

      if (percipioText) {
        return {
          url: location.href,
          title: document.title,
          text: percipioText,
          images: percipioImages,
          extraction_method: 'percipio_frame',
          needs_screenshot: false,
          skipped_image_count: 0,
        };
      }
      // EPUB content unavailable — screenshot the visible tab instead of capturing nav chrome
      console.warn('[DocuFlux] Percipio: no text extracted. Grant extension "On all sites" access.');
      return {
        url: location.href,
        title: document.title,
        text: '',
        images: [],
        extraction_method: 'percipio_screenshot',
        needs_screenshot: true,
        skipped_image_count: 0,
      };
    }

    const { element, method } = findContentElement();
    const { images, skipped, names } = await captureImages(element);
    const text = elementToMarkdown(element, names);

    // If content is too short (canvas-rendered pages like Kindle Cloud Reader),
    // signal the background to take a tab screenshot for OCR.
    const needsScreenshot = text.trim().length < 50;

    const pageData = {
      url: location.href,
      title: document.title,
      text,
      images,
      extraction_method: method,
      needs_screenshot: needsScreenshot,
      skipped_image_count: skipped,
    };

    return pageData;
  }

  // ─── Page Advancement ────────────────────────────────────────────────────────

  /**
   * Attempt to advance to the next page using the configured method.
   * Returns the method used ('click' | 'key' | 'area' | 'passive' | null).
   */
  function advancePage(config) {
    const method = config.nextMethod || 'selector';

    // Passive: user navigates manually, no automation
    if (method === 'passive') {
      return 'passive';
    }

    // CSS selector click
    if (method === 'selector' && config.nextButtonSelector) {
      const btn = document.querySelector(config.nextButtonSelector);
      if (btn) {
        btn.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
        return 'click';
      }
    }

    // Keyboard: ArrowRight (default for Kindle)
    if (method === 'key-right') {
      document.dispatchEvent(new KeyboardEvent('keydown', {
        key: 'ArrowRight', keyCode: 39, which: 39,
        bubbles: true, cancelable: true
      }));
      return 'key';
    }

    // Keyboard: Space
    if (method === 'key-space') {
      document.dispatchEvent(new KeyboardEvent('keydown', {
        key: ' ', keyCode: 32, which: 32,
        bubbles: true, cancelable: true
      }));
      return 'key';
    }

    // Area click: right 75% of viewport
    if (method === 'area-click') {
      const el = document.elementFromPoint(window.innerWidth * 0.75, window.innerHeight / 2);
      if (el) {
        el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
        return 'area';
      }
    }

    return null;
  }

  // ─── Screenshot Helpers ───────────────────────────────────────────────────────

  function requestScreenshot() {
    return new Promise((resolve, reject) => {
      chrome.runtime.sendMessage({ type: 'REQUEST_SCREENSHOT' }, response => {
        if (chrome.runtime.lastError) return reject(new Error(chrome.runtime.lastError.message));
        if (response?.error) return reject(new Error(response.error));
        resolve(response?.dataUrl || null);
      });
    });
  }

  /** Simple hash of a data URL string for change detection. */
  function hashString(str) {
    let h = 0;
    for (let i = 0; i < str.length; i++) {
      h = (Math.imul(31, h) + str.charCodeAt(i)) | 0;
    }
    return h;
  }

  // ─── Auto-capture Mode ────────────────────────────────────────────────────────

  async function startAutoCapture(config) {
    autoModeConfig = config;
    autoModeActive = true;
    autoRetryCount = 0;
    turnTimeoutRetries = 0;

    // Auto-detect Percipio and force passive mode (page events don't reach the cross-origin reader)
    if (isPercipioReader() && !config.nextMethod) {
      autoModeConfig.nextMethod = 'passive';
    }

    // Auto-detect Kindle Cloud Reader and force key-right advance
    if (isKindleReader() && (!config.nextMethod || config.nextMethod === 'selector')) {
      autoModeConfig.nextMethod = 'key-right';
    }

    // Detect canvas pages by capturing first page
    const firstPageData = await captureCurrentPage();
    lastCapturedContent = pageIdentity(firstPageData);
    // Percipio: never use screenshot mode — text extraction works via executeScript
    // even if the first attempt returns empty (timing). Always use DOM observer.
    const isCanvasPage = isPercipioReader() ? false : firstPageData.needs_screenshot;

    // Submit first page
    chrome.runtime.sendMessage({ type: 'SUBMIT_PAGE', pageData: firstPageData }, response => {
      if (!autoModeActive) return;
      if (!isContextValid()) { stopAutoCapture(); return; }
      if (response?.error) {
        console.warn('[DocuFlux] Failed to submit first page:', response.error);
        stopAutoCapture();
        chrome.runtime.sendMessage({ type: 'AUTO_CAPTURE_ERROR', reason: 'submit_failed' });
        return;
      }

      const pageCount = response?.page_count || 1;
      const maxPages = config.maxPages || 100;
      if (pageCount >= maxPages) {
        stopAutoCapture();
        chrome.runtime.sendMessage({ type: 'AUTO_CAPTURE_DONE', pageCount });
        return;
      }

      if (isCanvasPage) {
        // Canvas mode: use screenshot polling
        requestScreenshot().then(dataUrl => {
          lastScreenshotHash = dataUrl ? hashString(dataUrl) : null;
          advancePage(config);
          startScreenshotPoll(pageCount, maxPages);
        }).catch(() => {
          // No screenshot capability — fall through to DOM mode
          startDomObserver();
          advancePage(config);
          armPageTurnTimeout();
        });
      } else {
        // DOM mode: use MutationObserver
        startDomObserver();
        advancePage(config);
        armPageTurnTimeout();
      }
    });

    console.log('[DocuFlux] Auto-capture started');
  }

  function startDomObserver() {
    const { element } = findContentElement();
    // Kindle/Percipio: observe document.body. Kindle replaces content elements
    // on buffer refresh; Percipio swaps srcdoc iframes at the body level.
    const target = (isKindleReader() || isPercipioReader()) ? document.body : element;
    autoModeObserver = new MutationObserver(() => {
      if (!isContextValid()) { stopAutoCapture(); return; }
      clearTimeout(debounceTimer);
      debounceTimer = setTimeout(handleMutation, AUTO_CAPTURE_DEBOUNCE);
    });
    autoModeObserver.observe(target, { childList: true, subtree: true });
  }

  function startScreenshotPoll(currentPageCount, maxPages) {
    if (!autoModeActive) return;
    clearInterval(screenshotPollInterval);
    screenshotPollInterval = setInterval(async () => {
      if (!autoModeActive || !isContextValid()) { clearInterval(screenshotPollInterval); stopAutoCapture(); return; }
      if (submitting) return;

      let dataUrl;
      try {
        dataUrl = await requestScreenshot();
      } catch (e) {
        console.warn('[DocuFlux] Screenshot failed during poll:', e.message);
        return;
      }
      if (!dataUrl) return;

      const newHash = hashString(dataUrl);
      if (newHash === lastScreenshotHash) return; // Page hasn't changed yet

      // Page changed — clear turn timeout, capture the new page
      clearTimeout(pageTurnTimer);
      lastScreenshotHash = newHash;

      const pageData = {
        url: location.href,
        title: document.title,
        text: '',
        images: [{ filename: 'screenshot.jpg', b64: dataUrl, alt: '', is_screenshot: true }],
        extraction_method: 'screenshot',
      };

      submitting = true;
      chrome.runtime.sendMessage({ type: 'SUBMIT_PAGE', pageData }, response => {
        submitting = false;
        if (!autoModeActive) return;
        if (response?.error) {
          lastScreenshotHash = null;   // not saved, so the next poll must try it again
          autoRetryCount++;
          if (autoRetryCount >= MAX_AUTO_RETRIES) {
            stopAutoCapture();
            chrome.runtime.sendMessage({ type: 'AUTO_CAPTURE_ERROR', reason: 'max_retries' });
          }
          return;
        }
        autoRetryCount = 0;
        const newCount = response?.page_count || currentPageCount + 1;
        currentPageCount = newCount;

        if (newCount >= maxPages) {
          stopAutoCapture();
          chrome.runtime.sendMessage({ type: 'AUTO_CAPTURE_DONE', pageCount: newCount });
          return;
        }

        advancePage(autoModeConfig);
        armPageTurnTimeout();
      });
    }, PAGE_TURN_POLL_MS);

    armPageTurnTimeout();
  }

  function armPageTurnTimeout() {
    if (autoModeConfig?.nextMethod === 'passive') return;
    clearTimeout(pageTurnTimer);
    const timeout = isKindleReader() ? KINDLE_PAGE_TURN_TIMEOUT_MS : PAGE_TURN_TIMEOUT_MS;
    pageTurnTimer = setTimeout(async () => {
      if (!autoModeActive || !isContextValid()) { stopAutoCapture(); return; }
      // Before giving up, check if content changed (observer may have missed it during buffer reload)
      if (isKindleReader()) {
        const { element } = findContentElement();
        const text = elementToMarkdown(element);
        if (pageIdentity({ text }) !== lastCapturedContent && text.trim().length > 50) {
          // Content changed but observer missed it — process it
          handleMutation();
          return;
        }
        // Try advancing once more in case the page stalled (limit retries)
        turnTimeoutRetries++;
        if (turnTimeoutRetries > KINDLE_MAX_TURN_RETRIES) {
          stopAutoCapture();
          chrome.runtime.sendMessage({ type: 'AUTO_CAPTURE_ERROR', reason: 'page_turn_timeout' });
          return;
        }
        advancePage(autoModeConfig);
        armPageTurnTimeout();
        return;
      }
      stopAutoCapture();
      chrome.runtime.sendMessage({ type: 'AUTO_CAPTURE_ERROR', reason: 'page_turn_timeout' });
    }, timeout);
  }

  async function handleMutation() {
    if (!autoModeActive) return;
    if (!isContextValid()) { stopAutoCapture(); return; }

    const pageData = await captureCurrentPage();
    if (!autoModeActive) return;   // stopped while reading the page
    if (submitting) {
      // Look again afterwards: this may be a page turned while the last one was being saved.
      clearTimeout(debounceTimer);
      debounceTimer = setTimeout(handleMutation, AUTO_CAPTURE_DEBOUNCE);
      return;
    }
    if (pageIdentity(pageData) === lastCapturedContent) return; // No real change

    clearTimeout(pageTurnTimer);
    submitAutoPage(pageData);
  }

  /** What makes a page a different page. Image filenames change on every capture. */
  function pageIdentity(pageData) {
    return pageData.text.replace(/img_\d+_/g, '');
  }

  function submitAutoPage(pageData) {
    submitting = true;
    chrome.runtime.sendMessage({ type: 'SUBMIT_PAGE', pageData }, response => {
      submitting = false;
      if (!autoModeActive) return;
      if (!isContextValid()) { stopAutoCapture(); return; }

      if (response?.error) {
        autoRetryCount++;
        console.warn('[DocuFlux] Failed to submit page (attempt', autoRetryCount, '):', response.error);
        if (autoRetryCount < MAX_AUTO_RETRIES) {
          debounceTimer = setTimeout(handleMutation, 1500);
        } else {
          stopAutoCapture();
          chrome.runtime.sendMessage({ type: 'AUTO_CAPTURE_ERROR', reason: 'max_retries' });
        }
        return;
      }

      autoRetryCount = 0;
      turnTimeoutRetries = 0;
      lastCapturedContent = pageIdentity(pageData);
      const pageCount = response?.page_count || 0;
      const maxPages = autoModeConfig.maxPages || 100;

      if (pageCount >= maxPages) {
        stopAutoCapture();
        chrome.runtime.sendMessage({ type: 'AUTO_CAPTURE_DONE', pageCount });
        return;
      }

      advancePage(autoModeConfig);
      armPageTurnTimeout();
    });
  }

  function stopAutoCapture() {
    autoModeActive = false;
    if (autoModeObserver) {
      autoModeObserver.disconnect();
      autoModeObserver = null;
    }
    clearTimeout(debounceTimer);
    clearTimeout(pageTurnTimer);
    clearInterval(screenshotPollInterval);
    screenshotPollInterval = null;
    console.log('[DocuFlux] Auto-capture stopped');
  }

  // ─── Message Handler ──────────────────────────────────────────────────────────

  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (message.type === 'CAPTURE_PAGE') {
      captureCurrentPage().then(sendResponse).catch(e => sendResponse({ error: e.message }));
      return true;
    }
    if (message.type === 'START_AUTO_CAPTURE') {
      startAutoCapture(message.config || {}).catch(e => {
        chrome.runtime.sendMessage({ type: 'AUTO_CAPTURE_ERROR', reason: e.message });
      });
      sendResponse({ ok: true });
    }
    if (message.type === 'STOP_AUTO_CAPTURE') {
      stopAutoCapture();
      sendResponse({ ok: true });
    }
  });

  // ─── Event Bridge (Playwright CDP integration) ────────────────────
  // Listens for a CustomEvent and responds via another CustomEvent.
  // No window globals exposed — more secure than the old DOM attribute bridge.
  window.addEventListener('docuflux-capture-request', async (e) => {
    const reqTs = e.detail?.ts;
    if (!reqTs) return;
    try {
      const result = await captureCurrentPage();
      window.dispatchEvent(new CustomEvent('docuflux-capture-response', {
        detail: {
          ts: reqTs,
          text: result.text,
          method: result.extraction_method,
          hasImages: (result.images || []).length > 0,
        }
      }));
    } catch (err) {
      window.dispatchEvent(new CustomEvent('docuflux-capture-response', {
        detail: { ts: reqTs, error: err.message }
      }));
    }
  });

  // Test exports
  if (typeof module !== 'undefined') {
    module.exports = { findContentElement, elementToMarkdown, captureImages, captureCurrentPage };
  }
})();
