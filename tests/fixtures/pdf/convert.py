"""Convert the fixture PDFs with real Marker, the way the worker does.

Runs inside the worker image (see run.sh): python convert.py PDF_DIR OUT_DIR
Each document is converted in the worker's batch size, so what goes wrong
across batches goes wrong here too.
"""

import os
import sys
from pathlib import Path

from marker.converters.pdf import PdfConverter
from marker.models import create_model_dict
from marker.output import text_from_rendered

import pypdfium2 as pdfium

from batch_join import join_parts, unlink_dangling
from tasks.conversion import MARKER_BATCH_PAGES

source, out = Path(sys.argv[1]), Path(sys.argv[2])
models = create_model_dict()
for path in sorted(source.glob('*.pdf')):
    pdf = pdfium.PdfDocument(path)
    pages, parts = len(pdf), []
    pdf.close()
    images_dir = out / path.stem / 'images'
    images_dir.mkdir(parents=True, exist_ok=True)
    for start in range(0, pages, MARKER_BATCH_PAGES):
        config = {'pdftext_workers': 1,
                  'page_range': list(range(start, min(start + MARKER_BATCH_PAGES, pages)))}
        if os.environ.get('MARKER_MODE'):
            config['mode'] = os.environ['MARKER_MODE']
        converter = PdfConverter(artifact_dict=models, config=config,
                                 renderer=os.environ.get('RENDERER', 'tasks.marker_renderer.FigureRenderer'))
        text, _, images = text_from_rendered(converter(str(path)))
        for name, image in images.items():
            image.convert('RGB').save(images_dir / name)
            text = text.replace(f'({name})', f'(images/{name})')
        parts.append((text, start + 1))
    text, _ = unlink_dangling(join_parts(parts)[0])
    (out / path.stem / f'{path.stem}.md').write_text(text, encoding='utf-8')
    print('converted', path.name, pages, 'pages')
