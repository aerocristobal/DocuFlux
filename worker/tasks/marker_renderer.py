"""Marker renderers for captured pages and PDFs. Imported by name, only where Marker is installed.

Importing this module also changes how pdftext numbers a PDF's internal links.
"""
import logging
import re
from html import escape, unescape
from urllib.parse import unquote

from pdf_figures import figure_rects, share_inside

from marker.processors.code import CodeProcessor
from marker.renderers.markdown import MarkdownRenderer
from marker.schema import BlockTypes
from marker.schema.polygon import PolygonBox
from marker.schema.registry import get_block_class
from marker.settings import settings

import pdftext.extraction
from pdftext.pdf.links import get_links, merge_links
from pdftext.schema import PageReference

_IMG = re.compile(r'<img\b[^>]*>')
_IMG_WITH_SOURCE = re.compile(r'<img\b[^>]*\bsrc=["\'][^"\']')
_TAG = re.compile(r'<[^>]+>')
_SOURCELESS = r'<img\b(?![^>]*\bsrc=["\'][^"\'])[^>]*>'
# How the model opens a description. Any other paragraph may be the document's own
# text, and a description left in does less harm than text left out.
_DESCRIPTION = (r'(?:The|This|An?)\s+(?:[\w-]+\s+){0,2}?'
                r'(?:image|picture|photo|photograph|screenshot|screen|page|figure|diagram|'
                r'illustration|drawing|chart|graph|form|icon|logo)\s+'
                r'(?:shows?|displays?|contains?|depicts?|illustrates?|features?|presents?|includes?)\b')
# A block that starts with a bare <img> is a picture the OCR model described, such
# as one it read as a form. The paragraph after it may be more of the description.
_DESCRIBED_PICTURE = re.compile(
    r'^((?:\s*<content-ref\b[^>]*></content-ref>)*)'
    rf'(?:\s*(?:<p\b[^>]*>\s*{_SOURCELESS}\s*</p>|{_SOURCELESS})'
    rf'(?:\s*<p\b[^>]*>\s*{_DESCRIPTION}.*?</p>)?)+',
    re.DOTALL)
# Tables stay HTML in the Markdown, so an <img> in a cell never becomes a link.
_TABLE_OR_IMG_WITHOUT_SOURCE = re.compile(rf'(<table\b.*?</table>)|{_SOURCELESS}', re.DOTALL)
# A footer that cites something is part of the page, not of the running footer.
_CITATION = re.compile(r'(?:references?|sources?|citations?|authority|notes?)\s*:|references?\s+\d',
                       re.IGNORECASE)
# A page number stands this far to one side of its footer.
_PAGE_NUMBER_EDGE = 0.15
# A paragraph that stops mid-sentence, and one that carries a sentence on.
_STOPS_MID_SENTENCE = re.compile(r'(?:[a-z,;]|[a-z]-)$')
_CARRIES_ON = re.compile(r'[a-z](?![.)]\s)')
# A block almost all in a monospace font is a listing. Prose that names code is not.
_MONOSPACE = re.compile(r'mono(?!type)|courier|consol', re.IGNORECASE)
_CODE_SHARE = 0.9
# Above this share of a figure inside picture blocks, it has been kept already.
_KEPT_SHARE = 0.5
_RAISED = re.compile(r'<sup>([0-9A-Za-z]+)</sup>')
# A tag that the slice of text around a raised part has cut in two, or a whole one.
_TAG_OR_PART = re.compile(r'^[^<>]*>|<[^<>]*(?:>|$)')
_INLINE_TAG = re.compile(r'</?(?:a|b|i|u|em|strong|span|sup|sub|content-ref)\b[^<>]*>')
_HREF = re.compile(r'href=["\']([^"\']+)["\']')
_ADDRESS = re.compile(r'://|\bwww\.|[\w-]\.[a-z]{2,}/')
# What shows that an address goes on, after the raised part or before it.
_ADDRESS_GOES_ON = re.compile(r'[\w/=&%#?~+-]|\.\w')
_UNFINISHED = tuple('/=&%#?~+-_')
# The tail of an address that wrapped into a block of its own, to be recognised.
_TAIL_LENGTH = 8
# A query ending in a digit, such as ?t=45m5, where a letter is no footnote.
_QUERY_DIGIT = re.compile(r'\?\S*\d$')
# Far enough around a raised part to see the address it is in.
_NEARBY = 500


def _add_links_and_refs(pages, pdf):
    """pdftext's function of this name, numbering link targets over the whole PDF.

    A long PDF is converted a batch of pages at a time. pdftext only knows the
    links on the pages it was given, so a target linked from another batch got
    no anchor, and each batch numbered the targets differently.
    """
    refs = PageReference()
    for page_idx in range(len(pdf)):
        try:
            links = get_links(page_idx, pdf)
        except Exception:  # a page of another batch must not fail this one
            logging.warning("Could not read the links of PDF page %s", page_idx + 1, exc_info=True)
            continue
        for link in links:
            target, position = link['dest_page'], link['dest_pos']
            # The same links merge_links makes a target of.
            if target is not None and (position or target != page_idx):
                refs.add_ref(target, position or [0.0, 0.0])
    for page in pages:
        merge_links(page, pdf, refs)
    for page in pages:
        page['refs'] = refs.get_refs(page['page'])


pdftext.extraction.add_links_and_refs = _add_links_and_refs


def _is_empty_picture(html):
    return bool(_IMG.search(html)) and not _IMG_WITH_SOURCE.search(html) and not _TAG.sub('', html).strip()


def _plain_addresses(html):
    """Untags parts of web addresses, whose digits are set raised in some fonts.

    At the end of an address it may also be a footnote marker. There it is untagged
    if a link nearby has it in its address, the address is unfinished without it, or
    it is a letter ending a query.
    """
    def plain(part):
        # The end of a block ends a word; the end of a link or bold text does not.
        return _TAG_OR_PART.sub(' ', _INLINE_TAG.sub('', part))

    def judge(match):
        raised = match[1]
        around = html[max(0, match.start() - _NEARBY):match.end() + _NEARBY]
        before = plain(html[max(0, match.start() - _NEARBY):match.start()])
        # A marker right after this one is not the address going on.
        after = '' if html.startswith('<sup>', match.end()) else plain(
            html[match.end():match.end() + _NEARBY])
        # Spaced out, or split over two blocks, it still sits between slashes.
        if before.rstrip().endswith('/') and after.lstrip().startswith('/'):
            return raised
        word = unescape(re.search(r'\S*$', before)[0])
        # A redirect link holds the address it leads to percent-encoded.
        links = [unescape(link) for link in _HREF.findall(around)]
        links += [unquote(link) for link in links]
        address = _ADDRESS.search(word)
        if not address:
            tail = len(word) >= _TAIL_LENGTH and word.endswith(_UNFINISHED)
            return raised if tail and any(link.endswith(word + raised) for link in links) else match[0]
        if _ADDRESS_GOES_ON.match(after) or len(raised) > 3:  # too long for a footnote
            return raised
        so_far = word[address.start():]
        # A hyphen left from a line break is in the text but not in the link.
        unhyphenated = (so_far + raised).replace('-', '')
        if any(unhyphenated in link.replace('-', '') for link in links):
            return raised
        if len(raised) == 1 and raised.islower() and _QUERY_DIGIT.search(so_far):
            return raised
        complete = any(link.endswith(so_far) for link in links)
        return raised if word.endswith(_UNFINISHED) and not complete else match[0]

    return _RAISED.sub(judge, html)


def _without_page_number(document, page, block):
    """The text of a block, leaving out a number set off to one side of the page."""
    left, _, right, _ = page.polygon.bbox
    margin = (right - left) * _PAGE_NUMBER_EDGE
    return ''.join(
        span.text for span in block.contained_blocks(document, (BlockTypes.Span,))
        if not (span.text.strip().isdigit()
                and (span.polygon.bbox[2] <= left + margin
                     or span.polygon.bbox[0] >= right - margin)))


class CaptureRenderer(MarkdownRenderer):
    """Keeps blocks the OCR model saw as pictures, such as a table with icons in it.

    The model answers those with a bare <img/>, perhaps with a description, which
    would leave an image link without a file.
    """

    def extract_html(self, document, document_output, level=0):
        rescued = {}
        self._rescue(document, document_output, rescued)
        html, images = super().extract_html(document, document_output, level)
        return html, {**images, **rescued}

    def _rescue(self, document, output, rescued):
        for child in output.children or []:
            if child.id.block_type in self.image_blocks:
                continue  # saved whole already
            html = child.html or ''
            described = _DESCRIBED_PICTURE.match(html)
            if described or _is_empty_picture(html):
                name = f"{child.id.to_path()}.{settings.OUTPUT_IMAGE_FORMAT.lower()}"
                rescued[name] = self.extract_image(document, child.id)
                refs, rest = (described[1], html[described.end():]) if described else ('', '')
                child.html = f"{refs}<p><img src='{name}'></p>{rest}"
            else:
                self._rescue(document, child, rescued)
            if child.html:
                child.html = _TABLE_OR_IMG_WITHOUT_SOURCE.sub(lambda m: m[1] or '', child.html)


class FigureRenderer(CaptureRenderer):
    """Adds back a PDF's pictures that no picture block holds, and citing footers.

    Listings set in a monospace font become code blocks.

    What Marker made of a pictured region, such as a table, stays after the
    picture. Web addresses are also freed of superscript tags.
    """

    def extract_html(self, document, document_output, level=0):
        html, images = super().extract_html(document, document_output, level)
        # Only the whole page has each address in one piece.
        return (_plain_addresses(html) if level == 0 else html), images

    def __call__(self, document):
        # First: a listing is not a paragraph for a later step to join.
        try:
            self._fence_code(document)
        except Exception:
            logging.warning("Could not check the PDF's text for code", exc_info=True)
        try:
            self._restore_figures(document)
        except Exception:
            logging.warning("Could not check the PDF for lost figures", exc_info=True)
        try:
            self._keep_citations(document)
        except Exception:
            logging.warning("Could not check the page footers for citations", exc_info=True)
        try:
            self._join_pages(document)
        except Exception:
            logging.warning("Could not join paragraphs across pages", exc_info=True)
        return super().__call__(document)

    def _fence_code(self, document):
        """Make code blocks of the listings Marker read as text or headings."""
        kinds = (BlockTypes.Text, BlockTypes.SectionHeader)
        for page in document.pages:
            for block in list(page.structure_blocks(document)):
                # OCR'd text has no fonts to judge by.
                if block.block_type not in kinds or block.html:
                    continue
                spans = [(len(span.text.strip()), span.font)
                         for span in block.contained_blocks(document, (BlockTypes.Span,))]
                mono = sum(length for length, font in spans if _MONOSPACE.search(font))
                if not mono or mono < _CODE_SHARE * sum(length for length, _ in spans):
                    continue
                code = get_block_class(BlockTypes.Code)(
                    polygon=block.polygon, page_id=block.page_id, structure=block.structure,
                    text_extraction_method=block.text_extraction_method)
                page.replace_block(block, code)
                CodeProcessor().format_block(document, code)

    def _join_pages(self, document):
        """Mark an OCR'd paragraph that the next page carries on.

        Marker joins pages by the layout of their lines, which an OCR'd block,
        holding only HTML, does not have.
        """
        # A kept footer or header stands between the two parts, and is stepped over.
        aside = (BlockTypes.PageHeader, BlockTypes.PageFooter)
        pages = [[block for block in page.structure_blocks(document)
                  if block.block_type not in aside and not block.ignore_for_output]
                 for page in document.pages]
        for before, after in zip(pages, pages[1:]):
            if not before or not after:
                continue
            last, first = before[-1], after[0]
            if not all(b.block_type == BlockTypes.Text and b.html for b in (last, first)):
                continue
            opening = last.html.rfind('<p>')
            if (opening >= 0 and last.html.rstrip().endswith('</p>')
                    and _STOPS_MID_SENTENCE.search(last.raw_text(document).rstrip())
                    and _CARRIES_ON.match(first.raw_text(document).lstrip())):
                last.html = (f"{last.html[:opening]}<p block-type='Text' "
                             f"class='has-continuation'>{last.html[opening + 3:]}")

    def _keep_citations(self, document):
        """Put back the page footers that Marker drops but that cite a source."""
        for page in document.pages:
            for block in page.structure_blocks(document):
                if block.block_type != BlockTypes.PageFooter:
                    continue
                # An OCR'd footer holds its wording as HTML, any other one as spans.
                ocr = bool(block.html)
                text = block.raw_text(document) if ocr else _without_page_number(
                    document, page, block)
                text = ' '.join(text.split())
                if _CITATION.match(text):
                    if not ocr:
                        block.html = f'<p>{escape(text, quote=False)}</p>'
                    block.ignore_for_output = False

    def _restore_figures(self, document):
        pages = {page.page_id: page for page in document.pages}
        for page_id, rects in figure_rects(document.filepath, list(pages)).items():
            page = pages[page_id]
            # An image in a running header or footer was left out on purpose.
            accounted_for = (*self.image_blocks, BlockTypes.PageHeader, BlockTypes.PageFooter)
            pictures = [block.polygon.bbox
                        for block in page.contained_blocks(document, accounted_for)]
            for rect in rects:
                if sum(share_inside(rect, box) for box in pictures) < _KEPT_SHARE:
                    self._add_picture(document, page, rect)

    def _add_picture(self, document, page, rect):
        inside = [block for block in page.contained_blocks(document)
                  if share_inside(block.polygon.bbox, rect) > _KEPT_SHARE]
        for block in inside:
            # The model's description of a picture that is now there to be seen.
            if getattr(block, 'html', None):
                html = _DESCRIBED_PICTURE.sub(r'\1', block.html)
                block.html = re.sub(_SOURCELESS, '', html)
        at = self._position(document, page, rect, {block.id for block in inside})
        polygon = PolygonBox.from_bbox(list(rect))
        picture = page.add_block(get_block_class(BlockTypes.Picture), polygon)
        page.structure = page.structure or []
        page.structure.insert(at, picture.id)

    def _position(self, document, page, rect, inside):
        """Before the first block made from the picture, else the first below it."""
        blocks = page.structure_blocks(document)
        for at, block in enumerate(blocks):
            if block.id in inside or any(c.id in inside for c in block.contained_blocks(document)):
                return at
        middle = (rect[1] + rect[3]) / 2
        return next((at for at, block in enumerate(blocks) if block.polygon.bbox[1] >= middle),
                    len(blocks))
