"""Sentences split by floats are rejoined, and doubled list markers are fixed."""
import pytest

from conversion_check import markdown_words
from flow_postprocess import (fix_list_markers, join_split_ligatures, link_footnotes,
                              rejoin_split_sentences, repair_flow)


def doc(*blocks):
    return '\n\n'.join(blocks) + '\n'


@pytest.mark.parametrize('floats', [
    ('<sup>7</sup> *Ibid.*',),
    ('<sup>7</sup> *Ibid.*', '<sup>8</sup> *American Psychologist*, p. 409.'),
    ('![](images/a.jpeg)', 'FIGURE 1-5 Death rate and density'),
    ('**TABLE 3-1**  \nSeats', '| a | b |\n| --- | --- |\n| 1 | 2 |', 'SOURCE: *Gallup*'),
    ('<span id="page-3-0"></span>![](images/a.jpeg)',),
    ('Figure 2: A plot.', '![](images/a.jpeg)'),
    ('![](images/a.jpeg)', 'Reference: 32 CFR 2002.20(b)'),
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


def test_symbol_notes_are_linked_to_plain_markers():
    result = link_footnotes(doc(
        'It is rising. † Then it stops.\\*',
        r'<sup>\*</sup> Drucker, 317.',
        '- <sup>†</sup> http://example.org/a'))

    assert result.linked == 2
    assert result.text == doc(
        'It is rising.[^fn2] Then it stops.[^fn1]',
        '[^fn1]: Drucker, 317.',
        '[^fn2]: http://example.org/a')


def test_marks_start_again_after_each_note():
    result = link_footnotes(doc('One.†', '<sup>†</sup> first', 'Two.†', '<sup>†</sup> second'))

    assert result.text == doc('One.[^fn1]', '[^fn1]: first', 'Two.[^fn2]', '[^fn2]: second')


def test_raised_numbers_keep_their_printed_number():
    result = link_footnotes(doc('As Dahl put it.<sup>12</sup> Wold', '<sup>12</sup> Dahl, p. 88.'))

    assert result.text == doc('As Dahl put it.[^fn1-12] Wold', '[^fn1-12]: Dahl, p. 88.')
    assert markdown_words(result.text).count('12') == 2


@pytest.mark.parametrize('blocks', [
    ('One.† Two.†', '<sup>†</sup> which?'),                       # two candidates
    ('No marker here.', '<sup>†</sup> orphan'),
    ('Area is 5 \\* 3 wide.', r'<sup>\*</sup> note'),             # multiplication
    ('See § 12 of the act.', '<sup>§</sup> note'),                # a section sign
    ('The fit r<sup>2</sup> is high.', '<sup>2</sup> note'),      # a power
    ('Code `a†` and $x†$ only.', '<sup>†</sup> note'),
    ('Far away.†', *['Filler.'] * 20, '<sup>†</sup> note'),
    ('Table.<sup>a</sup>', '<sup>a</sup> table note'),
])
def test_an_unclear_footnote_is_left_as_it_was(blocks):
    assert link_footnotes(doc(*blocks)).text == doc(*blocks)


def test_linking_again_changes_nothing_and_labels_stay_unique():
    once = link_footnotes(doc('A.†', '<sup>†</sup> a')).text
    again = link_footnotes(once + '\n' + doc('B.†', '<sup>†</sup> b'))

    assert link_footnotes(once).text == once
    assert '[^fn2]: b' in again.text


def test_a_note_left_as_it_is_uses_up_its_marker():
    source = doc('Page one.†', '<sup>†</sup> first note\nwraps', 'Page two.',
                 '<sup>†</sup> second note')

    assert link_footnotes(source).text == source


def test_a_linked_marker_is_replaced_link_and_all():
    result = link_footnotes(doc('Claim.[<sup>8</sup>](#page-2-0)', '<sup>8</sup> Source.'))

    assert result.text == doc('Claim.[^fn1-8]', '[^fn1-8]: Source.')


@pytest.mark.parametrize('body', [
    'text\n```\ncode†\n```',
    'Run:\n\n  ```\n  code†\n\n  more†\n  ```',
    'Run:\n\n    code†',
    '[a† link](http://example.org)',
])
def test_code_and_link_text_are_not_rewritten(body):
    source = doc(body, '<sup>†</sup> note')

    assert link_footnotes(source).text == source


@pytest.mark.parametrize('body', [
    'Dated by <sup>2</sup>H methods.', 'So (a+b)<sup>2</sup> follows.',
])
def test_isotopes_and_powers_are_not_markers(body):
    source = doc(body, '<sup>2</sup> note')

    assert link_footnotes(source).text == source


def test_a_footnote_after_a_bracketed_year_is_linked():
    result = link_footnotes(doc('Shown (1968)<sup>2</sup> here.', '<sup>2</sup> note'))

    assert result.linked == 1


@pytest.mark.parametrize('split, whole', [
    ('Your profi le', 'Your profile'), ('Th e end', 'The end'), ('a signifi cant', 'a significant'),
    ('| fi ll in |', '| fill in |'), ('**Fi rst**', '**First**'), ('diffi cult', 'difficult'),
])
def test_a_word_split_after_a_ligature_is_joined(split, whole):
    source = doc(split, 'profile the significant fill first difficult')

    assert join_split_ligatures(source) == (doc(whole, 'profile the significant fill first difficult'), 1)


@pytest.mark.parametrize('text', [
    'The sci fi lms.',  # "film" is not in this text
    'Turn it off set aside. An offset.',
    'Run `profi le` now. A profile.',
    '```\nprofi le\n```\n\nA profile.',
    '[a](images/profi le.png) A profile.',
    'Profi Le and a profile.',
])
def test_words_that_may_be_meant_apart_are_left(text):
    assert join_split_ligatures(text) == (text, 0)
