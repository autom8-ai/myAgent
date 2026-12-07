"""PDF rendering limits. PDFs are generated here with PyMuPDF, so no binary fixtures are committed."""

import pymupdf
from app import pdf
from app.pdf import render_pdf


def make_pdf(pages=1, width=612, height=792):
    document = pymupdf.open()
    for number in range(pages):
        document.new_page(width=width, height=height).insert_text((72, 72), f'page {number + 1}')
    return document.tobytes()


def jpeg_size(data: bytes) -> tuple[int, int]:
    image = pymupdf.Pixmap(data)
    return image.width, image.height


def test_renders_at_most_eight_pages_but_reports_the_full_count():
    rendered = render_pdf(make_pdf(pages=23))
    assert rendered.page_count == 23
    assert len(rendered.pages) == pdf.MAX_PDF_PAGES == 8
