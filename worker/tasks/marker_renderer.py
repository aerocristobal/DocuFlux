"""Marker renderers for captured pages and PDFs. Imported by name, only where Marker is installed."""
import logging
import re

from pdf_figures import figure_rects, share_inside

from marker.renderers.markdown import MarkdownRenderer
from marker.schema import BlockTypes
from marker.schema.polygon import PolygonBox
from marker.schema.registry import get_block_class
from marker.settings import settings

_IMG = re.compile(r'<img\b[^>]*>')
_IMG_WITH_SOURCE = re.compile(r'<img\b[^>]*\bsrc=["\'][^"\']')
_TAG = re.compile(r'<[^>]+>')
_IMG_WITHOUT_SOURCE = re.compile(r'<img\b(?![^>]*\bsrc=["\'][^"\'])[^>]*>')
# Above this share of a figure inside picture blocks, it has been kept already.
_KEPT_SHARE = 0.5


def _is_empty_picture(html):
    return bool(_IMG.search(html)) and not _IMG_WITH_SOURCE.search(html) and not _TAG.sub('', html).strip()


class CaptureRenderer(MarkdownRenderer):
    """Keeps blocks the OCR model could not read, such as a table with icons in it.

    The model answers those with a bare <img/>, which would leave nothing in the document.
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
            if _is_empty_picture(child.html or ''):
                name = f"{child.id.to_path()}.{settings.OUTPUT_IMAGE_FORMAT.lower()}"
                rescued[name] = self.extract_image(document, child.id)
                child.html = f"<p><img src='{name}'></p>"
            else:
                self._rescue(document, child, rescued)


class FigureRenderer(MarkdownRenderer):
    """Adds back a PDF's pictures that no picture block holds.

    What Marker made of the region, such as a table, stays after the picture.
    """

    def __call__(self, document):
        try:
            self._restore_figures(document)
        except Exception:
            logging.warning("Could not check the PDF for lost figures", exc_info=True)
        return super().__call__(document)

    def _restore_figures(self, document):
        pages = {page.page_id: page for page in document.pages}
        for page_id, rects in figure_rects(document.filepath, list(pages)).items():
            page = pages[page_id]
            pictures = [block.polygon.bbox
                        for block in page.contained_blocks(document, self.image_blocks)]
            for rect in rects:
                if sum(share_inside(rect, box) for box in pictures) < _KEPT_SHARE:
                    self._add_picture(document, page, rect)

    def _add_picture(self, document, page, rect):
        inside = [block for block in page.contained_blocks(document)
                  if share_inside(block.polygon.bbox, rect) > _KEPT_SHARE]
        for block in inside:
            # The model's description of a picture that is now there to be seen.
            if getattr(block, 'html', None):
                block.html = _IMG_WITHOUT_SOURCE.sub('', block.html)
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
