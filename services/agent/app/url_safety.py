"""Guards for URLs the model or a user supplies: the SSRF check and the size-bounded download.

The agent runs next to private services (databases, the code runner, other containers) and on a home or
office LAN, and it holds credentials. A prompt-injected page or document could tell the model to "fetch"
an internal address and read the answer back. `public_url` therefore refuses anything that is not a
plain public http(s) host: IP literals, single-label and `.local`/`.internal`-style names, unusual
ports, embedded credentials, and any hostname whose DNS answers include a private, loopback or
link-local address. It is an initial check only: redirects and DNS rebinding are not covered here, so
callers use clients that do not follow redirects, and Firecrawl enforces its own egress policy.

`fetch_bounded` downloads a response while counting bytes and stops at a cap, so a hostile or
huge file cannot exhaust memory. It can also require a Content-Type prefix such as `image/`.

Used by the web tools (`web.py`) and document image embedding (`documents.py`).
"""

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx


async def public_url(url: str) -> bool:
    """Reject credentials, IP literals and DNS answers pointing to private networks.

    This is an initial URL guard. Firecrawl must enforce egress policy itself for
    redirects, subresources and DNS rebinding; it resolves URLs independently.
    """
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if len(url) > 2048 or parsed.scheme not in {'https', 'http'} or not host:
            return False
        if parsed.username or parsed.password or parsed.port not in {None, 80, 443}:
            return False
        if '.' not in host or host.endswith(('.local', '.internal', '.localhost', '.test', '.invalid')):
            return False
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            return False
        answers = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM),
            timeout=3,
        )
        return bool(answers) and all(ipaddress.ip_address(a[4][0]).is_global for a in answers)
    except (ValueError, OSError, TimeoutError):
        return False


async def fetch_bounded(
    client: httpx.AsyncClient, method: str, url: str, *, max_bytes: int, content_type: str | None = None, **kwargs
) -> bytes:
    """Stream a response and stop reading once it exceeds max_bytes.

    Raises httpx errors for transport and HTTP failures, and ValueError('response_too_large') or
    ValueError('unexpected_content_type') when the response is not acceptable. content_type is a
    prefix such as 'image/' that the Content-Type header must start with.
    """
    async with client.stream(method, url, **kwargs) as response:
        response.raise_for_status()
        if content_type and not response.headers.get('content-type', '').lower().startswith(content_type):
            raise ValueError('unexpected_content_type')
        payload = bytearray()
        async for chunk in response.aiter_bytes():
            payload.extend(chunk)
            if len(payload) > max_bytes:
                raise ValueError('response_too_large')
        return bytes(payload)
