"""calendar.media_hub_upcoming: what is coming up (the Calendar tab), for calendar cards and automations."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from .const import NAMES
from .entity import MediaHubEntity
from .hub import MediaHub

# An episode's or a film's event when the app gives no length.
DEFAULT_LENGTH = timedelta(minutes=30)


async def async_setup_entry(hass: HomeAssistant, entry: Any, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([MediaHubCalendar(entry.runtime_data)])


def to_event(item: dict[str, Any]) -> CalendarEvent | None:
    """An upcoming item as an event: all day for a date-only string, else 30 minutes from its time."""
    raw = item.get("date")
    if not raw:
        return None
    episode = (
        f"S{item['season']:02d}E{item['number']:02d}"
        if item.get("season") is not None and item.get("number") is not None
        else ""
    )
    summary = " · ".join(x for x in (item.get("title"), episode, item.get("episode")) if x)
    description = NAMES.get(item.get("app") or "", item.get("app") or "")
    day = dt_util.parse_date(raw)
    if day is not None:
        return CalendarEvent(start=day, end=day + timedelta(days=1), summary=summary, description=description)
    when = dt_util.parse_datetime(raw)
    if when is None:
        return None
    local = dt_util.as_local(when)
    return CalendarEvent(start=local, end=local + DEFAULT_LENGTH, summary=summary, description=description)


def _start(event: CalendarEvent) -> datetime:
    start = event.start
    if isinstance(start, datetime):
        return start
    return dt_util.start_of_local_day(start if isinstance(start, date) else dt_util.now().date())


def _end(event: CalendarEvent) -> datetime:
    end = event.end
    return end if isinstance(end, datetime) else dt_util.start_of_local_day(end)


class MediaHubCalendar(MediaHubEntity, CalendarEntity):
    _attr_translation_key = "upcoming"

    def __init__(self, hub: MediaHub) -> None:
        super().__init__(hub, "upcoming")
        self._unsub_boundary: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_boundary)
        self._schedule_boundary()

    @callback
    def _cancel_boundary(self) -> None:
        if self._unsub_boundary is not None:
            self._unsub_boundary()
            self._unsub_boundary = None

    @callback
    def _schedule_boundary(self) -> None:
        self._cancel_boundary()
        if self.hass is None:
            return
        now = dt_util.now()
        next_at = min(
            (at for event in self._events() for at in (_start(event), _end(event)) if at > now),
            default=None,
        )
        if next_at is not None:
            self._unsub_boundary = async_track_point_in_time(self.hass, self._on_boundary, next_at)

    @callback
    def _on_boundary(self, _now: datetime) -> None:
        self._unsub_boundary = None
        self._schedule_boundary()
        self.async_write_ha_state()

    @callback
    def _updated(self) -> None:
        self._schedule_boundary()
        super()._updated()

    def _events(self) -> list[CalendarEvent]:
        events = [e for e in (to_event(i) for i in self.hub.data.get("upcoming") or []) if e is not None]
        return sorted(events, key=_start)

    @property
    def event(self) -> CalendarEvent | None:
        """The next event (or the one going on)."""
        now = dt_util.now()
        for event in self._events():
            if _end(event) > now:
                return event
        return None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        # Every event overlapping the range, the one going on included.
        return [e for e in self._events() if _start(e) < end_date and _end(e) > start_date]
