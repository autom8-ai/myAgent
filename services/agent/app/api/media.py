"""/chat/media: one image, PDF, CSV or XLSX upload per turn, verified by content before use."""

import asyncio
import hashlib
import io
import json
import zipfile
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse

from ..media import XLSX_MIME_TYPE, Media
from ..pdf import PdfRejected, render_pdf
from .auth import require_token
from .chat import ID_PATTERN, run_turn
from .limits import MEDIA_FILE_LIMIT

router = APIRouter()

IMAGE_MIME_TYPES = frozenset({'image/jpeg', 'image/png', 'image/webp'})
PDF_MIME_TYPE = 'application/pdf'
MEDIA_MIME_TYPES = IMAGE_MIME_TYPES | {PDF_MIME_TYPE}
# Names clients give CSV files. Accepted only while code execution is enabled.
CSV_ALIASES = frozenset({'text/csv', 'text/comma-separated-values', 'application/csv', 'application/vnd.ms-excel'})
DEFAULT_CAPTIONS = {'image': '(image)', 'pdf': '(pdf)', 'data': '(data file)'}
PDF_RENDER_TIMEOUT_SECONDS = 25  # Hard bound around the thread; the renderer also stops between pages.


def sniff_image(data: bytes) -> str | None:
    """MIME type from magic bytes. A declared type must match this, or the file is rejected."""
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG'):
        return 'image/png'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


def sniff_media(data: bytes) -> str | None:
    """MIME type from magic bytes for an image or a PDF."""
    if data.startswith(b'%PDF-'):
        return PDF_MIME_TYPE
    return sniff_image(data)


def sniff_data(data: bytes, declared: str) -> str | None:
    """MIME type of a CSV or XLSX upload whose content matches its declared type, else None."""
    if declared == XLSX_MIME_TYPE:
        # Only the archive directory is read here. Parsing happens in the isolated runner.
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return XLSX_MIME_TYPE if 'xl/workbook.xml' in archive.namelist() else None
        except (zipfile.BadZipFile, OSError, ValueError):
            return None
    if declared in CSV_ALIASES and b'\x00' not in data and not data.startswith((b'%PDF-', b'PK\x03\x04')):
        return 'text/csv'
    return None


def media_digest(message: str, media: Media) -> str:
    """Receipt digest for a media turn: commits to the text and the media hash, never the bytes."""
    media_hash = hashlib.sha256(media.data).hexdigest()
    return hashlib.sha256(json.dumps([message, media.mime_type, media_hash]).encode()).hexdigest()


def unsupported() -> JSONResponse:
    return JSONResponse(status_code=415, content={'error': 'unsupported_media'})


@router.post('/chat/media', dependencies=[Depends(require_token)])
async def chat_media(
    request: Request,
    session_id: Annotated[str, Form(min_length=1, max_length=100, pattern=ID_PATTERN)],
    request_id: Annotated[str, Form(min_length=1, max_length=100, pattern=ID_PATTERN)],
    file: Annotated[UploadFile, File()],
    message: Annotated[str | None, Form(min_length=1, max_length=16000)] = None,
):
    state = request.app.state
    form = await request.form()  # Starlette caches the parsed form, so this does not reread the body.
    if len(form.getlist('file')) != 1:
        return JSONResponse(status_code=422, content={'error': 'invalid_request'})
    data = await file.read(MEDIA_FILE_LIMIT + 1)
    if len(data) > MEDIA_FILE_LIMIT:
        return JSONResponse(status_code=413, content={'error': 'media_too_large'})
    declared = (file.content_type or '').split(';', 1)[0].strip().lower()

    data_type = await asyncio.to_thread(sniff_data, data, declared) if data else None
    if data_type is not None:
        if not state.settings.adk_code_execution_enabled:
            return unsupported()
        media, text = Media(mime_type=data_type, data=data), message or DEFAULT_CAPTIONS['data']
    else:
        if not data or declared not in MEDIA_MIME_TYPES or sniff_media(data) != declared:
            return unsupported()
        if state.runtime.route_for({'text', 'image'}) is None:
            return unsupported()
        if declared == PDF_MIME_TYPE:
            # Rendering happens before the receipt, so a rejected PDF never leaves a stuck "running" receipt.
            try:
                async with asyncio.timeout(PDF_RENDER_TIMEOUT_SECONDS):
                    rendered = await asyncio.to_thread(render_pdf, data)
            except (PdfRejected, TimeoutError):
                return unsupported()
            media = Media(mime_type=declared, data=data, pages=rendered.pages, total_pages=rendered.page_count)
            text = message or DEFAULT_CAPTIONS['pdf']
        else:
            media, text = Media(mime_type=declared, data=data), message or DEFAULT_CAPTIONS['image']
    outcome = await run_turn(state, session_id, request_id, text, media_digest(text, media), media)
    return outcome.response()
