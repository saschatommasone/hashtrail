"""Asking a question about a folder, without waiting forever for its disk.

macOS waits for a network disk that is gone as long as it takes, e.g. if a laptop has left home while a share of the
NAS was mounted. Then even the question whether a folder is there hangs, and with it everything that comes after it:
the list of all roots, or the automatic scans of the others. So each question is asked in a thread of its own.
"""

import threading
from collections.abc import Callable
from pathlib import PurePath
from typing import TypeVar

from hashtrail.remote.helper import PLACES_OF_DISKS
from hashtrail.steps import tell

SECONDS_TO_WAIT = 20.0  # a disk that sleeps needs some time, too
SECONDS_UNTIL_TOLD = 1.0  # whoever waits longer than that wants to know why

Answer = TypeVar("Answer")


class _Question(threading.Thread):
    """If it hangs, that doesn't keep the program from ending, because it is a daemon."""

    def __init__(self, ask: Callable[[str], object], folder: str):
        super().__init__(name="ask-disk", daemon=True)
        self._ask, self._folder = ask, folder
        self.answer: object = None

    def run(self) -> None:
        self.answer = self._ask(self._folder)


_hanging: dict[str, _Question] = {}  # disk -> a question that it hasn't answered in time


def ask_disk(ask: Callable[[str], Answer], folder: str, if_silent: Answer) -> Answer:
    """`ask(folder)`, or `if_silent` if the disk doesn't answer in time.

    Then nobody waits for this disk again until it has answered: there would be more and more threads that hang.
    """
    disk = _disk_in_name_of(folder)
    hanging = _hanging.get(disk)
    if hanging is not None:
        if hanging.is_alive():
            return if_silent
        _hanging.pop(disk, None)
    question = _Question(ask, folder)
    question.start()
    question.join(min(SECONDS_UNTIL_TOLD, SECONDS_TO_WAIT))
    if question.is_alive():
        tell(f"Waiting for {disk}, which doesn't answer yet")
        question.join(max(SECONDS_TO_WAIT - SECONDS_UNTIL_TOLD, 0))
        tell("")
    if question.is_alive():
        _hanging[disk] = question
        return if_silent
    return question.answer


def _disk_in_name_of(folder: str) -> str:
    """The disk, as far as the path tells: /Volumes/nas for /Volumes/nas/photos. Otherwise, the folder itself."""
    parts = PurePath(folder).parts
    for place in map(PurePath, PLACES_OF_DISKS):
        if parts[: len(place.parts)] == place.parts:
            has_users = place.name == "media"  # /media/USER/DISK
            return str(PurePath(*parts[: len(place.parts) + (2 if has_users else 1)]))
    return folder
