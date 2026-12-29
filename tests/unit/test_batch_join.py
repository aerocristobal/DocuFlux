"""Repairing what batch boundaries split."""

import pytest

from batch_join import join_parts, relevel_headings, unlink_dangling

TABLE = '| Role | Duty |\n|------|------|\n| Owner | Decides |'


def _join(before, after):
    return join_parts([(before, 1), (after, 26)])


@pytest.mark.parametrize('continuation', [
    '| Steward | Curates |\n|---|---|\n| Custodian | Stores |',      # first row read as a header
    TABLE.replace('Owner | Decides', 'Steward | Curates') + '\n| Custodian | Stores |',  # header repeated
    'Table 3 (continued)\n\n| Steward | Curates |\n|---|---|\n| Custodian | Stores |',
])
def test_a_table_split_by_a_boundary_becomes_one_table(continuation):
    text, findings = _join(f'Intro.\n\n{TABLE}', continuation + '\n\nAfter.')

    rows = [line for line in text.split('\n') if line.startswith('|')]
    assert [r.split('|')[1].strip() for r in rows if '---' not in r] == ['Role', 'Owner', 'Steward', 'Custodian']
    assert sum('---' in r for r in rows) == 1
    assert text.endswith('After.\n')
    assert findings == [{'page': 26, 'note': 'table merged'}]


def test_tables_of_different_widths_are_left_alone_and_reported():
    text, findings = _join(TABLE, '| a | b | c |\n|---|---|---|\n| 1 | 2 | 3 |')

    assert TABLE in text and '| a | b | c |' in text
    assert findings == [{'page': 26, 'note': 'table not merged: 2 columns before the break, 3 after'}]


def test_an_escaped_pipe_is_not_a_column():
    text, findings = _join(TABLE, '| a \\| b | c |\n|---|---|')

    assert findings[0]['note'] == 'table merged'
    assert '| a \\| b | c |' in text


@pytest.mark.parametrize('before, after, joined', [
    ('The council approves the', 'policy each year.', 'The council approves the policy each year.'),
    ('Data gover-', 'nance matters.', 'Data governance matters.'),
    ('```python\nx = 1\n```', '```\ny = 2\n```', '```python\nx = 1\ny = 2\n```'),
])
def test_text_and_code_split_by_a_boundary_are_joined(before, after, joined):
    assert _join(before, after)[0] == joined + '\n'


@pytest.mark.parametrize('before, after', [
    ('A full sentence.', 'another one.'),
    ('## A heading', 'lowercase text'),
    ('Ends openly', '- a list item'),
    (TABLE, 'Plain text after the table.'),
    ('```python\nx = 1\n```', '```bash\nls\n```'),
])
def test_separate_blocks_stay_separate(before, after):
    assert _join(before, after) == (f'{before}\n\n{after}\n', [])


def _meta(method, *headings):
    return {'page_stats': [{'page_id': 0, 'text_extraction_method': method}],
            'table_of_contents': [
                {'title': title, 'page_id': 0, 'polygon': [[0, 0], [9, 0], [9, height], [0, height]]}
                for title, height in headings]}


def _by_size(heights):
    return [(h, h) for h in sorted(set(heights), reverse=True)]


def test_headings_are_ranked_across_batches():
    texts, changed = relevel_headings(
        ['## **Chapter 1**\n\n## Scope', '## Chapter 2\n\nbody'],
        [_meta('pdftext', ('Chapter 1', 30), ('Scope', 20)),
         _meta('pdftext', ('Chapter\n2', 60))],      # two printed lines of the same size
        _by_size)

    assert texts == ['# **Chapter 1**\n\n## Scope', '# Chapter 2\n\nbody']
    assert changed == 2


def test_headings_read_by_ocr_keep_their_level():
    texts, changed = relevel_headings(['### Scanned'], [_meta('surya', ('Scanned', 40))], _by_size)

    assert (texts, changed) == (['### Scanned'], 0)


def test_a_link_with_no_anchor_is_left_as_its_text():
    text = ('<span id="page-3-0"></span>## Scope\n\n'
            'See [the scope](#page-3-0), [note \\[2\\]](#page-9-1) and [<i>Annex</i>](#page-12-0).\n\n'
            '| <a href="#page-3-0">kept</a> | <a href="#page-9-1">gone</a> |\n\n'
            '[site](https://example.org/#page-1)')

    result, count = unlink_dangling(text)

    assert count == 3
    assert result == ('<span id="page-3-0"></span>## Scope\n\n'
                      'See [the scope](#page-3-0), note \\[2\\] and <i>Annex</i>.\n\n'
                      '| <a href="#page-3-0">kept</a> | gone |\n\n'
                      '[site](https://example.org/#page-1)')


def test_an_anchor_does_not_stop_a_split_paragraph_from_merging():
    text, findings = _join('<span id="page-1-0"></span>The owner decides what the',
                           '<span id="page-25-0"></span>steward curates.')

    assert text == ('<span id="page-1-0"></span>The owner decides what the '
                    '<span id="page-25-0"></span>steward curates.\n')
    assert findings == [{'page': 26, 'note': 'paragraph merged'}]
