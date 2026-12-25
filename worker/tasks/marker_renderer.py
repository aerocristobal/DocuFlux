"""Marker renderer for captured pages. Imported by name, only where Marker is installed."""
import re

from marker.renderers.markdown import MarkdownRenderer
from marker.settings import settings

_IMG = re.compile(r'<img\b[^>]*>')
_IMG_WITH_SOURCE = re.compile(r'<img\b[^>]*\bsrc=["\'][^"\']')
_TAG = re.compile(r'<[^>]+>')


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
