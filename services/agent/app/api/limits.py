"""Request size limits, enforced before any body is parsed."""

from fastapi.responses import JSONResponse

JSON_BODY_LIMIT = 100_000
MEDIA_BODY_LIMIT = 12_000_000  # One 10 MB file plus multipart overhead.
MEDIA_FILE_LIMIT = 10_000_000
BODY_LIMITS = {
    '/chat': JSON_BODY_LIMIT,
    '/trigger': JSON_BODY_LIMIT,
    '/webhook': JSON_BODY_LIMIT,
    '/chat/media': MEDIA_BODY_LIMIT,
}


class BodyLimitMiddleware:
    """Bound request allocation, including chunked bodies without Content-Length."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        limit = BODY_LIMITS.get(scope.get('path')) if scope['type'] == 'http' else None
        if limit is None:
            return await self.app(scope, receive, send)
        chunks, size = [], 0
        while True:
            chunk = await receive()
            if chunk['type'] == 'http.disconnect':
                return None
            payload = chunk.get('body', b'')
            size += len(payload)
            if size > limit:
                return await JSONResponse(status_code=413, content={'error': 'request_too_large'})(scope, receive, send)
            chunks.append(payload)
            if not chunk.get('more_body'):
                break
        delivered = False

        async def buffered_receive():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {'type': 'http.request', 'body': b''.join(chunks), 'more_body': False}

        return await self.app(scope, buffered_receive, send)
