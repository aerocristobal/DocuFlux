"""Repair reading order, list numbering, footnotes and split words in Markdown.

Marker writes blocks in page order, so a figure, table or footnote at the foot
or head of a page can land in the middle of a sentence. It also writes a
numbered list item as a list item that starts with its own number ("1. 1.").
Footnotes come out unlinked: the note as a line starting <sup>†</sup>, its
marker in the text often as a plain character. All these repairs are
conservative: what is ambiguous is left as it was.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from batch_join import _ANCHORS, _blocks

# "Figure 2 Death rate" is a caption; "Figure 2 shows" is prose.
_CAPTION = re.compile(r'^\**(?:(?:FIGURE|TABLE)\b'
                      r'|(?:Figure|Table|Fig\.)\s*\d+(?:[-.]\d+)*\**(?:\s*[.:|]|\s+[A-Z]))')
_FOOTNOTE = re.compile(r'^(?:<sup>|\[\^[\w-]+\]:)')
# Belongs to the figure or table above it, and does not make a float by itself.
_FLOAT_NOTE = re.compile(r'^(?:(?:SOURCES?|Sources?|NOTES?|Notes?|References?):|\\\*)')
_NOT_PROSE = re.compile(r'^(?:#|\||>|```|!\[|<|\$\$|(?:[-*_][ \t]*){3,}$)')
# A display equation is part of its sentence, so it is not here or among the floats.
_UNFINISHED = re.compile(r'(?:[A-Za-z0-9,;)\-—]|(?<!\$)\$)$')
# The next part of a split sentence. "a) ..." and "ii) ..." are list items.
_CONTINUATION = re.compile(r'^(?![ivxl]+[.)]\s)[a-z](?![.)]\s)')
_DOUBLED_MARKER = re.compile(
    r'^([ \t]*)(?:[-*+]|\d{1,3}\.)[ \t]+(?=(\d{1,3}\.[ \t]+))')
# The wording inside a figure comes in short pieces, close to its image.
_LABEL_LENGTH = 150
_LABEL_REACH = 8
# A footnote marker: a symbol, or a number printed as a superscript.
_SYMBOL = r'(?:\\\*){1,3}|†{1,3}|‡{1,3}|§{1,2}|¶{1,2}'
_NOTE = re.compile(rf'^(?:[-*+] )?((?:<span id="page-[^"]*"></span>)*)'
                   rf'<sup>({_SYMBOL}|\d{{1,3}})</sup>[ \t]*(?=\S)')
# A line that begins like a note, whether or not it can be made into one.
_NOTE_START = re.compile(rf'^\s*(?:[-*+] )?(?:<span id="page-[^"]*"></span>)*'
                         rf'\[?<sup>({_SYMBOL}|\d{{1,3}})</sup>')
_MARKER = re.compile(
    # A marker Marker already linked to its note is replaced link and all.
    rf'\[(?:<sup>(?P<linked>{_SYMBOL}|\d{{1,3}})</sup>|(?P<symbol>{_SYMBOL}))\]\(#page-[^)\s]*\)'
    r'|(?P<skip>`[^`]*`|(?<!\\)\$\$?[^$]+?(?<!\\)\$\$?'
    r'|\[(?:\\.|[^\[\]\\])*\]\([^)]*\)|\]\([^)]*\)|<(?!sup>)[^<>]*>)'
    rf'|<sup>(?P<raised>{_SYMBOL}|\d{{1,3}})</sup>'
    rf'|(?P<plain>{_SYMBOL})')
# A plain symbol is a marker only where one is printed: after punctuation or
# straight after a word, and not before a number ("5 \* 3", "§ 12").
_BEFORE_PLAIN = re.compile(r'(?:[.,;:!?"”\'’)\]*] ?|[^\W\d_])$')
_AFTER_PLAIN = re.compile(r'$|\s(?!\s*\d)|[,.;:)\]\'"”’]')
# A raised number after a number or a short symbol is a power, as in r² or cm².
# So is one after a bracketed expression, as in (a+b)².
_POWER_BASE = re.compile(r'(?:\d|(?<!\w)[^\W\d_]{1,2}'
                         r'|\((?:[^()]{0,3}|[^()]*(?:[+=×÷*/^−]| - )[^()]*)\))$')
# Blocks between a marker and its note: the rest of the page.
_NOTE_REACH = 20


@dataclass
class FlowResult:
    text: str
    sentences_rejoined: int = 0
    list_markers_fixed: int = 0


@dataclass
class FootnoteResult:
    text: str
    linked: int = 0


def _head(block):
    return _ANCHORS.sub('', block[0].lstrip())


def _is_float(block):
    head = _head(block)
    return (head.startswith(('![', '|', '<table'))
            or bool(_CAPTION.match(head) or _FOOTNOTE.match(head)))


def _length(block):
    return sum(len(line) for line in block)


def _is_figure_text(blocks, at):
    """Whether this block is wording inside a figure rather than body text.

    It is short, only short pieces lie between it and an image, and that image's
    caption is either below this block or above the image.
    """
    if _length(blocks[at]) > _LABEL_LENGTH:
        return False
    for before in range(at - 1, max(at - 1 - _LABEL_REACH, -1), -1):
        head = _head(blocks[before])
        if head.startswith('!['):
            break
        if _length(blocks[before]) > _LABEL_LENGTH or head.startswith('#') or _CAPTION.match(head):
            return False
    else:
        return False
    if before and _CAPTION.match(_head(blocks[before - 1])):
        return True
    # A caption followed by an image or table is that one's, not this figure's.
    return (at + 1 < len(blocks) and bool(_CAPTION.match(_head(blocks[at + 1])))
            and not (at + 2 < len(blocks)
                     and _head(blocks[at + 2]).startswith(('![', '|', '<table'))))


def _join(before, after, document):
    """One block from the two halves of a sentence, or None if they are not that."""
    head = _head(before)
    if _is_float(before) or _NOT_PROSE.match(head) or _FLOAT_NOTE.match(head):
        return None
    tail, rest = before[-1].rstrip(), after[0].lstrip()
    anchors = _ANCHORS.match(rest)[0]
    rest = rest[len(anchors):]
    if not _CONTINUATION.match(rest) or not _UNFINISHED.search(tail):
        return None
    hyphenated = re.search(r'([A-Za-z]+)-$', tail)
    if hyphenated:
        # Keep the hyphen of a word the document also hyphenates within a line.
        compound = f"{hyphenated[1]}-{re.match(r'[a-z]*', rest)[0]}"
        if not re.search(rf'\b{re.escape(compound)}\b', document, re.I):
            tail = tail[:-1]
        line = tail + anchors + rest
    else:
        line = f'{tail} {anchors}{rest}'
    return before[:-1] + [line] + after[1:]


def rejoin_split_sentences(text):
    """Join sentences that floats split, moving the floats after the paragraph.

    Returns (markdown, number of joins).
    """
    blocks = _blocks(text)
    joins, at = 0, 0
    while at < len(blocks):
        end, floats = at + 1, False
        while end < len(blocks):
            if _is_float(blocks[end]):
                floats = True
            elif not _FLOAT_NOTE.match(_head(blocks[end])):
                break
            end += 1
        merged = (_join(blocks[at], blocks[end], text)
                  if floats and end < len(blocks) and not _is_figure_text(blocks, at) else None)
        if merged:
            blocks[at] = merged
            del blocks[end]
            joins += 1  # stay here: the joined paragraph may be split again
        else:
            at += 1
    if not joins:
        return text, 0
    return '\n\n'.join('\n'.join(block) for block in blocks) + '\n', joins


def fix_list_markers(text):
    """Drop the extra marker from list items such as "1. 1." and "- 1.".

    The inner number is the one printed in the document, so it is kept. Lines
    nested in a changed item move with its text.
    Returns (markdown, number of lines changed).
    """
    lines = text.split('\n')
    changed, fenced = 0, False
    items = []  # (column the item's text started at, how far it has moved)
    for n, line in enumerate(lines):
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(' '))
        while items and indent < items[-1][0]:
            items.pop()
        shift = sum(moved for _, moved in items)
        match = None if fenced else _DOUBLED_MARKER.match(line)
        if line.lstrip().startswith('```'):
            fenced = not fenced
        if match:
            column = len(match[1]) + len(match[2])
            items.append((len(match[0]), column - len(match[0])))
            line = match[1] + line[match.end():]
            changed += 1
        if shift:
            line = ' ' * (indent + shift) + line.lstrip(' ')
        lines[n] = line
    return '\n'.join(lines), changed


def _markers(line):
    """(marker, start, end) for each place in a line of text that points to a note."""
    for match in _MARKER.finditer(line):
        before = line[:match.start()]
        marker = match['linked'] or match['symbol'] or match['raised']
        if marker:
            if marker.isdigit():
                if _POWER_BASE.search(before.rstrip('*_')):
                    continue
                # A mass number, as in ¹⁴C.
                if (not before or before[-1].isspace()) and line[match.end():][:1].isalpha():
                    continue
        elif (match['plain'] and _BEFORE_PLAIN.search(before)
                and _AFTER_PLAIN.match(line, match.end())):
            marker = match['plain']
        else:
            continue
        yield marker, match.start(), match.end()


def _text_blocks(lines):
    """The line numbers of each block of text, leaving out code."""
    block, fence, code = [], None, False
    for n, line in enumerate(lines + ['']):
        bare = line.lstrip()
        opens = bare[:3] if bare.startswith(('```', '~~~')) else None
        if fence or opens or not bare:
            if block:
                yield block
            block, code = [], code and not bare
            if fence:
                fence = None if opens == fence else fence
            else:
                fence = opens
            continue
        if not block:
            # Indented and not a list item: a code block.
            code = line.startswith(('    ', '\t')) and not re.match(r'(?:[-*+]|\d+\.)\s', bare)
        if not code:
            block.append(n)
    if block:
        yield block


def link_footnotes(markdown):
    """Make Markdown footnotes of the notes that have exactly one possible marker.

    A note's marker is looked for between the previous note with the same mark
    and the note itself, so marks may start again on every page. Give it a whole
    document: labels are numbered through it.
    """
    lines = markdown.split('\n')
    number = max(map(int, re.findall(r'\[\^fn(\d+)', markdown)), default=0)
    waiting = {}  # marker -> [(block, line, start, end)]
    refs = {}     # line -> [(start, end, label)]
    definitions = {}  # line -> the definition that replaces it
    linked = 0
    for at, block in enumerate(_text_blocks(lines)):
        notes = [_NOTE.match(lines[n]) for n in block]
        if not all(notes):
            starts = [_NOTE_START.match(lines[n]) for n in block]
            # A note that is left as it is still uses up its marker.
            for start in filter(None, starts):
                waiting.pop(start[1], None)
            if not starts[0]:
                for n, start in zip(block, starts):
                    if not start:
                        for marker, begin, end in _markers(lines[n]):
                            waiting.setdefault(marker, []).append((at, n, begin, end))
            continue
        for n, note in zip(block, notes):
            marker = note[2]
            found = [place for place in waiting.pop(marker, ()) if at - place[0] <= _NOTE_REACH]
            if len(found) != 1:
                continue
            number += 1
            linked += 1
            label = f'fn{number}-{marker}' if marker.isdigit() else f'fn{number}'
            _, row, begin, end = found[0]
            refs.setdefault(row, []).append((begin, end, label))
            definitions[n] = f'[^{label}]: {note[1]}{lines[n][note.end():]}'
    if not linked:
        return FootnoteResult(markdown)

    for row, places in refs.items():
        line = lines[row]
        for begin, end, label in sorted(places, reverse=True):
            line = f'{line[:begin].rstrip()}[^{label}]{line[end:]}'
        lines[row] = line
    out = []
    for n, line in enumerate(lines):
        line = definitions.get(n, line)
        # Each definition is its own block; notes left as they were stay a list.
        if out and out[-1].strip() and (n in definitions or (n - 1 in definitions and line.strip())):
            out.append('')
        out.append(line)
    return FootnoteResult('\n'.join(out), linked)


def repair_flow(markdown):
    text, markers = fix_list_markers(markdown)
    text, joins = rejoin_split_sentences(text)
    return FlowResult(text, sentences_rejoined=joins, list_markers_fixed=markers)


# Some fonts draw fi, fl, ff or Th as one glyph, and their text layer reads with a
# space after it: "profi le", "Th e". Code and link addresses are stepped over.
_SPLIT_LIGATURE = re.compile(
    r'(?P<skip>^(?P<fence>```|~~~).*?^(?P=fence)|`[^`\n]*`|\]\([^)\n]*\))'
    r'|(?<![^\W\d_])(?P<head>Th|[^\W\d_]*(?i:ffi|ffl|ff|fi|fl)) (?P<tail>[a-z]+)(?![^\W\d_])',
    re.DOTALL | re.MULTILINE)
# Words of their own that end like a ligature: "off set" is left as two words.
_ENDS_LIKE_LIGATURE = frozenset(
    'bluff cliff cuff if off puff scoff sheriff sci sniff staff stiff stuff tariff whiff'.split())


def join_split_ligatures(markdown):
    """Join the words a ligature has split. Returns (markdown, number of joins).

    Two parts are joined only when the whole word also occurs in the text.
    """
    known = {word.lower() for word in re.findall(r'[^\W\d_]+', markdown)}
    joins = 0

    def join(match):
        nonlocal joins
        head, tail = match['head'], match['tail']
        if (match['skip'] or head.lower() in _ENDS_LIKE_LIGATURE
                or (head + tail).lower() not in known):
            return match[0]
        joins += 1
        return head + tail

    return _SPLIT_LIGATURE.sub(join, markdown), joins
