"""Set Markdown heading levels from a PDF's bookmarks.

Marker ranks headings by font size, which is uneven; where a PDF carries an
outline, that is the author's own hierarchy.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

_HEADING = re.compile(r'^(#{1,6})(\s+)(.*)$')
_CONTENTS_LINK = '](#page-'  # an entry in a printed table of contents
_CHAPTER = re.compile(r'^\s*(?:chapter|appendix|section)\s+([\w.]+)\s*[:.\-–—]\s*', re.I)

# Below these, the bookmarks do not describe this document and are ignored.
MIN_MATCHES = 3
MIN_SHARE = 0.5


def _plain(title):
    title = re.sub(r'<[^>]+>|\]\([^)]*\)', '', title)
    return re.sub(r'[\W_]+', '', title).lower()


def apply_outline(markdown, bookmarks):
    """bookmarks is [(depth from 0, title)] in document order.

    A heading matching a bookmark takes its level. One that matches none is kept
    below the bookmarked heading it follows. Returns (markdown, matched count).
    """
    lines = markdown.split('\n')
    headings, fenced = [], False
    for n, line in enumerate(lines):
        if line.startswith('```'):
            fenced = not fenced
        match = None if fenced else _HEADING.match(line)
        if match and _CONTENTS_LINK not in line:
            headings.append((n, match, _plain(match.group(3))))

    wanted, aliases = [], {}
    for depth, title in bookmarks:
        key = _plain(title)
        wanted.append((key, min(depth + 1, 6)))
        # "Chapter 8: Data Quality" is often headed "Data Quality" or "8 Data Quality".
        chapter = _CHAPTER.match(title)
        if chapter and (short := _plain(title[chapter.end():])):
            aliases[short] = aliases[_plain(chapter[1]) + short] = key

    found = SequenceMatcher(
        None, [key for key, _ in wanted], [aliases.get(key, key) for _, _, key in headings],
        autojunk=False,
    ).get_matching_blocks()
    levels = {b + i: wanted[a + i][1] for a, b, size in found for i in range(size)}

    if len(levels) < MIN_MATCHES or len(levels) < MIN_SHARE * len(wanted):
        return markdown, 0

    parent = 0
    for index, (n, match, key) in enumerate(headings):
        current = len(match.group(1))
        if index in levels:
            level = parent = levels[index]
        elif parent and re.search(r'[^\W\d_]', key):  # not a bare chapter number
            level = min(max(current, parent + 1), 6)
        else:
            continue
        lines[n] = '#' * level + match.group(2) + match.group(3)
    return '\n'.join(lines), len(levels)
