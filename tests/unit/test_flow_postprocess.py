"""Sentences split by floats are rejoined, and doubled list markers are fixed."""
import pytest

from flow_postprocess import fix_list_markers, rejoin_split_sentences, repair_flow


def doc(*blocks):
    return '\n\n'.join(blocks) + '\n'


@pytest.mark.parametrize('floats', [
    ('<sup>7</sup> *Ibid.*',),
    ('<sup>7</sup> *Ibid.*', '<sup>8</sup> *American Psychologist*, p. 409.'),
    ('![](images/a.jpeg)', 'FIGURE 1-5 Death rate and density'),
    ('**TABLE 3-1**  \nSeats', '| a | b |\n| --- | --- |\n| 1 | 2 |', 'SOURCE: *Gallup*'),
    ('<span id="page-3-0"></span>![](images/a.jpeg)',),
    ('Figure 2: A plot.', '![](images/a.jpeg)'),
])
def test_a_sentence_split_by_floats_is_joined_and_they_follow_it(floats):
    text, joins = rejoin_split_sentences(doc('Drivers go longer distances at', *floats,
                                             'higher speeds there.', 'Next.'))
    assert joins == 1
    assert text == doc('Drivers go longer distances at higher speeds there.', *floats, 'Next.')


@pytest.mark.parametrize('legend', [
    ('- ③ B grows more slowly than P',),
    ('$S$ = proportion of seats', '$1 - V$ = proportion of votes for other party'),
])
def test_wording_of_a_figure_is_not_joined_to_the_text_after_it(legend):
    text = doc('![](a.png)', *legend, 'FIGURE 3-25 Relationships', 'size of the population.')
    assert rejoin_split_sentences(text) == (text, 0)


def test_a_word_split_by_a_footnote_loses_its_hyphen():
    text, _ = rejoin_split_sentences(doc('Data are analyzed. Ne-', '<sup>9</sup>A note.',
                                         'glecting the details.'))
    assert text.startswith('Data are analyzed. Neglecting the details.\n')


def test_a_compound_used_elsewhere_keeps_its_hyphen():
    text, _ = rejoin_split_sentences(doc('A two-party race.', 'This is a two-', '<sup>1</sup>A note.',
                                         'party system.'))
    assert 'This is a two-party system.' in text


def test_a_sentence_split_twice_is_joined_twice():
    text, joins = rejoin_split_sentences(doc('One', '![](a.png)', 'two', '<sup>1</sup>N.', 'three.'))
    assert joins == 2
    assert text == doc('One two three.', '![](a.png)', '<sup>1</sup>N.')


@pytest.mark.parametrize('blocks', [
    # The sentence had ended.
    ('It ended here.', '![](a.png)', 'iPhone sales rose.'),
    # What follows starts a sentence or a list item.
    ('No stop', '![](a.png)', 'The next one.'),
    ('No stop', '![](a.png)', 'a) first item'),
    # A display equation is part of the sentence.
    ('The equation is', '$$y = x$$', 'where x is given.'),
    ('The equation is', '$$y = x$$', '![](a.png)', 'where x is given.'),
    # Ordinary prose lies between.
    ('A lead-in', '![](a.png)', 'Table 3 shows more.', 'and so on.'),
    # Nothing floats between the two.
    ('a line of verse', 'and another one.'),
    ('## A heading', '![](a.png)', 'and text.'),
])
def test_what_is_not_clearly_split_is_left_alone(blocks):
    text = doc(*blocks)
    assert rejoin_split_sentences(text) == (text, 0)


@pytest.mark.parametrize('line,fixed', [
    ('1. 1. First', '1. First'),
    ('1. 2. “Improvement”', '2. “Improvement”'),
    ('- 1. First', '1. First'),
    ('   - 12. Nested', '   12. Nested'),
])
def test_doubled_list_markers_keep_the_printed_number(line, fixed):
    assert fix_list_markers(line) == (fixed, 1)


@pytest.mark.parametrize('text', [
    '1. First', '- an item', '- 1.5 litres', '- 1924. A year', '```\n1. 1. code\n```',
    '| 1. 1. | cell |', '* * *',
])
def test_other_lines_are_not_list_marker_errors(text):
    assert fix_list_markers(text) == (text, 0)


def test_repair_reports_both_and_is_stable():
    result = repair_flow(doc('- 1. Item', 'Split', '![](a.png)', 'here.'))
    assert (result.list_markers_fixed, result.sentences_rejoined) == (1, 1)
    again = repair_flow(result.text)
    assert (again.text, again.list_markers_fixed, again.sentences_rejoined) == (result.text, 0, 0)


def joined(*blocks):
    return rejoin_split_sentences(doc(*blocks))[1]


@pytest.mark.parametrize('before', [
    ('![](cover.png)', 'An intro.'),
    ('![](cover.png)', 'A long paragraph of body text. ' * 8),
])
def test_an_earlier_image_does_not_stop_a_join_before_a_table(before):
    assert joined(*before, 'Drivers go longer distances at', 'TABLE 3-1 Seats',
                  '| a |\n| --- |\n| 1 |', 'higher speeds there.') == 1


@pytest.mark.parametrize('caption', ['Figure 2 Death rate and density', 'Table 3 Results'])
def test_a_caption_without_punctuation_takes_no_text(caption):
    assert joined('![](a.png)', caption, '<sup>1</sup>A note.', 'higher speeds there.') == 0


def test_prose_about_a_figure_is_still_joined():
    assert joined('Figure 2 shows that drivers go at', '![](a.png)', 'higher speeds.') == 1


def test_wording_of_a_figure_captioned_above_is_left_alone():
    assert joined('Figure 2: A plot.', '![](a.png)', 'Years since 1900', '<sup>1</sup>A note.',
                  'higher speeds there.') == 0


@pytest.mark.parametrize('blocks', [
    ('---', '![](a.png)', 'and then.'),
    ('* * *', '![](a.png)', 'and then.'),
    ('No stop', '![](a.png)', 'ii) second item'),
    ('No stop', '![](a.png)', 'iv. fourth item'),
])
def test_rules_and_roman_numbered_items_are_left_alone(blocks):
    assert joined(*blocks) == 0


@pytest.mark.parametrize('text,fixed', [
    ('- 1. Parent\n  - child\n\n  more\n- next', '1. Parent\n   - child\n\n   more\n- next'),
    ('12. 1. Parent\n    - child', '1. Parent\n   - child'),
    ('- 1. Parent\n  - 2. Child\n    text', '1. Parent\n   2. Child\n      text'),
])
def test_nested_lines_move_with_their_item(text, fixed):
    assert fix_list_markers(text)[0] == fixed
