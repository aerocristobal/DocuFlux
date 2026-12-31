"""Blocks the OCR model answers with an empty picture are kept as a crop of the page."""
import importlib
import sys
import types
from types import SimpleNamespace

import pytest


class _Id:
    def __init__(self, name, kind):
        self.name, self.block_type = name, kind

    def to_path(self):
        return self.name


def block(name, kind, html='', children=()):
    return SimpleNamespace(id=_Id(name, kind), html=html, children=list(children))


class _PageReference:
    """pdftext's: targets are numbered per page in the order they are added."""

    def __init__(self):
        self.pages = {}

    def add_ref(self, page, coord):
        refs = self.pages.setdefault(page, [])
        if coord not in refs:
            refs.append(coord)
        return f'page-{page}-{refs.index(coord)}'

    def get_refs(self, page):
        return self.pages.get(page, [])


def _merge_links(page, pdf, refs):
    page['urls'] = [refs.add_ref(link['dest_page'], link['dest_pos']) for link in pdf[page['page']]]


@pytest.fixture
def renderer(monkeypatch):
    class MarkdownRenderer:
        image_blocks = ('Figure',)

        def extract_image(self, document, block_id):
            return f'crop of {block_id.name}'

        def extract_html(self, document, output, level=0):
            return output.html, {'figure.jpeg': 'crop of figure'}

    markdown = types.ModuleType('marker.renderers.markdown')
    markdown.MarkdownRenderer = MarkdownRenderer
    settings = types.ModuleType('marker.settings')
    settings.settings = SimpleNamespace(OUTPUT_IMAGE_FORMAT='JPEG')
    schema = types.ModuleType('marker.schema')
    schema.BlockTypes = SimpleNamespace(
        Picture='Picture', PageHeader='PageHeader', PageFooter='PageFooter', Span='Span', Text='Text',
        SectionHeader='SectionHeader', Code='Code')
    polygon = types.ModuleType('marker.schema.polygon')
    polygon.PolygonBox = SimpleNamespace(from_bbox=lambda bbox: SimpleNamespace(bbox=bbox))
    registry = types.ModuleType('marker.schema.registry')
    registry.get_block_class = lambda kind: kind
    code = types.ModuleType('marker.processors.code')
    code.CodeProcessor = lambda: SimpleNamespace(
        format_block=lambda document, block: setattr(block, 'formatted', True))
    extraction = types.ModuleType('pdftext.extraction')
    extraction.add_links_and_refs = None
    pdftext = types.ModuleType('pdftext')
    pdftext.extraction = extraction
    links = types.ModuleType('pdftext.pdf.links')
    links.get_links = lambda page_idx, pdf: pdf[page_idx]  # a fake PDF is its links per page
    links.merge_links = _merge_links
    pdftext_schema = types.ModuleType('pdftext.schema')
    pdftext_schema.PageReference = _PageReference
    for module in (pdftext, extraction, links, pdftext_schema):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setitem(sys.modules, 'pdftext.pdf', types.ModuleType('pdftext.pdf'))
    for module in (schema, polygon, registry):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setitem(sys.modules, 'marker.renderers.markdown', markdown)
    monkeypatch.setitem(sys.modules, 'marker.settings', settings)
    monkeypatch.setitem(sys.modules, 'marker.processors.code', code)
    monkeypatch.delitem(sys.modules, 'tasks.marker_renderer', raising=False)
    yield importlib.import_module('tasks.marker_renderer').CaptureRenderer()
    sys.modules.pop('tasks.marker_renderer', None)


@pytest.mark.parametrize('html', ['<img/>', '<img>', '<p><img alt="" /></p>', '<img src=""/>'])
def test_an_unread_block_becomes_a_picture_of_itself(renderer, html):
    table = block('table', 'Table', html)
    root = block('doc', 'Document', children=[block('group', 'TableGroup', '<ref/>', [table])])
    _, images = renderer.extract_html(None, root)
    assert images == {'figure.jpeg': 'crop of figure', 'table.jpeg': 'crop of table'}
    assert table.html == "<p><img src='table.jpeg'></p>"


@pytest.mark.parametrize('html', [
    '<table><tr><td>Money</td><td><img/></td></tr></table>', '<p>Text</p>', '',
    "<img src='kept.jpeg'>",
])
def test_blocks_with_content_are_left_alone(renderer, html):
    table = block('table', 'Table', html)
    _, images = renderer.extract_html(None, block('doc', 'Document', children=[table]))
    assert table.html == html
    assert list(images) == ['figure.jpeg']


def test_figures_already_saved_whole_are_left_alone(renderer):
    inner = block('inner', 'Text', '<img/>')
    root = block('doc', 'Document', children=[block('fig', 'Figure', '<ref/>', [inner])])
    _, images = renderer.extract_html(None, root)
    assert inner.html == '<img/>'
    assert list(images) == ['figure.jpeg']


# The shape of what the OCR model answers when it reads a picture as a form.
DESCRIBED = ('<img alt="A sign-up form."/>\n'
             '<p>The screenshot displays a sign-up form.</p>')


@pytest.mark.parametrize('html, kept', [
    (DESCRIBED, ''),
    ('<p><img alt="A sign-up form."/></p><p>The screenshot displays a sign-up form.</p>', ''),
    (DESCRIBED + '\n<ul><li>Post</li></ul>', '\n<ul><li>Post</li></ul>'),
])
def test_a_described_picture_becomes_the_picture(renderer, html, kept):
    form = block('form', 'Form', html)
    _, images = renderer.extract_html(None, block('doc', 'Document', children=[form]))
    assert form.html == "<p><img src='form.jpeg'></p>" + kept
    assert images['form.jpeg'] == 'crop of form'


@pytest.mark.parametrize('text', [
    'Turn off the power before you open the case.', 'The page after this one lists the parts.'])
def test_text_that_does_not_describe_the_picture_is_kept(renderer, text):
    form = block('form', 'Form', f'<img alt="A bell icon."/><p>{text}</p>')
    renderer.extract_html(None, block('doc', 'Document', children=[form]))
    assert form.html == f"<p><img src='form.jpeg'></p><p>{text}</p>"


@pytest.mark.parametrize('text', [  # as the model wrote them for two real books
    'The page contains the text "Keeping you informed" and a list of selected services.',
    "The screenshot displays the 'Create Issue' full form for a create issue."])
def test_real_descriptions_are_recognised(renderer, text):
    form = block('form', 'Form', f'<img alt="A form."/>\n<p>{text}</p>')
    renderer.extract_html(None, block('doc', 'Document', children=[form]))
    assert form.html == "<p><img src='form.jpeg'></p>"


def test_a_described_picture_keeps_the_anchor_before_it(renderer):
    anchor = "<content-ref src='/page/0/Reference/1'></content-ref>"
    form = block('form', 'Form', anchor + DESCRIBED)
    renderer.extract_html(None, block('doc', 'Document', children=[form]))
    assert form.html == anchor + "<p><img src='form.jpeg'></p>"


def test_a_picture_without_a_file_is_taken_out_of_a_sentence(renderer):
    text = block('text', 'Text', '<p>Press <img alt="a gear"/> to begin.</p>')
    _, images = renderer.extract_html(None, block('doc', 'Document', children=[text]))
    assert text.html == '<p>Press  to begin.</p>'
    assert list(images) == ['figure.jpeg']


def test_the_description_goes_when_the_figure_is_restored(renderer):
    form = block('form', 'Form', DESCRIBED + '<p>Post</p>')
    form.polygon = SimpleNamespace(bbox=[0, 0, 10, 10])
    page = SimpleNamespace(
        structure=[], contained_blocks=lambda document: [form],
        structure_blocks=lambda document: [],
        add_block=lambda kind, polygon: SimpleNamespace(id='picture'))
    figures = sys.modules['tasks.marker_renderer'].FigureRenderer()
    figures._add_picture(None, page, (0, 0, 10, 10))
    assert form.html == '<p>Post</p>'
    assert page.structure == ['picture']


@pytest.mark.parametrize('html, plain', [
    ('<p>blog.abegong.com/<sup>2014</sup>/<sup>03</sup>/</p>', '<p>blog.abegong.com/2014/03/</p>'),
    # As Marker renders tests/fixtures/pdf/urls.pdf: spaced out, over two blocks.
    ('<p>http://records.example.org/ <sup>2014</sup> /</p><p><sup>03</sup> /desk.html</p>',
     '<p>http://records.example.org/ 2014 /</p><p>03 /desk.html</p>'),
    ('<p>example.org/story/<sup>4411</sup> says</p>', '<p>example.org/story/4411 says</p>'),
    ('<p>http://www.<sup>37</sup>signals.com</p>', '<p>http://www.37signals.com</p>'),
    ("<p><a href='http://a.io/'>http://a.io/p-</a><a href='http://a.io/'><sup>12</sup></a></p>",
     "<p><a href='http://a.io/'>http://a.io/p-</a><a href='http://a.io/'>12</a></p>"),
    ('<p>http://www.wsj.com/articles/SB<sup>10001424052970203</sup></p>',
     '<p>http://www.wsj.com/articles/SB10001424052970203</p>'),
    # Only the link itself tells the end of an address from a footnote.
    ("<p>(<a href='http://bit.ly/2mp2334'>http://bit.ly/</a><sup>2</sup>mp<sup>2334</sup>). It</p>",
     "<p>(<a href='http://bit.ly/2mp2334'>http://bit.ly/</a>2mp2334). It</p>"),
    ("<p>(<a href='http://amzn.to/1K1g10O'>http://amzn.to/</a><sup>1</sup>K1g10<sup>O</sup>)</p>",
     "<p>(<a href='http://amzn.to/1K1g10O'>http://amzn.to/</a>1K1g10O)</p>"),
    # The second part of a wrapped link is its own block, with no "http" in it.
    ("<p>http://a.io/06<a href='http://a.io/06/a-b.html?r=all&_r=0'>/a-</a>b.</p>"
     "<p><a href='http://a.io/06/a-b.html?r=all&_r=0'>html?r=all&amp;_r=</a><sup>0</sup></p>",
     "<p>http://a.io/06<a href='http://a.io/06/a-b.html?r=all&_r=0'>/a-</a>b.</p>"
     "<p><a href='http://a.io/06/a-b.html?r=all&_r=0'>html?r=all&amp;_r=</a>0</p>"),
    # The link goes through a redirect, which holds the address percent-encoded.
    ("<p><a href='http://r.io/url?q=https%3A%2F%2Fa.io%2Ft-92d64e3&sa=D'>https://a.io/t-</a>92d64e<sup>3</sup></p>",
     "<p><a href='http://r.io/url?q=https%3A%2F%2Fa.io%2Ft-92d64e3&sa=D'>https://a.io/t-</a>92d64e3</p>"),
    # A hyphen left from a line break is not in the link's address.
    ("<p><a href='http://a.io/1K1gd0b'>Less</a> (http://a.io/1K-1gd0<sup>b</sup>) by</p>",
     "<p><a href='http://a.io/1K1gd0b'>Less</a> (http://a.io/1K-1gd0b) by</p>"),
    # No link at all, but footnotes are not letters after a query.
    ('<p><sup>*</sup> http://youtu.be/STuh?t=45m5<sup>s</sup></p>',
     '<p><sup>*</sup> http://youtu.be/STuh?t=45m5s</p>'),
])
def test_raised_characters_in_an_address_are_not_superscripts(renderer, html, plain):
    figures = sys.modules['tasks.marker_renderer'].FigureRenderer()
    assert figures.extract_html(None, block('doc', 'Document', html))[0] == plain


@pytest.mark.parametrize('html', [
    '<p>A claim.<sup>3</sup> The area is 4 m<sup>2</sup>, or 9 m/s<sup>2</sup>.</p>',
    '<p>See http://example.org/page.<sup>4</sup> Then more.</p>',
    '<p>(http://example.org/page)<sup>5</sup></p>',
    '<p>http://example.org/page <sup>6</sup></p>',
    '<p>GitHub.com<sup>7</sup></p>',
    '<p>See http://example.org/page<sup>4</sup> for more.</p>',
    "<p><a href='http://example.org/page'>http://example.org/page</a><sup>4</sup> says</p>",
    "<p><a href='http://example.org/'>http://example.org/</a><sup>4</sup> says</p>",
    '<p>See http://example.org/page.<sup>4</sup></p><p>Then more.</p>',
    '<li>http://example.org/page.<sup>4</sup></li><li>Next</li>',
    '<p>on the 4<sup>th</sup> at 4 km/h<sup>2</sup></p>',
    "<p>at http://example.org/.<a href='#page-2-0'><sup>8</sup></a></p>",
    '<p>http://example.org/find?q=1<sup>2</sup></p>',
    "<p><a href='http://example.org/a=1'>Total</a>: x=<sup>1</sup></p>",
    '<p>See www.example.org<sup>1</sup><sup>2</sup> for both.</p>',
])
def test_real_superscripts_stay(renderer, html):
    figures = sys.modules['tasks.marker_renderer'].FigureRenderer()
    assert figures.extract_html(None, block('doc', 'Document', html))[0] == html


def test_link_targets_are_numbered_and_anchored_across_the_whole_pdf(renderer):
    add_links_and_refs = sys.modules['pdftext.extraction'].add_links_and_refs
    link = lambda page, y: {'dest_page': page, 'dest_pos': [0.0, y]}
    pdf = [[link(2, 50.0)], [link(2, 90.0)], []]
    later, target = {'page': 1}, {'page': 2}

    add_links_and_refs([later], pdf)  # one batch holds the second link,
    add_links_and_refs([target], pdf)  # another the page both links point at

    assert later['urls'] == ['page-2-1']
    assert target['refs'] == [[0.0, 50.0], [0.0, 90.0]]


def test_a_page_whose_links_cannot_be_read_does_not_stop_the_others(renderer):
    add_links_and_refs = sys.modules['pdftext.extraction'].add_links_and_refs
    target = {'page': 2}
    pdf = {0: [{'dest_page': 2, 'dest_pos': [0.0, 50.0]}], 2: []}  # reading page 1 raises

    add_links_and_refs([target], pdf)

    assert target['refs'] == [[0.0, 50.0]]


def _footer(*spans):
    """A PageFooter block; each span is (text, left, right) on a page 100 wide."""
    spans = [SimpleNamespace(text=text, polygon=SimpleNamespace(bbox=[left, 95, right, 98]))
             for text, left, right in spans]
    return SimpleNamespace(block_type='PageFooter', html=None, ignore_for_output=True,
                           contained_blocks=lambda document, types: spans)


def _keep_citations(*footers):
    page = SimpleNamespace(polygon=SimpleNamespace(bbox=[0, 0, 100, 100]),
                           structure_blocks=lambda document: list(footers))
    figures = sys.modules['tasks.marker_renderer'].FigureRenderer()
    figures._keep_citations(SimpleNamespace(pages=[page]))


@pytest.mark.parametrize('spans, kept', [
    ([('Reference: 32 CFR 2002.20(b) ', 1, 51), ('6 ', 94, 97)], 'Reference: 32 CFR 2002.20(b)'),
    # The page number comes before the end of the citation in the text layer.
    ([('Reference: 32 CFR 2002.20', 1, 46), (' ', 44, 44), ('12', 93, 96), ('(b)(3) ', 45, 56)],
     'Reference: 32 CFR 2002.20 (b)(3)'),
    # On a left-hand page.
    ([('8', 3, 5), ('Source: A & B', 20, 60)], 'Source: A &amp; B'),
    # One of these footers was printed without its colon.
    ([('Reference 32 CFR 2002.20 ', 1, 50), ('21', 93, 96)], 'Reference 32 CFR 2002.20'),
    # A number inside the citation is not a page number.
    ([('Reference: title ', 1, 30), ('32', 31, 35), (' CFR', 36, 45)], 'Reference: title 32 CFR'),
])
def test_a_footer_that_cites_a_source_is_kept(renderer, spans, kept):
    footer = _footer(*spans)
    _keep_citations(footer)
    assert footer.html == f'<p>{kept}</p>'
    assert footer.ignore_for_output is False


@pytest.mark.parametrize('text', ['13', 'Chapter 3: Data', 'The CUI Handbook', 'Page 4 of 9', ''])
def test_page_numbers_and_running_titles_stay_out(renderer, text):
    footer = _footer((text, 40, 60))
    _keep_citations(footer)
    assert footer.html is None
    assert footer.ignore_for_output is True


@pytest.mark.parametrize('html, ignored', [
    ('<p>Reference: 32 CFR 2002.12</p>', False),
    ('<p>The CUI Handbook</p>', True),
])
def test_a_footer_that_was_read_by_ocr_is_judged_by_its_html(renderer, html, ignored):
    footer = _footer()
    footer.html = html
    footer.raw_text = lambda document: html[3:-4]
    _keep_citations(footer)
    assert footer.html == html
    assert footer.ignore_for_output is ignored


def _paragraph(text, kind='Text', html=None):
    html = f'<p>{text}</p>' if html is None else html
    return SimpleNamespace(block_type=kind, html=html, ignore_for_output=False,
                           raw_text=lambda document: text)


def _join_pages(*pages):
    pages = [SimpleNamespace(structure_blocks=lambda document, blocks=blocks: list(blocks))
             for blocks in pages]
    sys.modules['tasks.marker_renderer'].FigureRenderer()._join_pages(SimpleNamespace(pages=pages))


MARKED = "<p block-type='Text' class='has-continuation'>"


@pytest.mark.parametrize('tail, head', [
    ('we do not try to understand this', 'process. We expect it.'),
    ('for errors,', 'or for damages.'),
    ('a smart infor-', 'mation desk.'),
])
def test_a_paragraph_the_next_page_carries_on_is_marked(renderer, tail, head):
    last = _paragraph(tail)
    _join_pages([last, _paragraph('Reference: 2', 'PageFooter')], [_paragraph(head)])
    assert last.html == f'{MARKED}{tail}</p>'


@pytest.mark.parametrize('last, first', [
    (_paragraph('It ends here.'), _paragraph('and more')),
    (_paragraph('a title without a stop'), _paragraph('The next paragraph.')),
    (_paragraph('choose one of'), _paragraph('a) the first')),
    (_paragraph('read this', 'SectionHeader'), _paragraph('and more')),
    (_paragraph('read this'), _paragraph('and more', 'ListGroup')),
    (_paragraph('read this', html=''), _paragraph('and more')),   # laid out, not OCR'd
])
def test_paragraphs_that_stand_apart_are_left(renderer, last, first):
    html = last.html
    _join_pages([last], [first])
    assert last.html == html


def test_a_picture_between_the_pages_is_left_to_the_later_repair(renderer):
    last = _paragraph('read this')
    _join_pages([last, _paragraph('', 'Picture')], [_paragraph('and more')])
    assert last.html == '<p>read this</p>'


def _fence_code(spans, kind='Text', html=None):
    """Run the code step over one block, and return what stands in its place."""
    spans = [SimpleNamespace(text=text, font=font) for text, font in spans]
    listing = SimpleNamespace(block_type=kind, html=html, polygon=None, page_id=0, structure=[],
                              text_extraction_method='pdftext',
                              contained_blocks=lambda document, kinds: spans)
    blocks = [listing]
    page = SimpleNamespace(structure_blocks=lambda document: blocks,
                           replace_block=lambda old, new: blocks.__setitem__(blocks.index(old), new))
    registry_class = lambda kind: lambda **fields: SimpleNamespace(block_type=kind, **fields)
    module = sys.modules['tasks.marker_renderer']
    original, module.get_block_class = module.get_block_class, registry_class
    try:
        module.FigureRenderer()._fence_code(SimpleNamespace(pages=[page]))
    finally:
        module.get_block_class = original
    return blocks[0]


@pytest.mark.parametrize('kind', ['Text', 'SectionHeader'])
def test_a_monospace_block_becomes_code(renderer, kind):
    block_ = _fence_code([('# a comment', 'ABCDEF+UbuntuMono-Regular')], kind)

    assert block_.block_type == 'Code' and block_.formatted


@pytest.mark.parametrize('spans, html', [
    ([('Here we use ', 'ScalaPro-Regular'), ('Leak(0.25)', 'UbuntuMono-Regular')], None),
    ([('A heading', 'MonotypeCorsiva')], None),
    ([('', 'UbuntuMono-Regular')], None),
    ([('read by OCR', 'UbuntuMono-Regular')], '<p>read by OCR</p>'),
])
def test_other_blocks_stay_as_they_are(renderer, spans, html):
    assert _fence_code(spans, html=html).block_type == 'Text'
