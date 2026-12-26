"""Scanning roots regularly: every root can have a schedule, which is stored in the catalog.

hashtrail has no part that always runs in the background. What is due gets scanned by the window, as long as
it is open (gui/automatic_scans.py). While it is closed, a Mac can start hashtrail every hour
(launch_agent.py), and other systems can run `hashtrail scan --due`, e.g. as a cron job.
"""

import sqlite3
from datetime import date, datetime

from hashtrail.catalog.roots import Root
from hashtrail.catalog.scans import last_scan_of_whole_root

# The schedules a root can have, and how many days there are between two scans.
SCHEDULES = {"day": 1, "week": 7, "month": 30}


def describe_schedule(schedule: str | None) -> str:
    """For people: "every day", or "off"."""
    return f"every {schedule}" if schedule else "off"


def is_due(db: sqlite3.Connection, root: Root, today: date | None = None) -> bool:
    """True if a root should be scanned now, according to its schedule.

    Days on the calendar count, not hours: "every day" means once on each day, no matter at what time. It
    also doesn't matter who started a scan. There is only one try per day, so that a scan that fails or was
    stopped doesn't begin again and again.
    """
    if root.schedule is None or root.is_imported:
        return False
    today = today or date.today()
    if _day_of_last_scan(db, root) == today:
        return False
    last_success = _day_of_last_scan(db, root, only_complete=True)
    if last_success is None:
        return True
    days_since = (today - last_success).days
    # Less than 0 days: the clock was wrong back then. Better scan than wait for that day.
    return not 0 <= days_since < SCHEDULES[root.schedule]


def last_try(db: sqlite3.Connection, root: Root) -> str:
    """When the last scan of the whole root began, however it ended. "" (the earliest time) if there was none."""
    scan = last_scan_of_whole_root(db, root.id)
    return scan["started_at"] if scan else ""


def _day_of_last_scan(db: sqlite3.Connection, root: Root, only_complete: bool = False) -> date | None:
    """The day on which the last scan of the whole root ended (or began, if it is running or was interrupted)."""
    scan = last_scan_of_whole_root(db, root.id, only_complete)
    if scan is None:
        return None
    return datetime.fromisoformat(scan["finished_at"] or scan["started_at"]).astimezone().date()
