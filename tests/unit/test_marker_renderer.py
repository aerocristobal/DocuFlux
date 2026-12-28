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


@pytest.fixture
def renderer(monkeypatch):
    class MarkdownRenderer:
        image_blocks = ('Figure',)

        def extract_image(self, document, block_id):
            return f'crop of {block_id.name}'

        def extract_html(self, document, output, level=0):
            return output, {'figure.jpeg': 'crop of figure'}

    markdown = types.ModuleType('marker.renderers.markdown')
    markdown.MarkdownRenderer = MarkdownRenderer
    settings = types.ModuleType('marker.settings')
    settings.settings = SimpleNamespace(OUTPUT_IMAGE_FORMAT='JPEG')
    schema = types.ModuleType('marker.schema')
    schema.BlockTypes = SimpleNamespace(Picture='Picture')
    polygon = types.ModuleType('marker.schema.polygon')
    polygon.PolygonBox = SimpleNamespace(from_bbox=lambda bbox: SimpleNamespace(bbox=bbox))
    registry = types.ModuleType('marker.schema.registry')
    registry.get_block_class = lambda kind: kind
    for module in (schema, polygon, registry):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setitem(sys.modules, 'marker.renderers.markdown', markdown)
    monkeypatch.setitem(sys.modules, 'marker.settings', settings)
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
