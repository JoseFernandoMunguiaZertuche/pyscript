"""Time decorators."""

from __future__ import annotations

import asyncio
import datetime as dt
import locale
import logging
import math
import re
import time
from typing import ClassVar

from croniter import croniter
import voluptuous as vol

from homeassistant.const import SUN_EVENT_SUNRISE, SUN_EVENT_SUNSET
from homeassistant.helpers import config_validation as cv, sun
from homeassistant.util import dt as dt_util

from .. import decorator_abc
from ..decorator import WaitUntilDecoratorManager
from ..decorator_abc import DecoratorManagerStatus, DispatchData, TriggerHandlerDecorator, WaitUntilDecorator
from .base import AutoKwargsDecorator

_LOGGER = logging.getLogger(__name__)

# a date that omits the year, at the start of a datetime, eg: "12/24 18:00"
YEARLESS_DATE_RE = re.compile(r"(\d+)[-/](\d+)(?![-/\d])")


def dt_now():
    """Return current time."""
    # decorator_abc.dt_now is looked up on each call, so tests can patch it there.
    return decorator_abc.dt_now()


def parse_time_offset(offset_str):
    """Parse a time offset."""
    match = re.split(r"([-+]?\s*\d*\.?\d+(?:[eE][-+]?\d+)?)\s*(\w*)", offset_str)
    scale = 1
    value = 0
    if len(match) == 4:
        value = float(match[1].replace(" ", ""))
        if match[2] in {"m", "min", "mins", "minute", "minutes"}:
            scale = 60
        elif match[2] in {"h", "hr", "hour", "hours"}:
            scale = 60 * 60
        elif match[2] in {"d", "day", "days"}:
            scale = 60 * 60 * 24
        elif match[2] in {"w", "week", "weeks"}:
            scale = 60 * 60 * 24 * 7
        elif match[2] not in {"", "s", "sec", "second", "seconds"}:
            _LOGGER.error("can't parse time offset %s", offset_str)
    else:
        _LOGGER.error("can't parse time offset %s", offset_str)
    return value * scale


class TrigTime:
    """Class for trigger time functions."""

    #
    # Global hass instance
    #
    hass = None

    #
    # Mappings of day of week name to number, using US convention of sunday is 0.
    # Initialized based on locale at startup.
    #
    dow2int: ClassVar[dict[str, int]] = {}

    def __init__(self):
        """Warn on TrigTime instantiation."""
        _LOGGER.error("TrigTime class is not meant to be instantiated")

    @classmethod
    def init(cls, hass):
        """Initialize TrigTime, unless already done for this hass instance."""
        if cls.hass is hass:
            return
        cls.hass = hass

        try:
            for i in range(0, 7):
                cls.dow2int[locale.nl_langinfo(getattr(locale, f"ABDAY_{i + 1}")).lower()] = i
                cls.dow2int[locale.nl_langinfo(getattr(locale, f"DAY_{i + 1}")).lower()] = i
        except AttributeError:
            # Win10 Python doesn't have locale.nl_langinfo, so default to English days of week
            dow = [
                "sunday",
                "monday",
                "tuesday",
                "wednesday",
                "thursday",
                "friday",
                "saturday",
            ]
            for idx, name in enumerate(dow):
                cls.dow2int[name] = idx
                cls.dow2int[name[0:3]] = idx

    @classmethod
    async def parse_date_time(
        cls, date_time_str, day_offset, now, startup_time, *, missing_sun_raises=False, fold=0
    ):
        """
        Parse a date time string, returning naive local datetime, and whether it has a date.

        If the time of day comes twice because the clocks go back, fold says which of the two it is.
        """
        year = now.year
        month = now.month
        day = now.day
        fixed_date = False

        dt_str_orig = dt_str = date_time_str.strip().lower()
        #
        # parse the date, and the T (lower case here) that ISO format puts before the time
        #
        match0 = re.match(r"0*(\d+)[-/]0*(\d+)(?:[-/]0*(\d+))?t?", dt_str)
        match1 = re.match(r"(\w+)", dt_str)
        if match0:
            if match0[3]:
                year, month, day = int(match0[1]), int(match0[2]), int(match0[3])
            else:
                month, day = int(match0[1]), int(match0[2])
            day_offset = 0  # explicit date means no offset
            fixed_date = True
            dt_str = dt_str[len(match0.group(0)) :]
        elif match1:
            skip = True
            if match1[1] in cls.dow2int:
                dow = cls.dow2int[match1[1]]
                if dow >= (now.isoweekday() % 7):
                    day_offset = dow - (now.isoweekday() % 7)
                else:
                    day_offset = 7 + dow - (now.isoweekday() % 7)
                fixed_date = True
            elif match1[1] == "today":
                day_offset = 0
                fixed_date = True
            elif match1[1] == "tomorrow":
                day_offset = 1
                fixed_date = True
            else:
                if match1[1] == "now":
                    day_offset = 0
                    fixed_date = True
                skip = False
            if skip:
                dt_str = dt_str[len(match1.group(0)) :]
        if day_offset != 0:
            now = dt.datetime(year, month, day) + dt.timedelta(days=day_offset)
            year = now.year
            month = now.month
            day = now.day
        else:
            now = dt.datetime(year, month, day)
        dt_str = dt_str.strip()
        if len(dt_str) == 0:
            return now, fixed_date

        #
        # parse the time
        #
        match0 = re.match(r"0*(\d+):0*(\d+)(?::0*(\d*\.?\d+(?:[eE][-+]?\d+)?))?", dt_str)
        if match0:
            if match0[3]:
                hour, mins, sec = int(match0[1]), int(match0[2]), float(match0[3])
            else:
                hour, mins, sec = int(match0[1]), int(match0[2]), 0
            dt_str = dt_str[len(match0.group(0)) :]
        elif dt_str.startswith(SUN_EVENT_SUNRISE) or dt_str.startswith(SUN_EVENT_SUNSET):
            event = SUN_EVENT_SUNRISE if dt_str.startswith(SUN_EVENT_SUNRISE) else SUN_EVENT_SUNSET
            time_sun = sun.get_astral_event_date(cls.hass, event, dt.date(year, month, day))
            if time_sun is None:
                if missing_sun_raises:
                    raise ValueError(f"no {event} on {year}/{month}/{day} at this latitude")
                _LOGGER.warning("'%s' not defined at this latitude", dt_str)
                # return something in the past so it is ignored
                return now - dt.timedelta(days=100), fixed_date
            time_sun = dt_util.as_local(time_sun)
            dt_str = dt_str[len(event) :]
            now += time_sun.date() - now.date()
            hour, mins, sec = time_sun.hour, time_sun.minute, time_sun.second
        elif dt_str.startswith("noon"):
            hour, mins, sec = 12, 0, 0
            dt_str = dt_str[4:]
        elif dt_str.startswith("midnight"):
            hour, mins, sec = 0, 0, 0
            dt_str = dt_str[8:]
        elif dt_str.startswith("now") and dt_str_orig == dt_str:
            #
            # "now" means the first time, and only matches if there was no date specification
            #
            hour, mins, sec = 0, 0, 0
            now, fold = startup_time, startup_time.fold
            dt_str = dt_str[3:]
        else:
            hour, mins, sec = 0, 0, 0
        now += dt.timedelta(seconds=sec + 60 * (mins + 60 * hour))
        now = now.replace(fold=fold)  # adding a timedelta resets it
        #
        # parse the offset
        #
        dt_str = dt_str.strip()
        if len(dt_str) > 0:
            now = cls.add_duration(now, parse_time_offset(dt_str))
        return now, fixed_date

    @classmethod
    async def timer_active_check(cls, time_spec, now, startup_time):
        """Check if the given time matches the time specification."""
        results = {"+": [], "-": []}
        for entry in time_spec if isinstance(time_spec, list) else [time_spec]:
            this_match = False
            negate = False
            active_str = entry.strip()
            if active_str.startswith("not"):
                negate = True
                active_str = active_str.replace("not ", "")

            cron_match = re.match(r"cron\((?P<cron_expr>.*)\)", active_str)
            range_expr = re.match(r"range\(([^,]+),\s?([^,]+)\)", active_str)
            if cron_match:
                if not croniter.is_valid(cron_match.group("cron_expr")):
                    _LOGGER.error("Invalid cron expression: %s", cron_match)
                    return False

                this_match = croniter.match(cron_match.group("cron_expr"), now)

            elif range_expr:
                try:
                    dt_start, dt_end = range_expr.groups()
                except ValueError as exc:
                    _LOGGER.error("Invalid range expression: %s", exc)
                    return False

                start, _ = await cls.parse_date_time(dt_start.strip(), 0, now, startup_time)
                end, _ = await cls.parse_date_time(dt_end.strip(), 0, start, startup_time)

                if start <= end:
                    this_match = start <= now <= end
                else:  # Over midnight
                    this_match = now >= start or now <= end
            else:
                _LOGGER.error("Invalid time_active expression: %s", active_str)
                return False

            if negate:
                results["-"].append(not this_match)
            else:
                results["+"].append(this_match)

        # An empty spec, or only neg specs, is True
        result = (any(results["+"]) if results["+"] else True) and all(results["-"])

        return result

    @staticmethod
    def time_between(start, end):
        """Return the time that really passes between two naive local times, also across a DST change."""
        # datetime doesn't correctly subtract datetimes in different timezones, so do that in UTC.
        # See https://blog.ganssle.io/articles/2018/02/aware-datetime-arithmetic.html.
        return dt_util.as_local(end).astimezone(dt_util.UTC) - dt_util.as_local(start).astimezone(
            dt_util.UTC
        )

    @staticmethod
    def add_duration(start, seconds):
        """Return the naive local time that many seconds after start, also across a DST change."""
        #
        # The result can be in the hour that comes twice; its fold says which of the two it is.
        #
        end = dt_util.as_local(start).astimezone(dt_util.UTC) + dt.timedelta(seconds=seconds)
        return dt_util.as_local(end).replace(tzinfo=None)

    @classmethod
    def is_next(cls, this_t, now, startup_time):
        """Check if a time is still ahead. At startup, now counts too."""
        if this_t <= now and this_t.fold == 0:
            # Not ahead, even if this_t is a time that was skipped, which runs an hour later
            return now == this_t == startup_time
        return cls.time_between(now, this_t) > dt.timedelta(0)

    @classmethod
    async def next_yearly(cls, date_time_str, now, startup_time):
        """Return the next time of a datetime that omits the year, or None if there is none."""
        # Raises ValueError for a date that no year has, eg: 2/30
        dt.datetime(2000, *map(int, YEARLESS_DATE_RE.match(date_time_str).groups()))

        # Start with last year, since an offset can move its date into this year. Eight years
        # is the longest time between two Feb 29.
        for year in range(now.year - 1, now.year + 9):
            for fold in (0, 1):
                try:
                    this_t, _ = await cls.parse_date_time(
                        date_time_str,
                        0,
                        dt.datetime(year, 1, 1),
                        startup_time,
                        missing_sun_raises=True,
                        fold=fold,
                    )
                except ValueError:
                    # a year without that Feb 29, or without a sunrise or sunset on that date
                    break
                if cls.is_next(this_t, now, startup_time):
                    return this_t
                if this_t <= now:
                    break
        _LOGGER.warning("'%s' has no time in the next years", date_time_str)
        return None

    @classmethod
    async def next_once(cls, date_time_str, now, startup_time):
        """Return the next time of a once(), or None if there is none."""
        if YEARLESS_DATE_RE.match(date_time_str):
            return await cls.next_yearly(date_time_str, now, startup_time)

        this_t, fixed_date = await cls.parse_date_time(date_time_str, 0, now, startup_time)
        if fixed_date:
            if now < this_t and not cls.is_next(this_t, now, startup_time):
                #
                # The clocks went back, and this_t already came the first time. The second time is the
                # only one left.
                #
                this_t, _ = await cls.parse_date_time(date_time_str, 0, now, startup_time, fold=1)
            return this_t if cls.is_next(this_t, now, startup_time) else None

        #
        # Estimate which day has the next time, counted from today (-1 is yesterday). Sunrise and sunset
        # aren't exactly 24 hours apart, so that can be a day off. Check the day before and after it too,
        # and use the first time that's after now. Without a date, once() only uses the first of two equal
        # times, like cron().
        #
        day = (now - this_t).days + 1
        for day_offset in (day - 1, day, day + 1):
            this_t, _ = await cls.parse_date_time(date_time_str, day_offset, now, startup_time)
            if cls.is_next(this_t, now, startup_time):
                return this_t
        return None

    @classmethod
    async def next_period(cls, start_str, period, end_str, now, startup_time):
        """Return the next time of a period(), or None if there is none."""

        def next_run(start):
            """Return the first run after now, and how many seconds after start it is."""
            if cls.is_next(start, now, startup_time):
                return start, 0
            secs = period * (1.0 + math.floor(cls.time_between(start, now).total_seconds() / period))
            return cls.add_duration(start, secs), secs

        start, fixed_date_start = await cls.parse_date_time(start_str, 0, now, startup_time)
        if end_str is None:
            this_t, secs = next_run(start)
            days = math.floor(secs / (24 * 60 * 60))
            if fixed_date_start or days == 0:
                return this_t
            #
            # Without a date, a period() starts over every day. On a day with 23 or 25 hours, a run that's
            # a whole number of days after start isn't at the start time of its day, so use that instead.
            # A short period still runs in the extra hour.
            #
            restart, _ = await cls.parse_date_time(start_str, days, now, startup_time)
            if (
                dt_util.as_local(start).utcoffset() != dt_util.as_local(restart).utcoffset()
                and cls.time_between(this_t, restart).total_seconds() < period
                and cls.is_next(restart, now, startup_time)
            ):
                return restart
            return this_t

        end, fixed_date_end = await cls.parse_date_time(end_str, 0, now, startup_time)
        if not fixed_date_start and not fixed_date_end:
            end_offset = 1 if end < start else 0
            day_dither = [-1, 0, 1]
        else:
            end_offset = 0
            day_dither = [0]
        for day in day_dither:
            start, _ = await cls.parse_date_time(start_str, day, now, startup_time)
            end, _ = await cls.parse_date_time(end_str, day + end_offset, now, startup_time)
            this_t, _ = next_run(start)
            if cls.time_between(this_t, end) >= dt.timedelta(0):
                return this_t
        return None

    @classmethod
    async def timer_trigger_next(cls, time_spec, now, startup_time):
        """Return the next trigger time based on the given time and time specification."""
        next_time = None
        next_time_adj = None
        if not isinstance(time_spec, list):
            time_spec = [time_spec]
        for spec in time_spec:
            cron_match = re.search(r"cron\((?P<cron_expr>.*)\)", spec)
            match1 = re.split(r"once\((.*)\)", spec)
            match2 = re.split(r"period\(([^,]*),([^,]*)(?:,([^,]*))?\)", spec)
            if cron_match:
                if not croniter.is_valid(cron_match.group("cron_expr")):
                    _LOGGER.error("Invalid cron expression: %s", cron_match)
                    continue

                #
                # Handling DST changes is tricky; all times in pyscript are naive (no timezone).  Here and for
                # once() we do check timezones, in case now and next_time bracket a DST change.  We return
                # next_time as the local time of the next trigger according to the cron spec, and next_time_adj
                # is potentially adjusted so that (next_time_adj - now) is the correct timedelta to wait (eg: if
                # cron is a daily trigger at 6am, next_time will always be 6am tomorrow, and next_time_adj will
                # also be 6am, except on the day of a DST change, when it will be 5am or 7am, such that
                # (next_time_adj - now) is 23 hours or 25 hours.
                #
                # We might have to fetch multiple croniter times, in case (next_time_adj - now) is non-positive
                # after a DST change.
                #
                cron_iter = croniter(cron_match.group("cron_expr"), now, dt.datetime)
                delta = None
                while delta is None or delta.total_seconds() <= 0:
                    val = cron_iter.get_next()
                    delta = cls.time_between(now, val)

                if next_time is None or now + delta < next_time_adj:
                    next_time = val
                    next_time_adj = now + delta

            elif len(match1) == 3:
                #
                # once(...): match1[1] is the date and time in the parentheses
                #
                this_t = await cls.next_once(match1[1].strip(), now, startup_time)
                if this_t is not None:
                    this_t_adj = now + cls.time_between(now, this_t)
                    if next_time is None or this_t_adj < next_time_adj:
                        next_time, next_time_adj = this_t, this_t_adj

            elif len(match2) == 5:
                #
                # period(...): match2[1], [2] and [3] are the start, the interval and the optional end
                #
                start_str, period_str = match2[1].strip(), match2[2].strip()
                period = parse_time_offset(period_str)
                if period <= 0:
                    _LOGGER.error("Invalid non-positive period %s in period(): %s", period, time_spec)
                    continue

                end_str = None if match2[3] is None else match2[3].strip()
                this_t = await cls.next_period(start_str, period, end_str, now, startup_time)
                if this_t is not None:
                    this_t_adj = now + cls.time_between(now, this_t)
                    if next_time is None or this_t_adj < next_time_adj:
                        next_time, next_time_adj = this_t, this_t_adj

            else:
                _LOGGER.warning("Can't parse %s in time_trigger check", spec)
        return next_time, next_time_adj


def dt_utcnow():
    """Return current UTC time."""
    return dt_util.utcnow()


class TimeActiveDecorator(TriggerHandlerDecorator, AutoKwargsDecorator):
    """Implementation for @time_active."""

    name = "time_active"
    args_schema = vol.Schema(vol.All([vol.Coerce(str)], vol.Length(min=0)))
    kwargs_schema = vol.Schema(
        {
            vol.Optional("hold_off", default=0.0): vol.Any(None, cv.positive_float),
            vol.Optional("hold_off_send_last", default=False): cv.boolean,
        }
    )

    hold_off: float | None
    hold_off_send_last: bool

    last_trig_time: float = 0.0
    _hold_off_task: asyncio.Task | None = None
    _pending_data: DispatchData | None = None

    async def validate(self) -> None:
        """Validate the decorator arguments."""
        await super().validate()
        TrigTime.init(self.dm.hass)

    async def _dispatch_after_hold_off(self) -> None:
        """Dispatch the latest suppressed payload after the current hold-off window."""
        # only started when hold_off is set
        hold_off = self.hold_off or 0.0
        while self._pending_data is not None:
            delay = self.last_trig_time + hold_off - time.monotonic()
            if delay > 0.0:
                # A trigger may pass and clear _pending_data while we sleep;
                # re-check the loop condition after every await.
                await asyncio.sleep(delay)
                continue

            data = self._pending_data
            _LOGGER.debug("%s hold_off_send_last dispatching %s", self, data)
            await self.dm.dispatch(data)
            if self._pending_data is data:
                self._pending_data = None

    async def handle_dispatch(self, data: DispatchData) -> bool:
        """Handle dispatch."""
        if self.last_trig_time > 0.0 and self.hold_off is not None and self.hold_off > 0.0:
            if time.monotonic() - self.last_trig_time < self.hold_off:
                if self.hold_off_send_last:
                    self._pending_data = data
                    if self._hold_off_task is None or self._hold_off_task.done():
                        self._hold_off_task = self.dm.hass.async_create_background_task(
                            self._dispatch_after_hold_off(), f"{self} hold_off_send_last"
                        )
                return False

        if data is self._pending_data:
            self.last_trig_time = time.monotonic()
            return True

        if len(self.args) > 0:
            if "trigger_time" in data.func_args and isinstance(data.func_args["trigger_time"], dt.datetime):
                now = data.func_args["trigger_time"]
            else:
                now = dt_now()

            _LOGGER.debug("time_active now %s, %s", now, self)
            if not await TrigTime.timer_active_check(self.args, now, self.dm.startup_time):
                return False

        self.last_trig_time = time.monotonic()
        if data is not self._pending_data:
            self._pending_data = None
        return True

    async def stop(self) -> None:
        """Stop pending hold-off dispatch."""
        await super().stop()
        self._pending_data = None
        if self._hold_off_task is not None:
            self._hold_off_task.cancel()


class TimeTriggerDecorator(WaitUntilDecorator):
    """Implementation for @time_trigger."""

    name = "time_trigger"
    args_schema = vol.Schema([str])

    run_on_startup: bool = False
    run_on_shutdown: bool = False
    timespec: list[str]
    _cycle_task: asyncio.Task | None = None

    async def validate(self) -> None:
        """Validate the decorator arguments."""
        await super().validate()
        TrigTime.init(self.dm.hass)
        self.timespec = self.args

        if len(self.timespec) == 0:
            self.run_on_startup = True
            return

        while "startup" in self.timespec:
            self.run_on_startup = True
            self.timespec.remove("startup")
        while "shutdown" in self.timespec:
            self.run_on_shutdown = True
            self.timespec.remove("shutdown")

    async def _cycle(self):
        if self.run_on_startup:
            await self.dispatch(DispatchData({"trigger_type": "time", "trigger_time": "startup"}))

        first_run = True
        try:
            while self.dm.status is DecoratorManagerStatus.RUNNING:
                if first_run:
                    now = self.dm.startup_time
                    first_run = False
                else:
                    now = dt_now()

                _LOGGER.debug("time_trigger now %s", now)
                time_next, time_next_adj = await TrigTime.timer_trigger_next(
                    self.timespec, now, self.dm.startup_time
                )
                _LOGGER.debug(
                    "trigger %s time_next = %s, time_next_adj = %s, now = %s",
                    self.dm.name,
                    time_next,
                    time_next_adj,
                    now,
                )
                if time_next is None:
                    _LOGGER.debug("trigger %s finished", self.name)
                    if isinstance(self.dm, WaitUntilDecoratorManager):
                        await self.dispatch(DispatchData({"trigger_type": "none"}))
                    break

                # replace with homeassistant.helpers.event.async_track_point_in_utc_time?
                timeout = (time_next_adj - now).total_seconds()
                # Check the wait against UTC, not naive local time: time_next_adj already
                # accounts for a DST change, and local time repeats an hour when the
                # clocks go back, which would make us wait that hour again.
                deadline = dt_utcnow() + dt.timedelta(seconds=timeout)
                _LOGGER.debug("%s sleeping for %s seconds", self, timeout)
                await asyncio.sleep(timeout)
                _LOGGER.debug("%s finish sleeping for %s seconds", self, timeout)
                while True:
                    timeout = (deadline - dt_utcnow()).total_seconds()
                    if timeout <= 1e-6:
                        break
                    _LOGGER.debug("%s additional sleep for %s seconds", self, timeout)
                    await asyncio.sleep(timeout)

                await self.dispatch(DispatchData({"trigger_type": "time", "trigger_time": time_next}))
        except asyncio.CancelledError:
            raise

    async def stop(self):
        """Stop the trigger."""
        if self._cycle_task is not None:
            self._cycle_task.cancel()
        if self.run_on_shutdown:
            await self.dispatch(DispatchData({"trigger_type": "time", "trigger_time": "shutdown"}))

    def _on_task_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.dm.logger.error("%s failed", self, exc_info=exc)

    async def start(self) -> None:
        """Start the decorator."""
        await super().start()
        self._cycle_task = self.dm.hass.async_create_background_task(self._cycle(), repr(self))
        self._cycle_task.add_done_callback(self._on_task_done)
