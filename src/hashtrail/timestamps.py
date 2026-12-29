"""Timestamps.

The catalog stores points in time as ISO 8601 text in UTC, e.g. "2026-12-05T14:03:11+00:00".
Text in this format sorts in time order, so SQL can compare it directly.
"""

import calendar
import re
from datetime import date, datetime, time, timedelta, timezone

from hashtrail.errors import HashtrailError


def utc_now() -> str:
    """The current time as catalog text."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def to_utc_text(moment: datetime) -> str:
    """Convert a datetime to catalog text. Without a time zone, it is taken as local time."""
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_moment(text: str) -> datetime:
    """Parse a point in time given on the command line.

    "2026-01-31" means the end of that day. "2026-01-31T14:30" (or with a space instead of
    the "T") is local time, unless a time zone is included.
    """
    try:
        if len(text) == len("2026-01-31"):
            moment = datetime.combine(date.fromisoformat(text), time.max)
        else:
            moment = datetime.fromisoformat(text)
        to_utc_text(moment)  # not possible for the first and last moments that Python knows
        return moment
    except (ValueError, OverflowError):
        raise HashtrailError(
            f"Not a date or time: {text!r}. Use for example 2026-01-31 or 2026-01-31T14:30."
        ) from None


def parse_period(text: str) -> tuple[datetime, datetime]:
    """The first and the last moment of a time given on the command line: a day, "2026-01" for a month, "2026" for a year.

    Also a moment, as for `parse_moment`: then both are the same.
    """
    match = re.fullmatch(r"(\d{4})(?:-(\d\d))?(?:-(\d\d))?", text)
    if match is None:
        moment = parse_moment(text)
        return moment, moment
    year, month, day = (part and int(part) for part in match.groups())
    try:
        first = date(year, month or 1, day or 1)
        last = date(year, month or 12, day or calendar.monthrange(year, month or 12)[1])
        period = datetime.combine(first, time.min), datetime.combine(last, time.max)
        for moment in period:
            to_utc_text(moment)
        return period
    except (ValueError, OverflowError, calendar.IllegalMonthError):
        raise HashtrailError(f"Not a date: {text!r}. Use for example 2026, 2026-01 or 2026-01-31.") from None


# --- modification times of files: nanoseconds since 1970 ----------------------------------------

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def to_nanoseconds(moment: datetime) -> int:
    """Without a time zone, it is taken as local time."""
    return (moment.astimezone(timezone.utc) - _EPOCH) // timedelta(microseconds=1) * 1000


def from_nanoseconds(number: int | None) -> str | None:
    """As catalog text. None if it is unknown, or a time that no calendar here knows (some disks have such ones)."""
    if number is None:
        return None
    try:
        text = to_utc_text(_EPOCH + timedelta(microseconds=number // 1000))
        format_local(text)
    except (ValueError, OverflowError):
        return None
    return text


def format_day(moment: str | None) -> str:
    """Only the day of a time in the catalog, as it was here: "2026-12-26". Unknown (None) -> ""."""
    return format_local(moment)[:10]


def format_local(text: str | None, with_seconds: bool = False) -> str:
    """Show catalog text as local time for people, e.g. "2026-12-05 15:03"."""
    if not text:
        return ""
    return datetime.fromisoformat(text).astimezone().strftime(f"%Y-%m-%d %H:%M{':%S' if with_seconds else ''}")
