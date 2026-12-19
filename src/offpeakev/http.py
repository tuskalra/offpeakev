"""Tiny HTTP helper on the standard library: timeouts, size limit, same-origin redirects only, async via thread."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import __version__

USER_AGENT = f"offpeakev/{__version__}"
MAX_BYTES = 5 * 1024 * 1024


class HttpError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (old.scheme, old.netloc) != (new.scheme, new.netloc):
            raise HttpError(f"refusing redirect to another origin ({new.netloc})", code)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check_url(url: str, allow_http: bool = False) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" or (parts.scheme == "http" and allow_http):
        if not parts.netloc:
            raise ValueError(f"URL has no host: {url!r}")
        return url
    raise ValueError(f"only https URLs are allowed (got {parts.scheme or 'none'}://): {_mask(url)}")


def _mask(url: str) -> str:
    """Never print secrets that ride in a query string."""
    parts = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qsl(parts.query)
    q = [(k, "***" if k.lower() in {"securitytoken", "token", "key", "apikey"} else v) for k, v in q]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))


def _request(
    method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float, max_bytes: int
) -> bytes:
    req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": USER_AGENT, **headers})
    opener = urllib.request.build_opener(_SameOriginRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = resp.read(max_bytes + 1)
    except urllib.error.HTTPError as e:
        raise HttpError(f"HTTP {e.code} from {urllib.parse.urlsplit(url).netloc}", e.code) from None
    except urllib.error.URLError as e:
        raise HttpError(f"cannot reach {urllib.parse.urlsplit(url).netloc}: {e.reason}") from None
    except TimeoutError:
        raise HttpError(f"timeout talking to {urllib.parse.urlsplit(url).netloc}") from None
    except OSError as e:
        raise HttpError(f"network error talking to {urllib.parse.urlsplit(url).netloc}: {e}") from None
    if len(data) > max_bytes:
        raise HttpError(f"response from {urllib.parse.urlsplit(url).netloc} larger than {max_bytes} bytes")
    return data


async def get_bytes(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = 15,
    max_bytes: int = MAX_BYTES,
    allow_http: bool = False,
) -> bytes:
    check_url(url, allow_http)
    return await asyncio.to_thread(_request, "GET", url, headers or {}, None, timeout, max_bytes)


async def get_json(
    url: str, headers: dict[str, str] | None = None, timeout: float = 15, allow_http: bool = False
) -> Any:
    raw = await get_bytes(url, headers, timeout, allow_http=allow_http)
    try:
        return json.loads(raw)
    except ValueError:
        raise HttpError(f"invalid JSON from {urllib.parse.urlsplit(url).netloc}") from None


async def post_json(
    url: str, payload: dict, headers: dict[str, str] | None = None, timeout: float = 15, allow_http: bool = False
) -> bytes:
    check_url(url, allow_http)
    h = {"Content-Type": "application/json", **(headers or {})}
    return await asyncio.to_thread(_request, "POST", url, h, json.dumps(payload).encode(), timeout, MAX_BYTES)


async def post_text(
    url: str, text: str, headers: dict[str, str] | None = None, timeout: float = 10, allow_http: bool = False
) -> bytes:
    check_url(url, allow_http)
    return await asyncio.to_thread(_request, "POST", url, headers or {}, text.encode(), timeout, 64 * 1024)
