"""PPTX slide breaks (shared/pptx_slide_breaks.lua), run through the real Pandoc."""
import re
import shutil
import subprocess
import zipfile

import pytest

from pandoc_options import PPTX_ARGS, build_pandoc_cmd

pytestmark = pytest.mark.unit

needs_pandoc = pytest.mark.skipif(shutil.which('pandoc') is None, reason='pandoc not installed')

# A 1x1 PNG.
PNG = bytes.fromhex(
    '89504e470d0a1a0a0000000d4948445200000001000000010806000000'
    '1f15c4890000000d4944415478da63fcffffff7f0009fb03fd2a86e38a'
    '0000000049454e44ae426082')


def slide_texts(tmp_path, markdown):
    """Convert markdown to PPTX and return the text runs of each slide, joined."""
    (tmp_path / 'i.png').write_bytes(PNG)
    (tmp_path / 'in.md').write_text(markdown)
    cmd = build_pandoc_cmd('markdown', 'pptx', 'in.md', 'out.pptx')
    subprocess.run(cmd, cwd=tmp_path, check=True, capture_output=True, timeout=60)
    with zipfile.ZipFile(tmp_path / 'out.pptx') as deck:
        names = sorted((n for n in deck.namelist() if re.match(r'ppt/slides/slide\d+\.xml$', n)),
                       key=lambda n: int(re.findall(r'\d+', n)[0]))
        return [' '.join(re.findall(r'<a:t>(.*?)</a:t>', deck.read(n).decode())).split()
                for n in names]


def test_only_pptx_gets_the_filter():
    assert PPTX_ARGS[0] in build_pandoc_cmd('markdown', 'pptx', 'in.md', 'out.pptx')
    assert PPTX_ARGS[0] not in build_pandoc_cmd('markdown', 'docx', 'in.md', 'out.docx')


@needs_pandoc
@pytest.mark.parametrize('markdown, slides', [
    pytest.param('# A\n\nintro\n\n| h |\n|---|\n| cell |\n',
                 [['A', 'intro'], ['h', 'cell']], id='text-then-table'),
    pytest.param('# A\n\nintro\n\n![cap](i.png)\n\nafter\n',
                 [['A', 'intro'], ['cap'], ['after']], id='text-then-figure'),
    pytest.param('# A\n\nintro\n\n![](i.png)\n',
                 [['A', 'intro'], []], id='text-then-bare-picture'),
    pytest.param('# A\n\n| h |\n|---|\n| cell |\n',
                 [['A', 'h', 'cell']], id='table-stays-with-slide-heading'),
    pytest.param('# A\n\nintro\n\n## Sub\n\n| h |\n|---|\n| cell |\n',
                 [['A', 'intro', 'Sub'], ['h', 'cell']], id='table-under-subheading'),
])
def test_tables_and_pictures_break_slides(tmp_path, markdown, slides):
    assert slide_texts(tmp_path, markdown) == slides
