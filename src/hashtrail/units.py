"""Sizes, counts and durations for people: "1.2 GB", "12,345", "3 minutes"."""

import re

from hashtrail.errors import HashtrailError

_SIZE_UNITS = ["B", "KB", "MB", "GB", "TB", "PB"]
_UNIT_EXPONENTS = {"": 0, "K": 1, "M": 2, "G": 3, "T": 4, "P": 5}
BIGGEST_SIZE = BIGGEST_NUMBER = 2**63 - 1  # more than any file has, and the most that SQLite can handle
_DURATION_TEXT = re.compile(
    r"(?:(?P<hours>\d{1,4}(?:\.\d+)?)\s*h(?:ours?)?)?\s*(?:(?P<minutes>\d{1,6}(?:\.\d+)?)\s*m(?:in(?:utes?)?)?)?", re.IGNORECASE
)
_SIZE_TEXT = re.compile(r"(?P<number>\d+(?:\.\d+)?)\s*(?P<unit>[KMGTP]?)(?P<binary>i?)B?", re.IGNORECASE)


def format_size(size: int | None) -> str:
    """1234567 -> "1.2 MB". Decimal units, like the macOS Finder. Unknown (None) -> ""."""
    if size is None:
        return ""
    if size < 1000:
        return f"{size} B"
    value = float(size)
    for unit in _SIZE_UNITS[1:]:
        value /= 1000
        if round(value, 1) < 1000 or unit == _SIZE_UNITS[-1]:
            return f"{value:.1f} {unit}"
    raise AssertionError("unreachable")


def format_count(count: int | None) -> str:
    """12345 -> "12,345". Unknown (None) -> ""."""
    return "" if count is None else f"{count:,}"


def with_note(state: str, note: str | None) -> str:
    """ "not connected: the blue one, in the drawer"."""
    return f"{state}: {note}" if note else state


def plural(count: int, word: str, plural_word: str | None = None) -> str:
    """plural(1, "place") -> "1 place", plural(3, "place") -> "3 places"."""
    return f"{count:,} {word}" if count == 1 else f"{count:,} {plural_word or word + 's'}"


def format_share(share: float) -> str:
    """0.873 -> "87.3%". Only exactly 1 is shown as "100%": 0.9996 is "99.9%", not all of it."""
    return "100%" if share == 1 else f"{min(share, 0.999):.1%}"


def format_duration(seconds: float) -> str:
    """42 -> "42 seconds", 200 -> "3 minutes", 8000 -> "2 h 13 min"."""
    if seconds < 90:
        return plural(max(round(seconds), 1), "second")
    minutes = round(seconds / 60)
    if minutes < 90:
        return plural(minutes, "minute")
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


def parse_duration(text: str) -> float:
    """ "2h", "90m", "1h30m", "45 min" -> seconds."""
    match = _DURATION_TEXT.fullmatch(text.strip())
    if match is None or not any(match.groups()):
        raise HashtrailError(f"Not a duration: {text!r}. Write it as e.g. 2h, 90m or 1h30m.")
    seconds = 3600 * float(match["hours"] or 0) + 60 * float(match["minutes"] or 0)
    if not seconds:
        raise HashtrailError("That is no time at all. Write it as e.g. 2h, 90m or 1h30m.")
    return seconds


def parse_size(text: str) -> int:
    """ "500", "1MB", "2.5 GB", "4KiB" -> bytes. KB, MB, ... are powers of 1000; KiB, MiB, ... of 1024."""
    match = _SIZE_TEXT.fullmatch(text.strip())
    if match is None:
        raise HashtrailError(f"Not a size: {text!r}. Use for example 500KB, 1MB or 2.5GB.")
    base = 1024 if match["binary"] else 1000
    exponent = _UNIT_EXPONENTS[match["unit"].upper()]
    return min(int(float(match["number"]) * base**exponent), BIGGEST_SIZE)
