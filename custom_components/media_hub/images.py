"""The posters and backdrops, through Home Assistant: /api/media_hub/image/<size>/<file> fetches
https://image.tmdb.org/t/p/<size>/<file>, so the browser never talks to TMDB itself.

The images are public (TMDB's), and an <img> sends no Home Assistant token, so the view needs no sign-in. It only
fetches TMDB's image files: a size from a fixed list and a file name of TMDB's shape, nothing else.
"""

from __future__ import annotations

import asyncio
import re
from http import HTTPStatus

import aiohttp
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN, IMAGE_HOST, IMAGE_SIZES, IMAGE_URL

_FILE = re.compile(r"^[A-Za-z0-9_-]{6,64}\.(?:jpg|jpeg|png|svg|webp)$")
_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "svg": "image/svg+xml", "webp": "image/webp"}
_TIMEOUT = aiohttp.ClientTimeout(total=20)
# How long a poster waits for its turn (seconds): a page full of them on a slow line still shows them all.
_WAIT = 30
_MAX_BYTES = 4 * 1024 * 1024
_MAX_CONCURRENT = 8
_CHUNK = 64 * 1024


class MediaHubImageView(HomeAssistantView):
    url = f"{IMAGE_URL}/{{size}}/{{name}}"
    name = f"api:{DOMAIN}:image"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._sem = asyncio.Semaphore(_MAX_CONCURRENT)

    async def get(self, _request: web.Request, size: str, name: str) -> web.StreamResponse:
        if size not in IMAGE_SIZES or not _FILE.fullmatch(name):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        session = async_get_clientsession(self.hass)
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout=_WAIT)
        except TimeoutError:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        try:
            async with session.get(f"{IMAGE_HOST}/{size}/{name}", timeout=_TIMEOUT, allow_redirects=False) as resp:
                if resp.status != HTTPStatus.OK:
                    return web.Response(status=HTTPStatus.NOT_FOUND)
                if getattr(resp, "content_length", None) is not None and resp.content_length > _MAX_BYTES:
                    return web.Response(status=HTTPStatus.NOT_FOUND)
                content_type = str(getattr(resp, "content_type", "") or "").lower()
                if (
                    content_type
                    and content_type != "application/octet-stream"
                    and not content_type.startswith("image/")
                ):
                    return web.Response(status=HTTPStatus.NOT_FOUND)
                # read(n) may return fewer bytes than the whole file before EOF: read up to EOF in chunks.
                body = bytearray()
                async for chunk in resp.content.iter_chunked(_CHUNK):
                    if len(body) + len(chunk) > _MAX_BYTES:
                        return web.Response(status=HTTPStatus.NOT_FOUND)
                    body.extend(chunk)
        except (aiohttp.ClientError, TimeoutError):
            return web.Response(status=HTTPStatus.BAD_GATEWAY)
        finally:
            self._sem.release()
        kind = _TYPES[name.rsplit(".", 1)[1].lower()]
        # A poster never changes for a given file name: the browser keeps it a week.
        return web.Response(
            body=bytes(body),
            content_type=kind,
            headers={
                "Cache-Control": "public, max-age=604800, immutable",
                "Content-Security-Policy": "default-src 'none'; sandbox",
                "X-Content-Type-Options": "nosniff",
            },
        )
