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
