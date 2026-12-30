"""Where a PDF's pages hold pictures.

Marker's layout model can read a figure as a table or as running text, and a
model then transcribes it, sometimes inventing what it says. The PDF itself
records where its raster images are, which shows when a figure was lost.
"""

from __future__ import annotations

import hashlib
from collections import Counter

# Points. Smaller images are icons, bullets and rules.
MIN_WIDTH = 72
MIN_HEIGHT = 36
# An image covering this much of its page is a scan or a background.
MAX_PAGE_SHARE = 0.85
# On a page with no text, a smaller one is still a scan, printed inside margins.
MAX_SHARE_WITHOUT_TEXT = 0.5
# The same image in the same place on this many pages is a logo, a banner or a
# watermark.
REPEATED_ON_PAGES = 3
# An image with more words than this drawn over it is a background to text.
MAX_WORDS_OVER = 3
# Images closer than this are strips of one picture.
JOIN_GAP = 1.5


def figure_rects(path, page_indexes):
    """{page index: [(x0, y0, x1, y1)]} in points from the page's top left.

    Rotated pages are skipped, and so are a scanned PDF's pages without text:
    what is on them is the scan, which may fill only part of a short page.
    """
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c

    def images_of(page):
        return page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=1)

    def placed(page, image):
        """What the image is and where on its page, to the nearest point."""
        left, _, _, top = page.get_bbox()
        l, b, r, t = image.get_bounds()
        data = hashlib.sha256(bytes(image.get_data(decode_simple=False))).digest()
        return data, round(l - left), round(top - t), round(r - l), round(t - b)

    found = {}
    pdf = pdfium.PdfDocument(path)
    try:
        # Counted over the whole PDF, not only the batch of pages asked for.
        pages_with = Counter()
        scans = 0
        for index in range(len(pdf)):
            page = pdf[index]
            images = list(images_of(page))
            pages_with.update({placed(page, image) for image in images})
            scans += _is_scan(page, images)
        scanned = scans > len(pdf) / 2
        for index in page_indexes:
            page = pdf[index]
            if page.get_rotation():
                continue
            left, bottom, right, top = page.get_bbox()
            images = [image for image in images_of(page)
                      if pages_with[placed(page, image)] < REPEATED_ON_PAGES]
            text = page.get_textpage()
            largest = MAX_PAGE_SHARE
            if _wordless(text):
                if scanned:
                    continue
                largest = MAX_SHARE_WITHOUT_TEXT
            rects = []
            for l, b, r, t in _join([image.get_bounds() for image in images]):
                l, b, r, t = max(l, left), max(b, bottom), min(r, right), min(t, top)
                if r - l < MIN_WIDTH or t - b < MIN_HEIGHT:
                    continue
                if (r - l) * (t - b) > largest * (right - left) * (top - bottom):
                    continue
                if len(text.get_text_bounded(l + 2, b + 2, r - 2, t - 2).split()) > MAX_WORDS_OVER:
                    continue
                rects.append((l - left, top - t, r - left, top - b))
            if rects:
                found[index] = sorted(rects, key=lambda rect: (rect[1], rect[0]))
    finally:
        pdf.close()
    return found


def _wordless(textpage):
    return len(textpage.get_text_range().split()) <= MAX_WORDS_OVER


def _is_scan(page, images):
    """Whether one picture covers most of a page without text."""
    left, bottom, right, top = page.get_bbox()
    covered = max(((r - l) * (t - b)
                   for l, b, r, t in _join([image.get_bounds() for image in images])), default=0)
    return (covered > MAX_SHARE_WITHOUT_TEXT * (right - left) * (top - bottom)
            and _wordless(page.get_textpage()))


def _join(rects):
    """Merge rectangles that touch or overlap."""
    joined = []
    for rect in rects:
        while True:
            near = next((other for other in joined if _touch(rect, other)), None)
            if near is None:
                break
            joined.remove(near)
            rect = (min(rect[0], near[0]), min(rect[1], near[1]),
                    max(rect[2], near[2]), max(rect[3], near[3]))
        joined.append(tuple(rect))
    return joined


def _touch(a, b):
    return (a[0] <= b[2] + JOIN_GAP and b[0] <= a[2] + JOIN_GAP
            and a[1] <= b[3] + JOIN_GAP and b[1] <= a[3] + JOIN_GAP)


def share_inside(box, rect):
    """The share of box's area that lies inside rect."""
    width = min(box[2], rect[2]) - max(box[0], rect[0])
    height = min(box[3], rect[3]) - max(box[1], rect[1])
    area = (box[2] - box[0]) * (box[3] - box[1])
    return width * height / area if area > 0 and width > 0 and height > 0 else 0.0
