"""Asking a slow disk several questions at the same time, before their answers are needed.

On a network disk, each question ("is this file still there, and how big is it?") can take some milliseconds, mostly just for the way there and
back. The backup check asks some of them about every file and its copy, so for a hundred thousand files, it could wait for an hour, although
the disk had little to do.

Only the waiting is shared here. Every file is still asked about, and whoever needs an answer still decides about one file after the
other, in the same order. If an answer wasn't asked for ahead, it is asked for right then.
"""

from collections import deque
from collections.abc import Callable, Hashable, Iterable, Iterator
from concurrent.futures import Future
from concurrent.futures import TimeoutError as NotYet
from itertools import islice
from typing import Any, TypeVar

from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.workers import Workers
from hashtrail.steps import StopCheck

AT_ONCE = 8  # as many as the folders that a scan lists at the same time
FILES_AHEAD = 64  # so an answer is never much older than if it was asked for when it is needed
SECONDS_BETWEEN_STOP_CHECKS = 0.1

Item = TypeVar("Item")
Question = tuple[Callable[..., Any], tuple[Hashable, ...]]


class AskedAhead:
    """Answers that are on their way. The questions must not use the catalog: its connection belongs to one thread."""

    def __init__(self, should_stop: StopCheck = lambda: False):
        self._should_stop = should_stop
        self._workers: Workers | None = None  # only if something is asked ahead
        self._answers: dict[Question, Future] = {}

    def ask(self, question: Callable[..., Any], *about: Hashable) -> Question:
        """Somebody will need `question(*about)` in a moment."""
        if self._workers is None:
            self._workers = Workers(AT_ONCE, "ask")
        key = question, about
        if key not in self._answers:
            self._answers[key] = self._workers.submit(question, *about)
        return key

    def answer(self, question: Callable[..., Any], *about: Hashable) -> Any:
        """`question(*about)`. An answer that was asked for ahead is only used once."""
        answer = self._answers.pop((question, about), None) if self._answers else None
        if answer is None:
            return question(*about)
        while True:
            try:
                return answer.result(SECONDS_BETWEEN_STOP_CHECKS)
            except NotYet:
                if answer.done():  # the question itself has failed like that
                    raise
                if self._should_stop():  # also if the disk doesn't answer anymore
                    raise ScanCancelled("The check was cancelled.") from None

    def forget(self, questions: Iterable[Question]) -> None:
        """Nobody needs these answers anymore."""
        for question in questions:
            self._answers.pop(question, None)

    def close(self) -> None:
        self._answers.clear()
        if self._workers is not None:
            self._workers.close(wait=False)
            self._workers = None

    def one_by_one(self, items: Iterable[Item], ask: Callable[[Item], list[Question]]) -> Iterator[Item]:
        """The same items in the same order. `ask` asks what will be needed for one of them, while earlier ones are still being worked on."""
        items, waiting = iter(items), deque[tuple[Item, list[Question]]]()
        while True:
            for item in islice(items, FILES_AHEAD - len(waiting)):
                waiting.append((item, ask(item)))
            if not waiting:
                return
            item, questions = waiting.popleft()
            yield item
            self.forget(questions)
