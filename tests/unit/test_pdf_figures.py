"""Pictures a PDF holds are kept even when Marker reads them as a table or text."""
import importlib
import sys
import types
from types import SimpleNamespace

import pytest

from pdf_figures import figure_rects, share_inside


def _pdf(path, images, text=(), pages=1, taller=0, grey='80', ink=()):
    """A 600x800 PDF, its pages alike. images: (x, y, width, height) from the bottom left."""
    draw = [f'q {w} 0 0 {h} {x} {y} cm /Im Do Q' for x, y, w, h in images]
    draw += [f'BT /F1 12 Tf {x} {y} Td ({words}) Tj ET' for x, y, words in text]
    draw += [f'{x} {y} {w} {h} re f' for x, y, w, h in ink]
    stream = '\n'.join(draw)
    objects = [
        '<</Type/Catalog/Pages 2 0 R>>',
        f'<</Type/Pages/Kids[{" ".join(["3 0 R", *(f"{7 + i} 0 R" for i in range(pages - 1))])}]'
        f'/Count {pages}>>',
        '<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 800]/Contents 4 0 R'
        '/Resources<</Font<</F1 6 0 R>>/XObject<</Im 5 0 R>>>>>>',
        f'<</Length {len(stream)}>>stream\n{stream}\nendstream',
        '<</Type/XObject/Subtype/Image/Width 1/Height 1/ColorSpace/DeviceGray'
        '/BitsPerComponent 8/Filter/ASCIIHexDecode/Length 3>>'
        f'stream\n{grey}>\nendstream',
        '<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>',
    ]
    # A taller page puts the same drawing further from its top.
    objects += [objects[2].replace('600 800', f'600 {800 + taller * i}') for i in range(1, pages)]
    pdf, offsets = '%PDF-1.4\n', []
    for number, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f'{number} 0 obj\n{body}\nendobj\n'
    start = len(pdf)
    pdf += f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'
    pdf += ''.join(f'{o:010d} 00000 n \n' for o in offsets)
    pdf += f'trailer<</Size {len(objects) + 1}/Root 1 0 R>>\nstartxref\n{start}\n%%EOF'
    path.write_text(pdf)
    return str(path)


def test_a_picture_is_reported_from_the_top_of_the_page(tmp_path):
    path = _pdf(tmp_path / 'a.pdf', [(100, 500, 300, 200)])

    assert figure_rects(path, [0]) == {0: [(100, 100, 400, 300)]}


def test_strips_of_one_picture_are_joined(tmp_path):
    path = _pdf(tmp_path / 'a.pdf', [(100, 500, 300, 100), (100, 600, 300, 100)])

    assert figure_rects(path, [0]) == {0: [(100, 100, 400, 300)]}


@pytest.mark.parametrize('images, text', [
    ([(100, 500, 20, 20)], []),                                        # an icon
    ([(0, 0, 600, 800)], []),                                          # a scanned page
    ([(50, 400, 500, 300)], [(80, 600, 'words set on a shaded box')]),  # a background
])
def test_images_that_are_not_figures_are_ignored(tmp_path, images, text):
    assert figure_rects(_pdf(tmp_path / 'a.pdf', images, text), [0]) == {}


@pytest.mark.parametrize('pages, kept', [(2, True), (3, False)])
def test_an_image_repeated_over_many_pages_is_decoration(tmp_path, pages, kept):
    path = _pdf(tmp_path / 'a.pdf', [(50, 720, 108, 43)], pages=pages)

    assert bool(figure_rects(path, [0])) is kept


def test_a_figure_repeated_in_different_places_is_still_a_figure(tmp_path):
    path = _pdf(tmp_path / 'a.pdf', [(100, 500, 300, 200)], pages=4, taller=100)

    assert figure_rects(path, [0]) == {0: [(100, 100, 400, 300)]}


@pytest.mark.parametrize('text, kept', [
    ([], False),                                             # a scan inside margins
    ([(60, 40, 'A page of the report with a chart above')], True),
])
def test_a_large_image_on_a_page_without_text_is_a_scan(tmp_path, text, kept):
    path = _pdf(tmp_path / 'a.pdf', [(36, 72, 528, 656)], text)

    assert bool(figure_rects(path, [0])) is kept


def _document(path, images_by_page):
    """A PDF of 600x800 pages without text, each with its own images."""
    objects = ['<</Type/Catalog/Pages 2 0 R>>', None,
               '<</Type/XObject/Subtype/Image/Width 1/Height 1/ColorSpace/DeviceGray'
               '/BitsPerComponent 8/Filter/ASCIIHexDecode/Length 3>>stream\n80>\nendstream']
    kids = []
    for images in images_by_page:
        stream = '\n'.join(f'q {w} 0 0 {h} {x} {y} cm /Im Do Q' for x, y, w, h in images)
        number = len(objects) + 1
        kids.append(f'{number} 0 R')
        objects.append(f'<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 800]/Contents {number + 1} 0 R'
                       '/Resources<</XObject<</Im 3 0 R>>>>>>')
        objects.append(f'<</Length {len(stream)}>>stream\n{stream}\nendstream')
    objects[1] = f'<</Type/Pages/Kids[{" ".join(kids)}]/Count {len(kids)}>>'
    pdf, offsets = '%PDF-1.4\n', []
    for number, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f'{number} 0 obj\n{body}\nendobj\n'
    start = len(pdf)
    pdf += f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'
    pdf += ''.join(f'{o:010d} 00000 n \n' for o in offsets)
    pdf += f'trailer<</Size {len(objects) + 1}/Root 1 0 R>>\nstartxref\n{start}\n%%EOF'
    path.write_text(pdf)
    return str(path)


SCAN = [(0, 0, 600, 800)]
SHORT_PAGE = [(30, 500, 320, 190)]


@pytest.mark.parametrize('others, kept', [(SCAN, False), (SHORT_PAGE, True)])
def test_a_short_page_of_a_scanned_book_is_not_a_figure(tmp_path, others, kept):
    path = _document(tmp_path / 'a.pdf', [others, [(31, 501, 320, 190)] if not kept else
                                          [(100, 100, 300, 200)], others])

    assert (1 in figure_rects(path, [1])) is kept


def test_two_charts_on_a_page_without_text_are_not_a_scan(tmp_path):
    charts = [(30, 420, 540, 300), (30, 80, 540, 300)]
    path = _document(tmp_path / 'a.pdf', [charts, [(30, 420, 500, 290)], charts])

    assert len(figure_rects(path, [0])[0]) == 2


def test_share_inside():
    assert share_inside((0, 0, 10, 10), (5, 0, 20, 10)) == 0.5
    assert share_inside((0, 0, 10, 10), (20, 20, 30, 30)) == 0.0


def block(name, kind, bbox, html=None):
    return SimpleNamespace(id=name, block_type=kind, polygon=SimpleNamespace(bbox=bbox),
                           html=html, contained_blocks=lambda document, types=None: [])


class Page:
    page_id = 0

    def __init__(self, *blocks):
        self.blocks = list(blocks)
        self.structure = [b.id for b in blocks]

    def contained_blocks(self, document, kinds=None):
        return [b for b in self.structure_blocks(document) if kinds is None or b.block_type in kinds]

    def structure_blocks(self, document):
        by_id = {b.id: b for b in self.blocks}
        return [by_id[i] for i in self.structure]

    def add_block(self, kind, polygon):
        added = block(f'added{len(self.blocks)}', kind, polygon.bbox)
        self.blocks.append(added)
        return added


@pytest.fixture
def restore(monkeypatch):
    stubs = {
        'marker.renderers.markdown': {'MarkdownRenderer': type('MarkdownRenderer', (), {
            'image_blocks': ('Picture',), '__call__': lambda self, document: 'rendered'})},
        'marker.settings': {'settings': None},
        'marker.processors.code': {'CodeProcessor': None},
        'marker.schema': {'BlockTypes': SimpleNamespace(
            Picture='Picture', PageHeader='PageHeader', PageFooter='PageFooter')},
        'marker.schema.polygon': {'PolygonBox': SimpleNamespace(
            from_bbox=lambda bbox: SimpleNamespace(bbox=bbox))},
        'marker.schema.registry': {'get_block_class': lambda kind: kind},
        'pdftext': {},
        'pdftext.extraction': {},
        'pdftext.pdf': {},
        'pdftext.pdf.links': {'get_links': None, 'merge_links': None},
        'pdftext.schema': {'PageReference': None},
    }
    for name, attributes in stubs.items():
        module = types.ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    sys.modules['pdftext'].extraction = sys.modules['pdftext.extraction']
    monkeypatch.delitem(sys.modules, 'tasks.marker_renderer', raising=False)
    renderer = importlib.import_module('tasks.marker_renderer')

    def run(page, rects):
        monkeypatch.setattr(renderer, 'figure_rects', lambda path, indexes: {0: rects})
        assert renderer.FigureRenderer()(SimpleNamespace(pages=[page], filepath='x')) == 'rendered'
        return [b.block_type for b in page.structure_blocks(None)]

    yield run
    sys.modules.pop('tasks.marker_renderer', None)


FIGURE = (100, 100, 400, 300)


def test_a_figure_read_as_a_table_is_put_back_before_the_table(restore):
    table = block('table', 'Table', (100, 100, 400, 300),
                  '<img alt="invented"/><table><tr><td>a</td></tr></table>')
    page = Page(block('intro', 'Text', (100, 20, 400, 80)), table)

    assert restore(page, [FIGURE]) == ['Text', 'Picture', 'Table']
    assert table.html == '<table><tr><td>a</td></tr></table>'


def test_a_figure_no_block_covers_goes_above_the_text_below_it(restore):
    page = Page(block('intro', 'Text', (100, 20, 400, 80)),
                block('after', 'Caption', (100, 310, 400, 330)))

    assert restore(page, [FIGURE]) == ['Text', 'Picture', 'Caption']


def test_a_figure_marker_kept_is_not_added_again(restore):
    page = Page(block('figure', 'Picture', (105, 105, 395, 295)))

    assert restore(page, [FIGURE]) == ['Picture']


@pytest.mark.parametrize('kind', ['PageHeader', 'PageFooter'])
def test_an_image_in_a_header_or_footer_is_not_added(restore, kind):
    page = Page(block('edge', kind, (100, 100, 400, 300)))

    assert restore(page, [FIGURE]) == [kind]


def test_a_failed_check_leaves_the_conversion_alone(restore, monkeypatch):
    renderer = sys.modules['tasks.marker_renderer']
    monkeypatch.setattr(renderer, 'figure_rects', lambda *a: 1 / 0)

    assert renderer.FigureRenderer()(SimpleNamespace(pages=[], filepath='x')) == 'rendered'


# A scan inside margins so wide that it covers less than half of its page.
NARROW_SCAN = [(120, 120, 368, 560)]


@pytest.mark.parametrize('pages, kept', [(4, False), (2, True)])
def test_images_placed_alike_on_most_wordless_pages_are_scans(tmp_path, pages, kept):
    # Too few pages to tell a scan from a figure printed twice.
    path = _pdf(tmp_path / 'a.pdf', NARROW_SCAN, pages=pages)

    assert bool(figure_rects(path, [0])) is kept


def test_a_drawing_on_a_scanned_page_is_reported_without_the_rest(tmp_path):
    path = _pdf(tmp_path / 'a.pdf', NARROW_SCAN, pages=4, grey='FF',
                ink=[(200, 400, 150, 100),   # a drawing
                     (130, 200, 300, 10)])   # a line of type

    assert figure_rects(path, [0]) == {0: [(200, 300, 350, 400)]}


def test_parts_of_a_drawing_are_reported_together(tmp_path):
    path = _pdf(tmp_path / 'a.pdf', NARROW_SCAN, pages=4, grey='FF',
                ink=[(200, 400, 100, 60), (250, 320, 150, 60)])

    assert figure_rects(path, [0]) == {0: [(200, 340, 400, 480)]}
