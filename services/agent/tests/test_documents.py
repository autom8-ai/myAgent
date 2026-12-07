"""Document tools: generation helpers, image embedding, and turn-context registration."""

import httpx
from app.context import _turn
from app.documents import (
    DocumentToolset,
    _fetch_images,
    _make_docx_bytes,
    _make_pdf_bytes,
    _make_xlsx_bytes,
    document_tools,
)

# ------------------------------------------------------------------ helpers


# ------------------------------------------------------------ PDF generation


def test_make_pdf_bytes_returns_pdf_magic():
    data = _make_pdf_bytes('My Title', 'Hello world.', {})
    assert data.startswith(b'%PDF-')


# ----------------------------------------------------------- DOCX generation


def test_make_docx_bytes_returns_zip_magic():
    data = _make_docx_bytes('My Title', 'Hello world.', {})
    assert data[:2] == b'PK'


# ----------------------------------------------------------- XLSX generation


def test_make_xlsx_bytes_returns_zip_magic():
    data = _make_xlsx_bytes('Title', 'Sheet1', ['A', 'B', 'C'], [[1, 2, 3], [4, 5, 6]])
    assert data[:2] == b'PK'


# -------------------------------------------------- document_tools factory


# -------------------------------------------------- _turn context registration


async def test_create_pdf_registers_attachment():
    tools = document_tools(None)
    tool = next(t for t in tools if t.name == 'create_pdf_document')
    ctx = {'attachments': []}
    token = _turn.set(ctx)
    try:
        result = await tool.run_async(
            args={'title': 'Test', 'content': 'Hello.', 'filename': 'test.pdf'}, tool_context=None
        )
    finally:
        _turn.reset(token)
    assert result == {'status': 'ok', 'name': 'test.pdf'}
    assert len(ctx['attachments']) == 1
    att = ctx['attachments'][0]
    assert att['name'] == 'test.pdf'
    assert att['mime_type'] == 'application/pdf'
    assert att['data'].startswith(b'%PDF-')


# -------------------------------------------------- image fetching & embedding

# Minimal valid 1x1 JPEG
_JPEG_1X1 = (
    b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00'
    b'\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t'
    b'\x08\n\x0c\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a'
    b"\x1f\x1e\x1d\x1a\x1c\x1c $.' \",#\x1c\x1c(7),01444\x1f'9=82<.342\x1e!"
    b'\x1b\x1c\x1c\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00'
    b'\xff\xc4\x00\x1f\x00\x00\x01\x05\x01\x01\x01\x01\x01\x01\x00\x00'
    b'\x00\x00\x00\x00\x00\x00\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b'
    b'\xff\xc4\x00\xb5\x10\x00\x02\x01\x03\x03\x02\x04\x03\x05\x05\x04'
    b'\x04\x00\x00\x01}\x01\x02\x03\x00\x04\x11\x05\x12!1A\x06\x13Qa'
    b'\x07"q\x142\x81\x91\xa1\x08#B\xb1\xc1\x15R\xd1\xf0$3br'
    b"\x82\t\n\x16\x17\x18\x19\x1a%&'()*456789:CDEFGHIJSTUVWXYZ"
    b'cdefghijstuvwxyz\x83\x84\x85\x86\x87\x88\x89\x8a\x92\x93\x94\x95'
    b'\x96\x97\x98\x99\x9a\xa2\xa3\xa4\xa5\xa6\xa7\xa8\xa9\xaa\xb2\xb3'
    b'\xb4\xb5\xb6\xb7\xb8\xb9\xba\xc2\xc3\xc4\xc5\xc6\xc7\xc8\xc9\xca'
    b'\xd2\xd3\xd4\xd5\xd6\xd7\xd8\xd9\xda\xe1\xe2\xe3\xe4\xe5\xe6\xe7'
    b'\xe8\xe9\xea\xf1\xf2\xf3\xf4\xf5\xf6\xf7\xf8\xf9\xfa'
    b'\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xfb\xd4P\x00\x00\x00\xff\xd9'
)


async def test_pdf_tool_refuses_when_the_turn_cannot_deliver_files():
    tool = next(t for t in document_tools(None) if t.name == 'create_pdf_document')
    token = _turn.set({'attachments': None})
    try:
        result = await tool.run_async(args={'title': 'T', 'content': 'x', 'filename': 'a.pdf'}, tool_context=None)
    finally:
        _turn.reset(token)
    assert result == {'status': 'error', 'error': 'files_cannot_be_delivered_here'}


async def test_document_tools_are_only_offered_when_files_can_be_delivered():
    toolset = DocumentToolset(None)
    token = _turn.set({'attachments': []})
    try:
        assert len(await toolset.get_tools()) == 3
    finally:
        _turn.reset(token)
    token = _turn.set({'attachments': None})
    try:
        assert await toolset.get_tools() == []
    finally:
        _turn.reset(token)


async def test_fetch_images_skips_private_addresses_big_files_and_non_images(monkeypatch):
    async def public(url):
        return 'example.test' in url

    monkeypatch.setattr('app.documents.public_url', public)
    requested = []

    def handler(request):
        requested.append(request.url.path)
        if request.url.path == '/ok.jpg':
            return httpx.Response(200, content=_JPEG_1X1, headers={'content-type': 'image/jpeg'})
        if request.url.path == '/page':
            return httpx.Response(200, content=b'<html>', headers={'content-type': 'text/html'})
        return httpx.Response(200, content=b'x' * 5_000_001, headers={'content-type': 'image/png'})

    content = '\n'.join(
        f'![x]({u})'
        for u in [
            'http://192.168.1.10/a.png',
            'https://a.example.test/ok.jpg',
            'https://a.example.test/page',
            'https://a.example.test/huge.png',
        ]
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await _fetch_images(http, content)
    assert result == {'https://a.example.test/ok.jpg': _JPEG_1X1}
    assert '/a.png' not in requested
