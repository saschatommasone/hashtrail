"""Tests of the threads that list folders and read files: they never keep the program from ending."""

import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import wait
from pathlib import Path

import pytest

from hashtrail.scan.workers import Workers

from helpers import write_files

HANGING_SCAN = """
import os, sys, time
from hashtrail.cli import app
from hashtrail.scan import hashing, walker

def hang(place):
    if place.name == "3":
        print("hangs", flush=True)
        time.sleep(600)  # as if the disk didn't answer: nothing wakes up this thread

list_folder, read = walker._ask_one_by_one, hashing.read_and_hash
if sys.argv[1] == "listing":
    walker._ask_one_by_one = lambda folder: hang(folder) or list_folder(folder)
    walker.list_at_once = lambda folder: (_ for _ in ()).throw(walker.NotPossible("no"))
    walker.is_on_network_disk = lambda folder: True
else:
    hashing.read_and_hash = lambda file, count: hang(file.parent) or read(file, count)
app(["scan", sys.argv[2]])
"""


@pytest.mark.parametrize("step", ["listing", "reading"])
def test_ctrl_c_ends_a_scan_that_waits_for_a_disk(tmp_path, step):
    """The threads of Python's ThreadPoolExecutor keep the program alive until the disk answers, or Ctrl-C is pressed a third time."""
    write_files(tmp_path / "data", {f"{number}/file": str(number) for number in range(9)})
    environment = {**os.environ, "HASHTRAIL_CATALOG": str(tmp_path / "catalog.db"), "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    process = subprocess.Popen(
        [sys.executable, "-c", HANGING_SCAN, step, str(tmp_path / "data")], env=environment, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.default_int_handler),  # it is ignored if the tests run in the background
    )  # fmt: skip
    try:
        while "hangs" not in process.stdout.readline():
            assert process.poll() is None
        time.sleep(0.5)  # by now, the scan itself waits for this answer, too
        process.send_signal(signal.SIGINT)  # asks for a clean end
        time.sleep(1)
        process.send_signal(signal.SIGINT)  # insists
        process.wait(timeout=15)
    finally:
        process.kill()
        process.communicate()


def test_work_is_done_in_order_and_errors_are_told():
    done, workers = [], Workers(1, "test")
    answers = [workers.submit(lambda number=number: done.append(number) or 10 // number) for number in (5, 2, 0, 1)]
    wait(answers, timeout=10)
    assert done == [5, 2, 0, 1] and [answer.result() for answer in answers if not answer.exception()] == [2, 5, 10]
    assert isinstance(answers[2].exception(), ZeroDivisionError)
    workers.close(wait=True)
    assert not any(thread.name.startswith("test-") for thread in threading.enumerate())


def test_nothing_new_is_begun_after_the_end():
    may_go_on, begun, workers = threading.Event(), [], Workers(2, "test")
    answers = [workers.submit(lambda number=number: begun.append(number) or may_go_on.wait(10)) for number in range(6)]
    while len(begun) < 2:
        time.sleep(0.001)
    workers.close(wait=False)  # doesn't wait for the two that are at it
    assert [answer.cancelled() for answer in answers] == [False, False, True, True, True, True]
    may_go_on.set()
    wait(answers[:2], timeout=10)
    assert sorted(begun) == [0, 1] and answers[0].result() is True
