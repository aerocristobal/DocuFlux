/**
 * DocuFlux Capture - Content Script
 *
 * Extracts page content and images from the DOM.
 * Supports Kindle Cloud Reader and generic article/main content.
 * For auto-capture it describes the page, turns to the next one, and lets the user point
 * out the Next button; auto-capture.js decides when to do each.
 */

(function () {
  'use strict';

  // Guard against double-initialization when dynamically injected
  if (window.__docufluxContentLoaded) return;
  window.__docufluxContentLoaded = true;

  // ─── Constants ───────────────────────────────────────────────────────────────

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
  const MIN_PAGE_TEXT = 50;             // characters — below this a page is captured as a screenshot

  // ─── Content Extraction ──────────────────────────────────────────────────────

  const textLength = el => el.innerText.trim().length;

  /**
   * The element holding the page's content. Of the candidates, start from the one with the
   * most text and take the tightest one that still holds most of it: that finds the article
   * inside <main>, but not a short teaser that merely comes first.
   */
  function findContentElement() {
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
        // Turndown has already escaped backslashes in text; doing it again would undo its escapes.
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

  /**
   * Kindle shows each page as one picture. Everything else there is menus and hidden
   * strings, so its text is never the book's. Returns null if the reader is not as expected.
   */
  function kindlePicture() {
    if (!document.querySelector('#kr-renderer')) return null;
    const img = document.querySelector('#kr-renderer .kg-full-page-img img');
    if (!img?.complete || !img.naturalWidth) throw new Error('The page is still loading. Try again in a moment.');
    return drawToDataUrl(img);
  }

  const kindleTitle = () => document.querySelector('.top-chrome__book-title')?.textContent.trim() || document.title;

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

    if (isKindleReader()) {
      const picture = kindlePicture();
      return {
        url: location.href,
        title: kindleTitle(),
        text: '',
        images: picture ? [{ filename: 'screenshot.jpg', b64: picture, alt: '', is_screenshot: true }] : [],
        extraction_method: 'kindle',
        needs_screenshot: !picture,
        skipped_image_count: 0,
      };
    }

    const { element, method } = findContentElement();
    const { images, skipped, names } = await captureImages(element);
    const text = elementToMarkdown(element, names);

    // If content is too short (canvas-rendered pages),
    // signal the background to take a tab screenshot for OCR.
    const needsScreenshot = text.trim().length < MIN_PAGE_TEXT;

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

  // ─── Describing the page (for auto-capture) ──────────────────────────────────

  /** A short stand-in for a long string, good only for telling whether it changed. */
  function digest(str) {
    let a = 0xdeadbeef;
    let b = 0x41c6ce57;
    for (let i = 0; i < str.length; i++) {
      const c = str.charCodeAt(i);
      a = Math.imul(a ^ c, 2654435761);
      b = Math.imul(b ^ c, 1597334677);
    }
    return `${str.length}:${(a >>> 0).toString(36)}${(b >>> 0).toString(36)}`;
  }

  /**
   * text is null when the page has nothing readable, so has to be looked at instead: at
   * screenshot, if the page supplies a picture of itself.
   */
  function describePage() {
    if (isKindleReader()) {
      return { url: location.href, title: kindleTitle(), text: null, screenshot: kindlePicture() };
    }
    const { element } = findContentElement();
    const text = element.innerText.trim();
    const pictures = [...element.querySelectorAll('img')].map(img => img.currentSrc || img.src);
    return {
      url: location.href,
      title: document.title,
      text: text.length >= MIN_PAGE_TEXT ? digest([text, ...pictures].join('\n')) : null,
    };
  }

  // ─── Turning pages ───────────────────────────────────────────────────────────

  const NEXT_LABEL = /^(next|continue|older)( (page|chapter|section|lesson|topic|article|post|part|step|unit)s?)?\s*[›»→>]*$|^[›»→]$/i;
  const NEXT_PREFIX = /^next\b/i;
  const PAGER = 'nav, [role="navigation"], [class*="pag" i], [class*="next" i], [rel~="next"]';
  const SLIDESHOW = '[class*="carousel" i], [class*="slide" i], [class*="swiper" i], [aria-roledescription]';

  const isVisible = el => (el.checkVisibility ? el.checkVisibility({ visibilityProperty: true }) : true);
  const isDisabled = el => el.disabled || el.getAttribute('aria-disabled') === 'true'
    || /(^|[\s_-])disabled($|\s)/i.test(el.className);
  const labels = el => [el.getAttribute('aria-label'), el.title, el.innerText]
    .map(s => (s || '').replace(/\s+/g, ' ').trim()).filter(Boolean);

  /** Another page of this site, as opposed to elsewhere, or a place on this page. */
  function isPageLink(el) {
    if (typeof el.href !== 'string' || !/^https?:$/.test(new URL(el.href).protocol)) return false;
    const url = new URL(el.href);
    return url.origin === location.origin && url.href.split('#')[0] !== location.href.split('#')[0];
  }

  /** The way to the next page: what the page declares first, then what is labelled Next. */
  function findNext() {
    const declared = [...document.querySelectorAll('link[rel~="next"], a[rel~="next"]')].find(isPageLink);
    if (declared) return declared;
    const controls = [...document.querySelectorAll('a, button, [role="button"]')]
      .filter(el => isVisible(el) && !el.closest(SLIDESHOW));
    // A link elsewhere is never the next page, whatever it says.
    const usable = controls.filter(el => !/^https?:/.test(el.href || '')
      || new URL(el.href).origin === location.origin);
    return usable.find(el => labels(el).some(s => NEXT_LABEL.test(s)))
      || usable.find(el => el.closest(PAGER) && labels(el).some(s => NEXT_PREFIX.test(s) && s.length < 150))
      || null;
  }

  function pressKey(key, keyCode) {
    const target = document.activeElement || document.body;
    for (const type of ['keydown', 'keyup']) {
      target.dispatchEvent(new KeyboardEvent(type, {
        key, code: key === ' ' ? 'Space' : key, keyCode, which: keyCode, bubbles: true, cancelable: true,
      }));
    }
  }

  /** See turnPage() in auto-capture.js for what the outcomes mean. */
  function turnPage({ method, selector }) {
    // On a book's last page Kindle offers only the way back.
    if (isKindleReader() && document.querySelector('#kr-chevron-left') && !document.querySelector('#kr-chevron-right')) {
      return { outcome: 'end' };
    }
    if (method === 'key-right') { pressKey('ArrowRight', 39); return { outcome: 'turned' }; }
    if (method === 'key-space') { pressKey(' ', 32); return { outcome: 'turned' }; }

    let el = null;
    if (method === 'next-link') el = findNext();
    if (method === 'selector' && selector) el = document.querySelector(selector);
    if (method === 'area-click') el = document.elementFromPoint(innerWidth * 0.75, innerHeight / 2);
    if (!el) return { outcome: 'none' };
    if (isDisabled(el)) return { outcome: 'end' };
    if (method === 'next-link' && isPageLink(el)) return { outcome: 'link', url: el.href };
    setTimeout(() => el.click());    // after replying: the click may unload this page
    return { outcome: 'turned' };
  }

  // ─── Choosing the Next button by hand ────────────────────────────────────────

  /** A selector for el that should also find its counterpart on the following pages. */
  function selectorFor(el) {
    const tag = el.tagName.toLowerCase();
    const unique = s => document.querySelectorAll(s).length === 1;
    const candidates = [];
    if (el.id && !/\d{2,}/.test(el.id)) candidates.push(`#${CSS.escape(el.id)}`);
    for (const name of ['data-testid', 'aria-label', 'rel', 'title', 'name']) {
      const value = el.getAttribute(name);
      if (value) candidates.push(`${tag}[${name}="${CSS.escape(value)}"]`);
    }
    for (const c of el.classList) candidates.push(`${tag}.${CSS.escape(c)}`);
    const found = candidates.find(unique);
    if (found) return found;

    const path = [];
    for (let node = el; node && node !== document.body; node = node.parentElement) {
      const same = [...node.parentElement.children].filter(n => n.tagName === node.tagName);
      path.unshift(`${node.tagName.toLowerCase()}:nth-of-type(${same.indexOf(node) + 1})`);
    }
    return `body > ${path.join(' > ')}`;
  }

  let endPicking = null;

  function pickNextButton() {
    endPicking?.();
    const box = document.createElement('div');
    box.style.cssText = 'position:fixed;z-index:2147483647;pointer-events:none;border:3px solid #2547d0;'
      + 'border-radius:4px;background:rgba(37,71,208,.15);display:none';
    const hint = document.createElement('div');
    hint.setAttribute('role', 'status');
    hint.textContent = 'Click the button that turns to the next page. Press Esc to cancel.';
    hint.style.cssText = 'position:fixed;z-index:2147483647;top:12px;left:50%;transform:translateX(-50%);'
      + 'pointer-events:none;padding:10px 16px;border-radius:6px;background:#16213e;color:#fff;font:14px system-ui';
    document.documentElement.append(box, hint);

    const target = e => e.target.closest?.('a, button, [role="button"], input') || e.target;
    const move = e => {
      const r = target(e).getBoundingClientRect();
      Object.assign(box.style, {
        display: 'block', left: `${r.left}px`, top: `${r.top}px`, width: `${r.width}px`, height: `${r.height}px`,
      });
    };
    const swallow = e => { e.preventDefault(); e.stopImmediatePropagation(); };
    const click = e => {
      swallow(e);
      const selector = selectorFor(target(e));
      endPicking();
      chrome.runtime.sendMessage({ type: 'NEXT_BUTTON_PICKED', selector });
    };
    const key = e => { if (e.key === 'Escape') { swallow(e); endPicking(); } };
    const listeners = { mousemove: move, mousedown: swallow, mouseup: swallow, click, keydown: key };
    for (const [type, fn] of Object.entries(listeners)) addEventListener(type, fn, true);
    endPicking = () => {
      for (const [type, fn] of Object.entries(listeners)) removeEventListener(type, fn, true);
      box.remove();
      hint.remove();
      endPicking = null;
    };
  }

  // ─── Message Handler ──────────────────────────────────────────────────────────

  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (message.type === 'CAPTURE_PAGE') {
      captureCurrentPage().then(sendResponse).catch(e => sendResponse({ error: e.message }));
      return true;
    }
    if (message.type === 'DESCRIBE_PAGE') {
      try { sendResponse(describePage()); } catch (e) { sendResponse({ error: e.message }); }
    }
    if (message.type === 'TURN_PAGE') sendResponse(turnPage(message));
    if (message.type === 'FIND_NEXT') {
      const next = findNext();
      sendResponse({ label: next && !isDisabled(next) ? labels(next)[0]?.slice(0, 60) || 'Next' : null });
    }
    if (message.type === 'PICK_NEXT_BUTTON') { pickNextButton(); sendResponse({ ok: true }); }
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
    module.exports = {
      findContentElement, elementToMarkdown, captureImages, captureCurrentPage, describePage, turnPage, selectorFor,
    };
  }
})();
