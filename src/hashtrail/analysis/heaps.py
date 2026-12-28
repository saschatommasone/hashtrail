"""Which of two folders with the same files is a heap, and which one is sorted?

If all of A is also in B, A could go. But if A is a sorted folder, and B a big folder with downloads, somebody has sorted these
files into A by hand. Then they should go from B instead.

A heap has nearly all files that both have in one single folder. In the sorted one, they are spread over several folders, with
several files in each, and none of these folders has most of them. If that isn't clear, there is no answer: two copies with the
same folders, two folders that are sorted in different ways, or a heap with a folder for each file.

This can be wrong, e.g. if a program has made these folders. So it is only a hint which of the two to clean up. It must never
decide whether something can be deleted: coverage.py and cleanup.py do that, and they don't ask this.
"""

from collections import Counter
from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass

MIN_SHARE_OF_HEAP = 0.8  # of the files that both have, in one folder
MAX_SHARE_OF_SORTED = 0.5  # ... in the biggest folder of the sorted one
MIN_FOLDERS = 3
MIN_FILES_PER_FOLDER = 3  # on average


@dataclass(frozen=True)
class Heap:
    """One of two folders is a heap."""

    is_a: bool  # it is folder A; False: folder B
    sorted_into: int  # over how many folders the other one spreads the files that both have
    is_all_in_one: bool  # all of these files are in one folder of the heap; False: only nearly all

    @property
    def name(self) -> str:
        return "A" if self.is_a else "B"

    @property
    def other_name(self) -> str:
        return "B" if self.is_a else "A"

    def describe(self) -> str:
        """The hint in one sentence, with its reason."""
        where = "they are all in one" if self.is_all_in_one else "nearly all of them are in one"
        return (
            f"{self.name} is probably the one to clean up: {self.other_name} sorts these files into {self.sorted_into:,} folders, "
            f"in {self.name} {where}."
        )


def find_heap(common: Iterable[tuple[int, Sequence[Hashable], Sequence[Hashable]]]) -> Heap | None:
    """Which of two folders is a heap? None if it isn't clear.

    `common` says about the contents that both have: how many, which folders in A they are in directly, and which ones in B.
    Folders where nothing can be cleaned up, and where no file counts as the copy that stays, have to be left out of these.
    """
    total, in_a, in_b = 0, _Side(), _Side()
    for count, folders_a, folders_b in common:
        total += count
        in_a.add(count, folders_a)
        in_b.add(count, folders_b)
    for is_a, one, other in ((True, in_a, in_b), (False, in_b, in_a)):
        if one.is_heap(total) and other.is_sorted(total):
            return Heap(is_a, len(other.held), one.biggest == total)
    return None


class _Side:
    """How the contents that both folders have are spread over one of them."""

    def __init__(self) -> None:
        self.held: Counter[Hashable] = Counter()  # folder -> how many of them it holds. Some can be in several folders
        self._found = 0  # how many of them are in any folder that counts

    def add(self, count: int, folders: Sequence[Hashable]) -> None:
        self._found += count if folders else 0
        for folder in folders:
            self.held[folder] += count

    @property
    def biggest(self) -> int:
        return max(self.held.values(), default=0)

    def is_heap(self, total: int) -> bool:
        return self.biggest > 0 and self.biggest >= MIN_SHARE_OF_HEAP * total

    def is_sorted(self, total: int) -> bool:
        return (
            len(self.held) >= MIN_FOLDERS
            and self._found >= MIN_SHARE_OF_HEAP * total
            and self._found >= MIN_FILES_PER_FOLDER * len(self.held)
            and self.biggest <= MAX_SHARE_OF_SORTED * total
        )
