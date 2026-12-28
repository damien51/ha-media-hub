"""Regression tests for the security, collector, hub and calendar audit fixes."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.auth.permissions import PolicyPermissions
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.media_hub import collect
from custom_components.media_hub.calendar import to_event
from custom_components.media_hub.config_flow import validate
from custom_components.media_hub.const import (
    CONF_LIMITS,
    CONF_REQUESTS,
    CONF_USERS,
    DOMAIN,
    REPAIR_SEERR_AUTH,
    REQUESTS_ADMINS,
)
from custom_components.media_hub.diagnostics import async_get_config_entry_diagnostics
from custom_components.media_hub.images import MediaHubImageView
from custom_components.media_hub.parental import age_of
from custom_components.media_hub.seerr import SeerrClient, read_bounded

from .common import API, mock_seerr, setup_hub

_MSG_IDS: Iterator[int] = count(1)


async def _ws(client, **message):
    msg_id = next(_MSG_IDS)
    await client.send_json({"id": msg_id, **message})
    return await client.receive_json()


def test_parental_ratings_and_country_normalization() -> None:
    assert age_of("180") is None
    assert age_of("A", " in ") == 18
    assert age_of("A", "ca") == 18
    assert age_of("M") == 15
    assert age_of("CAT III") == 18
    assert age_of("C", "CA") == 0


async def test_image_proxy_rejects_redirect_and_oversize_header(hass: HomeAssistant) -> None:
    class _Resp:
        def __init__(self, status: int, content_length: int | None = None) -> None:
            self.status = status
            self.content_type = "image/jpeg"
            self.content_length = content_length

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> None:
            return None

    for resp in (_Resp(302), _Resp(200, content_length=5 * 1024 * 1024)):
        seen: dict[str, object] = {}

        def _get(*_args, _resp=resp, _seen=seen, **kwargs):
            _seen.update(kwargs)
            return _resp

        session = SimpleNamespace(get=_get)
        with patch("custom_components.media_hub.images.async_get_clientsession", return_value=session):
            out = await MediaHubImageView(hass).get(SimpleNamespace(), "w342", "abcdef123.jpg")
        assert seen["allow_redirects"] is False
        assert out.status == 404


async def test_diagnostics_redact_sensitive_keys(hass: HomeAssistant, aioclient_mock) -> None:
    mock_seerr(aioclient_mock)
    entry = await setup_hub(hass, options={CONF_USERS: {"u1": 3}, CONF_LIMITS: {"u1": 12}})
    entry.runtime_data.data["requests"] = [{"user": "alice", "root_folder": "/secret/movies"}]
    entry.runtime_data.data["issues"] = [{"message": "private note", "user": "bob"}]
    entry.runtime_data.data["disks"] = [{"path": "/mnt/private", "free": 100, "unit": "GB"}]
    entry.runtime_data.data["history"] = {"items": [{"reason": "disk full"}], "apps": [], "errors": []}
    diag = await async_get_config_entry_diagnostics(hass, entry)
    blob = str(diag)
    for leaked in ("alice", "bob", "/secret/movies", "private note", "/mnt/private", "disk full"):
        assert leaked not in blob
    assert diag["options"][CONF_USERS] == "**REDACTED**"
    assert diag["options"][CONF_LIMITS] == "**REDACTED**"


async def test_ws_report_open_to_everyone_and_rollback(
    hass: HomeAssistant, aioclient_mock, hass_ws_client, hass_admin_user
) -> None:
    mock_seerr(aioclient_mock)
    entry = await setup_hub(
        hass,
        options={CONF_REQUESTS: REQUESTS_ADMINS, CONF_USERS: {hass_admin_user.id: 3}},
    )
    hass_admin_user.groups = []
    client = await hass_ws_client(hass)
    report = {"type": "media_hub/report", "media_type": "movie", "tmdb_id": 603, "kind": "audio", "message": "No sound"}
    # Requests kept for the administrators: reporting stays open, and a report Seerr refuses doesn't count.
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{API}/issue", status=500)
    mock_seerr(aioclient_mock)
    failed = await _ws(client, **report)
    assert failed["success"] is False
    assert hass_admin_user.id not in entry.runtime_data._reports
    issue_calls = [c for c in aioclient_mock.mock_calls if c[0] == "POST" and c[1].path == "/api/v1/issue"]
    # With the API key: a Seerr account has no permission to report by default.
    assert issue_calls and "X-API-User" not in issue_calls[-1][3]


async def test_ws_state_filters_sessions_by_policy_read(
    hass: HomeAssistant, aioclient_mock, hass_ws_client, hass_admin_user
) -> None:
    mock_seerr(aioclient_mock)
    entry = await setup_hub(hass)
    entry.runtime_data.data["streams"] = {
        "sessions": [
            {"player": "media_player.allowed", "title": "Open"},
            {"player": "media_player.secret", "title": "Secret"},
        ],
        "tautulli": None,
        "users": [],
    }
    hass_admin_user.groups = []
    hass_admin_user.permissions = PolicyPermissions(
        {"entities": {"entity_ids": {"media_player.allowed": True, "media_player.secret": False}}},
        perm_lookup=None,
    )
    client = await hass_ws_client(hass)
    res = await _ws(client, type="media_hub/state")
    assert res["success"] is True
    assert [s["player"] for s in res["result"]["streams"]["sessions"]] == ["media_player.allowed"]
    assert res["result"]["counts"]["streams"] == 1


async def test_hub_downloading_seerr_user_and_403_repair(hass: HomeAssistant, aioclient_mock) -> None:
    mock_seerr(aioclient_mock)
    entry = await setup_hub(hass, options={CONF_USERS: {"*": 3}})
    hub = entry.runtime_data
    hub.data["downloads"] = {
        "items": [
            {"title": "Done", "status": "completed", "progress": 100.0},
            {"title": "Active", "status": "downloading", "progress": 42.0},
        ],
        "speeds": [],
        "counts": [],
        "controls": [],
    }
    assert hub.downloading == 1
    assert hub.seerr_user(None) is None
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API}/request", status=403)
    aioclient_mock.get(f"{API}/request/count", status=403)
    await hub.async_refresh()
    # Seerr answers 403, not 401, to a wrong API key.
    assert ir.async_get(hass).async_get_issue(DOMAIN, REPAIR_SEERR_AUTH) is not None


def test_calendar_to_event_preserves_midnight_datetime() -> None:
    all_day = to_event({"title": "Glass Garden", "date": "2026-12-20", "app": "radarr"})
    assert all_day is not None and all_day.start == date(2026, 12, 20) and all_day.end == date(2026, 12, 21)
    midnight = to_event({"title": "Night Show", "date": "2026-12-20T00:00Z", "app": "sonarr"})
    assert midnight is not None and isinstance(midnight.start, datetime)
    assert midnight.end - midnight.start == timedelta(minutes=30)


def test_collect_disks_pairs_sabnzbd_free_and_total(hass: HomeAssistant) -> None:
    reg = er.async_get(hass)
    free_ent = reg.async_get_or_create("sensor", "sabnzbd", "free", suggested_object_id="sabnzbd_free_disk_space")
    total_ent = reg.async_get_or_create("sensor", "sabnzbd", "total", suggested_object_id="sabnzbd_total_disk_space")
    hass.states.async_set(free_ent.entity_id, "250", {"unit_of_measurement": "GB", "friendly_name": "SABnzbd Free"})
    hass.states.async_set(total_ent.entity_id, "1000", {"unit_of_measurement": "GB", "friendly_name": "SABnzbd Total"})
    found = collect.disks(hass)
    assert len(found) == 1
    assert found[0]["free"] == 250.0
    assert found[0]["total"] == 1000.0


class _Chunks:
    """A body arriving in pieces, as from the network: read() gives one at a time."""

    def __init__(self, *chunks: bytes) -> None:
        self.chunks = list(chunks)

    async def read(self, _n: int = -1) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""


async def test_read_bounded_reads_every_chunk_and_stops_at_the_limit() -> None:
    assert await read_bounded(SimpleNamespace(content=_Chunks(b'{"a":', b" 1}")), 100) == b'{"a": 1}'
    with pytest.raises(ValueError, match="too large"):
        await read_bounded(SimpleNamespace(content=_Chunks(b"x" * 60, b"x" * 60)), 100)


async def test_search_is_read_again_once_a_title_changed(hass: HomeAssistant, aioclient_mock) -> None:
    mock_seerr(aioclient_mock)
    entry = await setup_hub(hass)
    client: SeerrClient = entry.runtime_data.client

    def searches() -> int:
        return sum(c[1].path == "/api/v1/search" for c in aioclient_mock.mock_calls)

    await client.search("glass")
    await client.search("glass")
    assert searches() == 1
    client.forget("movie", 603)
    await client.search("glass")
    assert searches() == 2


async def test_an_address_not_understood_is_an_error(hass: HomeAssistant) -> None:
    """It must not pass for "no Seerr", which would drop the settings."""
    assert await validate(hass, {"seerr_url": "ftp://seerr.test"}) == {"seerr_url": "url_required"}
    assert await validate(hass, {"seerr_url": ""}) == {}
