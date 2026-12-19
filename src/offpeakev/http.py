"""Tiny HTTP helper on the standard library: timeouts, size limit, same-origin redirects only, async via thread."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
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


def host_of(url: str) -> str:
    """Host name only: user names, passwords, paths and queries in a URL may be secrets."""
    try:
        return urllib.parse.urlsplit(url).hostname or "?"
    except ValueError:
        return "?"


def read_token(env: str) -> str:
    """The token in environment variable `env`, or "". Never put the value in an error message."""
    tok = os.environ.get(env, "").strip() if env else ""
    if tok and not (tok.isascii() and tok.isprintable() and " " not in tok):
        raise ValueError(f"environment variable {env} contains characters that cannot be part of a token")
    return tok


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (old.scheme, old.netloc) != (new.scheme, new.netloc):
            raise HttpError(f"refusing redirect to another origin ({new.hostname})", code)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check_url(url: str, allow_http: bool = False) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" or (parts.scheme == "http" and allow_http):
        if not parts.netloc:
            raise ValueError("URL has no host")
        return url
    raise ValueError(f"only https URLs are allowed (got {parts.scheme or 'none'}://) for {host_of(url)}")


def _request(
    method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float, max_bytes: int
) -> bytes:
    req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": USER_AGENT, **headers})
    opener = urllib.request.build_opener(_SameOriginRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = resp.read(max_bytes + 1)
    except urllib.error.HTTPError as e:
        raise HttpError(f"HTTP {e.code} from {host_of(url)}", e.code) from None
    except urllib.error.URLError as e:
        raise HttpError(f"cannot reach {host_of(url)}: {e.reason}") from None
    except TimeoutError:
        raise HttpError(f"timeout talking to {host_of(url)}") from None
    except (http.client.HTTPException, ValueError):  # details could contain a header or URL: do not repeat them
        raise HttpError(f"{host_of(url)} did not answer with valid HTTP, or the request was not valid") from None
    except OSError as e:
        raise HttpError(f"network error talking to {host_of(url)}: {e}") from None
    if len(data) > max_bytes:
        raise HttpError(f"response from {host_of(url)} larger than {max_bytes} bytes")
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
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = 15,
    allow_http: bool = False,
    max_bytes: int = MAX_BYTES,
) -> Any:
    raw = await get_bytes(url, headers, timeout, max_bytes, allow_http)
    try:
        return json.loads(raw)
    except ValueError:
        raise HttpError(f"invalid JSON from {host_of(url)}") from None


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
