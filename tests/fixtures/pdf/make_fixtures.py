"""Write the synthetic PDFs that reproduce conversion defects seen on real books.

Everything in them is made up. Run from the repository root to rewrite them:

    python tests/fixtures/pdf/make_fixtures.py
"""

import random
import zlib
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
WIDTH, HEIGHT = 432, 648
# More pages than the worker converts at a time.
LINK_PAGES = 30


class Pdf:
    """Just enough of a PDF writer: text, images, grey boxes and internal links."""

    def __init__(self):
        self.pages = []

    def page(self):
        self.pages.append({'draw': [], 'images': [], 'links': []})
        return self.pages[-1]

    @staticmethod
    def text(page, x, y, words, size=10, bold=False, rise=0):
        """y is measured from the top of the page."""
        escaped = words.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
        page['draw'].append(f'BT /F{2 if bold else 1} {size} Tf {rise} Ts '
                            f'{x} {HEIGHT - y} Td ({escaped}) Tj ET')

    def paragraph(self, page, y, lines, x=54):
        for number, line in enumerate(lines):
            self.text(page, x, y + number * 14, line)

    @staticmethod
    def image(page, x, y, width, picture):
        height = width * picture.height / picture.width
        page['images'].append(picture)
        page['draw'].append(f'q {width} 0 0 {height:.2f} {x} {HEIGHT - y - height:.2f} cm '
                            f'/Im{len(page["images"])} Do Q')

    @staticmethod
    def box(page, x, y, width, height):
        page['draw'].append(f'q 0.92 g {x} {HEIGHT - y - height} {width} {height} re f Q')

    @staticmethod
    def link(page, x, y, width, target):
        page['links'].append((x, HEIGHT - y - 3, x + width, HEIGHT - y + 10, target))

    def save(self, path):
        objects = [None, None,
                   b'<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>',
                   b'<</Type/Font/Subtype/Type1/BaseFont/Helvetica-Bold>>']

        def add(body):
            objects.append(body)
            return len(objects)

        def stream(head, data):
            packed = zlib.compress(data, 9)
            return add(f'<<{head}/Filter/FlateDecode/Length {len(packed)}>>stream\n'.encode()
                       + packed + b'\nendstream')

        numbers = [add(None) for _ in self.pages]
        for number, page in zip(numbers, self.pages):
            xobjects = ''
            for index, picture in enumerate(page['images'], 1):
                image = stream(f'/Type/XObject/Subtype/Image/Width {picture.width}'
                               f'/Height {picture.height}/ColorSpace/DeviceRGB/BitsPerComponent 8',
                               picture.convert('RGB').tobytes())
                xobjects += f'/Im{index} {image} 0 R'
            annots = ' '.join(
                f'{add(self._link(rect, numbers[rect[4]]))} 0 R' for rect in page['links'])
            content = stream('', '\n'.join(page['draw']).encode('latin-1'))
            objects[number - 1] = (
                f'<</Type/Page/Parent 2 0 R/MediaBox[0 0 {WIDTH} {HEIGHT}]/Contents {content} 0 R'
                f'/Annots[{annots}]/Resources<</Font<</F1 3 0 R/F2 4 0 R>>'
                f'/XObject<<{xobjects}>>>>>>').encode()
        kids = ' '.join(f'{number} 0 R' for number in numbers)
        objects[0] = b'<</Type/Catalog/Pages 2 0 R>>'
        objects[1] = f'<</Type/Pages/Kids[{kids}]/Count {len(numbers)}>>'.encode()

        out, offsets = bytearray(b'%PDF-1.4\n'), []
        for number, body in enumerate(objects, 1):
            offsets.append(len(out))
            out += f'{number} 0 obj\n'.encode() + body + b'\nendobj\n'
        start = len(out)
        out += f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'.encode()
        out += ''.join(f'{offset:010d} 00000 n \n' for offset in offsets).encode()
        out += (f'trailer<</Size {len(objects) + 1}/Root 1 0 R>>\n'
                f'startxref\n{start}\n%%EOF\n').encode()
        path.write_bytes(bytes(out))

    @staticmethod
    def _link(rect, target):
        x0, y0, x1, y1, _ = rect
        return (f'<</Type/Annot/Subtype/Link/Rect[{x0} {y0} {x1} {y1}]/Border[0 0 0]'
                f'/Dest[{target} 0 R/XYZ 0 {HEIGHT} 0]>>').encode()


# --- pictures: drawn at twice their printed size -----------------------------

def _canvas(width, height, fill='white'):
    picture = Image.new('RGB', (width, height), fill)
    return picture, ImageDraw.Draw(picture)


def _font(size):
    return ImageFont.load_default(size)


def forms():
    """Two dense application forms side by side."""
    picture, draw = _canvas(660, 260)
    for left, title in ((8, 'HARBOR LIBRARY CARD APPLICATION'), (336, 'Harbor Library Card')):
        draw.rectangle((left, 8, left + 316, 252), outline='black', width=2)
        draw.rectangle((left, 8, left + 316, 32), fill='black')
        draw.text((left + 8, 13), title, fill='white', font=_font(12))
        for row, label in enumerate(['Family name', 'Given name', 'Street address', 'Town',
                                     'Postal code', 'Telephone', 'Signature']):
            top = 40 + row * 30
            draw.text((left + 8, top + 6), label, fill='black', font=_font(11))
            draw.rectangle((left + 112, top, left + 306, top + 24), outline='gray')
            for tick in range(3):
                draw.rectangle((left + 130 + tick * 56, top + 7, left + 140 + tick * 56, top + 17),
                               outline='gray')
    return picture


def handwriting():
    """A plot grid scribbled on ruled paper, too untidy to read reliably."""
    random.seed(7)
    picture, draw = _canvas(660, 440, (246, 246, 252))
    for x in range(10, 660, 92):
        draw.line((x, 10, x + random.randint(-4, 4), 430), fill=(70, 70, 120), width=1)
    for y in range(10, 440, 42):
        draw.line((10, y, 650, y + random.randint(-4, 4)), fill=(70, 70, 120), width=1)
    for column in range(7):
        for row in range(10):
            for line in range(3):
                x, y = 16 + column * 92, 18 + row * 42 + line * 11
                points = [(x + step * 4, y + random.randint(-4, 4))
                          for step in range(random.randint(4, 19))]
                draw.line(points, fill=(30, 30, 140), width=1)
    return picture


def console():
    """A screen of aligned readings, which a layout model tends to call a table."""
    picture, draw = _canvas(600, 330, 'black')
    green = (90, 230, 90)
    draw.text((14, 12), 'SAMPLE ID: A-17        MODE: CHECK        UNITS: 10', fill=green, font=_font(15))
    draw.text((250, 52), 'ACTUAL        TARGET', fill=green, font=_font(15))
    for row, name in enumerate(['FLOW RATE', 'PUMP COUNT', 'RUN TIME', 'ARM ANGLE',
                                'TRAY WIDTH', 'TRAY DEPTH', 'FILTER', 'ADAPTER']):
        value = f'{(row + 1) * 12.5:.6f}'
        draw.text((14, 84 + row * 24), f'{name:<14}', fill=green, font=_font(15))
        draw.text((250, 84 + row * 24), f'{value}    {value}    OK', fill=green, font=_font(15))
    return picture


def sales_table():
    """A table that was printed as a picture."""
    picture, draw = _canvas(660, 250)
    draw.rectangle((0, 0, 660, 36), fill=(30, 50, 110))
    draw.text((10, 9), 'Lamp shipments by colour', fill='white', font=_font(17))
    rows = [('Colour', 'First half', 'Second half', 'Change'), ('Amber', '217', '205', '-5%'),
            ('Blue', '85', '84', '-1%'), ('Green', '39', '74', '90%'), ('Red', '9', '11', '22%'),
            ('Total', '350', '374', '7%')]
    for row, cells in enumerate(rows):
        for column, cell in enumerate(cells):
            draw.text((14 + column * 165, 48 + row * 33), cell, fill='black', font=_font(16))
        draw.line((0, 76 + row * 33, 660, 76 + row * 33), fill='gray')
    return picture


# --- documents ----------------------------------------------------------------

PROSE = ['The harbour library keeps a short record of every change it makes,',
         'so that a new volunteer can see how the lending desk came to work',
         'the way it does. Each figure below shows one stage of that record,',
         'and the paragraphs around it explain what the volunteers learned.']


def figures():
    """Pages 1-4 hold a figure each; page 5 has text on a shaded background."""
    pdf = Pdf()
    for number, (picture, caption) in enumerate(
            [(forms(), 'The application form before and after the redesign.'),
             (handwriting(), 'A planning grid kept by hand.'),
             (console(), 'The readings screen on the sorting machine.'),
             (sales_table(), 'Shipments reported by the lamp supplier.')], 1):
        page = pdf.page()
        pdf.paragraph(page, 60, PROSE)
        pdf.image(page, 51, 130, 330, picture)
        below = 130 + 330 * picture.height / picture.width + 20
        pdf.text(page, 54, below, f'FIGURE 1-{number}', bold=True)
        pdf.text(page, 54, below + 14, caption)
        pdf.paragraph(page, below + 44, PROSE)
    page = pdf.page()
    background = Image.new('RGB', (40, 40), (232, 232, 232))
    pdf.paragraph(page, 60, PROSE)
    pdf.image(page, 54, 130, 320, background)
    pdf.text(page, 70, 160, 'Interview with a volunteer', size=13, bold=True)
    pdf.paragraph(page, 190, PROSE + PROSE, x=70)
    return pdf


# Every page must read differently, or Marker drops the text as repeated boilerplate.
TOPICS = ('binding repairs lamp oil map drawers ferry timetables tide tables chess sets '
          'seed packets radio logs bell ropes ink bottles ladder safety coal deliveries '
          'clock winding stamp albums kite storage net mending bread ovens snow shovels '
          'piano tuning glass jars boot racks compass cases quilt patterns anchor chains '
          'honey frames sail patches key cabinets fog horns paint tins garden twine '
          'window blinds sorting trays reading lamps date stamps').split()


def links():
    """A long book whose first page and index link across it."""
    pdf = Pdf()
    pages = [pdf.page() for _ in range(LINK_PAGES)]
    for number, page in enumerate(pages, 1):
        pdf.text(page, 54, 60, f'Section {number}', size=16, bold=True)
        first, second = TOPICS[2 * number - 2:2 * number]
        pdf.paragraph(page, 90, [
            f'This section is about {first} and {second} in the lending desk store.',
            f'Volunteers noted who last checked the {first}, and why it mattered,',
            f'before anyone moved the {second} to a different shelf.'])
        pdf.text(page, 54, 610, f'{number} | HARBOUR RECORDS', size=8)
    pdf.text(pages[0], 54, 180, 'The closing notes are in the last section.')
    pdf.link(pages[0], 54, 180, 200, LINK_PAGES - 2)
    # A target converted in the same batch as its link, to compare with.
    pdf.text(pages[1], 54, 180, 'The opening rules are in the fourth section.')
    pdf.link(pages[1], 54, 180, 200, 3)
    for row, target in enumerate((2, 8, 14, 27)):
        words = f'lending desk, see section {target}'
        pdf.text(pages[-1], 54, 200 + row * 18, words)
        pdf.link(pages[-1], 54, 200 + row * 18, 180, target - 1)
    return pdf


def urls():
    """An address whose digits have a smaller, higher glyph box than its letters.

    Books set them from another font; here they are smaller and raised, which
    the text extractor judges the same way.
    """
    pdf = Pdf()
    page = pdf.page()
    pdf.paragraph(page, 60, PROSE)
    pdf.text(page, 54, 160, 'The full account is at http://records.example.org/', size=10)
    x = 295
    for words, width, size, rise in (('2014', 23, 8, 4), ('/', 3, 10, 0), ('03', 12, 8, 4),
                                     ('/desk.html', 50, 10, 0)):
        pdf.text(page, x, 160, words, size=size, rise=rise)
        x += width
    pdf.paragraph(page, 190, ['The volunteers keep that page up to date after every meeting,',
                              'and print a copy for the desk at the start of each season.'])
    return pdf


def numbers():
    """Left and right pages with different running footers, as printed books have.

    Neither footer is on more than half the pages.
    """
    pdf = Pdf()
    for number in range(100, 112):
        page = pdf.page()
        pdf.paragraph(page, 60, PROSE)
        if number == 103:
            for row, (name, value) in enumerate([('Item', 'Count'), ('Lamps', '13'), ('Desks', '15'),
                                                 ('Chairs', '12'), ('Shelves', '11')]):
                pdf.text(page, 60, 200 + row * 18, name)
                pdf.text(page, 220, 200 + row * 18, value)
        footer = f'{number} | HARBOUR RECORDS' if number % 2 == 0 else f'THE LENDING DESK | {number}'
        pdf.text(page, 54, 610, footer, size=8)
    return pdf


def logo():
    """A letterhead mark, wider and taller than an icon."""
    picture, draw = _canvas(216, 86, (30, 50, 110))
    draw.text((20, 28), 'HARBOUR', fill='white', font=_font(30))
    return picture


def letterhead():
    """Every page carries the same logo in its header."""
    pdf, mark = Pdf(), logo()
    for number in range(1, 7):
        page = pdf.page()
        pdf.image(page, 54, 24, 108, mark)
        pdf.text(page, 54, 130, f'Minutes, part {number}', size=16, bold=True)
        first, second = TOPICS[2 * number - 2:2 * number]
        pdf.paragraph(page, 160, [
            f'The committee talked about {first} and {second} this month.',
            f'Members agreed to look at the {first} again in the spring.'])
    return pdf


def scan():
    """Pages scanned and then printed inside margins, with no text layer."""
    pdf = Pdf()
    for number in range(1, 3):
        picture, draw = _canvas(720, 1080)
        draw.text((40, 40), f'Ledger sheet {number}', fill='black', font=_font(36))
        for row, line in enumerate(PROSE * 3):
            draw.text((40, 130 + row * 44), line, fill='black', font=_font(19))
        pdf.image(pdf.page(), 36, 54, 360, picture)
    return pdf


DOCUMENTS = {'figures': figures, 'links': links, 'urls': urls, 'numbers': numbers,
             'letterhead': letterhead, 'scan': scan}


if __name__ == '__main__':
    for name, build in DOCUMENTS.items():
        build().save(HERE / f'{name}.pdf')
        print(f'{name}.pdf', (HERE / f'{name}.pdf').stat().st_size, 'bytes')
