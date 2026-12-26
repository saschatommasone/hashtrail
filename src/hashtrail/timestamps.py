"""Timestamps.

The catalog stores points in time as ISO 8601 text in UTC, e.g. "2026-12-05T14:03:11+00:00".
Text in this format sorts in time order, so SQL can compare it directly.
"""

from datetime import date, datetime, time, timezone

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


def format_local(text: str | None, with_seconds: bool = False) -> str:
    """Show catalog text as local time for people, e.g. "2026-12-05 15:03"."""
    if not text:
        return ""
    return datetime.fromisoformat(text).astimezone().strftime(f"%Y-%m-%d %H:%M{':%S' if with_seconds else ''}")
