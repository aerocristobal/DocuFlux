"""Compare converted Markdown with the PDF's text layer.

Used by the worker to flag and correct errors, and by
scripts/conversion_errors.py to report them.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher

GRAM = 3            # words that must match in a row to count as found
MIN_RUN = 8         # shorter gaps are usually reordering or layout noise
MIN_PAGE_WORDS = 5
MAX_GARBLED = 0.05  # share of unreadable characters before a page is not trusted
LOOP_REPEATS = 5    # back-to-back copies that make a loop
LOOP_WORDS = 40     # and the least they must add up to
LOOP_PERIOD = 60    # longest repeating unit looked for

_CJK = r'\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af'
_TOKEN = re.compile(rf'\d+(?:[.,]\d+)*|[{_CJK}]|[^\W\d_{_CJK}]+')


def words(text):
    """Comparable tokens. CJK has no spaces, so each character is one."""
    text = unicodedata.normalize('NFKC', text)  # ligatures, full-width forms
    text = re.sub(r'[\ufffe\x02\u00ad]\s*', '', text)   # pdfium's hyphenation marks
    text = re.sub(r'(?<=[^\W\d])-\s*\n\s*(?=[a-z])', '', text)
    return _TOKEN.findall(text.lower())


def _plain_math(match):
    """LaTeX as a PDF's text layer would have it: 10^{18} extracts as 1018."""
    math = re.sub(r'\\[a-zA-Z]+', ' ', match.group(0))
    return re.sub(r'(?<=\d)\^\{?(?=\d)', '', math)


def markdown_words(markdown):
    # A footnote label stands for the number printed there, if it was one.
    text = re.sub(r'\[\^fn\d+(?:-(\d+))?\]', r' \1 ', markdown)
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)', ' ', text)           # images
    text = re.sub(r'\]\([^)]*\)', ' ', text)                    # link targets
    text = re.sub(r'(?s)<math[^>]*>.*?</math>', _plain_math, text)
    text = re.sub(r'(?<=\d)<sup>(?=\d)', '', text)
    text = re.sub(r'</?[a-zA-Z][^<>]*>', ' ', text)             # HTML tags
    text = re.sub(r'\$\$[^$]+\$\$|\$[^$\n]+\$', _plain_math, text)
    text = re.sub(r'(?m)^\s*(?:\d+\.|[-*+])\s+', ' ', text)     # list markers
    return words(re.sub(r'\\(?=\W)', '', text))


def strip_running_lines(pages):
    """Drop running headers, footers and page numbers, which converters omit.

    Only the first and last two lines of a page can be one. It is one if it
    recurs on most pages, or if a number at its start or end counts up with the
    pages, as the footers of left and right pages do on half of them each.
    """
    def key(line):
        return re.sub(r'\d+', '#', line.strip().lower())

    def folios(line, page):
        ends = re.findall(r'^\d+(?=\s|$)|(?<=\s)\d+$', line.strip())
        return [(key(line), int(n) - page) for n in ends]

    split = [[line for line in page.split('\n') if line.strip()] for page in pages]
    edges = [{i for i in (0, 1, len(p) - 2, len(p) - 1) if 0 <= i < len(p)} for p in split]
    seen = Counter(k for p, at in zip(split, edges) for k in {key(p[i]) for i in at})
    limit = max(3, len(pages) // 2 + 1)
    counted = Counter(f for n, (p, at) in enumerate(zip(split, edges))
                      for f in {f for i in at for f in folios(p[i], n)})
    return ['\n'.join(line for i, line in enumerate(p)
                      if not (len(p) >= 5 and i in at and (line.strip().isdigit()
                                           or (len(pages) >= 4 and seen[key(line)] >= limit)
                                           or any(counted[f] >= 3 for f in folios(line, n)))))
            for n, (p, at) in enumerate(zip(split, edges))]


def page_problem(text):
    """Why a page's text layer cannot be used as a reference, or None."""
    garbled = sum(c == '\ufffd' or unicodedata.category(c) in ('Co', 'Cn') for c in text)
    if garbled > MAX_GARBLED * max(len(text), 1):
        return 'garbled'
    if len(words(text)) < MIN_PAGE_WORDS:
        return 'no text'
    return None


def _grams(tokens):
    return {tuple(tokens[i:i + GRAM]) for i in range(len(tokens) - GRAM + 1)}


def unmatched_runs(tokens, other_grams, surplus):
    """Passages of tokens absent from the other side.

    surplus counts words this side has more of than the other. A run made of
    words that are not surplus has only been moved, as in a reflowed table.
    """
    covered = [False] * len(tokens)
    for i in range(len(tokens) - GRAM + 1):
        if tuple(tokens[i:i + GRAM]) in other_grams:
            covered[i:i + GRAM] = [True] * GRAM
    runs, start = [], None
    for i, found in enumerate(covered + [True]):
        if not found:
            start = i if start is None else start
        elif start is not None:
            run = tokens[start:i]
            if len(run) >= MIN_RUN and sum(surplus[w] > 0 for w in run) >= len(run) / 2:
                runs.append(run)
            start = None
    return runs


def _numbers(tokens):
    plain = (t.replace(',', '') for t in tokens if t[0].isdigit())
    return Counter(t for t in plain if len(t) > 1)


def _alike(a, b):
    return SequenceMatcher(None, a, b).ratio() >= 0.66


def number_mismatches(source, output, everything):
    """(missing, extra, likely misreads) for numbers of two or more digits.

    source is what the output should hold, everything all that the PDF holds.
    """
    missing = _numbers(source) - _numbers(output)
    extra = _numbers(output) - _numbers(everything)
    misreads, unused = [], sorted(extra.elements())
    for number in sorted(missing.elements()):
        close = max((e for e in unused if abs(len(e) - len(number)) <= 1),
                    key=lambda e: SequenceMatcher(None, number, e).ratio(), default=None)
        if close and len(number) >= 3 and _alike(number, close):
            misreads.append((number, close))
            unused.remove(close)
    return sorted(missing.elements()), sorted(extra.elements()), misreads


# A whole number standing alone: not part of a word such as 100K or v2.
_NUMBER = re.compile(r'(?<![\w.,])\d+(?:[.,]\d+)*(?![\w]|[.,]\d)')
# Table cells holding formulae, whose digits the text layer runs together, and
# other parts of a row whose digits are markup.
_FORMULA = re.compile(r'\$|\^|\\[a-zA-Z]|<math|<su[pb]>')
_MARKUP = re.compile(r'<[^<>]*>|\]\([^)]*\)')


def _correctable(row):
    """The row with everything that must not be edited blanked out."""
    cells = (' ' * len(c) if _FORMULA.search(c) else c for c in row.split('|'))
    return _MARKUP.sub(lambda m: ' ' * len(m.group()), '|'.join(cells))


def _subsequence(needle, haystack):
    it = iter(haystack)
    return all(n in it for n in needle)


def _replacements(numbers, lines):
    """Candidates from the text layer for each number of one table row.

    A line of the PDF supports a candidate when it holds at least two of the
    row's other numbers, in order, with the candidate in the same place.
    """
    found = {}
    for i, number in enumerate(numbers):
        before, after = numbers[:i], numbers[i + 1:]
        for line in lines:
            for j, candidate in enumerate(line):
                if candidate == number or ('.' in candidate) != ('.' in number) \
                        or abs(len(candidate) - len(number)) > 1 or not _alike(candidate, number):
                    continue
                left = [n for n in before if n in line[:j]]
                right = [n for n in after if n in line[j + 1:]]
                anchored = len(left) + len(right)
                if (anchored >= 2 and anchored >= len(numbers) - 2
                        and _subsequence(left, line[:j]) and _subsequence(right, line[j + 1:])):
                    found.setdefault(i, set()).add(candidate)
    return found


def correct_table_numbers(markdown, pages):
    """Put back numbers misread in Markdown tables, using the PDF's text layer.

    A number is replaced only if the output has more copies of it than the PDF,
    the replacement is short of copies, and the rest of the row points to one
    line of the PDF. Returns (markdown, [(wrong, right), ...]).
    """
    usable = [p.replace('\r', '') for p in pages if not page_problem(p)]
    lines = [[m.group().replace(',', '') for m in _NUMBER.finditer(line)]
             for page in usable for line in page.split('\n')]
    written = {m.group().replace(',', ''): m.group()
               for page in usable for m in _NUMBER.finditer(page)}
    source = _numbers([n for p in pages for n in words(p)])
    output = _numbers(markdown_words(markdown))
    missing, extra = source - output, output - source

    fixed, rows = [], markdown.split('\n')
    for at, row in enumerate(rows):
        if not row.startswith('|'):
            continue
        spans = list(_NUMBER.finditer(_correctable(row)))
        numbers = [m.group().replace(',', '') for m in spans]
        if len(numbers) < 3 or any(_subsequence(numbers, line) for line in lines):
            continue  # too little to go on, or the PDF has this row as it is
        for i, candidates in sorted(_replacements(numbers, lines).items(), reverse=True):
            wrong = numbers[i]
            candidates = [c for c in candidates if missing[c] > 0]
            if len(candidates) != 1 or extra[wrong] <= 0:
                continue
            right = candidates[0]
            start, end = spans[i].span()
            row = row[:start] + written[right] + row[end:]
            missing[right] -= 1
            extra[wrong] -= 1
            fixed.append((wrong, right))
        rows[at] = row
    return '\n'.join(rows), fixed


def find_loop(tokens):
    """The first passage repeated back-to-back many times, or None."""
    for period in range(1, LOOP_PERIOD + 1):
        same = 0
        for i in range(period, len(tokens)):
            same = same + 1 if tokens[i] == tokens[i - period] else 0
            if same + period >= max(LOOP_WORDS, LOOP_REPEATS * period):
                return ' '.join(tokens[i - period + 1:i + 1])
    return None


def analyse(pages, markdown):
    """Compare the text of each PDF page with the converted Markdown."""
    raw = [p.replace('\r', '') for p in pages]
    pages = strip_running_lines(raw)
    skipped = {n: problem for n, p in enumerate(raw, 1) if (problem := page_problem(p))}
    usable = {n: words(p) for n, p in enumerate(pages, 1) if n not in skipped}
    source = [w for tokens in usable.values() for w in tokens]
    output = markdown_words(markdown)
    lost, added = Counter(source) - Counter(output), Counter(output) - Counter(source)

    output_grams = _grams(output)
    missing = [{'page': n, 'words': len(run), 'text': ' '.join(run[:20])}
               for n, tokens in usable.items()
               for run in unmatched_runs(tokens, output_grams, lost)]
    # A short page or a table still belongs to the source, so match against every page.
    everything = [w for p in raw for w in words(p)]
    invented = [{'words': len(run), 'text': ' '.join(run[:20])}
                for run in unmatched_runs(output, _grams(everything), added)]

    loop = find_loop(output)
    if loop and find_loop(everything):
        loop = None  # the document itself repeats like this

    lost_numbers, new_numbers, misreads = number_mismatches(source, output, everything)
    # Output from a skipped page has no reference, so it cannot be judged.
    if skipped:
        invented, new_numbers = [], []
    missed = sum(m['words'] for m in missing)
    return {
        'pages': len(pages),
        'skipped_pages': skipped,
        'source_words': len(source),
        'output_words': len(output),
        'coverage': round(1 - missed / len(source), 4) if source else None,
        'missing': missing,
        'invented': invented,
        'missing_numbers': lost_numbers,
        'extra_numbers': new_numbers,
        'likely_misreads': misreads,
        'loop': loop,
    }


def read_pages(pdf_path):
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(pdf_path)
    try:
        return [page.get_textpage().get_text_range() for page in pdf]
    finally:
        pdf.close()


def track(log_path, name, result, **extra):
    """Append this run to the log and return the last run of the same document."""
    previous = None
    if os.path.exists(log_path):
        with open(log_path, encoding='utf-8') as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry.get('document') == name:
                    previous = entry
    entry = {'time': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'document': name,
             'coverage': result['coverage'], 'loop': bool(result['loop']),
             'skipped_pages': len(result['skipped_pages']),
             **{k: len(result[k]) for k in ('missing', 'invented', 'missing_numbers',
                                            'extra_numbers', 'likely_misreads')},
             **extra}
    with open(log_path, 'a', encoding='utf-8') as f:
        f.write(json.dumps(entry) + '\n')
    return previous
