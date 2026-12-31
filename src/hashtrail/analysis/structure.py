"""The folders of A and B next to each other: where are the files of each folder on the other side?

A list of files that are "in another place" can have thousands of lines, although somebody has only renamed one folder. This makes a picture
of it: the folders of A on the left, those of B on the right, and a band from each folder to those with its files. gui/structure_view.py
paints it. What has to be worked out is in here, without any window:

- Which folder of A is which one in B, also if it has another name or is somewhere else (`Structure.partner`).
- Which folders to open, so that the picture says as much as possible in a few rows (`first_view`): a folder that has only been moved needs no
  more than one row, however many folders are in it.
- In which order, and at which height: folders that belong together are next to each other.

No file is left out: each one is in exactly one row, and each row says about all of its files whether they are on the other side.
"""

import re
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from itertools import accumulate
from operator import add
from typing import NamedTuple

from hashtrail.analysis.comparing import Comparison, File
from hashtrail.analysis.pairing import Pairs
from hashtrail.paths import path_inside, split
from hashtrail.units import format_size, plural

A, B = 0, 1  # the two sides
NAMES = ("A", "B")

# Where the content of a file is on the other side.
SAME_PLACE = "in the same place"
OTHER_PLACE = "in another place"
OTHER_CONTENT = "with another content"  # it isn't there, but another file is in its place
ONLY_HERE = "only here"

# The kinds of rows.
FOLDER = "folder"
FILES = "files"  # those that are directly in an open folder
MORE = "more"  # the rest of its folders, if there are too many

ROWS_AT_FIRST = 36  # on each side
FOLDERS_AT_ONCE = 12  # of an open folder: the most interesting ones. Those that are the same on both sides only fill up half of that
MORE_TIMES = 4  # so many more after a click on "... more folders"
NEARLY_ALL = 0.9
FOLDERS_IN_SENTENCE = 3


class Numbers(NamedTuple):
    """How many files there are, and where their contents are on the other side."""

    files: int = 0
    size: int = 0
    same: int = 0
    moved: int = 0
    only: int = 0
    only_size: int = 0
    replaced: int = 0  # those of `only` with another file in their place on the other side

    def __add__(self, other: "Numbers") -> "Numbers":
        return Numbers(*map(add, self, other))

    def __sub__(self, other: "Numbers") -> "Numbers":
        return Numbers(*(one - another for one, another in zip(self, other, strict=True)))


class _Link(NamedTuple):
    """Files that are directly in one folder, and belong to files that are directly in one folder of the other side."""

    folder: int
    other: int
    kind: str
    files: int  # in this folder. Several of them can belong to the same file on the other side
    other_files: int


class _Relation(NamedTuple):
    """The folder on the other side that is most like this one."""

    folder: int
    score: float  # 0 to 1
    kept: int  # so many files are at the same path within both folders
    kept_from_top: int  # the same if it was compared with the whole other side


@dataclass(frozen=True)
class Part:
    """Some of the files of a row. The parts of a row are drawn on top of each other, in this order."""

    kind: str
    files: int
    band: int | None  # which band begins here


@dataclass(frozen=True)
class Row:
    """One line on one side of the picture: a folder, the files right in an open folder, or several folders in one."""

    side: int
    kind: str  # FOLDER, FILES or MORE
    folder: int  # its number in the structure. For FILES and MORE: the folder that they are in
    path: str  # of this folder, within A or B
    name: str
    depth: int
    line: int  # at which height it is
    can_open: bool
    is_open: bool
    numbers: Numbers
    parts: tuple[Part, ...]  # none for an open folder: its files are in the rows below it
    text: str  # what can be said about it, in words
    best: str | None  # the folder on the other side that is most like this one

    @property
    def key(self) -> tuple[int, str, int]:
        return self.side, self.kind, self.folder


@dataclass(frozen=True)
class Band:
    """The files that a row of A and a row of B have in common."""

    row_a: int
    row_b: int
    kind: str
    files_a: int
    files_b: int
    # Which part of the height of each row, from 0 to 1.
    top_a: float
    bottom_a: float
    top_b: float
    bottom_b: float


@dataclass(frozen=True)
class Picture:
    """What is shown right now, with the folders that are open."""

    rows: tuple[list[Row], list[Row]]  # of A and of B
    bands: list[Band]
    lines: int

    def row(self, key: tuple[int, str, int]) -> Row | None:
        return next((row for row in self.rows[key[0]] if row.key == key), None)


Opened = Mapping[tuple[int, int], int]  # {(side, folder): how many of its folders are shown}


class _Tree:
    """All folders of one side, as a walk finds them: those in folder number i have the numbers after it, up to `end[i]`."""

    def __init__(self, folders_with_files: set[str]):
        paths = {""}
        for path in folders_with_files:
            while path not in paths:
                paths.add(path)
                path = split(path)[0]
        self.paths = sorted(paths, key=lambda path: path.split("/") if path else [])
        self.number = {path: number for number, path in enumerate(self.paths)}
        self.above = [self.number[split(path)[0]] for path in self.paths]
        self.folders: list[list[int]] = [[] for _ in self.paths]
        self.end = [number + 1 for number in range(len(self.paths))]
        for number in range(len(self.paths) - 1, 0, -1):
            above = self.above[number]
            self.folders[above].append(number)
            self.end[above] = max(self.end[above], self.end[number])
        # If there is nothing in a folder but one other folder, both are shown as one: "Trips/2023".
        self.deepest = list(range(len(self.paths)))
        for number in range(len(self.paths) - 1, 0, -1):
            if len(self.folders[number]) == 1 and self.paths[number] not in folders_with_files:
                self.deepest[number] = self.deepest[self.folders[number][0]]

    def name(self, folder: int) -> str:
        return split(self.paths[folder])[1]

    def name_within(self, folder: int, above: int) -> str:
        return path_inside(self.paths[above], self.paths[folder]) or ""


class Structure:
    """What A and B have in common, folder by folder.

    It doesn't change once it is made, except that it remembers what it has worked out. So threads can share it.
    """

    def __init__(self, files_a: Mapping[str, File], files_b: Mapping[str, File], pairs: Pairs):
        self._trees = tuple(_Tree({path.rpartition("/")[0] for path in files}) for files in (files_a, files_b))
        links: dict[tuple[int, int, str], list[int]] = defaultdict(lambda: [0, 0])  # {(folder in A, folder in B, kind): files}
        self._sums = tuple(
            self._sum_up(side, files, other_files, partners, guessed, links)
            for side, files, other_files, partners, guessed in (
                (A, files_a, files_b, {**pairs.others_a, **dict(pairs.twins)}, pairs.guessed_a),
                (B, files_b, files_a, {**pairs.others_b, **{other: one for one, other in pairs.twins}}, pairs.guessed_b),
            )
        )
        self._links = (
            sorted(_Link(one, other, kind, in_a, in_b) for (one, other, kind), (in_a, in_b) in links.items()),
            sorted(_Link(other, one, kind, in_b, in_a) for (one, other, kind), (in_a, in_b) in links.items()),
        )
        self._first_links = tuple([link.folder for link in links_of_side] for links_of_side in self._links)
        self._relations: dict[tuple[int, int], _Relation | None] = {}

    def _sum_up(
        self,
        side: int,
        files: Mapping[str, File],
        other_files: Mapping[str, File],
        partners: Mapping[str, str],
        guessed: set[str],
        links: dict[tuple[int, int, str], list[int]],
    ) -> list[Numbers]:
        """The numbers of all folders before each one, so that the difference of two of them says what is in a folder."""
        numbers, other_numbers = self._trees[side].number, self._trees[1 - side].number
        files_in, size_in, same_in, moved_in, only_in, only_size_in, replaced_in = ([0] * len(numbers) for _ in Numbers._fields)
        for path, file in files.items():
            folder_path = path.rpartition("/")[0]
            folder, size, there = numbers[folder_path], file.size or 0, other_files.get(path)
            files_in[folder] += 1
            size_in[folder] += size
            if there is not None and there.content_id == file.content_id:
                same_in[folder] += 1
                other, kind = other_numbers[folder_path], SAME_PLACE
            elif (partner := partners.get(path)) is not None:
                moved_in[folder] += 1
                if path in guessed:
                    continue  # a band to any of 500 copies would only be in the way
                other, kind = other_numbers[partner.rpartition("/")[0]], OTHER_PLACE
            else:
                only_in[folder] += 1
                only_size_in[folder] += size
                if there is None:
                    continue
                replaced_in[folder] += 1
                other, kind = other_numbers[folder_path], OTHER_CONTENT
            links[(folder, other, kind) if side == A else (other, folder, kind)][side] += 1
        sums = (accumulate(counts, initial=0) for counts in (files_in, size_in, same_in, moved_in, only_in, only_size_in, replaced_in))
        return [Numbers(*row) for row in zip(*sums, strict=True)]

    # --- which folder is which one -----------------------------------------------------------

    @property
    def has_folders(self) -> bool:
        return any(len(tree.paths) > 1 for tree in self._trees)

    def number(self, side: int, path: str) -> int:
        return self._trees[side].number[path]

    def numbers(self, side: int, folder: int) -> Numbers:
        """Of all files in this folder, and in the folders in it."""
        return self._sums[side][self._trees[side].end[folder]] - self._sums[side][folder]

    def _numbers_directly_in(self, side: int, folder: int) -> Numbers:
        return self._sums[side][folder + 1] - self._sums[side][folder]

    def _links_in(self, side: int, folder: int) -> list[_Link]:
        first = self._first_links[side]
        return self._links[side][bisect_left(first, folder) : bisect_left(first, self._trees[side].end[folder])]

    def _links_directly_in(self, side: int, folder: int) -> list[_Link]:
        first = self._first_links[side]
        return self._links[side][bisect_left(first, folder) : bisect_left(first, folder + 1)]

    def _relation(self, side: int, folder: int) -> _Relation | None:
        """The folder on the other side with the most in common. None if there is nothing in common at all."""
        if (side, folder) not in self._relations:
            self._relations[side, folder] = self._find_relation(side, folder)
        return self._relations[side, folder]

    def _find_relation(self, side: int, folder: int) -> _Relation | None:
        """Compares the folder with each one on the other side that has some of its files, and with those above them."""
        tree, other_tree = self._trees[side], self._trees[1 - side]
        directly: Counter[int] = Counter()
        kept: Counter[int] = Counter()  # files that are at the same path within this folder and within that one
        kept_own: Counter[int] = Counter()
        inside = len(tree.paths[folder]) + 1 if folder else 0
        for link in self._links_in(side, folder):
            directly[link.other] += link.files + link.other_files
            path, other_path = tree.paths[link.folder][inside:], other_tree.paths[link.other]
            if not path or other_path == path or other_path.endswith("/" + path):
                top = other_tree.number[other_path[: len(other_path) - len(path)].rstrip("/")] if path else link.other
                kept[top] += link.files + link.other_files
                if link.kind != OTHER_CONTENT:
                    kept_own[top] += link.files
        common: Counter[int] = Counter()
        for other, files in directly.items():
            while other:
                common[other] += files
                other = other_tree.above[other]
            common[0] += files
        if not directly:
            return None
        files = self.numbers(side, folder).files

        def rank(other: int) -> tuple:
            # If the folders in both are the same, too, that says more than a few files that only one of them has.
            score = common[other] / (files + self.numbers(1 - side, other).files) * (0.7 + 0.3 * kept[other] / common[other])
            is_same_path = other_tree.paths[other] == tree.paths[folder]
            return round(score, 3), is_same_path, other_tree.name(other) == tree.name(folder), -other

        # A folder with nothing but one other folder in it isn't shown on its own, so it is no answer.
        best = max((other for other in common if other_tree.deepest[other] == other), key=rank)
        return _Relation(best, rank(best)[0], kept_own[best], kept_own[0])

    def partner(self, side: int, folder: int) -> int | None:
        """The folder on the other side that this one is: both have the most in common with each other.

        If neither of the two has one, those with the same path belong together, also if they have no file in common.
        """
        if not folder:
            return 0  # that is what the user wants to compare
        if (mutual := self._mutual(side, folder)) is not None:
            return mutual
        twin = self._trees[1 - side].number.get(self._trees[side].paths[folder])
        return twin if twin is not None and self._mutual(1 - side, twin) is None else None

    def _mutual(self, side: int, folder: int) -> int | None:
        there = self._relation(side, folder)
        if there is None or not there.folder:
            return None
        return there.folder if self._relation(1 - side, there.folder).folder == folder else None

    @cached_property
    def better_pair(self) -> tuple[str, str] | None:
        """Two folders (within A and B) that should be compared instead, because one of them is only a level deeper.

        If A is nas:Photos, and B is a whole disk with the folder "Backup/Photos", everything is in another place.
        """
        for side in (A, B):
            there = self._relation(side, 0)
            files = self.numbers(side, 0).files
            if there is not None and there.kept >= 0.5 * files and there.kept - there.kept_from_top >= 0.25 * files:
                path = self._trees[1 - side].paths[there.folder]
                return ("", path) if side == A else (path, "")
        return None

    # --- which folders are open --------------------------------------------------------------

    def first_view(self) -> Opened:
        """Opens the folders that say the most, until there are enough rows."""
        opened: dict[tuple[int, int], int] = {}
        rows = [1, 1]
        candidates: dict[tuple[int, int], int] = {(A, 0): 1, (B, 0): 1}  # {folder that can be seen: how much its row doesn't explain}
        while candidates:
            side, folder = max(candidates, key=candidates.__getitem__)
            both = [place for place in self._with_partner(side, folder) if place in candidates]
            new_rows = [0, 0]
            for place in both:
                del candidates[place]
                new_rows[place[0]] += self._rows_in(*place)
            if folder and any(rows[side] + new_rows[side] > ROWS_AT_FIRST for side in (A, B)):
                continue
            for side, folder in both:
                if not self._trees[side].folders[folder]:
                    continue
                opened[side, folder] = FOLDERS_AT_ONCE
                rows[side] += new_rows[side]
                for inside in self._folders_to_show(side, folder, FOLDERS_AT_ONCE)[0]:
                    other = self.partner(side, inside)
                    unexplained = self._unexplained(side, inside) + (0 if other is None else self._unexplained(1 - side, other))
                    if unexplained and self._trees[side].folders[inside]:
                        candidates[side, inside] = unexplained
        return opened

    def toggle(self, opened: Opened, side: int, folder: int) -> Opened:
        """Opens or closes a folder, together with its partner."""
        now = dict(opened)
        both = self._with_partner(side, folder)
        if (side, folder) in now:
            for place in both:
                now.pop(place, None)
        else:
            now.update({place: FOLDERS_AT_ONCE for place in both if self._trees[place[0]].folders[place[1]] and place not in now})
        return now

    def show_more(self, opened: Opened, side: int, folder: int) -> Opened:
        """More of the folders in an open one, and in its partner."""
        both = self._with_partner(side, folder)
        return {place: count * MORE_TIMES if place in both else count for place, count in opened.items()}

    def _with_partner(self, side: int, folder: int) -> list[tuple[int, int]]:
        """This folder and its partner, as they are shown."""
        other = self.partner(side, folder)
        return [(side, folder)] + ([] if other is None else [(1 - side, self._trees[1 - side].deepest[other])])

    def _unexplained(self, side: int, folder: int) -> int:
        """How many files a single row for this folder says too little about.

        Nothing is left to say if all of them are only here, or if the whole folder is somewhere else, just as it is.
        """
        numbers, there = self.numbers(side, folder), self._relation(side, folder)
        return numbers.files - max(numbers.only, 0 if there is None else there.kept)

    def _rows_in(self, side: int, folder: int) -> int:
        shown, hidden = self._folders_to_show(side, folder, FOLDERS_AT_ONCE)
        return len(shown) + bool(hidden) + bool(shown and self._numbers_directly_in(side, folder).files)

    def _folders_to_show(self, side: int, folder: int, count: int) -> tuple[list[int], list[int]]:
        """The folders in this one: those that are shown, and the rest of them."""
        tree = self._trees[side]
        folders = [tree.deepest[inside] for inside in tree.folders[folder]]
        folders.sort(key=lambda inside: natural_key(tree.name_within(inside, folder)))

        def rank(inside: int) -> tuple:  # the same for both partners, so that both are shown
            other = self.partner(side, inside)
            mine, theirs = self.numbers(side, inside), Numbers() if other is None else self.numbers(1 - side, other)
            name = tree.name(inside) if side == A or other is None else self._trees[A].name(other)
            return -(mine.files - mine.same + theirs.files - theirs.same), -(mine.files + theirs.files), natural_key(name)

        ranks = {inside: rank(inside) for inside in folders}
        with_differences = sum(ranks[inside][0] < 0 for inside in folders)
        room = min(count, max(with_differences, count // 2))
        if len(folders) <= room + 1:  # a row that says "1 more folder" could as well be that folder
            return folders, []
        shown = set(sorted(folders, key=ranks.__getitem__)[:room])
        return [inside for inside in folders if inside in shown], [inside for inside in folders if inside not in shown]

    def _are_same(self, side: int, above: int, folders: Iterable[int]) -> bool:
        """Whether nobody has to look into these folders in `above`: everything is in the same place on the other side, and there is no more."""
        tree, other_tree = self._trees[side], self._trees[1 - side]
        for folder in folders:
            while tree.above[folder] != above:  # the other side can have something else in the folders between them
                folder = tree.above[folder]
            numbers = self.numbers(side, folder)
            if numbers.same != numbers.files or self.numbers(1 - side, other_tree.number[tree.paths[folder]]).files != numbers.files:
                return False
        return True

    # --- the picture -------------------------------------------------------------------------

    def picture(self, opened: Opened) -> Picture:
        """The rows of both sides, and the bands between them, if these folders are open."""
        rows_a, row_of_a = self._list_rows(A, opened, None)
        rows_b, row_of_b = self._list_rows(B, opened, row_of_a)
        files: dict[tuple[int, int, str], list[int]] = defaultdict(lambda: [0, 0])
        for link in self._links[A]:
            both = files[row_of_a[link.folder], row_of_b[link.other], link.kind]
            both[A] += link.files
            both[B] += link.other_files
        lines_a, lines_b, line_count = self._align(rows_a, rows_b, files)

        bands = sorted(files)
        parts = tuple(self._parts_of_rows(side, rows, bands, files) for side, rows in ((A, rows_a), (B, rows_b)))
        spans: tuple[dict[int, tuple[float, float]], ...] = ({}, {})
        for side in (A, B):
            for row_parts in parts[side]:
                total, done = sum(part.files for part in row_parts), 0
                for part in row_parts:
                    if part.band is not None:
                        spans[side][part.band] = (done / total, (done + part.files) / total)
                    done += part.files
        return Picture(
            tuple(
                [self._finish_row(side, row, line, row_parts) for row, line, row_parts in zip(rows, lines, parts[side], strict=True)]
                for side, rows, lines in ((A, rows_a, lines_a), (B, rows_b, lines_b))
            ),
            [Band(*band, *files[band], *spans[A][number], *spans[B][number]) for number, band in enumerate(bands)],
            line_count,
        )

    def _list_rows(self, side: int, opened: Opened, row_of_other: Sequence[int] | None) -> tuple[list["_PlainRow"], list[int]]:
        """The rows of one side from top to bottom, and for each folder the row with the files that are directly in it.

        If the rows of the other side are given, the folders are in the order of those that they belong to. So fewer bands cross each other.
        """
        tree = self._trees[side]
        rows: list[_PlainRow] = []
        row_of = [-1] * len(tree.paths)

        def add_row(row: _PlainRow, *covers: tuple[int, int]) -> None:
            for start, end in covers:
                row_of[start:end] = [len(rows)] * (end - start)
            rows.append(row)

        def position(folder: int, above: int) -> tuple:
            if row_of_other is None:
                return (0,)
            top = folder
            while True:
                other = self.partner(side, top)
                if other is not None:
                    return 0, next(row for row in row_of_other[other:] if row >= 0)  # the first row of its partner
                if tree.above[top] == above:
                    break
                top = tree.above[top]
            files_in_row: Counter[int] = Counter()
            for link in self._links_in(side, folder):
                files_in_row[row_of_other[link.other]] += link.files
            half, seen = files_in_row.total() / 2, 0
            for row in sorted(files_in_row):
                seen += files_in_row[row]
                if seen >= half:
                    return 0, row
            return 1, 0  # what is only here comes last

        waiting: list[tuple[str, int, int, int, Sequence[int]]] = [(FOLDER, 0, 0, 0, ())]  # not recursive: folders can be very deep
        while waiting:
            kind, folder, above, depth, hidden = waiting.pop()
            if kind == FILES:
                add_row(_PlainRow(FILES, folder, depth), (folder, folder + 1))
            elif kind == MORE:
                add_row(_PlainRow(MORE, folder, depth, hidden=tuple(hidden)), *((one, tree.end[one]) for one in hidden))
            elif (side, folder) not in opened or not tree.folders[folder]:
                add_row(_PlainRow(FOLDER, folder, depth, above=above), (folder, tree.end[folder]))
            else:
                add_row(_PlainRow(FOLDER, folder, depth, above=above, is_open=True))
                shown, hidden = self._folders_to_show(side, folder, opened[side, folder])
                below = [(FILES, folder, folder, depth + 1, ())] if self._numbers_directly_in(side, folder).files else []
                below += [(FOLDER, inside, folder, depth + 1, ()) for inside in sorted(shown, key=lambda inside: position(inside, folder))]
                below += [(MORE, folder, folder, depth + 1, hidden)] if hidden else []
                waiting.extend(reversed(below))
        return rows, row_of

    def _align(
        self, rows_a: Sequence["_PlainRow"], rows_b: Sequence["_PlainRow"], files: Mapping[tuple[int, int, str], Sequence[int]]
    ) -> tuple[list[int], list[int], int]:
        """At which height each row is: what belongs together is next to each other, as far as nothing has to change its order for that."""
        number_b = {(row.kind, row.folder): number for number, row in enumerate(rows_b)}
        partners: dict[int, int] = {}
        for number, row in enumerate(rows_a):
            other = number_b.get((row.kind, self.partner(A, row.folder)))
            if other is not None:
                partners[number] = other
        taken = set(partners.values())
        for number, row in enumerate(rows_a):
            for _, folder in self._with_partner(A, row.folder)[1:]:  # a partner that is shown together with the only folder in it
                other = number_b.get((row.kind, folder))
                if number not in partners and other is not None and other not in taken:
                    partners[number] = other
                    taken.add(other)
        # What has no partner is next to the row with most of its files, if that has none either.
        in_common: Counter[tuple[int, int]] = Counter()
        for (one, other, _), counts in files.items():
            in_common[one, other] += sum(counts)
        used = set(partners)
        for one, other in sorted(in_common, key=lambda pair: (-in_common[pair], pair)):
            if one not in used and other not in taken:
                partners[one] = other
            used.add(one)
            taken.add(other)

        lines: tuple[list[int], list[int]] = ([], [])
        line = 0
        for one, other in [*_longest_in_order(sorted(partners.items())), (len(rows_a), len(rows_b))]:
            for side, end in ((A, one), (B, other)):
                lines[side].extend(range(line, line + end - len(lines[side])))
            line = max([line, *(side[-1] + 1 for side in lines if side)])
            if one < len(rows_a):
                lines[A].append(line)
                lines[B].append(line)
                line += 1
        return *lines, line

    def _parts_of_rows(
        self, side: int, rows: Sequence["_PlainRow"], bands: Sequence[tuple[int, int, str]], files: Mapping[tuple[int, int, str], Sequence[int]]
    ) -> list[tuple[Part, ...]]:
        """What the files of each row are, from top to bottom: first those with a band, in the order of the rows where these end."""
        with_band: list[list[tuple[int, str, int]]] = [[] for _ in rows]
        for number, band in enumerate(bands):
            with_band[band[side]].append((band[1 - side], band[2], number))
        parts = []
        for row, its_bands in zip(rows, with_band, strict=True):
            if row.is_open:
                parts.append(())
                continue
            numbers = self._numbers_of_row(side, row)
            of_row = [Part(kind, files[bands[number]][side], number) for _, kind, number in sorted(its_bands)]
            counts: Counter[str] = Counter()
            for part in of_row:
                counts[part.kind] += part.files
            rest = ((OTHER_PLACE, numbers.moved - counts[OTHER_PLACE]), (ONLY_HERE, numbers.only - counts[OTHER_CONTENT]))
            parts.append((*of_row, *(Part(kind, count, None) for kind, count in rest if count)))
        return parts

    def _numbers_of_row(self, side: int, row: "_PlainRow") -> Numbers:
        if row.kind == FILES:
            return self._numbers_directly_in(side, row.folder)
        if row.kind == MORE:
            total = Numbers()
            for folder in row.hidden:
                total += self.numbers(side, folder)
            return total
        return self.numbers(side, row.folder)

    def _finish_row(self, side: int, row: "_PlainRow", line: int, parts: tuple[Part, ...]) -> Row:
        tree, numbers = self._trees[side], self._numbers_of_row(side, row)
        can_open = row.kind == MORE or (row.kind == FOLDER and bool(tree.folders[row.folder]))
        name = {
            FOLDER: tree.name_within(row.folder, row.above),
            FILES: f"{plural(numbers.files, 'file')} directly in it",
            MORE: f"{len(row.hidden):,} more folders{', all the same' if self._are_same(side, row.folder, row.hidden) else ''}",
        }[row.kind]
        best = None
        if row.kind == FOLDER:
            there = self._relation(side, row.folder)
            best = self.partner(side, row.folder) if there is None else there.folder
        return Row(
            side, row.kind, row.folder, tree.paths[row.folder], name, row.depth, line, can_open, row.is_open, numbers, parts,
            self._describe(side, row, numbers), None if best is None else self._trees[1 - side].paths[best],
        )  # fmt: skip

    # --- in words ----------------------------------------------------------------------------

    def _describe(self, side: int, row: "_PlainRow", numbers: Numbers) -> str:
        """Where the files of a row are on the other side, in one or two sentences."""
        here, other = NAMES[side], NAMES[1 - side]
        is_one = numbers.files == 1
        if numbers.same == numbers.files:
            text = f"{'It' if is_one else 'All of them'} {'is' if is_one else 'are'} in the same place in {other}."
        elif numbers.only == numbers.files:
            text = f"{'It isn’t' if is_one else 'None of them is'} in {other}."
        elif numbers.moved == numbers.files:
            text = (
                f"{'It' if is_one else 'All of them'} {'is' if is_one else 'are'} in {other}, but in another "
                f"place{self._say_where(side, row, numbers)}."
            )
        else:
            parts = []
            if numbers.same:
                parts.append(f"{numbers.same:,} in the same place in {other}")
            if numbers.moved:
                parts.append(f"{numbers.moved:,} in another place in {other}{self._say_where(side, row, numbers)}")
            if numbers.only:
                parts.append(f"{numbers.only:,} only in {here}{f' ({format_size(numbers.only_size)})' if numbers.only_size else ''}")
            text = f"{', '.join(parts[:-1])}, and {parts[-1]}."
        if numbers.replaced:
            text += (
                f" In the place of {numbers.replaced:,} that {'is' if numbers.replaced == 1 else 'are'} only in {here}, {other} has another "
                "file with the same name."
            )
        if row.kind == FOLDER:
            partner = self.partner(side, row.folder)
            theirs = Numbers() if partner is None else self.numbers(1 - side, partner)
            if theirs.only and not numbers.only:
                text += f" {other} has {plural(theirs.only, 'more file')} there."
        return text

    def _say_where(self, side: int, row: "_PlainRow", numbers: Numbers) -> str:
        """ ": Trips/Norway", for the files that are in another place."""
        tree, folders = self._trees[1 - side], Counter()
        links = self._links_directly_in(side, row.folder) if row.kind == FILES else []
        for folder in row.hidden if row.kind == MORE else [row.folder] if row.kind == FOLDER else []:
            links += self._links_in(side, folder)
        for link in links:
            if link.kind == OTHER_PLACE and link.files:  # not those that only have a second copy of a file in here
                folders[link.other] += link.files
        known = folders.total()
        scattered = numbers.moved - known
        many = f"{'' if scattered == numbers.moved else f'{scattered:,} of them '}in many folders"
        if not known:
            return f", {many}"

        def named(folder: int) -> str:
            return f"“{tree.paths[folder]}”" if folder else f"the top folder of {NAMES[1 - side]}"

        biggest = sorted(folders, key=lambda place: (-folders[place], place))
        most_like_it = self._relation(side, row.folder).folder if row.kind == FOLDER else 0
        inside = sum(folders[folder] for folder in folders if most_like_it <= folder < tree.end[most_like_it])
        if len(folders) == 1:
            text = f"in {named(biggest[0])}"
        elif most_like_it and inside >= NEARLY_ALL * known:
            text = f"{'' if inside == known else 'nearly all '}in {named(most_like_it)}"
        else:
            shown = [f"{named(folder)} ({folders[folder]:,})" for folder in biggest[:FOLDERS_IN_SENTENCE]]
            rest = len(biggest) - len(shown)
            text = f"in {', '.join(shown)}" + (f" and {plural(rest, 'more folder')}" if rest else "")
        return f": {text}{f', and {many}' if scattered else ''}"


@dataclass(frozen=True)
class _PlainRow:
    """A row before it is known what belongs to it on the other side."""

    kind: str
    folder: int
    depth: int
    above: int = 0  # in which open folder its row is
    is_open: bool = False
    hidden: tuple[int, ...] = ()  # only for MORE: the folders that it stands for


def structure_of(comparison: Comparison) -> Structure:
    return Structure(comparison.files_a, comparison.files_b, comparison.pairs)


def natural_key(name: str) -> tuple:
    """ "Day 2" comes before "Day 10", and upper and lower case make no difference."""
    parts = re.split(r"(\d+)", name.casefold())
    return tuple(int(part) if number % 2 else part for number, part in enumerate(parts)), name


def _longest_in_order(pairs: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """As many of these pairs as possible, so that both numbers get bigger and bigger. The first numbers do already."""
    last: list[int] = []  # the pair with the smallest second number that ends a row of this length
    seconds: list[int] = []
    before: list[int] = []
    for number, (_, second) in enumerate(pairs):
        length = bisect_left(seconds, second)
        before.append(last[length - 1] if length else -1)
        last[length : length + 1] = [number]
        seconds[length : length + 1] = [second]
    chosen = []
    number = last[-1] if last else -1
    while number >= 0:
        chosen.append(pairs[number])
        number = before[number]
    return chosen[::-1]
