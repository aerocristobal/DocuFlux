"""Empty table grids in DOCX input, which Pandoc 3.7 reads as tables with no cells."""

import zipfile
import xml.dom.minidom

from docx_tables import repair_table_grids

NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _cell(text, props=''):
    return f'<w:tc>{props}<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:tc>'


def _docx(tmp_path, body, footnotes=None):
    path = tmp_path / 'in.docx'
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('word/document.xml', f'<w:document {NS}><w:body>{body}</w:body></w:document>')
        z.writestr('word/styles.xml', '<w:tblGrid />')
        if footnotes:
            z.writestr('word/footnotes.xml', f'<w:footnotes {NS}>{footnotes}</w:footnotes>')
    return path


def _repair(tmp_path, source):
    out = tmp_path / 'out.docx'
    assert repair_table_grids(source, out)
    with zipfile.ZipFile(out) as z:
        return {name: z.read(name).decode() for name in z.namelist()}


def _columns(xml_text):
    """Column widths of every table, in document order."""
    doc = xml.dom.minidom.parseString(xml_text)
    return [[c.getAttribute('w:w') for c in grid.getElementsByTagName('w:gridCol')]
            for grid in doc.getElementsByTagName('w:tblGrid')]


def test_empty_grid_gets_one_column_per_cell_of_the_widest_row(tmp_path):
    table = (f'<w:tbl><w:tblGrid />'
             f'<w:tr>{_cell("a")}</w:tr><w:tr>{_cell("b")}{_cell("c")}</w:tr></w:tbl>')

    parts = _repair(tmp_path, _docx(tmp_path, table))

    assert _columns(parts['word/document.xml']) == [['3960', '3960']]
    assert parts['word/styles.xml'] == '<w:tblGrid />'


def test_spans_and_skipped_columns_count_towards_the_width(tmp_path):
    row = ('<w:tr><w:trPr><w:gridBefore w:val="1"/></w:trPr>'
           + _cell('wide', '<w:tcPr><w:gridSpan w:val="2"/></w:tcPr>') + _cell('x') + '</w:tr>')

    parts = _repair(tmp_path, _docx(tmp_path, f'<w:tbl><w:tblGrid></w:tblGrid>{row}</w:tbl>'))

    assert _columns(parts['word/document.xml']) == [['1980'] * 4]


def test_nested_tables_and_footnotes_are_counted_separately(tmp_path):
    inner = f'<w:tbl><w:tblGrid/><w:tr>{_cell("1")}{_cell("2")}{_cell("3")}</w:tr></w:tbl>'
    outer = f'<w:tbl><w:tblGrid/><w:tr><w:tc>{inner}<w:p/></w:tc></w:tr></w:tbl>'
    note = f'<w:tbl><w:tblGrid/><w:tr>{_cell("n")}</w:tr></w:tbl>'

    parts = _repair(tmp_path, _docx(tmp_path, outer, footnotes=note))

    assert _columns(parts['word/document.xml']) == [['7920'], ['2640'] * 3]
    assert _columns(parts['word/footnotes.xml']) == [['7920']]


def test_document_whose_grids_have_columns_is_left_alone(tmp_path):
    table = f'<w:tbl><w:tblGrid><w:gridCol w:w="100"/></w:tblGrid><w:tr>{_cell("a")}</w:tr></w:tbl>'

    assert not repair_table_grids(_docx(tmp_path, table), tmp_path / 'out.docx')
    assert not (tmp_path / 'out.docx').exists()


def test_unreadable_input_is_left_for_pandoc_to_report(tmp_path):
    not_a_zip = tmp_path / 'broken.docx'
    not_a_zip.write_bytes(b'not a zip')

    assert not repair_table_grids(not_a_zip, tmp_path / 'out.docx')
    assert not repair_table_grids(_docx(tmp_path, '<w:tblGrid/><unclosed>'), tmp_path / 'out.docx')
