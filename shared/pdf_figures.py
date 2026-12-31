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
# A scan printed inside wide margins covers less of its page than this, but more
# than _MIN_SCAN_SHARE, and lies where the scans of the other pages do.
_MIN_SCAN_SHARE = 0.25
# A drawing on a scanned page is ink without a blank row for this share of the
# page's height. A line of type is much lower.
_DRAWING_HEIGHT = 0.05
# Parts of a drawing closer together than this, as a share of the page's height.
_DRAWING_GAP = 0.03
# Ink this much of the scan is the scan itself: a dark page or a cover.
_WHOLE_SCAN = 0.8
# Pixels per point, enough to keep the blank rows between lines of type.
_SCALE = 2
# Grey levels below this are ink.
_INK = 160


def figure_rects(path, page_indexes):
    """{page index: [(x0, y0, x1, y1)]} in points from the page's top left.

    Rotated pages are skipped. On a scanned PDF's pages without text the only
    image is the scan, so what is reported there is the drawings seen in it.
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
        wordless = []  # (share covered, box) of the largest image on each such page
        for index in range(len(pdf)):
            page = pdf[index]
            images = list(images_of(page))
            pages_with.update({placed(page, image) for image in images})
            if _wordless(page.get_textpage()):
                wordless.append(_largest(page, images))
        scanned = _is_scanned(wordless, len(pdf))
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
                    drawings = _drawings(page, _largest(page, images_of(page))[1])
                    if drawings:
                        found[index] = drawings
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


def _largest(page, images):
    """(share of the page, box to the nearest point) of the largest image."""
    left, bottom, right, top = page.get_bbox()
    boxes = _join([image.get_bounds() for image in images])
    if not boxes:
        return 0, None
    l, b, r, t = max(boxes, key=lambda box: (box[2] - box[0]) * (box[3] - box[1]))
    share = (r - l) * (t - b) / ((right - left) * (top - bottom))
    return share, (round(l), round(b), round(r), round(t))


def _is_scanned(wordless, page_count):
    """Whether most pages are a picture without text: a large one, or one placed
    where those of most other such pages are."""
    boxes = Counter(box for share, box in wordless if share > _MIN_SCAN_SHARE)
    usual, count = boxes.most_common(1)[0] if boxes else (None, 0)
    if count < REPEATED_ON_PAGES or count <= len(wordless) / 2:
        usual = None
    scans = sum(share > MAX_SHARE_WITHOUT_TEXT or (usual is not None and box == usual)
                for share, box in wordless)
    return scans > page_count / 2


def _drawings(page, scan):
    """The drawings on a scanned page: ink too tall to be a line of type."""
    if scan is None:
        return []
    ink = page.render(scale=_SCALE, grayscale=True).to_numpy() < _INK
    ink = ink.reshape(ink.shape[0], ink.shape[1])
    height = ink.shape[0]
    # Runs of rows that hold ink, as [first, one past last].
    runs = []
    for row in ink.any(axis=1).nonzero()[0].tolist():
        if runs and row == runs[-1][1]:
            runs[-1][1] = row + 1
        else:
            runs.append([row, row + 1])
    tall = []
    for first, end in runs:
        if end - first < _DRAWING_HEIGHT * height:
            continue
        if tall and first - tall[-1][1] < _DRAWING_GAP * height:
            tall[-1][1] = end
        else:
            tall.append([first, end])
    scan_area = (scan[2] - scan[0]) * (scan[3] - scan[1])
    drawings = []
    for first, end in tall:
        columns = ink[first:end].any(axis=0).nonzero()[0]
        x0, x1 = int(columns[0]) / _SCALE, (int(columns[-1]) + 1) / _SCALE
        y0, y1 = first / _SCALE, end / _SCALE
        if x1 - x0 < MIN_WIDTH or (x1 - x0) * (y1 - y0) > _WHOLE_SCAN * scan_area:
            continue
        drawings.append((x0, y0, x1, y1))
    return drawings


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
