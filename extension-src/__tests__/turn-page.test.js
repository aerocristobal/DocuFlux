import { describe, it, expect, beforeEach } from 'vitest';

require('./helpers/chrome-mock');
if (!('innerText' in HTMLElement.prototype)) {
  // Like a browser's, this keeps the text of separate blocks apart.
  Object.defineProperty(HTMLElement.prototype, 'innerText', {
    get() {
      const walker = document.createTreeWalker(this, NodeFilter.SHOW_TEXT);
      const found = [];
      while (walker.nextNode()) found.push(walker.currentNode.data);
      return found.join('\n');
    },
  });
}
globalThis.CSS ??= { escape: s => s.replace(/([^\w-])/g, '\\$1') };
const { turnPage, describePage, selectorFor } = require('../content.js');

const next = html => {
  document.head.innerHTML = '';
  document.body.innerHTML = html;
  const { outcome, url } = turnPage({ method: 'next-link' });
  return url ? url.replace(location.origin, '') : outcome;
};

describe('finding the next page', () => {
  it.each([
    ['rel=next', '<a href="/9">Next</a><a rel="next" href="/2">More</a>', '/2'],
    ['a plain Next link', '<a href="/2">Next</a>', '/2'],
    ['an arrow', '<nav><a href="/0">‹</a><a href="/2">Next →</a></nav>', '/2'],
    ['a named next chapter', '<nav><a href="/0">Previous: One</a><a href="/2">Next: Installing it</a></nav>', '/2'],
    ['a documentation pager', '<a class="pagination-nav__link pagination-nav__link--next" href="/2"><div>Next</div><div>Installation »</div></a>', '/2'],
    ['an aria-label', '<a aria-label="Next page" href="/2"><svg></svg></a>', '/2'],
    ['a button', '<button>Next</button>', 'turned'],
    ['a disabled button', '<button disabled>Next</button>', 'end'],
    ['a link marked disabled', '<a class="btn is-disabled" href="/2">Next</a>', 'end'],
    ['no next page', '<a href="/1">Previous</a>', 'none'],
    ['an article about what is next', '<p><a href="/z">Next generation of phones</a></p>', 'none'],
    ['a slideshow', '<div class="carousel"><button>Next</button></div>', 'none'],
    ['a link to another site', '<a rel="next" href="https://ads.test/2">Next</a>', 'none'],
  ])('%s', (_name, html, expected) => expect(next(html)).toBe(expected));

  it('reads link elements in the head', () => {
    document.head.innerHTML = '<link rel="next" href="/2">';
    document.body.innerHTML = '<a href="/9">Next</a>';
    expect(turnPage({ method: 'next-link' }).url).toBe(`${location.origin}/2`);
  });
});

describe('the other ways to turn', () => {
  beforeEach(() => { document.body.innerHTML = '<button id="go">Go</button>'; });

  it('presses keys that reach the document', () => {
    const keys = [];
    document.addEventListener('keydown', e => keys.push(e.key));
    turnPage({ method: 'key-right' });
    turnPage({ method: 'key-space' });
    expect(keys).toEqual(['ArrowRight', ' ']);
  });

  it('clicks the chosen button after replying', async () => {
    let clicks = 0;
    document.querySelector('#go').onclick = () => clicks++;
    expect(turnPage({ method: 'selector', selector: '#go' })).toEqual({ outcome: 'turned' });
    expect(clicks).toBe(0);
    await new Promise(r => setTimeout(r, 5));
    expect(clicks).toBe(1);
    expect(turnPage({ method: 'selector', selector: '#gone' })).toEqual({ outcome: 'none' });
  });
});

describe('describePage', () => {
  it('changes with the text and the pictures, and is null without readable text', () => {
    document.body.innerHTML = `<article>${'x'.repeat(200)}<img src="/a.png"></article>`;
    const first = describePage().text;
    expect(describePage().text).toBe(first);
    document.querySelector('img').src = '/b.png';
    expect(describePage().text).not.toBe(first);
    document.body.innerHTML = '<canvas></canvas>';
    expect(describePage().text).toBe(null);
  });
});

describe('selectorFor', () => {
  it.each([
    ['<button id="next">x</button>', '#next'],
    ['<button id="ember1234" aria-label="Next page">x</button>', 'button[aria-label="Next\\ page"]'],
    ['<button class="btn fwd">x</button><button class="btn">y</button>', 'button.fwd'],
    ['<div><button>x</button></div><button>y</button>', 'body > div:nth-of-type(1) > button:nth-of-type(1)'],
  ])('%s', (html, expected) => {
    document.body.innerHTML = html;
    const el = document.querySelector('button');
    expect(selectorFor(el)).toBe(expected);
    expect(document.querySelector(selectorFor(el))).toBe(el);
  });
});
