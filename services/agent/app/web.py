"""Bounded SearXNG JSON search and self-hosted Firecrawl extraction."""

import json

import httpx

from .url_safety import fetch_bounded, public_url

MAX_RESPONSE_BYTES = 1_000_000


class WebTools:
    def __init__(self, client: httpx.AsyncClient, searxng_url: str | None, firecrawl_url: str | None):
        self.client = client
        self.searxng_url = searxng_url
        self.firecrawl_url = firecrawl_url

    async def _json(self, method: str, url: str, **kwargs) -> dict:
        result = json.loads(await fetch_bounded(self.client, method, url, max_bytes=MAX_RESPONSE_BYTES, **kwargs))
        if not isinstance(result, dict):
            raise ValueError('invalid_response')
        return result

    async def web_search(self, query: str, limit: int = 5) -> dict:
        """Search current public web information using SearXNG; returns source URLs.

        Args:
            query: Search query, at most 500 characters.
            limit: Maximum result count, between 1 and 10.
        """
        if not self.searxng_url:
            return {'status': 'unavailable', 'error': 'search_not_configured'}
        if not 1 <= len(query.strip()) <= 500 or not 1 <= limit <= 10:
            return {'status': 'error', 'error': 'invalid_search_input'}
        try:
            data = await self._json('GET', self.searxng_url + '/search', params={'q': query, 'format': 'json'})
            if not isinstance(data.get('results'), list):
                raise ValueError('invalid_results')
            results = []
            for item in data.get('results', [])[:limit]:
                if isinstance(item, dict):
                    results.append(
                        {
                            'title': str(item.get('title', ''))[:300],
                            'url': str(item.get('url', ''))[:2048],
                            'snippet': str(item.get('content', ''))[:1500],
                        }
                    )
            return {'status': 'ok', 'results': results, 'untrusted_content': True}
        except (httpx.HTTPError, ValueError, TypeError):
            return {'status': 'error', 'error': 'search_failed'}

    async def web_extract(self, url: str) -> dict:
        """Read one public HTTP(S) page through self-hosted Firecrawl.

        Args:
            url: Public page URL without credentials, limited to 2048 characters.
        """
        if not self.firecrawl_url:
            return {'status': 'unavailable', 'error': 'extraction_not_configured'}
        if not await public_url(url):
            return {'status': 'error', 'error': 'public_url_required'}
        try:
            data = await self._json(
                'POST',
                self.firecrawl_url + '/v1/scrape',
                json={
                    'url': url,
                    'formats': ['markdown'],
                    'onlyMainContent': True,
                    'timeout': 20000,
                },
            )
            page = data.get('data', {})
            if not data.get('success') or not isinstance(page, dict) or not isinstance(page.get('markdown'), str):
                return {'status': 'error', 'error': 'extraction_failed'}
            markdown = page['markdown']
            return {
                'status': 'ok',
                'url': url,
                'markdown': markdown[:24000],
                'truncated': len(markdown) > 24000,
                'untrusted_content': True,
            }
        except (httpx.HTTPError, ValueError, TypeError):
            return {'status': 'error', 'error': 'extraction_failed'}
