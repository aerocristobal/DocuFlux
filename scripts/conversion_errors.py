#!/usr/bin/env python3
"""Measure conversion errors by comparing Markdown with its PDF's text layer.

    python scripts/conversion_errors.py input.pdf output.md [--log errors.jsonl]

Reports passages missing from the output, output with no source in the PDF,
numbers that differ and repetition loops, then suggests what to try. Findings
are leads to check by eye: the text layer can be wrong too. Needs pypdfium2.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'shared'))

from conversion_check import analyse, read_pages, track  # noqa: E402


def recommend(result):
    """Next steps suggested by what was found."""
    skipped = Counter(result['skipped_pages'].values())
    steps = []
    if result['loop']:
        steps.append('Repetition loop: reconvert the affected pages, and have the worker '
                     'fail or retry a batch whose output repeats like this.')
    if result['missing']:
        steps.append('Missing passages: check those pages. If they were dropped, reconvert with '
                     'MARKER_MODE=fast (uses the text layer) and compare the two reports. '
                     'Lettering inside figures also shows up here and is not an error.')
    if result['likely_misreads']:
        steps.append('Numbers look misread: check them against the PDF. If confirmed, try '
                     'MARKER_MODE=fast, or correct numbers from the text layer.')
    elif len(result['missing_numbers']) > 5:
        steps.append('Many numbers are missing: look at tables, equations and footnotes on '
                     'those pages.')
    if result['invented']:
        steps.append('Output with no source: check for invented text. Text read from figures '
                     'and LaTeX from equations also show up here and are not errors.')
    if skipped['garbled']:
        steps.append('Garbled text layer: convert with force_ocr, as this PDF\'s own text '
                     'cannot be trusted.')
    if skipped['no text']:
        steps.append('Pages with little or no text were not checked. If they are scans, only '
                     'proofreading can verify them.')
    return steps or ['No errors detected by these checks. Nothing to change.']


def report(result, previous=None):
    lines = []
    if result['coverage'] is None:
        lines.append('Coverage: not measured (no usable text layer)')
    else:
        change = ''
        if previous and previous.get('coverage') is not None:
            change = f" ({result['coverage'] - previous['coverage']:+.2%} since last run)"
        lines.append(f"Coverage: {result['coverage']:.2%} of the text layer found{change}")
    lines.append(f"Words: {result['source_words']} in PDF, {result['output_words']} in output; "
                 f"{len(result['skipped_pages'])} of {result['pages']} pages not checked")
    for title, found in (('Missing passages', result['missing']),
                         ('Output with no source', result['invented'])):
        lines.append(f'{title}: {len(found)}')
        for item in sorted(found, key=lambda i: -i['words'])[:5]:
            page = f"page {item['page']}, " if 'page' in item else ''
            lines.append(f"  {page}{item['words']} words: {item['text']}")
    lines.append(f"Numbers: {len(result['missing_numbers'])} missing, "
                 f"{len(result['extra_numbers'])} extra")
    lines += [f'  {a} in PDF, {b} in output?' for a, b in result['likely_misreads'][:10]]
    if result['loop']:
        lines.append(f"Repetition loop: {result['loop']}")
    lines.append('Next steps:')
    lines += [f'  - {step}' for step in recommend(result)]
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('pdf')
    parser.add_argument('markdown')
    parser.add_argument('--log', help='JSONL file to append this run to')
    parser.add_argument('--json', action='store_true', help='print every finding as JSON')
    args = parser.parse_args(argv)

    with open(args.markdown, encoding='utf-8', errors='replace') as f:
        result = analyse(read_pages(args.pdf), f.read())
    previous = track(args.log, os.path.basename(args.pdf), result) if args.log else None
    if args.json:
        print(json.dumps({**result, 'next_steps': recommend(result)}, indent=2, ensure_ascii=False))
    else:
        print(report(result, previous))


if __name__ == '__main__':
    sys.exit(main())
