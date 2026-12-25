/**
 * DocuFlux Capture - How to turn pages on each kind of site
 *
 * Shared by the background script and the extension's own pages.
 */

const SITE_PROFILES = [
  {
    id: 'kindle',
    name: 'Kindle',
    matches: host => /^read\.amazon\.[a-z.]+$/.test(host),
    method: 'key-right',
    turnTimeoutMs: 15000,    // the reader reloads its buffer every hundred pages or so
  },
  {
    id: 'percipio',
    name: 'Percipio',
    matches: host => host === 'percipio.com' || host.endsWith('.percipio.com'),
    method: 'frame-next',
    turnTimeoutMs: 8000,
  },
  {
    id: 'web',
    name: null,
    matches: () => true,
    method: 'next-link',
    turnTimeoutMs: 15000,
  },
];

/** In words, what each method does. */
const TURN_METHODS = {
  'next-link': 'Follow the Next link',
  'key-right': 'Press the right arrow key',
  'key-space': 'Press the space bar',
  'area-click': 'Click the right side of the page',
  'frame-next': 'Click Next inside the reader',
  selector: 'Click the button I choose',
  manual: 'I turn the pages myself',
};

const DEFAULT_AUTO_SETTINGS = { delayMs: 800, maxPages: 500, finishWhenDone: false, selector: '' };

function siteProfile(url) {
  const host = URL.canParse(url) ? new URL(url).hostname : '';
  return SITE_PROFILES.find(p => p.matches(host));
}

/** What to use on a site: its profile, overridden by what the user last chose there. */
function autoSettingsFor(url, savedBySite = {}) {
  const host = URL.canParse(url) ? new URL(url).hostname : '';
  return { ...DEFAULT_AUTO_SETTINGS, method: siteProfile(url).method, ...savedBySite[host] };
}

/** Site access that turning pages this way needs, beyond the page now open. */
function accessNeeded(url, method, forceOcr) {
  if (siteProfile(url).id === 'percipio') return ['*://*.percipio.com/*'];
  if (method !== 'next-link' && method !== 'selector') return [];
  // Only access to every site allows screenshots once the first page has been left.
  return forceOcr ? ['<all_urls>'] : [`${new URL(url).origin}/*`];
}

if (typeof module !== 'undefined') {
  module.exports = { SITE_PROFILES, TURN_METHODS, DEFAULT_AUTO_SETTINGS, siteProfile, autoSettingsFor, accessNeeded };
}
