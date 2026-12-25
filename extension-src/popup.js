/**
 * DocuFlux Capture - Popup Controller
 */

'use strict';

// ─── State ───────────────────────────────────────────────────────────────────

const ASSEMBLY_POLL_MS = 2000;
let pollTimer = null;

// ─── DOM References ───────────────────────────────────────────────────────────

const $ = id => document.getElementById(id);

const els = {
  serverUrl: $('server-url'),
  serverUrlDisplay: $('server-url-display'),
  saveConfig: $('save-config'),
  sessionTitle: $('session-title'),
  targetFormat: $('target-format'),
  forceOcr: $('force-ocr'),
  startCaptureBtn: $('start-capture-btn'),
  capturePageBtn: $('capture-page-btn'),
  toggleAutoBtn: $('toggle-auto-btn'),
  autoSettings: $('auto-settings'),
  nextMethod: $('next-method'),
  nextSelector: $('next-selector'),
  maxPages: $('max-pages'),
  pauseBtn: $('pause-btn'),
  endBtn: $('end-btn'),
  resumeBtn: $('resume-btn'),
  endBtnPaused: $('end-btn-paused'),
  sessionTitleDisplay: $('session-title-display'),
  pageCount: $('page-count'),
  pausedTitleDisplay: $('paused-title-display'),
  pausedPageCount: $('paused-page-count'),
  captureToggle: $('capture-toggle'),
  progressLabel: $('progress-label'),
  progressFill: $('progress-fill'),
  progressDetail: $('progress-detail'),
  downloadLink: $('download-link'),
  newCaptureBtn: $('new-capture-btn'),
  retryBtn: $('retry-btn'),
  skipWaitingBtn: $('skip-waiting-btn'),
  cancelAssemblyBtn: $('cancel-assembly-btn'),
  statusMsg: $('status-msg'),
  serverStatusDot: $('server-status-dot'),
};

// ─── Server URL Validation ────────────────────────────────────────────────────

function isLocalhostUrl(url) {
  try {
    const hostname = new URL(url).hostname;
    return hostname === 'localhost' || hostname === '127.0.0.1';
  } catch { return false; }
}

function validateServerUrl(raw) {
  let url;
  try { url = new URL(raw); } catch {
    return { valid: false, error: 'Invalid URL format' };
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    return { valid: false, error: 'URL must use http or https' };
  }
  if (url.protocol === 'http:' && !isLocalhostUrl(raw)) {
    return { valid: false, error: 'HTTPS required for remote servers (HTTP allowed only for localhost)' };
  }
  return { valid: true, url: url.origin };
}

function updateServerStatusDot(serverUrl) {
  const dot = els.serverStatusDot;
  if (!dot) return;
  try {
    const url = new URL(serverUrl);
    if (url.protocol === 'https:') {
      dot.className = 'status-dot secure';
    } else if (isLocalhostUrl(serverUrl)) {
      dot.className = 'status-dot local';
    } else {
      dot.className = 'status-dot';
    }
  } catch {
    dot.className = 'status-dot';
  }
}

// ─── UI Helpers ───────────────────────────────────────────────────────────────

const SECTIONS = ['no-session-section', 'active-section', 'paused-section', 'progress-section', 'result-section'];

function showSection(id) {
  SECTIONS.forEach(s => $(s).classList.toggle('hidden', s !== id));
  updateToggleChip(id);
}

function updateToggleChip(section) {
  const toggle = els.captureToggle;
  if (section === 'active-section') {
    toggle.textContent = '\u25CF Capture ON';
    toggle.className = 'capture-toggle on';
  } else if (section === 'paused-section') {
    toggle.textContent = '\u25CF Capture ON \u00B7 PAUSED';
    toggle.className = 'capture-toggle paused';
  } else {
    toggle.textContent = '\u25CF Capture OFF';
    toggle.className = 'capture-toggle off';
  }
}

function showStatus(msg, type = 'info', keep = false) {
  els.statusMsg.textContent = msg;
  els.statusMsg.className = `status-msg status-${type}`;
  clearTimeout(showStatus._timer);
  if (!keep) showStatus._timer = setTimeout(() => els.statusMsg.classList.add('hidden'), 4000);
}

function setProgress(pct, detail = '') {
  els.progressFill.style.width = `${pct}%`;
  els.progressDetail.textContent = detail;
}

// ─── Background Communication ─────────────────────────────────────────────────

function bg(type, data = {}, retries = 2) {
  return new Promise((resolve, reject) => {
    chrome.runtime.sendMessage({ type, ...data }, response => {
      const err = chrome.runtime.lastError;
      if (err) {
        // Background event page may not be ready yet — retry once
        if (retries > 0 && err.message && err.message.includes('Receiving end does not exist')) {
          setTimeout(() => bg(type, data, retries - 1).then(resolve).catch(reject), 150);
        } else {
          reject(new Error(err.message));
        }
        return;
      }
      if (response?.error) return reject(new Error(response.error));
      resolve(response);
    });
  });
}

function getActiveTab() {
  return new Promise((resolve, reject) => {
    chrome.tabs.query({ active: true, currentWindow: true }, tabs => {
      if (chrome.runtime.lastError) return reject(new Error(chrome.runtime.lastError.message));
      if (!tabs || !tabs[0]) return reject(new Error('No active tab found'));
      resolve(tabs[0]);
    });
  });
}

// ─── Init ─────────────────────────────────────────────────────────────────────

function saveAutoCaptureSettings() {
  const settings = {
    nextMethod: els.nextMethod.value,
    nextSelector: els.nextSelector.value,
    maxPages: els.maxPages.value,
  };
  return new Promise(resolve => chrome.storage.local.set({ autoCaptureSettings: settings }, resolve));
}

function restoreAutoCaptureSettings() {
  return new Promise(resolve => {
    chrome.storage.local.get('autoCaptureSettings', result => {
      const s = result?.autoCaptureSettings;
      if (!s) return resolve();
      if (s.nextMethod) els.nextMethod.value = s.nextMethod;
      if (s.nextSelector) els.nextSelector.value = s.nextSelector;
      if (s.maxPages) els.maxPages.value = s.maxPages;
      resolve();
    });
  });
}

async function detectSiteRecommendations(tabUrl) {
  if (!tabUrl) return;
  try {
    const hostname = new URL(tabUrl).hostname;
    if (hostname === 'read.amazon.com') {
      // Only set default if user hasn't saved a preference
      if (els.nextMethod.value === 'selector') els.nextMethod.value = 'key-right';
      showStatus('Kindle detected: using Arrow Right for page advance', 'info');
    } else if (hostname.endsWith('.percipio.com')) {
      if (els.nextMethod.value === 'selector') els.nextMethod.value = 'passive';

      // Check if we have host permissions for cross-origin frame access
      const hasPerms = await new Promise(resolve => {
        chrome.permissions.contains({ origins: ['https://cdn2.percipio.com/*'] }, resolve);
      });
      if (!hasPerms) {
        showStatus('Percipio: grant "On all sites" access (click Grant below)', 'error');
        // Insert a one-time grant button after the status message
        const btn = document.createElement('button');
        btn.textContent = 'Grant Site Access';
        btn.className = 'btn-secondary';
        btn.style.marginTop = '6px';
        btn.addEventListener('click', async () => {
          const granted = await new Promise(resolve => {
            chrome.permissions.request({ origins: ['<all_urls>'] }, resolve);
          });
          if (granted) {
            btn.remove();
            showStatus('Permissions granted! Reload the Percipio page, then capture.', 'success');
          } else {
            showStatus('Permission denied. Right-click extension icon → "On all sites"', 'error');
          }
        });
        els.statusMsg.after(btn);
      } else {
        showStatus('Percipio detected: Passive mode (or use Playwright CDP for auto-capture)', 'info');
      }
    }
  } catch { /* not a web page */ }
}

/**
 * Publish this browser's capture identity to the DocuFlux page, when that page is the
 * active tab.
 *
 * GET /api/captures is scoped to the caller's identity. The extension is identified by
 * its X-Client-ID header, but the web UI is a different caller with only a Flask session,
 * so it cannot see extension-created captures unless it sends the same client id. Writing
 * it into the page's localStorage lets main.js do that.
 *
 * Uses the activeTab permission, which is granted for the current tab when the user opens
 * the popup — no extra host permission is needed, and nothing is written to any other origin.
 */
async function publishClientIdToDocuFlux(tab, serverUrl, clientId) {
  if (!tab?.id || !tab.url || !clientId) return;
  try {
    if (new URL(tab.url).origin !== new URL(serverUrl).origin) return;
  } catch {
    return;
  }
  try {
    await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: id => { try { localStorage.setItem('docuflux_client_id', id); } catch { /* storage blocked */ } },
      args: [clientId],
    });
  } catch { /* page not scriptable; the UI simply falls back to session-scoped captures */ }
}

async function init() {
  const config = await bg('GET_CONFIG');
  els.serverUrl.value = config.serverUrl;
  els.serverUrlDisplay.textContent = config.serverUrl.replace(/^https?:\/\//, '');
  updateServerStatusDot(config.serverUrl);

  const tab = await getActiveTab().catch(() => null);
  await publishClientIdToDocuFlux(tab, config.serverUrl, config.clientId);
  // Apply site-specific defaults first, then restore saved settings on top
  await detectSiteRecommendations(tab?.url);
  await restoreAutoCaptureSettings();

  render(await bg('GET_SESSION'));
}

// ─── Rendering ────────────────────────────────────────────────────────────────

const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

/** Draw the popup from the session the background holds; nothing here keeps its own copy. */
function render(session) {
  clearTimeout(pollTimer);
  if (!session) return showSection('no-session-section');

  const waiting = session.pending ? ` \u00B7 ${session.pending} waiting` : '';
  const count = plural(session.pageCount, 'page') + waiting;

  if (session.status === 'active') {
    showSection('active-section');
    els.sessionTitleDisplay.textContent = session.title;
    els.pageCount.textContent = count;
    els.toggleAutoBtn.textContent = session.autoTabId ? '\u25A0 Stop auto' : '\u25B6 Auto';
  } else if (session.status === 'paused') {
    showSection('paused-section');
    els.pausedTitleDisplay.textContent = session.title;
    els.pausedPageCount.textContent = count;
  } else if (session.status === 'done') {
    els.downloadLink.href = session.downloadUrl;
    showSection('result-section');
    if (session.warning) showStatus(session.warning, 'error', true);
    return;
  } else {
    renderFinishing(session);
  }
  if (session.deliveryError) {
    showStatus(session.deliveryError.blocked
      ? `The server refused a page: ${session.deliveryError.message}`
      : `${session.deliveryError.message}. Pages are saved here and will be sent when it responds.`,
    'error', true);
  }
}

/** Everything from pressing End to having a document: finishing, assembling, failed. */
function renderFinishing(session) {
  showSection('progress-section');
  const failed = session.status === 'failed';
  const blocked = !!session.deliveryError?.blocked;
  els.retryBtn.classList.toggle('hidden', !failed && !session.deliveryError);
  els.skipWaitingBtn.classList.toggle('hidden', !(blocked && session.pending));
  els.skipWaitingBtn.textContent = `Finish without ${plural(session.pending, 'unsent page')}`;

  if (failed) {
    els.progressLabel.textContent = 'The document could not be created';
    setProgress(0, session.error);
  } else if (session.status === 'finishing') {
    els.progressLabel.textContent = session.pending
      ? `Sending ${plural(session.pending, 'remaining page')}...` : 'Finishing...';
    setProgress(0);
  } else {
    els.progressLabel.textContent = 'Assembling document...';
    setProgress(session.progress || 0, session.progressError || '');
    pollTimer = setTimeout(async () => {
      render(await bg('REFRESH_ASSEMBLY').catch(e => ({ ...session, progressError: e.message })));
    }, ASSEMBLY_POLL_MS);
  }
}

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === 'local' && changes.activeSession) render(changes.activeSession.newValue);
});

// ─── Handlers ─────────────────────────────────────────────────────────────────

els.saveConfig.addEventListener('click', async () => {
  try {
    const raw = els.serverUrl.value.trim();
    const result = validateServerUrl(raw);
    if (!result.valid) {
      showStatus(result.error, 'error');
      return;
    }

    // Confirm URL change
    const current = els.serverUrlDisplay.textContent;
    const newDisplay = raw.replace(/^https?:\/\//, '');
    if (current && current !== newDisplay) {
      if (!confirm(`Change server URL to ${raw}?`)) return;
    }

    await bg('SET_CONFIG', { serverUrl: raw });
    els.serverUrlDisplay.textContent = newDisplay;
    updateServerStatusDot(raw);
    showStatus('Server URL saved', 'success');

    // Non-blocking health check
    try {
      const resp = await fetch(raw.replace(/\/$/, '') + '/api/v1/capture/health');
      if (!resp.ok) showStatus('Server URL saved (health check returned non-OK)', 'info');
    } catch {
      showStatus('Server URL saved (could not reach server)', 'info');
    }
  } catch (e) {
    showStatus(e.message, 'error');
  }
});

els.startCaptureBtn.addEventListener('click', async () => {
  try {
    els.startCaptureBtn.disabled = true;
    const title = els.sessionTitle.value.trim() || 'Captured Document';
    const toFormat = els.targetFormat.value;
    const tab = await getActiveTab().catch(() => null);
    const sourceUrl = tab?.url || '';
    render(await bg('CREATE_SESSION', { title, toFormat, sourceUrl, forceOcr: els.forceOcr.checked }));
    showStatus('Session started', 'success');
  } catch (e) {
    showStatus(e.message, 'error');
  } finally {
    els.startCaptureBtn.disabled = false;
  }
});

els.capturePageBtn.addEventListener('click', async () => {
  try {
    els.capturePageBtn.disabled = true;
    els.capturePageBtn.textContent = 'Capturing...';

    const result = await bg('CAPTURE_TAB', { tabId: (await getActiveTab()).id });
    const skipped = result.skipped_image_count || 0;
    if (skipped > 0) {
      showStatus(`Page ${result.page_count} captured (${skipped} image${skipped !== 1 ? 's' : ''} skipped: no access to their site)`, 'info');
    } else {
      showStatus(`Page ${result.page_count} captured`, 'success');
    }
  } catch (e) {
    showStatus(e.message, 'error');
  } finally {
    els.capturePageBtn.disabled = false;
    els.capturePageBtn.textContent = 'Capture This Page';
  }
});

els.toggleAutoBtn.addEventListener('click', async () => {
  try {
    if ((await bg('GET_SESSION'))?.autoTabId) {
      render(await bg('STOP_AUTO_CAPTURE'));
      els.autoSettings.classList.add('hidden');
      showStatus('Auto-capture stopped', 'info');
      return;
    }
    els.autoSettings.classList.remove('hidden');
    const config = {
      nextMethod: els.nextMethod.value || 'selector',
      nextButtonSelector: els.nextSelector.value.trim() || null,
      maxPages: parseInt(els.maxPages.value, 10) || 100,
    };
    await saveAutoCaptureSettings();
    render(await bg('START_AUTO_CAPTURE', { tabId: (await getActiveTab()).id, config }));
    showStatus('Auto-capture started', 'success');
  } catch (e) {
    showStatus(e.message, 'error');
  }
});

/** Wire a button to a background message; the popup redraws when the session changes. */
function onClickSend(button, type, data) {
  button.addEventListener('click', async () => {
    button.disabled = true;
    els.statusMsg.classList.add('hidden');
    try {
      await bg(type, data);
      render(await bg('GET_SESSION'));
    } catch (e) {
      showStatus(e.message, 'error');
    } finally {
      button.disabled = false;
    }
  });
}

onClickSend(els.pauseBtn, 'SET_PAUSED', { paused: true });
onClickSend(els.resumeBtn, 'SET_PAUSED', { paused: false });
onClickSend(els.endBtn, 'FINISH_SESSION');
onClickSend(els.endBtnPaused, 'FINISH_SESSION');
onClickSend(els.retryBtn, 'FINISH_SESSION');
onClickSend(els.skipWaitingBtn, 'FINISH_SESSION', { skipWaiting: true });
onClickSend(els.newCaptureBtn, 'CLEAR_SESSION');
onClickSend(els.cancelAssemblyBtn, 'CLEAR_SESSION');

chrome.runtime.onMessage.addListener(message => {
  if (message.type === 'AUTO_CAPTURE_DONE') {
    showStatus(`Auto-capture complete: ${message.pageCount} pages`, 'success');
  }
  if (message.type === 'AUTO_CAPTURE_ERROR') {
    const reasons = {
      page_turn_timeout: 'Page did not turn. Check your advance method',
      max_retries: 'Pages could not be saved',
      submit_failed: 'The first page could not be saved',
    };
    showStatus(`Auto-capture stopped: ${reasons[message.reason] || message.reason}`, 'error', true);
  }
});

// ─── Start ────────────────────────────────────────────────────────────────────

init().catch(e => {
  showStatus(e.message, 'error');
  showSection('no-session-section'); // fallback so popup is never blank
});
