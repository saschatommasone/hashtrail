"""What a long piece of work is doing right now, so that whoever waits for it can see that, and whether it shall stop.

On a slow network disk, a check can take many minutes. If nothing moves in all that time, it looks as if the program hangs. So a long analysis
calls `tell` now and then, and the window listens (see BackgroundJob in gui/jobs.py). If nobody does, nothing happens.

Both have to be in the same thread. That way, no function in between has to know about it.
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

StopCheck = Callable[[], bool]  # a long piece of work asks this now and then: True once nobody wants its answer anymore

SECONDS_BETWEEN = 0.1  # nobody can read faster than that

_this_thread = threading.local()


@dataclass(frozen=True)
class Step:
    """One thing that a long piece of work does, and how far it is with that."""

    what: str  # e.g. "Looking for copies". "": nothing in particular
    done: int = 0
    total: int = 0  # 0: nobody knows how many there are
    unit: str = "files"

    def describe(self) -> str:
        return f"{self.what}: {min(self.done, self.total):,} of {self.total:,} {self.unit}" if self.total else self.what


class _Listener:
    """Passes on what is new to `listen`, and leaves out what would come too fast."""

    def __init__(self, listen: Callable[[Step], None]):
        self._listen = listen
        self._last, self._told_at = Step(""), 0.0

    def hear(self, step: Step, is_same_step: bool = False) -> None:
        now = time.monotonic()
        if (step.what != self._last.what and not is_same_step) or now - self._told_at >= SECONDS_BETWEEN:
            self._last, self._told_at = step, now
            self._listen(step)


@contextmanager
def listening(listen: Callable[[Step], None]) -> Iterator[None]:
    """During the `with` block, `listen` hears of the steps of this thread: every new one, but not every single file."""
    before = getattr(_this_thread, "listener", None)
    _this_thread.listener = _Listener(listen)
    try:
        yield
    finally:
        _this_thread.listener = before


def tell(what: str, done: int = 0, total: int = 0, unit: str = "files", is_same_step: bool = False) -> None:
    """`is_same_step`: nothing new begins, only the text is another one, e.g. because there is a number in it."""
    listener: _Listener | None = getattr(_this_thread, "listener", None)
    if listener is not None:
        listener.hear(Step(what, done, total, unit), is_same_step)
