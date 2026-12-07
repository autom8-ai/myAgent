"""Authentication dependencies. The user identity is fixed by configuration, never by the request."""

import hmac

from fastapi import Header, HTTPException, Request


def _matches(supplied: str | None, secret: str) -> bool:
    return supplied is not None and hmac.compare_digest(supplied.encode(), secret.encode())


async def require_token(request: Request, authorization: str | None = Header(default=None)) -> None:
    """/chat, /chat/media and /memory: `Authorization: Bearer <ADK_API_TOKEN>`; open when no token is set."""
    token = request.app.state.settings.adk_api_token
    if token is None:
        return
    if not _matches(authorization, 'Bearer ' + token.get_secret_value()):
        raise HTTPException(status_code=401, detail='unauthorized')


async def require_webhook_token(
    request: Request,
    authorization: str | None = Header(default=None),
    x_webhook_token: str | None = Header(default=None),
    x_gitlab_token: str | None = Header(default=None),
) -> None:
    """/trigger and /webhook: ADK_TRIGGER_API_TOKEN as a Bearer token, X-Webhook-Token or X-Gitlab-Token.

    404 when no trigger token is configured, so the endpoints do not exist.
    """
    token = request.app.state.settings.adk_trigger_api_token
    if token is None:
        raise HTTPException(status_code=404, detail='not_found')
    secret = token.get_secret_value()
    bearer = authorization[len('Bearer ') :] if authorization and authorization.startswith('Bearer ') else None
    ok = False
    for supplied in (bearer, x_webhook_token, x_gitlab_token):
        ok |= _matches(supplied, secret)
    if not ok:
        raise HTTPException(status_code=401, detail='unauthorized')
