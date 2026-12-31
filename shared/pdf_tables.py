"""Recover table text from a PDF's text layer.

Marker can keep only the first line of a cell holding several paragraphs or
bullets. Where a table is ruled and the PDF has a text layer, the cells can be
read directly. A Markdown table is only replaced by a version that keeps its
words and either adds text or rejoins pieces of one table.
"""

from __future__ import annotations

import re
from collections import Counter

# Share of a Markdown table's words that must be in a PDF table for them to match.
MATCH_SHARE = 0.85
# A rebuilt table may lack at most this share of the words it replaces.
MAX_LOST_SHARE = 0.05
MIN_WORDS = 8    # smaller tables are too easy to match by accident
MIN_GAINED = 3   # words that must be recovered to replace a table that is whole
LONG_CELL = 40   # letters
# Recovered long cells also found in the surrounding text: at least this many and
# this share of them means part of the table was written out as text.
MIN_REPEATS = 2
REPEAT_SHARE = 0.25


def _glue(a, b):
    return a + b if a.endswith(('-', '/')) else f'{a} {b}'


def _cell(page, box):
    """One cell as Markdown, keeping paragraphs and bullet lists."""
    if box is None:
        return ''
    blocks, last = [], None  # [is bullet, text]
    # Not strict: a ruled box may reach past the edge of its page.
    for line in page.crop(box, strict=False).extract_text_lines():
        text = line['text'].strip()
        gap = last is not None and line['top'] - last['bottom'] > 0.6 * (last['bottom'] - last['top'])
        if text.startswith('•'):
            blocks.append([True, text.lstrip('• ').strip()])
        elif blocks and not gap:
            blocks[-1][1] = _glue(blocks[-1][1], text)
        else:
            blocks.append([False, text])
        last = line
    out, items = [], []
    for bullet, text in blocks + [[False, None]]:
        if bullet:
            items.append(f'<li>{text}</li>')
            continue
        if items:
            out.append('<ul> ' + ' '.join(items) + ' </ul>')
            items = []
        if text:
            out.append(text)
    return '<br><br>'.join(out).replace('|', '\\|')


def _text_lines(page, top, bottom):
    """Lines of text in a horizontal band of the page, ignoring bare page numbers."""
    if bottom - top < 1:
        return 0
    lines = page.crop((0, top, page.width, bottom), strict=False).extract_text_lines()
    return sum(not line['text'].strip().isdigit() for line in lines)


def read_tables(pdf_path):
    """Ruled tables as lists of rows, joining those that run across pages.

    A table continues the previous one when nothing but the running header
    lies between them and it has the same columns.
    """
    import pdfplumber
    tables, open_end = [], None  # open_end: page whose last table reaches its end
    with pdfplumber.open(pdf_path) as pdf:
        for number, page in enumerate(pdf.pages):
            found = sorted(page.find_tables(), key=lambda t: t.bbox[1])
            for index, table in enumerate(found):
                rows = [[_cell(page, box) for box in row.cells] for row in table.rows]
                if len(rows) < 2 or len(rows[0]) < 2:
                    open_end = None
                    continue
                if (index == 0 and open_end == number - 1 and len(rows[0]) == len(tables[-1][0])
                        and _text_lines(page, 0, table.bbox[1]) <= 1):
                    repeated = _words(' '.join(rows[0])) == _words(' '.join(tables[-1][0]))
                    tables[-1].extend(rows[1:] if repeated else rows)
                else:
                    tables.append(rows)
                last = index == len(found) - 1
                open_end = number if last and not _text_lines(page, table.bbox[3], page.height) else None
            if not found:
                open_end = None
            page.close()  # frees the page's parsed objects
    return tables


def _words(text):
    text = re.sub(r'</?[a-zA-Z][^<>]*>|\]\([^)]*\)', ' ', text)
    return Counter(re.findall(r'\w+', text.lower()))


def _letters(text):
    return re.sub(r'[\W_]+', '', re.sub(r'</?[a-zA-Z][^<>]*>', '', text)).lower()


def _render(rows):
    header = [c.replace('<br><br>', ' ') for c in rows[0]]
    return ['| ' + ' | '.join(r) + ' |' for r in [header, ['---'] * len(header)] + rows[1:]]


def _table_blocks(lines):
    blocks, start = [], None
    for n, line in enumerate(lines + ['']):
        if line.startswith('|'):
            start = n if start is None else start
        elif start is not None:
            blocks.append((start, n))
            start = None
    return blocks


def recover_tables(markdown, tables):
    """Replace damaged or split Markdown tables with those read from the PDF.

    tables comes from read_tables(). Returns (markdown, number replaced).
    """
    lines = markdown.split('\n')
    bags = [_words(' '.join(c for row in t for c in row)) for t in tables]

    runs, last = [], 0  # [table index, first line, end line, blocks]
    for start, end in _table_blocks(lines):
        words = _words('\n'.join(lines[start:end]))
        total = sum(words.values())
        if total < MIN_WORDS:
            continue
        shares = [sum((words & bag).values()) / total for bag in bags]
        best = max(shares, default=0)
        if best < MATCH_SHARE:
            continue
        # Alike tables (a repeated template) are taken in document order.
        matches = [i for i, share in enumerate(shares) if share == best]
        index = last = next((i for i in matches if i >= last), matches[0])
        if runs and runs[-1][0] == index and not any(line.strip() for line in lines[runs[-1][2]:start]):
            runs[-1][2], runs[-1][3] = end, runs[-1][3] + 1
        else:
            runs.append([index, start, end, 1])

    used = Counter(index for index, *_ in runs)
    replaced = 0
    for index, start, end, blocks in reversed(runs):
        if used[index] > 1:
            continue
        old = '\n'.join(lines[start:end])
        words, bag = _words(old), bags[index]
        header = _words(' '.join(tables[index][0]))  # pieces each repeat it
        lost = sum(count for word, count in (words - bag).items() if word not in header)
        if lost > MAX_LOST_SHARE * sum(words.values()):
            continue
        if blocks == 1 and sum((bag - words).values()) < MIN_GAINED:
            continue
        # Part of the table may have come out as ordinary text; replacing the rest
        # with the whole would print that part twice. Other tables are not looked at,
        # as similar tables legitimately share cells.
        prose = _letters('\n'.join(l for l in lines[:start] + lines[end:] if not l.startswith('|')))
        had = _letters(old)
        recovered = [text for row in tables[index] for text in map(_letters, row)
                     if len(text) >= LONG_CELL and text not in had]
        repeats = sum(text in prose for text in recovered)
        if repeats >= MIN_REPEATS and repeats >= REPEAT_SHARE * len(recovered):
            continue
        lines[start:end] = _render(tables[index])
        replaced += 1
    return '\n'.join(lines), replaced
