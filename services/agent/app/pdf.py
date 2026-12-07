"""PDF to page images for the vision model. Runs in a worker thread; errors never carry document content."""

import math
import time
from dataclasses import dataclass

import pymupdf

MAX_PDF_PAGES = 8
PDF_DPI = 144
PDF_MAX_SIDE_PX = 1600
PDF_JPEG_QUALITY = 80
PDF_OUTPUT_BYTES = 8_000_000  # Total JPEG bytes per PDF; later pages are dropped once this is reached.
PDF_RENDER_SECONDS = 20  # Checked between pages; the route adds a hard bound on top.

# MuPDF prints parser diagnostics to stderr, which can quote document text. Keep them out of logs.
pymupdf.TOOLS.mupdf_display_errors(False)
pymupdf.TOOLS.mupdf_display_warnings(False)


class PdfRejected(Exception):
    """The PDF cannot be rendered. The message names the reason for tests only; it is never returned to clients."""


@dataclass(frozen=True)
class RenderedPdf:
    pages: tuple[bytes, ...]  # JPEG bytes of the first pages, at most MAX_PDF_PAGES
    page_count: int  # Pages in the whole document


def render_pdf(data: bytes) -> RenderedPdf:
    """Render the first pages, bounded by page count, page size, output bytes and time."""
    deadline = time.monotonic() + PDF_RENDER_SECONDS
    try:
        with pymupdf.open(stream=data, filetype='pdf') as document:
            if document.is_encrypted:
                raise PdfRejected('encrypted')
            page_count = document.page_count
            if page_count < 1:
                raise PdfRejected('no pages')
            pages, produced = [], 0
            for index in range(min(page_count, MAX_PDF_PAGES)):
                if time.monotonic() > deadline:
                    break
                page = document[index]
                longest = max(page.rect.width, page.rect.height)
                if not (math.isfinite(longest) and longest > 0):
                    raise PdfRejected('invalid page size')
                # 144 DPI, but the zoom shrinks for oversized pages so the longest side stays within the cap.
                zoom = min(PDF_DPI / 72, PDF_MAX_SIDE_PX / longest)
                pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
                if max(pixmap.width, pixmap.height) > PDF_MAX_SIDE_PX or pixmap.width < 1 or pixmap.height < 1:
                    raise PdfRejected('pixmap size')
                jpeg = pixmap.tobytes('jpeg', jpg_quality=PDF_JPEG_QUALITY)
                if produced + len(jpeg) > PDF_OUTPUT_BYTES:
                    break
                produced += len(jpeg)
                pages.append(jpeg)
    except PdfRejected:
        raise
    except Exception:  # noqa: BLE001 - every parser failure becomes PdfRejected
        # Corrupt, unparsable or otherwise unrenderable input. The cause is deliberately dropped.
        raise PdfRejected('unrenderable') from None
    if not pages:
        raise PdfRejected('no renderable pages')
    return RenderedPdf(pages=tuple(pages), page_count=page_count)
