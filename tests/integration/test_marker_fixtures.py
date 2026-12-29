"""Defects seen in real conversions, checked on real Marker output.

Marker and its OCR engine are not available to CI, so these are skipped unless
MARKER_FIXTURE_OUTPUT points at converted fixtures. tests/fixtures/pdf/run.sh
converts them in the worker container and runs this file.
"""
import os
import re
from pathlib import Path

import pytest

OUTPUT = os.environ.get('MARKER_FIXTURE_OUTPUT')

pytestmark = pytest.mark.skipif(
    not OUTPUT, reason='needs real Marker output: run tests/fixtures/pdf/run.sh')


def markdown(name):
    return (Path(OUTPUT) / name / f'{name}.md').read_text(encoding='utf-8')


@pytest.mark.parametrize('page', [0, 1, 2, 3], ids=['forms', 'handwriting', 'console', 'table'])
def test_every_figure_is_kept_as_a_picture(page):
    links = re.findall(rf'!\[[^\]]*\]\((images/_page_{page}_[^)]+)\)', markdown('figures'))

    assert links, 'the figure was dropped or only transcribed'
    assert all((Path(OUTPUT) / 'figures' / link).is_file() for link in links)


def test_text_on_a_shaded_background_is_not_made_a_picture():
    text = markdown('figures')

    assert '_page_4_' not in text
    assert 'Interview with a volunteer' in text


def test_the_link_fixture_has_links_to_check():
    assert len(re.findall(r'\]\(#page-', markdown('links'))) >= 3


def anchors(text):
    return set(re.findall(r'id="(page-[^"]+)"', text))


def test_a_link_within_one_batch_has_its_anchor():
    text = markdown('links')
    target = re.search(r'\[[^\]]*fourth section[^\]]*\]\(#(page-[^)]+)\)', text)

    assert target and target.group(1) in anchors(text)


def test_every_internal_link_has_its_anchor():
    text = markdown('links')

    assert set(re.findall(r'\]\(#(page-[^)]+)\)', text)) <= anchors(text)


def test_links_across_batches_stay_links():
    # Two on the first pages and four in the closing index.
    assert len(re.findall(r'\]\(#page-', markdown('links'))) == 6


def test_the_url_fixture_keeps_its_address():
    # Spacing and superscript tags aside: the latter are the next test's business.
    text = re.sub(r'</?sup>|\s', '', markdown('urls'))

    assert re.search(r'http://records\.example\.org/2014/03/desk\.html', text)


def test_an_address_keeps_its_digits_plain():
    # The fixture has nothing that should be superscript.
    assert '<sup>' not in markdown('urls')


@pytest.mark.parametrize('name', ['figures', 'links', 'urls'])
def test_no_image_link_is_left_without_a_file(name):
    assert ']()' not in markdown(name)


def test_a_header_logo_is_not_repeated_on_every_page():
    assert markdown('letterhead').count('![](') <= 1


def test_a_scan_with_margins_is_not_added_as_a_picture():
    text = markdown('scan')
    assert 'Ledger sheet' in text
    assert '![](' not in text
