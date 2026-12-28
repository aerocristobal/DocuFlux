import json
import sys
from unittest.mock import MagicMock

from conversion_check import analyse, correct_table_numbers, read_pages, track, words
from quality import QualityReport, add_number_check, score_markdown
from scripts.conversion_errors import main, recommend, report

PARA = ('The quarterly review found that the northern depot shipped 4821 units during March '
        'while the southern depot held its inventory steady across the whole reporting period.')
OTHER = ('Maintenance crews replaced every worn conveyor belt before the autumn peak and logged '
         'each repair in the shared register so that auditors could trace the work later on.')


def test_faithful_output_has_no_findings():
    result = analyse([PARA, OTHER], f'# {PARA}\n\n**{OTHER}**')
    assert result['coverage'] == 1
    assert not result['missing'] and not result['invented'] and not result['missing_numbers']
    assert recommend(result) == ['No errors detected by these checks. Nothing to change.']


def test_dropped_paragraph_is_reported_with_its_page():
    result = analyse([PARA, OTHER], PARA)
    assert [m['page'] for m in result['missing']] == [2]
    assert result['coverage'] < 0.6


def test_reordered_blocks_are_not_errors():
    result = analyse([PARA, OTHER], f'{OTHER}\n\n{PARA}')
    assert not result['missing'] and not result['invented']


def test_misread_number_is_paired():
    result = analyse([PARA], PARA.replace('4821', '4827'))
    assert result['likely_misreads'] == [('4821', '4827')]


def test_invented_text_and_loop():
    looped = PARA + ' ' + 'the figures were not available at this time ' * 8
    result = analyse([PARA], looped)
    assert result['invented']
    assert result['loop']


def test_unusable_text_layer_is_not_judged():
    result = analyse(['', '\ue000' * 200], PARA)
    assert result['skipped_pages'] == {1: 'no text', 2: 'garbled'}
    assert result['coverage'] is None
    assert not result['invented']


def test_hyphenation_ligatures_and_cjk():
    assert words('infor-\nmation con\ufffe\r\nfirm \ufb01le') == ['information', 'confirm', 'file']
    assert words('日本語') == ['日', '本', '語']


def test_running_headers_are_ignored():
    body = '\n'.join([PARA] + ['A short line.'] * 4)
    pages = [f'ACME Internal Handbook Confidential Draft Copy {n}\n{body}' for n in range(1, 6)]
    assert not analyse(pages, '\n'.join([body] * 5))['missing']


def test_footers_counting_up_on_alternate_pages_are_ignored_but_misreads_are_not():
    body = '\n'.join(['Opening words.', 'More words.', PARA, 'Closing words.', 'The end.'])
    feet = [f'{n} | RECORDS' if n % 2 == 0 else f'THE DESK | {n}' for n in range(100, 112)]
    pages = [f'{body}\n{foot}' for foot in feet]
    output = '\n\n'.join([body] * 12)
    assert not analyse(pages, output)['missing_numbers']
    misread = analyse(pages, output.replace('4821', '4827', 1))
    assert misread['likely_misreads'] == [('4821', '4827')]


def test_edge_numbers_that_do_not_count_up_with_the_pages_are_kept():
    body = '\n'.join(['Opening words.', 'More words.', PARA, 'Closing words.', 'The end.'])
    totals = ['5310', '9990', '7045']  # on too few pages to be a running footer
    pages = [f'{body}\nDepot total {total}' for total in totals] + [body] * 5
    assert analyse(pages, '\n\n'.join([body] * 8))['missing_numbers'] == sorted(totals)


def test_repeated_body_text_is_neither_header_nor_loop():
    pages = [f'Chapter {n}\nIntro\nThis is the body of page {n} of the check.\nMore\nEnd' for n in range(1, 11)]
    result = analyse(pages, '\n\n'.join(pages))
    assert not result['loop'] and not result['invented'] and not result['skipped_pages']


def test_flattened_exponents_match_latex():
    result = analyse([PARA + ' It cost 3.3 · 1018 operations.'],
                     PARA + ' It cost $3.3 \\cdot 10^{18}$ operations.')
    assert not result['missing_numbers'] and not result['extra_numbers']


def test_log_returns_the_previous_run(tmp_path):
    log = tmp_path / 'errors.jsonl'
    result = analyse([PARA], PARA)
    assert track(log, 'a.pdf', result) is None
    assert track(log, 'a.pdf', result)['coverage'] == 1


# The rows of a table as a PDF's text layer lists them.
TABLE_PAGE = PARA + """
base 2048 4.92 25.8 65
1024 128 128 4.66 26.0 168
4096 4.75 26.2 90
0.2 4.95 25.5"""


def table(*rows):
    body = '\n'.join(f'| {r} |' for r in rows)
    return f'{PARA}\n\n| a | b |\n| --- | --- |\n{body}'


def test_misread_table_numbers_are_corrected():
    markdown = table('base | 2048 | 4.92 | 25.8 | 65', '1024 | 128 | 128 | 4.66 | 26.0 | 68',
                     '| | 4.95 | 26.2 | 90', '0.2 | 4.95 | 25.5')
    text, fixed = correct_table_numbers(markdown, [TABLE_PAGE])
    assert sorted(fixed) == [('4.95', '4.75'), ('68', '168')]
    assert '| 4.75 | 26.2 | 90' in text and '26.0 | 168 |' in text
    assert '0.2 | 4.95 | 25.5' in text  # the row that really says 4.95


def test_numbers_are_left_alone_without_enough_support():
    # One neighbour only; a formula; and a number the PDF does hold that often.
    for row in ('26.2 | 4.95', '$4.95$ | 26.2 | 90', '4.92 | 25.8 | 65'):
        markdown = table(row)
        assert correct_table_numbers(markdown, [TABLE_PAGE]) == (markdown, [])


def test_formula_cells_are_never_edited():
    page = PARA + '\nTransformer 27.3 38.1 3.3 1018'
    for cell in (r'<b><math>3.3 \cdot 10^{18}</math></b>', '$10^{18}$', '10<sup>18</sup>'):
        markdown = table(f'27.3 | 38.1 | {cell}')
        assert correct_table_numbers(markdown, [page]) == (markdown, [])


def test_ambiguous_replacement_is_not_made():
    page = PARA + '\n4.75 26.2 90\n4.55 26.2 90'
    markdown = table('4.95 | 26.2 | 90')
    assert correct_table_numbers(markdown, [page])[1] == []


def test_number_mismatch_stops_a_good_grade():
    quality = score_markdown('# Title\n\n' + PARA * 4, page_count=1)
    assert quality.grade == 'good'
    add_number_check(quality, {'misread': 1, 'missing': 2, 'corrected': 3})
    assert quality.grade == 'fair' and 'number_mismatch' in quality.reason_codes
    assert quality.metrics['numbers_corrected'] == 3


def test_command_line_reports_and_logs(tmp_path, monkeypatch, capsys):
    pdfium = MagicMock()
    page = MagicMock()
    page.get_textpage.return_value.get_text_range.return_value = PARA
    pdfium.PdfDocument.return_value.__iter__.return_value = [page]
    monkeypatch.setitem(sys.modules, 'pypdfium2', pdfium)
    assert read_pages('x.pdf') == [PARA]

    output, log = tmp_path / 'x.md', tmp_path / 'log.jsonl'
    output.write_text(PARA.replace('4821', '4827'))
    log.write_text('cut sho\n')
    main(['x.pdf', str(output), '--log', str(log)])
    assert '4821 in PDF, 4827 in output?' in capsys.readouterr().out
    main(['x.pdf', str(output), '--log', str(log), '--json'])
    assert json.loads(capsys.readouterr().out)['next_steps']
    assert 'since last run' in report(analyse([PARA], PARA), {'coverage': 0.5})


def test_worker_corrects_flags_and_logs(tmp_path, monkeypatch):
    from worker.tasks import conversion

    output, log = tmp_path / 'out.md', tmp_path / 'log.jsonl'
    monkeypatch.setattr(conversion, 'read_pages', lambda path: [TABLE_PAGE])
    monkeypatch.setattr(conversion, 'CONVERSION_LOG', str(log))
    markdown = table('| | 4.95 | 26.2 | 90', '0.2 | 4.95 | 25.5')
    text, check = conversion._check_numbers('job', 'in.pdf', str(output), markdown)
    assert '| 4.75 | 26.2 |' in text and output.read_text() == text
    assert json.loads(check)['corrected'] == 1
    assert json.loads(log.read_text())['corrected'] == [['4.95', '4.75']]

    monkeypatch.setattr(conversion, 'CONVERSION_LOG', str(tmp_path / 'no' / 'log'))
    assert conversion._check_numbers('job', 'in.pdf', str(output), PARA)[1]
    monkeypatch.setattr(conversion, 'read_pages', MagicMock(side_effect=OSError))
    assert conversion._check_numbers('job', 'in.pdf', str(output), PARA) == (PARA, '')


def test_number_mismatch_can_only_lower_a_grade():
    poor = score_markdown('', page_count=1)
    add_number_check(poor, {'misread': 1})
    assert poor.grade == 'poor' and poor.score == 0

    fair = score_markdown(PARA, page_count=20)  # sparse and without headings
    assert fair.grade == 'poor' or fair.score < 75
    add_number_check(fair, {'misread': 1})
    assert fair.grade == 'poor'

    clean = score_markdown('# Title\n\n' + PARA * 4, page_count=1)
    add_number_check(clean, {'misread': 0, 'corrected': 2})
    assert clean.grade == 'good' and not clean.reason_codes


def test_a_fair_grade_that_stays_above_the_poor_line_is_still_fair():
    quality = QualityReport(grade='fair', score=80)
    add_number_check(quality, {'misread': 1})
    assert quality.grade == 'fair' and quality.score == 50
