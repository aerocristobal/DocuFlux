"""Join the Markdown of page batches and repair what the batch boundaries broke.

A long PDF is converted a batch of pages at a time, so Marker never sees both
sides of a boundary: a table, paragraph or code block running across it comes
out in two pieces, and heading levels are ranked within each batch separately.
"""

from __future__ import annotations

import re

from table_postprocess import _split_row
from quality import _TABLE_SEP_RE

_UNESCAPED_PIPE = re.compile(r'(?<!\\)\|')
_HEADING = re.compile(r'^(#{1,6})(\s+)(.*)$')
_CONTINUED = re.compile(r'\b(continued|cont\.|cont’d|cont\'d)', re.I)
_NOT_PROSE = re.compile(r'^(#|\||>|[-*+]\s|\d+[.)]\s|```|!\[|<)')
# What a link jumps to; it says nothing about what kind of block it starts.
_ANCHORS = re.compile(r'^(?:<span id="page-[^"]*"></span>)*')
# The text of a link may hold brackets: escaped ones, or one nested pair.
_INTERNAL_LINK = re.compile(
    r'\[((?:\\.|[^\[\]\\]|\[(?:\\.|[^\[\]\\])*\])*)\]\(#(page-[^)\s]*)\)')
# Marker writes the links inside table cells as HTML.
_INTERNAL_HTML_LINK = re.compile(r'<a href=["\']#(page-[^"\']*)["\']>(.*?)</a>', re.S)


def _cells(row):
    # table_postprocess splits on every pipe; an escaped one belongs to its cell.
    return [c.replace('\0', '\\|') for c in _split_row(row.replace('\\|', '\0'))]


def _is_table(lines):
    return (len(lines) >= 2 and all(line.lstrip().startswith('|') for line in lines)
            and _UNESCAPED_PIPE.search(lines[0]) is not None
            and _TABLE_SEP_RE.match(lines[1].strip()) is not None)


def _join_table(before, after):
    """Both sides are blocks (lists of lines). Returns (merged lines or None, note)."""
    width, next_width = len(_cells(before[0])), len(_cells(after[0]))
    if width != next_width:
        return None, f'table not merged: {width} columns before the break, {next_width} after'
    header, rows = after[0], after[2:]
    # Marker makes a continuation's first row its header. Keep it as data unless
    # it is the table's own header printed again, or empty.
    if _cells(header) != _cells(before[0]) and any(_cells(header)):
        rows = [header] + rows
    return before + rows, 'table merged'


def _join_blocks(before, after):
    """Return (merged lines or None, note); note is None if nothing was split."""
    if _is_table(before):
        return _join_table(before, after) if _is_table(after) else (None, None)

    if before[-1].strip() == '```' and after[0].startswith('```'):
        language = after[0][3:].strip()
        opening = next((line for line in before if line.startswith('```')), '```')
        if language in ('', opening[3:].strip()):
            return before[:-1] + after[1:], 'code block merged'

    tail, head = before[-1].rstrip(), after[0].lstrip()
    anchors = _ANCHORS.match(head)[0]
    head = head[len(anchors):]
    if (_NOT_PROSE.match(_ANCHORS.sub('', before[0])) or _NOT_PROSE.match(head)
            or not head[:1].islower()):
        return None, None
    if re.search(r'[a-z]-$', tail):
        return before[:-1] + [tail[:-1] + anchors + head] + after[1:], 'paragraph merged'
    if re.search(r'[a-z,;]$', tail):
        return before[:-1] + [f'{tail} {anchors}{head}'] + after[1:], 'paragraph merged'
    return None, None


def _blocks(text):
    """Split Markdown at blank lines, keeping fenced code blocks whole."""
    blocks, current, fenced = [], [], False
    for line in text.strip('\n').split('\n'):
        if line.startswith('```'):
            fenced = not fenced
        if line.strip() or fenced:
            current.append(line)
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks


def join_parts(parts):
    """Join batches given as (markdown, first page number) in page order.

    Returns (markdown, findings): one finding {'page', 'note'} for every split
    found at a boundary, whether or not it could be repaired.
    """
    joined, findings = [], []
    for text, first_page in parts:
        blocks = _blocks(text)
        # A "Table 3 (continued)" caption would keep the two halves apart.
        if (joined and len(blocks) > 1 and _is_table(joined[-1]) and _is_table(blocks[1])
                and len(blocks[0]) == 1 and _CONTINUED.search(blocks[0][0])):
            blocks = blocks[1:]
        if joined and blocks:
            merged, note = _join_blocks(joined[-1], blocks[0])
            if note:
                findings.append({'page': first_page, 'note': note})
            if merged:
                joined[-1] = merged
                blocks = blocks[1:]
        joined.extend(blocks)
    return '\n\n'.join('\n'.join(block) for block in joined) + '\n', findings


def unlink_dangling(text):
    """Leave as plain text each internal link whose anchor is not in the document.

    Returns (markdown, number of links unlinked).
    """
    anchors = set(re.findall(r'id=["\'](page-[^"\']*)["\']', text))
    unlinked = 0

    def keep(match, anchor, words):
        nonlocal unlinked
        if anchor in anchors:
            return match[0]
        unlinked += 1
        return words

    text = _INTERNAL_LINK.sub(lambda m: keep(m, m[2], m[1]), text)
    text = _INTERNAL_HTML_LINK.sub(lambda m: keep(m, m[1], m[2]), text)
    return text, unlinked


def _plain(title):
    title = re.sub(r'<[^>]+>|\]\([^)]*\)', '', title)
    return re.sub(r'[\W_]+', '', title).lower()


def relevel_headings(texts, metadata, bucket_headings):
    """Rank headings across all batches, as Marker does within one document.

    Only headings from a PDF's text layer are ranked by size (OCR'd ones carry
    the model's own level). bucket_headings is Marker's clustering function.
    Returns (texts, number of heading lines changed).
    """
    headings = []  # (batch index, plain title, line height)
    for i, meta in enumerate(metadata):
        from_text_layer = {p['page_id'] for p in meta.get('page_stats', [])
                           if p.get('text_extraction_method') == 'pdftext'}
        for item in meta.get('table_of_contents', []):
            if item['page_id'] not in from_text_layer:
                continue
            ys = [y for _, y in item['polygon']]
            height = (max(ys) - min(ys)) / (item['title'].strip().count('\n') + 1)
            headings.append((i, _plain(item['title']), height))
    if not headings:
        return texts, 0

    ranges = bucket_headings([h for _, _, h in headings])

    def level(height):
        for index, (lowest, _) in enumerate(ranges):
            if height >= lowest * 0.99:  # Marker's height tolerance
                return index + 1
        return 2  # Marker's default level

    changed, result = 0, []
    for i, text in enumerate(texts):
        wanted = [(title, level(height)) for batch, title, height in headings if batch == i]
        lines = text.split('\n')
        for n, line in enumerate(lines):
            match = _HEADING.match(line)
            if not match:
                continue
            found = next((w for w in wanted if w[0] == _plain(match.group(3))), None)
            if found:
                wanted.remove(found)
                new_line = '#' * found[1] + match.group(2) + match.group(3)
                changed += new_line != line
                lines[n] = new_line
        result.append('\n'.join(lines))
    return result, changed
