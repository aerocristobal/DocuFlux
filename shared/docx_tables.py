"""Give DOCX tables that declare no columns the column list Pandoc 3 needs.

Pandoc 2.9, which the worker images shipped until Ubuntu 26.04, wrote an empty
``<w:tblGrid />`` for tables without explicit widths. Pandoc 3.7 reads such a
table and silently drops its cells.
"""

from __future__ import annotations

import logging
import re
import zipfile
from xml.parsers import expat

# The parts Pandoc reads tables from.
_PARTS = ('word/document.xml', 'word/footnotes.xml', 'word/endnotes.xml',
          'word/comments.xml')
_EMPTY_GRID = re.compile(rb'<w:tblGrid\s*(?:/>|>\s*</w:tblGrid>)')
# Text width of a US Letter page with 1" margins, in twentieths of a point.
_PAGE_WIDTH = 7920
# Word's own limit, so a forged gridSpan cannot balloon the file.
_MAX_COLUMNS = 63


def _span(attrs):
    try:
        return min(max(int(attrs.get('w:val', 0)), 0), _MAX_COLUMNS)
    except ValueError:
        return 0


def _fill_grids(data):
    """Return `data` with each empty grid filled, or None if none needed it."""
    if not _EMPTY_GRID.search(data):
        return None

    parser = expat.ParserCreate()
    tables, edits = [], []

    def start(name, attrs):
        if name == 'w:tbl':
            tables.append({'grid': None, 'row': 0, 'columns': 0})
            return
        if not tables:
            return
        table = tables[-1]
        if name == 'w:tblGrid':
            table['grid'] = _EMPTY_GRID.match(data, parser.CurrentByteIndex)
        elif name == 'w:tr':
            table['row'] = 0
        elif name == 'w:tc':
            table['row'] += 1
        elif name == 'w:gridSpan':
            table['row'] += max(_span(attrs) - 1, 0)  # the cell is counted already
        elif name in ('w:gridBefore', 'w:gridAfter'):
            table['row'] += _span(attrs)

    def end(name):
        if not tables:
            return
        if name == 'w:tr':
            table = tables[-1]
            table['columns'] = max(table['columns'], table['row'])
        elif name == 'w:tbl':
            table = tables.pop()
            columns = min(table['columns'], _MAX_COLUMNS)
            if table['grid'] and columns:
                # Pandoc ignores a column that has no width.
                column = b'<w:gridCol w:w="%d"/>' % (_PAGE_WIDTH // columns)
                edits.append((*table['grid'].span(),
                              b'<w:tblGrid>' + column * columns + b'</w:tblGrid>'))

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.Parse(data, True)

    if not edits:
        return None
    pieces, position = [], 0
    for begin, finish, grid in sorted(edits):
        pieces += [data[position:begin], grid]
        position = finish
    pieces.append(data[position:])
    return b''.join(pieces)


def repair_table_grids(source, destination):
    """Write a repaired copy of the DOCX at `source` to `destination`.

    Returns False, writing nothing usable, when there is nothing to repair or the
    file cannot be read: the caller then converts the original, and Pandoc
    reports whatever is wrong with it.
    """
    try:
        with zipfile.ZipFile(source) as docx:
            repaired = {}
            for name in _PARTS:
                if name in docx.namelist():
                    data = _fill_grids(docx.read(name))
                    if data is not None:
                        repaired[name] = data
            if not repaired:
                return False
            with zipfile.ZipFile(destination, 'w', zipfile.ZIP_DEFLATED) as copy:
                for item in docx.infolist():
                    data = repaired.get(item.filename)
                    copy.writestr(item, docx.read(item) if data is None else data)
        return True
    except Exception as error:  # best-effort: never fail a job over the repair
        logging.warning(f"DOCX table repair skipped for {source}: {error}")
        return False
