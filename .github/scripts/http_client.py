"""Shared HTTP client that always sends an explicit, non-default User-Agent."""

from http.client import HTTPException, IncompleteRead
from urllib import request as _urllib_request

__all__ = ["HTTPException", "IncompleteRead", "is_valid_user_agent", "open_url"]


class _NoRedirect(_urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENERS = {}


def is_valid_user_agent(value):
    if not isinstance(value, str) or "\r" in value or "\n" in value:
        return False
    stripped = value.strip()
    return bool(stripped) and not stripped.lower().startswith("python-urllib")


def _require_user_agent(value):
    if not is_valid_user_agent(value):
        raise ValueError("User-Agent must be a non-blank, non-default client identity")
    return value.strip()


def _opener_for(*, context, follow_redirects):
    if context is None:
        opener = _OPENERS.get(follow_redirects)
        if opener is None:
            opener = _urllib_request.build_opener(*(() if follow_redirects else (_NoRedirect(),)))
            opener.addheaders = []
            _OPENERS[follow_redirects] = opener
        return opener
    handlers = [_urllib_request.HTTPSHandler(context=context)]
    if not follow_redirects:
        handlers.append(_NoRedirect())
    opener = _urllib_request.build_opener(*handlers)
    opener.addheaders = []
    return opener


def open_url(
    url,
    *,
    user_agent,
    method=None,
    data=None,
    headers=None,
    timeout=30,
    context=None,
    follow_redirects=True,
):
    if not isinstance(url, str):
        raise TypeError("url must be a string")
    identity = _require_user_agent(user_agent)
    request_headers = {}
    for key, value in (headers or {}).items():
        if key.lower() == "user-agent":
            identity = _require_user_agent(value)
        else:
            request_headers[key] = value
    request_headers["User-Agent"] = identity
    request = _urllib_request.Request(url, data=data, headers=request_headers, method=method)
    return _opener_for(context=context, follow_redirects=follow_redirects).open(request, timeout=timeout)
