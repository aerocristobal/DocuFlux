"""What can be checked on the fixture PDFs without Marker.

The PDFs are synthetic; tests/fixtures/pdf/make_fixtures.py writes them.
"""
from pathlib import Path

import pytest

from conversion_check import analyse, read_pages
from pdf_figures import figure_rects

FIXTURES = Path(__file__).parents[1] / 'fixtures' / 'pdf'

PROSE = ('The harbour library keeps a short record of every change it makes, '
         'so that a new volunteer can see how the lending desk came to work '
         'the way it does. Each figure below shows one stage of that record, '
         'and the paragraphs around it explain what the volunteers learned.')


def test_every_figure_page_reports_its_picture_and_the_shaded_page_none():
    found = figure_rects(str(FIXTURES / 'figures.pdf'), range(5))

    assert sorted(found) == [0, 1, 2, 3]
    assert [len(rects) for rects in found.values()] == [1, 1, 1, 1]


@pytest.mark.xfail(strict=True, reason='running footers on fewer than '
                   'half the pages are counted as content, then paired with unrelated numbers')
def test_page_numbers_are_not_reported_as_misread_values():
    table = ('| Item | Count |\n| --- | --- |\n| Lamps | 13 |\n| Desks | 15 |\n'
             '| Chairs | 12 |\n| Shelves | 11 |')
    # A faithful conversion, plus a number read out of a picture.
    markdown = '\n\n'.join([PROSE] * 6 + [table] + [PROSE] * 6 + ['The sign reads 1000 loans.'])

    result = analyse(read_pages(str(FIXTURES / 'numbers.pdf')), markdown)

    assert result['likely_misreads'] == []
