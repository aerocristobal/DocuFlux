"""Repair reading order and list numbering in Marker's Markdown.

Marker writes blocks in page order, so a figure, table or footnote at the foot
or head of a page can land in the middle of a sentence. It also writes a
numbered list item as a list item that starts with its own number ("1. 1.").
Both repairs are conservative: what is ambiguous is left as it was.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from batch_join import _ANCHORS, _blocks

# "Figure 2 Death rate" is a caption; "Figure 2 shows" is prose.
_CAPTION = re.compile(r'^\**(?:(?:FIGURE|TABLE)\b'
                      r'|(?:Figure|Table|Fig\.)\s*\d+(?:[-.]\d+)*\**(?:\s*[.:|]|\s+[A-Z]))')
_FOOTNOTE = re.compile(r'^<sup>')
# Belongs to the figure or table above it, and does not make a float by itself.
_FLOAT_NOTE = re.compile(r'^(?:(?:SOURCES?|Sources?|NOTES?|Notes?):|\\\*)')
_NOT_PROSE = re.compile(r'^(?:#|\||>|```|!\[|<|\$\$|(?:[-*_][ \t]*){3,}$)')
# A display equation is part of its sentence, so it is not here or among the floats.
_UNFINISHED = re.compile(r'(?:[A-Za-z0-9,;)\-—]|(?<!\$)\$)$')
# The next part of a split sentence. "a) ..." and "ii) ..." are list items.
_CONTINUATION = re.compile(r'^(?![ivxl]+[.)]\s)[a-z](?![.)]\s)')
_DOUBLED_MARKER = re.compile(
    r'^([ \t]*)(?:[-*+]|\d{1,3}\.)[ \t]+(?=(\d{1,3}\.[ \t]+))')
# The wording inside a figure comes in short pieces, close to its image.
_LABEL_LENGTH = 150
_LABEL_REACH = 8


@dataclass
class FlowResult:
    text: str
    sentences_rejoined: int = 0
    list_markers_fixed: int = 0


def _head(block):
    return _ANCHORS.sub('', block[0].lstrip())


def _is_float(block):
    head = _head(block)
    return (head.startswith(('![', '|', '<table'))
            or bool(_CAPTION.match(head) or _FOOTNOTE.match(head)))


def _length(block):
    return sum(len(line) for line in block)


def _is_figure_text(blocks, at):
    """Whether this block is wording inside a figure rather than body text.

    It is short, only short pieces lie between it and an image, and that image's
    caption is either below this block or above the image.
    """
    if _length(blocks[at]) > _LABEL_LENGTH:
        return False
    for before in range(at - 1, max(at - 1 - _LABEL_REACH, -1), -1):
        head = _head(blocks[before])
        if head.startswith('!['):
            break
        if _length(blocks[before]) > _LABEL_LENGTH or head.startswith('#') or _CAPTION.match(head):
            return False
    else:
        return False
    if before and _CAPTION.match(_head(blocks[before - 1])):
        return True
    # A caption followed by an image or table is that one's, not this figure's.
    return (at + 1 < len(blocks) and bool(_CAPTION.match(_head(blocks[at + 1])))
            and not (at + 2 < len(blocks)
                     and _head(blocks[at + 2]).startswith(('![', '|', '<table'))))


def _join(before, after, document):
    """One block from the two halves of a sentence, or None if they are not that."""
    head = _head(before)
    if _is_float(before) or _NOT_PROSE.match(head) or _FLOAT_NOTE.match(head):
        return None
    tail, rest = before[-1].rstrip(), after[0].lstrip()
    anchors = _ANCHORS.match(rest)[0]
    rest = rest[len(anchors):]
    if not _CONTINUATION.match(rest) or not _UNFINISHED.search(tail):
        return None
    hyphenated = re.search(r'([A-Za-z]+)-$', tail)
    if hyphenated:
        # Keep the hyphen of a word the document also hyphenates within a line.
        compound = f"{hyphenated[1]}-{re.match(r'[a-z]*', rest)[0]}"
        if not re.search(rf'\b{re.escape(compound)}\b', document, re.I):
            tail = tail[:-1]
        line = tail + anchors + rest
    else:
        line = f'{tail} {anchors}{rest}'
    return before[:-1] + [line] + after[1:]


def rejoin_split_sentences(text):
    """Join sentences that floats split, moving the floats after the paragraph.

    Returns (markdown, number of joins).
    """
    blocks = _blocks(text)
    joins, at = 0, 0
    while at < len(blocks):
        end, floats = at + 1, False
        while end < len(blocks):
            if _is_float(blocks[end]):
                floats = True
            elif not _FLOAT_NOTE.match(_head(blocks[end])):
                break
            end += 1
        merged = (_join(blocks[at], blocks[end], text)
                  if floats and end < len(blocks) and not _is_figure_text(blocks, at) else None)
        if merged:
            blocks[at] = merged
            del blocks[end]
            joins += 1  # stay here: the joined paragraph may be split again
        else:
            at += 1
    if not joins:
        return text, 0
    return '\n\n'.join('\n'.join(block) for block in blocks) + '\n', joins


def fix_list_markers(text):
    """Drop the extra marker from list items such as "1. 1." and "- 1.".

    The inner number is the one printed in the document, so it is kept. Lines
    nested in a changed item move with its text.
    Returns (markdown, number of lines changed).
    """
    lines = text.split('\n')
    changed, fenced = 0, False
    items = []  # (column the item's text started at, how far it has moved)
    for n, line in enumerate(lines):
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(' '))
        while items and indent < items[-1][0]:
            items.pop()
        shift = sum(moved for _, moved in items)
        match = None if fenced else _DOUBLED_MARKER.match(line)
        if line.lstrip().startswith('```'):
            fenced = not fenced
        if match:
            column = len(match[1]) + len(match[2])
            items.append((len(match[0]), column - len(match[0])))
            line = match[1] + line[match.end():]
            changed += 1
        if shift:
            line = ' ' * (indent + shift) + line.lstrip(' ')
        lines[n] = line
    return '\n'.join(lines), changed


def repair_flow(markdown):
    text, markers = fix_list_markers(markdown)
    text, joins = rejoin_split_sentences(text)
    return FlowResult(text, sentences_rejoined=joins, list_markers_fixed=markers)
