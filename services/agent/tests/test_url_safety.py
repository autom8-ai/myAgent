"""Outbound URL guard and the bounded fetch used by the web tools and document images."""

import asyncio
import socket

import httpx
import pytest
from app.url_safety import fetch_bounded, public_url
from app.web import WebTools


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError('network access is disabled in tests')

    monkeypatch.setattr(socket.socket, 'connect', refuse)
    monkeypatch.setattr(socket, 'getaddrinfo', refuse)


def fake_dns(monkeypatch, answers):
    """Replace the running loop's resolver. answers: {host: [ip, ...]}."""

    async def getaddrinfo(host, port, *, type=0, **kwargs):
        if host not in answers:
            raise socket.gaierror('no such host')
        return [
            (socket.AF_INET6 if ':' in ip else socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, port or 443))
            for ip in answers[host]
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', getaddrinfo)


@pytest.mark.parametrize(
    'url',
    [
        'ftp://news.example.com/a',
        'https://user:pass@news.example.com/',
        'https://news.example.com:8443/',
        'https://localhost/',
        'https://printer.local/',
        'https://127.0.0.1/',
        'https://10.0.0.5/',
        'https://169.254.169.254/latest/meta-data',
        'https://[::1]/',
        'https:///path-only',
        '',
        'https://news.example.com/' + 'a' * 2100,
    ],
)
async def test_public_url_rejects_non_public_targets(url):
    assert await public_url(url) is False


async def test_public_url_checks_what_dns_answers(monkeypatch):
    fake_dns(monkeypatch, {'news.example.com': ['93.184.216.34'], 'sneaky.example.com': ['::ffff:127.0.0.1']})
    assert await public_url('https://news.example.com/a') is True
    assert await public_url('https://sneaky.example.com/a') is False


class CountingStream(httpx.AsyncByteStream):
    """Endless body that records how much the client actually consumed."""

    def __init__(self):
        self.sent = 0

    async def __aiter__(self):
        while True:
            self.sent += 65_536
            yield b'a' * 65_536


async def test_fetch_bounded_stops_reading_at_the_cap():
    stream = CountingStream()
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream, headers={'content-type': 'image/png'})
        )
    )
    with pytest.raises(ValueError, match='response_too_large'):
        await fetch_bounded(client, 'GET', 'https://x.example.test/', max_bytes=200_000)
    assert stream.sent <= 400_000


async def test_fetch_bounded_checks_the_content_type_prefix():
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=b'<html>', headers={'content-type': 'text/html'})
        )
    )
    with pytest.raises(ValueError, match='unexpected_content_type'):
        await fetch_bounded(client, 'GET', 'https://x.example.test/', max_bytes=1000, content_type='image/')
    assert await fetch_bounded(client, 'GET', 'https://x.example.test/', max_bytes=1000) == b'<html>'


async def test_web_search_and_extract_use_the_bounded_json_fetch(monkeypatch):
    fake_dns(monkeypatch, {'news.example.com': ['93.184.216.34']})

    def handler(request):
        if request.url.path == '/search':
            return httpx.Response(
                200, json={'results': [{'title': 'T', 'url': 'https://a.example.test', 'content': 'S'}]}
            )
        return httpx.Response(200, json={'success': True, 'data': {'markdown': '# Page'}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tools = WebTools(client, 'https://search.example.test', 'https://crawl.example.test')
    assert (await tools.web_search('q'))['results'][0]['title'] == 'T'
    assert (await tools.web_extract('https://news.example.com/a'))['markdown'] == '# Page'
    assert (await tools.web_extract('https://127.0.0.1/'))['error'] == 'public_url_required'
