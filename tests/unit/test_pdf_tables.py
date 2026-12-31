"""Table text recovered from the PDF's text layer."""

from unittest.mock import patch

import pytest

from pdf_tables import read_tables, recover_tables

FULL = [['Group', 'Business Benefit'],
        ['Sales', '<ul> <li>Lower maintenance cost for planning</li> <li>Better forecasting of revenue</li> </ul>'],
        ['Finance', 'Accurate customer count for internal and external reporting']]
DAMAGED = ('| Group | Business Benefit |\n|---|---|\n| Sales | Lower maintenance cost for planning |\n'
           '| Finance | Accurate customer count for internal |')


def test_a_table_missing_text_is_replaced():
    text, count = recover_tables(f'Before.\n\n{DAMAGED}\n\nAfter.', [FULL])

    assert count == 1
    assert 'Better forecasting of revenue' in text and 'external reporting' in text
    assert text.startswith('Before.\n\n| Group |') and text.endswith('|\n\nAfter.')


def test_pieces_of_one_table_are_rejoined():
    pieces = ('| Group | Business Benefit |\n|---|---|\n| Sales | Lower maintenance cost for planning, '
              'better forecasting of revenue |\n\n| Group | Business Benefit |\n|---|---|\n'
              '| Finance | Accurate customer count for internal and external reporting |')

    text, count = recover_tables(pieces, [FULL])

    assert count == 1 and text.count('| --- |') == 1


@pytest.mark.parametrize('markdown', [
    # words the PDF table does not have: replacing would lose them
    DAMAGED + '\n| Legal | Stronger compliance with fewer consultations needed for every deal |',
    # a different table
    '| Name | City |\n|---|---|\n| Ann Smith | Lives in Chicago near the lake shore |',
    # part of the table came out as text, so the whole table would print it twice
    DAMAGED + '\n\nBetter forecasting of revenue and lower maintenance cost for planning\n\n'
    'Accurate customer count for internal and external reporting',
])
def test_a_table_is_left_alone_when_replacing_it_could_lose_or_repeat_text(markdown):
    table = [['Group', 'Business Benefit'],
             ['Sales', 'Better forecasting of revenue and lower maintenance cost for planning'],
             FULL[2]]

    assert recover_tables(markdown, [table]) == (markdown, 0)


def _pdf(path, pages):
    """A text-layer PDF of ruled two-column tables, one per page."""
    objects = ['<</Type/Catalog/Pages 2 0 R>>',
               '<</Type/Pages/Kids[%s]/Count %d>>' % (
                   ' '.join(f'{4 + i * 2} 0 R' for i in range(len(pages))), len(pages)),
               '<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>']
    for i, rows in enumerate(pages):
        draw = [f'BT /F1 12 Tf {90 + col * 200} {700 - n * 24 - 17} Td ({cell}) Tj ET'
                for n, row in enumerate(rows) for col, cell in enumerate(row)]
        draw += [f'80 {700 - n * 24} m 480 {700 - n * 24} l S' for n in range(len(rows) + 1)]
        draw += [f'{x} 700 m {x} {700 - len(rows) * 24} l S' for x in (80, 280, 480)]
        stream = '\n'.join(draw)
        objects.append('<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 3 0 R>>>>'
                       f'/Contents {5 + i * 2} 0 R>>')
        objects.append(f'<</Length {len(stream)}>>stream\n{stream}\nendstream')
    pdf, offsets = '%PDF-1.4\n', []
    for number, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f'{number} 0 obj\n{body}\nendobj\n'
    start = len(pdf)
    pdf += f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'
    pdf += ''.join(f'{o:010d} 00000 n \n' for o in offsets)
    pdf += f'trailer<</Size {len(objects) + 1}/Root 1 0 R>>\nstartxref\n{start}\n%%EOF'
    path.write_text(pdf)
    return str(path)


def test_ruled_tables_are_read_and_joined_across_pages(tmp_path):
    header = ('Role', 'Duty')
    path = _pdf(tmp_path / 't.pdf', [[header, ('Owner', 'Decides')], [header, ('Steward', 'Curates')]])

    assert read_tables(path) == [[['Role', 'Duty'], ['Owner', 'Decides'], ['Steward', 'Curates']]]


@pytest.mark.parametrize('force_ocr, rebuilt', [(False, True), (True, False)])
def test_conversion_rebuilds_tables_unless_the_text_layer_is_distrusted(tmp_path, force_ocr, rebuilt):
    from tasks import conversion
    out = tmp_path / 'doc.md'
    out.write_text(DAMAGED)

    with patch.object(conversion, 'read_tables', return_value=[FULL]), \
            patch.object(conversion._pkg, 'update_job_metadata'):
        text = conversion._finish_from_pdf('job', 'missing.pdf', str(out), DAMAGED, {'force_ocr': force_ocr})

    assert ('Better forecasting' in text) is rebuilt
    assert out.read_text() == text


def test_conversion_leaves_no_internal_link_without_its_anchor(tmp_path):
    from tasks import conversion
    out = tmp_path / 'doc.md'
    text = '<span id="page-0-0"></span>See [here](#page-0-0) and [there](#page-4-0).\n'

    with patch.object(conversion._pkg, 'update_job_metadata'):
        result = conversion._finish_from_pdf('job', 'missing.pdf', str(out), text, {})

    assert result == '<span id="page-0-0"></span>See [here](#page-0-0) and there.\n'
    assert out.read_text() == result


def test_footnotes_are_linked_after_the_pdf_checks(tmp_path, monkeypatch):
    from tasks import conversion
    seen = []
    monkeypatch.setattr(conversion, '_recover_table_text',
                        lambda job, path, out, text: seen.append(text) or text)
    monkeypatch.setattr(conversion, '_check_numbers', lambda job, path, out, text: (text, ''))
    monkeypatch.setattr(conversion._pkg, 'update_job_metadata', lambda *a: None)
    source = 'It rose.†\n\n<sup>†</sup> Source.'
    out = tmp_path / 'out.md'
    out.write_text(source)

    text = conversion._finish_from_pdf('job', 'missing.pdf', str(out), source, {})

    assert seen == [source]
    assert text == out.read_text() == 'It rose.[^fn1]\n\n[^fn1]: Source.'


def test_a_box_reaching_past_the_page_is_still_read():
    from pdf_tables import _cell

    class Page:
        def crop(self, box, strict=True):
            if strict:
                raise ValueError('not fully within parent page bounding box')
            return self

        def extract_text_lines(self):
            return [{'text': 'Sales', 'top': 0, 'bottom': 10}]

    assert _cell(Page(), (390, -56, 563, 195)) == 'Sales'
