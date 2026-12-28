"""The recent history of the Usenet download clients (SABnzbd, NZBGet), for the administrators.

Home Assistant's SABnzbd and NZBGet integrations offer no action for their history, so it is read from each client's
own API, with the address and credentials of the client's config entry in Home Assistant. Those stay here: the panel
only gets the finished jobs (name, date, size, status, reason). Each client is on its own: one failing never empties
the others, it is named in `errors`.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from datetime import UTC, datetime
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util.json import json_loads

_LOGGER = logging.getLogger(__name__)

# The finished jobs kept, newest first, all clients merged.
HISTORY_LIMIT = 50
_MAX_BYTES = 10 * 1024 * 1024
_APIKEY_RE = re.compile(r"(apikey=)[^&\s]+", re.IGNORECASE)
TIMEOUT = aiohttp.ClientTimeout(total=10)
HISTORY_APPS = ("sabnzbd", "nzbget")


class HistoryError(Exception):
    """A client that could not be read."""


def _stamp(value: Any) -> str | None:
    """A Unix time as an ISO date (UTC), or None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    val = float(value)
    if not math.isfinite(val) or val <= 0:
        return None
    try:
        return datetime.fromtimestamp(val, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _job(app: str, title: Any, date: Any, size: Any, failed: bool, reason: Any) -> dict[str, Any] | None:
    if not isinstance(title, str) or not title:
        return None
    byte_size: int | None = None
    if not isinstance(size, bool) and isinstance(size, int | float):
        fsize = float(size)
        if math.isfinite(fsize) and fsize > 0:
            byte_size = int(fsize)
    return {
        "app": app,
        "title": title,
        "date": _stamp(date),
        "size": byte_size,
        "status": "failed" if failed else "completed",
        "reason": str(reason or "")[:200] if failed else "",
    }


async def _json(session: aiohttp.ClientSession, method: str, url: str, **kwargs: Any) -> Any:
    try:
        async with session.request(method, url, timeout=TIMEOUT, allow_redirects=False, **kwargs) as resp:
            if resp.status >= 400:
                raise HistoryError(f"HTTP {resp.status}")
            if 300 <= resp.status < 400:
                raise HistoryError(f"HTTP {resp.status} redirect")
            content_length = getattr(resp, "content_length", None)
            if isinstance(content_length, int) and content_length > _MAX_BYTES:
                raise HistoryError("Response too large")
            stream = getattr(resp, "content", None)
            if stream is not None and hasattr(stream, "read"):
                raw = await stream.read(_MAX_BYTES + 1)
            else:
                raw = await resp.read()
            if len(raw) > _MAX_BYTES:
                raise HistoryError("Response too large")
            return json_loads(raw.decode("utf-8"))
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        msg = _APIKEY_RE.sub(r"\1REDACTED", str(err) or type(err).__name__)
        raise HistoryError(msg) from err


def sabnzbd_jobs(answer: Any) -> list[dict[str, Any]]:
    """The jobs of SABnzbd's `mode=history` answer."""
    if isinstance(answer, dict) and (answer.get("status") is False or answer.get("error")):
        raise HistoryError(str(answer.get("error") or "SABnzbd error")[:200])
    history = answer.get("history") if isinstance(answer, dict) else None
    slots = history.get("slots") if isinstance(history, dict) else None
    out = []
    for slot in slots or []:
        if not isinstance(slot, dict):
            continue
        status = str(slot.get("status") or "")
        if status.lower() not in ("completed", "failed"):
            continue  # still being verified, repaired or unpacked: not finished yet
        job = _job(
            "sabnzbd", slot.get("name"), slot.get("completed"), slot.get("bytes"),
            status.lower() == "failed", slot.get("fail_message"),
        )  # fmt: skip
        if job:
            job["id"] = slot.get("nzo_id")
            out.append(job)
    return out


async def _sabnzbd(session: aiohttp.ClientSession, entry: ConfigEntry) -> list[dict[str, Any]]:
    url = str(entry.data.get("url") or "").rstrip("/")
    key = entry.data.get("api_key")
    if not url or not key:
        raise HistoryError("no address or API key")
    ssl = None if entry.data.get("verify_ssl", True) else False
    # Read current history and archive (SABnzbd 4) concurrently; keep current if archive fails.
    current_ans, archive_ans = await asyncio.gather(
        *(
            _json(
                session,
                "GET",
                f"{url}/api",
                params={"mode": "history", "output": "json", "apikey": key, "limit": str(HISTORY_LIMIT), "archive": a},
                ssl=ssl,
            )
            for a in ("0", "1")
        ),
        return_exceptions=True,
    )
    if isinstance(current_ans, BaseException):
        raise current_ans
    jobs: dict[Any, dict[str, Any]] = {}
    for job in sabnzbd_jobs(current_ans):
        jobs.setdefault(job.pop("id") or (job["title"], job["date"]), job)
    if isinstance(archive_ans, BaseException):
        _LOGGER.debug("SABnzbd archive read failed (%s): %s", entry.title, archive_ans)
    else:
        try:
            for job in sabnzbd_jobs(archive_ans):
                jobs.setdefault(job.pop("id") or (job["title"], job["date"]), job)
        except HistoryError as err:
            _LOGGER.debug("SABnzbd archive error (%s): %s", entry.title, err)
    return list(jobs.values())


def nzbget_jobs(answer: Any) -> list[dict[str, Any]]:
    """The jobs of NZBGet's `history` JSON-RPC answer (the hidden records left out)."""
    items = answer.get("result") if isinstance(answer, dict) else None
    out = []
    for item in items or []:
        if not isinstance(item, dict) or str(item.get("Kind") or "NZB").upper() != "NZB":
            continue  # URL fetches and duplicate markers are no downloads
        status = str(item.get("Status") or "").upper()
        if status.startswith("DELETED"):
            continue  # removed by hand: no download to report
        mb = item.get("FileSizeMB")
        size = mb * 1024 * 1024 if not isinstance(mb, bool) and isinstance(mb, int | float) else None
        job = _job(
            "nzbget", item.get("NZBName") or item.get("Name"), item.get("HistoryTime"),
            size, status.startswith("FAILURE"), status,
        )  # fmt: skip
        if job:
            out.append(job)
    return out


async def _nzbget(session: aiohttp.ClientSession, entry: ConfigEntry) -> list[dict[str, Any]]:
    data = entry.data
    host = data.get("host")
    if not host:
        raise HistoryError("no host")
    scheme = "https" if data.get("ssl") else "http"
    host_part = f"[{host}]" if isinstance(host, str) and ":" in host and not host.startswith("[") else host
    url = f"{scheme}://{host_part}:{data.get('port') or 6789}/jsonrpc"
    user, password = data.get("username"), data.get("password")
    auth = aiohttp.BasicAuth(user, password or "") if user else None
    ssl = None if data.get("verify_ssl", True) else False
    rpc = {"method": "history", "params": [False], "id": 1}
    answer = await _json(session, "POST", url, json=rpc, auth=auth, ssl=ssl)
    if isinstance(answer, dict) and answer.get("error"):
        raise HistoryError(str(answer["error"])[:200])
    return nzbget_jobs(answer)


READERS = {"sabnzbd": _sabnzbd, "nzbget": _nzbget}


async def download_history(hass: HomeAssistant) -> dict[str, Any]:
    """The last finished jobs of every loaded SABnzbd and NZBGet entry, newest first, and the clients that failed."""
    session = async_get_clientsession(hass)
    entries = [
        (app, entry)
        for app in HISTORY_APPS
        for entry in hass.config_entries.async_entries(app)
        if entry.state is ConfigEntryState.LOADED
    ]
    if not entries:
        return {"items": [], "apps": [], "errors": []}
    answers = await asyncio.gather(*(READERS[app](session, entry) for app, entry in entries), return_exceptions=True)
    items: list[dict[str, Any]] = []
    apps: list[str] = []
    errors: list[str] = []
    for (app, entry), answer in zip(entries, answers, strict=True):
        if isinstance(answer, BaseException):
            _LOGGER.debug("%s history (%s): %s", app, entry.title, answer)
            if app not in errors:
                errors.append(app)
            continue
        items.extend(answer)
        if app not in apps:
            apps.append(app)
    items.sort(key=lambda j: j["date"] or "", reverse=True)
    return {"items": items[:HISTORY_LIMIT], "apps": apps, "errors": errors}
