import { describe, it, expect, beforeEach, vi } from 'vitest';

// The real libraries, as content.js finds them in the page
globalThis.DOMPurify = require('dompurify')(window);
globalThis.TurndownService = require('turndown');

// jsdom doesn't support innerText — polyfill it as textContent for testing
if (!('innerText' in HTMLElement.prototype)) {
  Object.defineProperty(HTMLElement.prototype, 'innerText', {
    get() { return this.textContent; },
    set(v) { this.textContent = v; },
  });
}

// Mock chrome APIs
require('./helpers/chrome-mock');

// content.js is an IIFE — require it to run, then access exports via module.exports
const content = require('../content.js');

describe('findContentElement', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('returns body when no semantic elements are found', () => {
    document.body.innerHTML = '<div>Short text</div>';
    const result = content.findContentElement();
    expect(result.element).toBe(document.body);
    expect(result.method).toBe('body');
  });

  it('finds an article element with sufficient text', () => {
    document.body.innerHTML = `<article>${'x'.repeat(200)}</article>`;
    const result = content.findContentElement();
    expect(result.element.tagName).toBe('ARTICLE');
    expect(result.method).toBe('generic');
  });

  it('finds a main element with sufficient text', () => {
    document.body.innerHTML = `<main>${'x'.repeat(200)}</main>`;
    const result = content.findContentElement();
    expect(result.element.tagName).toBe('MAIN');
    expect(result.method).toBe('generic');
  });

  it('prefers the main content to a teaser that comes first', () => {
    document.body.innerHTML = `<article id="teaser">${'t'.repeat(150)}</article><main>${'x'.repeat(5000)}</main>`;
    expect(content.findContentElement().element.tagName).toBe('MAIN');
  });

  it('takes the article rather than the page furniture around it', () => {
    document.body.innerHTML = `<main><nav>${'n'.repeat(200)}</nav><article>${'x'.repeat(5000)}</article></main>`;
    expect(content.findContentElement().element.tagName).toBe('ARTICLE');
  });

  it('keeps every article when a page is a list of them', () => {
    document.body.innerHTML = `<main>${`<article>${'x'.repeat(500)}</article>`.repeat(5)}</main>`;
    expect(content.findContentElement().element.tagName).toBe('MAIN');
  });

  it('skips generic elements with too little text', () => {
    document.body.innerHTML = '<article>short</article>';
    const result = content.findContentElement();
    expect(result.method).toBe('body');
  });
});

describe('Kindle', () => {
  // As served in December 2026: the page is a picture, among menus and hidden test strings.
  const reader = inside => `<div id="kr-renderer"><div class="kg-full-page-img">${inside}</div></div>
    <p>Kindle Library</p><p>Page i of 228</p>${'<p>Test: .nav-sprite-v1</p>'.repeat(10)}`;
  const at = (host, run) => {
    vi.stubGlobal('location', { hostname: host, href: `https://${host}/?asin=B0` });
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({ fillRect() {}, drawImage() {} });
    vi.spyOn(HTMLCanvasElement.prototype, 'toDataURL').mockReturnValue('data:image/jpeg;base64,PAGE');
    return Promise.resolve(run()).finally(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });
  };
  const showPage = (width = 2530) => {
    document.body.innerHTML = reader('<img>');
    const img = document.querySelector('img');
    Object.defineProperty(img, 'complete', { value: width > 0 });
    Object.defineProperty(img, 'naturalWidth', { value: width });
  };

  it('captures the picture of the page and none of the text around it', () => at('read.amazon.com', async () => {
    showPage();
    expect(await content.captureCurrentPage()).toMatchObject({
      text: '', needs_screenshot: false,
      images: [{ filename: 'screenshot.jpg', b64: 'data:image/jpeg;base64,PAGE', is_screenshot: true }],
    });
    expect(content.describePage()).toMatchObject({ text: null, screenshot: 'data:image/jpeg;base64,PAGE' });
  }));

  it('names the page after the book', () => at('read.amazon.com', async () => {
    showPage();
    expect(content.describePage().title).toBe(document.title);
    document.body.insertAdjacentHTML('beforeend', '<ion-title class="top-chrome__book-title"> My Book </ion-title>');
    expect(content.describePage().title).toBe('My Book');
    expect((await content.captureCurrentPage()).title).toBe('My Book');
  }));

  it('knows the last page by its having only a Previous arrow', () => at('read.amazon.com', () => {
    const turn = arrows => {
      document.body.innerHTML = arrows.map(a => `<button id="kr-chevron-${a}"></button>`).join('');
      return content.turnPage({ method: 'key-right' }).outcome;
    };
    expect(turn(['left'])).toBe('end');
    expect(turn(['left', 'right'])).toBe('turned');
    expect(turn(['right'])).toBe('turned');
    expect(turn([])).toBe('turned');       // the arrows may just be hidden
  }));

  it('does not take a page that is still loading', () => at('read.amazon.co.uk', async () => {
    for (const html of [() => showPage(0), () => { document.body.innerHTML = reader(''); }]) {
      html();
      await expect(content.captureCurrentPage()).rejects.toThrow(/still loading/);
      expect(() => content.describePage()).toThrow(/still loading/);
    }
  }));

  it('asks for a screenshot if the reader has changed, never using the text', () => at('read.amazon.com', async () => {
    document.body.innerHTML = '<p>Kindle Library, and many more words than a page of pictures has</p>';
    expect(await content.captureCurrentPage()).toMatchObject({ text: '', images: [], needs_screenshot: true });
    expect(content.describePage().text).toBe(null);
  }));
});

describe('elementToMarkdown', () => {
  it('converts headings to markdown', () => {
    const div = document.createElement('div');
    div.innerHTML = '<h1>Title</h1><h2>Subtitle</h2>';
    const md = content.elementToMarkdown(div);
    expect(md).toContain('# Title');
    expect(md).toContain('## Subtitle');
  });

  it('converts bold and italic', () => {
    const div = document.createElement('div');
    div.innerHTML = '<p><strong>bold</strong> and <em>italic</em></p>';
    const md = content.elementToMarkdown(div);
    expect(md).toContain('**bold**');
    expect(md).toContain('_italic_');
  });

  it('converts links to markdown format', () => {
    const div = document.createElement('div');
    div.innerHTML = '<a href="https://example.com">click</a>';
    const md = content.elementToMarkdown(div);
    expect(md).toContain('[click](https://example.com/)');
  });

  it('converts lists to markdown', () => {
    const div = document.createElement('div');
    div.innerHTML = '<ul><li>one</li><li>two</li></ul>';
    const md = content.elementToMarkdown(div);
    expect(md).toMatch(/^-\s+one$/m);
    expect(md).toMatch(/^-\s+two$/m);
  });

  it('converts code elements', () => {
    const div = document.createElement('div');
    div.innerHTML = '<code>const x = 1</code>';
    const md = content.elementToMarkdown(div);
    expect(md).toContain('`const x = 1`');
  });

  it('handles empty elements', () => {
    const div = document.createElement('div');
    div.innerHTML = '';
    const md = content.elementToMarkdown(div);
    expect(md).toBe('');
  });

  it('normalises excessive newlines', () => {
    const div = document.createElement('div');
    div.innerHTML = '<p>one</p><p></p><p></p><p></p><p>two</p>';
    const md = content.elementToMarkdown(div);
    // Should not have more than 2 consecutive newlines
    expect(md).not.toMatch(/\n{3,}/);
  });

  const md = html => {
    const div = document.createElement('div');
    div.innerHTML = html;
    return content.elementToMarkdown(div);
  };

  it('fences code blocks, with or without an inner code element', () => {
    expect(md('<pre><code class="language-js">a()\n  b()</code></pre>')).toBe('```js\na()\n  b()\n```');
    expect(md('<pre>a()\n  <b>b()</b></pre>')).toBe('```\na()\n  b()\n```');
  });

  it('converts tables, escaping pipes and joining lines in cells', () => {
    expect(md('<table><tr><th>A</th><th>B</th></tr><tr><td>1|2</td><td><p>x</p><p><b>y</b></p></td></tr></table>'))
      .toBe('| A | B |\n| --- | --- |\n| 1\\|2 | x **y** |');
  });

  it('escapes backslashes in table cells only once', () => {
    expect(md('<table><tr><th>A</th><th>B</th></tr><tr><td>a\\b|c *x*</td><td><code>a\\|b</code></td></tr></table>'))
      .toBe('| A | B |\n| --- | --- |\n| a\\\\b\\|c \\*x\\* | `a\\\\|b` |');
  });

  it('keeps the content of a table used for layout', () => {
    const out = md('<table><tr><td><h2>Heading</h2><p>Body</p></td></tr></table>');
    expect(out).toContain('## Heading');
    expect(out).toContain('Body');
    expect(out).not.toContain('|');
  });

  it('nests and numbers lists', () => {
    const out = md('<ol><li>one<ul><li>inner</li></ul></li><li>two</li></ol>');
    expect(out).toMatch(/^1\.\s+one\n\s+-\s+inner\n2\.\s+two$/);
  });

  it('keeps bold intact after a line break', () => {
    expect(md('<p>a<br><strong>b</strong></p>')).toMatch(/^a\s*\n\*\*b\*\*$/);
  });

  it('makes links absolute and drops scripts', () => {
    expect(md('<a href="/x">l</a><script>evil()</script>')).toBe(`[l](${location.origin}/x)`);
    expect(md('<a href="javascript:evil()">l</a>')).not.toContain('javascript');
  });

  it('puts a captured image where it was on the page', () => {
    const div = document.createElement('div');
    div.innerHTML = '<p>before</p><img alt="Fig" src="blob:x"><p>after</p><img src="data:image/png;base64,AA==">';
    const names = new Map([[div.querySelector('img'), 'img_1_0.jpg']]);
    expect(content.elementToMarkdown(div, names)).toBe('before\n\n![Fig](img_1_0.jpg)\n\nafter');
  });
});

describe('captureImages', () => {
  const image = src => {
    const img = document.createElement('img');
    img.src = src;
    Object.defineProperty(img, 'naturalWidth', { value: 100 });
    Object.defineProperty(img, 'naturalHeight', { value: 100 });
    return img;
  };

  it('asks the background for images the page may not read, and counts the rest', async () => {
    const div = document.createElement('div');
    div.append(image('https://cdn.test/ok.png'), image('https://cdn.test/no.png'));
    HTMLCanvasElement.prototype.getContext = () => { throw new Error('tainted'); };
    chrome.runtime.sendMessage = async m => ({ dataUrl: m.url.includes('ok') ? 'data:image/png;base64,AA==' : null });
    const { images, skipped, names } = await content.captureImages(div);
    expect(skipped).toBe(1);
    expect(images).toHaveLength(1);
    expect(images[0].filename).toMatch(/^img_\d+_0\.png$/);
    expect(names.get(div.firstChild)).toBe(images[0].filename);
  });
});
