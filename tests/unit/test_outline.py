"""Heading levels taken from PDF bookmarks."""

from outline import apply_outline

BOOKMARKS = [(0, 'Chapter 1: Foundations'), (1, 'Scope'), (1, 'Conclusion'),
             (0, 'Chapter 2: Quality'), (1, 'Conclusion')]


def _levels(text):
    return [(line.split(' ')[0].count('#'), line.split(' ', 1)[1])
            for line in text.split('\n') if line.startswith('#')]


def test_headings_take_the_level_of_their_bookmark():
    text, matched = apply_outline(
        '# 1\n\n### Foundations\n\n# **Scope**\n\n## A detail\n\n#### Conclusion\n\n'
        '## Quality\n\n# Conclusion', BOOKMARKS)

    assert matched == 5
    assert _levels(text) == [(1, '1'), (1, 'Foundations'), (2, '**Scope**'), (3, 'A detail'),
                             (2, 'Conclusion'), (1, 'Quality'), (2, 'Conclusion')]


def test_printed_contents_entries_and_code_do_not_take_matches():
    contents = '### [Scope](#page-9-0) 4'
    text, _ = apply_outline(
        f'{contents}\n\n```\n# Scope\n```\n\n# Foundations\n\n# Scope\n\n# Conclusion\n\n'
        '# Quality\n\n# Conclusion', BOOKMARKS)

    assert text.startswith(f'{contents}\n\n```\n# Scope\n```\n\n# Foundations\n\n## Scope')


def test_bookmarks_that_do_not_describe_the_document_are_ignored():
    markdown = '# Cover\n\n### Something else'

    assert apply_outline(markdown, [(0, 'Cover'), (1, 'Page 2'), (1, 'Page 3')]) == (markdown, 0)
    assert apply_outline(markdown, []) == (markdown, 0)


def test_a_chapter_headed_with_its_number_matches():
    text, matched = apply_outline('### **1 Foundations**\n\n# Scope\n\n# Conclusion\n\n### 2 Quality', BOOKMARKS)

    assert matched == 4
    assert _levels(text) == [(1, '**1 Foundations**'), (2, 'Scope'), (2, 'Conclusion'), (1, '2 Quality')]
