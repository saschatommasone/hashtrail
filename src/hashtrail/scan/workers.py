"""Threads that do work in the background, but never keep the program from ending.

If a network disk is gone, macOS can let a thread wait for it for hours, and nothing wakes it up. Python's own ThreadPoolExecutor
waits for its threads at the end of the program, also after Ctrl-C.
"""

import threading
from collections.abc import Callable
from concurrent.futures import Future
from queue import Empty, SimpleQueue
from typing import Any


class Workers:
    """Some threads that do what is submitted, in this order."""

    def __init__(self, count: int, name: str):
        self._tasks: SimpleQueue[tuple[Future, Callable, tuple] | None] = SimpleQueue()
        self._threads = [threading.Thread(target=self._work, name=f"{name}-{number}", daemon=True) for number in range(count)]
        for thread in self._threads:
            thread.start()

    def submit(self, work: Callable[..., Any], *arguments: Any) -> Future:
        answer: Future = Future()
        self._tasks.put((answer, work, arguments))
        return answer

    def close(self, wait: bool) -> None:
        """Begin nothing new. With `wait`, return when the threads are done with what they do right now."""
        try:
            while True:
                task = self._tasks.get_nowait()
                if task is not None:
                    task[0].cancel()
        except Empty:
            pass
        for _ in self._threads:
            self._tasks.put(None)
        if wait:
            for thread in self._threads:
                thread.join()

    def _work(self) -> None:
        while (task := self._tasks.get()) is not None:
            answer, work, arguments = task
            if answer.set_running_or_notify_cancel():
                try:
                    answer.set_result(work(*arguments))
                except BaseException as error:
                    answer.set_exception(error)
            del task, answer, work, arguments  # an idle thread must not keep anything alive
