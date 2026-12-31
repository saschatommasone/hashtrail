"""The picture of two folders: which folder of A is which one in B, what is shown of it, and is everything in it true?"""

import random
import re
from collections import Counter

import pytest

from hashtrail.analysis.comparing import ONLY_IN_A, ONLY_IN_B, File, compare_folders
from hashtrail.analysis.pairing import MANY_PLACES, Pairs, pair_up
from hashtrail.analysis.structure import (
    FILES,
    FOLDER,
    FOLDERS_AT_ONCE,
    MORE,
    ONLY_HERE,
    OTHER_CONTENT,
    OTHER_PLACE,
    ROWS_AT_FIRST,
    SAME_PLACE,
    A,
    B,
    Picture,
    Structure,
    _longest_in_order,
    natural_key,
    structure_of,
)
from hashtrail.paths import is_within, split
from hashtrail.scan.targets import resolve_location

from helpers import scan_tree, write_files

EMPTY = 0  # the content of empty files in these tests


def structure(in_a: dict[str, int], in_b: dict[str, int], size: int = 10) -> Structure:
    """From {path: content}."""
    files = [{path: File(content, 0 if content == EMPTY else size, None, 1, 1) for path, content in side.items()} for side in (in_a, in_b)]
    return Structure(*files, pair_up(in_a, in_b, meaningless={EMPTY}))


def photos(folder: str, numbers: range) -> dict[str, int]:
    return {f"{folder}/{number}.jpg": number for number in numbers}


def shown(picture: Picture) -> list[tuple[str, str]]:
    """What is next to each other in the picture, line by line. An open folder ends with "/"."""
    lines = [["", ""] for _ in range(picture.lines)]
    for side in (A, B):
        for row in picture.rows[side]:
            assert not lines[row.line][side], "two rows at the same height"
            lines[row.line][side] = "  " * row.depth + (row.name or "*") + ("/" if row.is_open else "")
    return [(one, other) for one, other in lines]


def bands(picture: Picture) -> dict[tuple[str, str, str], tuple[int, int]]:
    names = [[row.path if row.kind == FOLDER else f"{row.path}:{row.kind}" for row in rows] for rows in picture.rows]
    return {(names[A][it.row_a], names[B][it.row_b], it.kind): (it.files_a, it.files_b) for it in picture.bands}


def row(picture: Picture, side: int, path: str, kind: str = FOLDER):
    return next(it for it in picture.rows[side] if (it.path, it.kind) == (path, kind))


# --- which file belongs to which one -------------------------------------------------------------


def test_copies_follow_their_folder():
    """The cover of an album is in all albums. Before, it was said to be in the first one in the alphabet."""
    a = {**photos("Norway", range(1, 5)), **photos("Garden", range(5, 9)), "Norway/cover": 99, "Garden/cover": 99}
    b = {**photos("Trips/Oslo", range(1, 5)), **photos("At home", range(5, 9)), "Trips/Oslo/cover": 99, "At home/cover": 99, "Aaa/cover": 99}
    pairs = pair_up(a, b)
    assert dict(pairs.twins)["Norway/cover"] == "Trips/Oslo/cover" and dict(pairs.twins)["Garden/cover"] == "At home/cover"
    assert pairs.others_b == {"Aaa/cover": "Garden/cover"} and not pairs.others_a and not pairs.guessed_b  # only two places: that is no guess


def test_copy_follows_the_folder_above_or_its_own_name():
    a = {"Norway/day 1/1": 1, "Norway/icons/x": 99, "Norway/icons/y": 99, "far/album/z": 98, "far/other/z": 98}
    b = {"Trips/Norway/day 1/1": 1, "Trips/Norway/icons/x": 99, "Trips/Norway/icons/y": 99, "0/icons/x": 99, "1/other/z": 98, "2/album/z": 98}
    twins = dict(pair_up(a, b).twins)
    assert twins["Norway/icons/x"] == "Trips/Norway/icons/x" and twins["Norway/icons/y"] == "Trips/Norway/icons/y"
    assert twins["far/album/z"] == "2/album/z" and twins["far/other/z"] == "1/other/z"


def test_file_without_a_free_partner():
    # A has the photo three times, B once. Nothing is missing, and the one in B belongs to that in the same place.
    pairs = pair_up({"x/1": 1, "y/1": 1, "z/2": 1}, {"x/1": 1})
    assert pairs == Pairs(others_a={"y/1": "x/1", "z/2": "x/1"})
    # A file whose place has another content now, while its own content is somewhere else.
    assert pair_up({"1": 1, "2": 2}, {"1": 2, "2": 3}) == Pairs(others_a={"2": "1"}, others_b={"1": "2"})


@pytest.mark.parametrize("names", [("p", "q"), ("q", "p")])
def test_most_files_of_a_folder_decide_where_it_went(names):
    """Whatever comes first in the alphabet, or in the list of files."""
    most, few = names
    for numbers in (range(1, 9), range(8, 0, -1)):
        a = {f"x/{number}": number for number in numbers} | {"x/cover": 99, "z/cover": 99}
        b = {f"{most if number > 3 else few}/{number}": number for number in numbers} | {"p/cover": 99, "q/cover": 99}
        assert dict(pair_up(a, b).twins)["x/cover"] == f"{most}/cover"
        assert pair_up({**a, "y/cover": 99}, b).others_a in ({"y/cover": "p/cover"}, {"z/cover": "p/cover"})
        for remainder in (0, 1):  # as many here as there: always the same one
            same = {f"{'p' if number % 2 == remainder else 'q'}/{number}": number for number in numbers} | {"p/cover": 99, "q/cover": 99}
            assert dict(pair_up(a, same).twins)["x/cover"] == "p/cover"


def test_files_that_stayed_count_too():
    # Only one photo of x went to y, so the cover of x is the one in x, although it has another name now.
    a = {**{f"x/{number}": number for number in range(1, 6)}, "x/cover": 99, "z/cover": 99}
    b = {**{f"x/{number}": number for number in range(1, 5)}, "y/5": 5, "x/front": 99, "a/front": 99, "y/front": 99}
    assert dict(pair_up(a, b).twins)["x/cover"] == "x/front"


def test_second_copy_belongs_to_the_one_in_its_folder():
    # x is y now, and has only one of the two copies left. The first copy in the alphabet is another one, which stayed where it is.
    a = {"x/1": 1, "x/2": 2, "x/cover": 99, "x/cover 2": 99, "a/same": 99}
    pairs = pair_up(a, {"y/1": 1, "y/2": 2, "y/front": 99, "a/same": 99})
    assert dict(pairs.twins)["x/cover"] == "y/front" and pairs.others_a == {"x/cover 2": "y/front"}


def test_a_few_copies_are_no_guess():
    a, b = ({f"{side} {number}/LICENSE": 7 for number in range(MANY_PLACES)} for side in "ab")
    assert len(pair_up(a, b).twins) == MANY_PLACES and not pair_up(a, b).guessed_a
    b["b x/LICENSE"] = 7
    assert len(pair_up(a, b).guessed_a) == MANY_PLACES and len(pair_up(a, b).guessed_b) == MANY_PLACES + 1


def test_licences_and_empty_files_are_only_guessed():
    licences = [{f"{side} {number}/LICENSE": 7 for number in range(MANY_PLACES + 1)} for side in "ab"]
    pairs = pair_up(*licences)
    assert len(pairs.twins) == len(pairs.guessed_a) == len(pairs.guessed_b) == MANY_PLACES + 1
    pairs = pair_up({"x/1": EMPTY}, {"y/2": EMPTY}, meaningless={EMPTY})
    assert pairs.twins == [("x/1", "y/2")] and pairs.guessed_a == {"x/1"} and pairs.guessed_b == {"y/2"}
    assert structure({"x/1": EMPTY}, {"y/2": EMPTY}).picture({}).bands == []


@pytest.mark.parametrize("seed", range(60))
def test_pairs_against_the_files(seed):
    rng = random.Random(seed)
    a, b = random_side(rng), random_side(rng)
    pairs = pair_up(a, b, meaningless={EMPTY})
    twins_a, twins_b = [one for one, _ in pairs.twins], [other for _, other in pairs.twins]
    assert len(set(twins_a)) == len(twins_a) and len(set(twins_b)) == len(twins_b) and pairs.twins == sorted(pairs.twins)
    assert all(a[one] == b[other] and one not in b and other not in a for one, other in pairs.twins)
    for mine, theirs, twins, others, guessed in ((a, b, twins_a, pairs.others_a, pairs.guessed_a), (b, a, twins_b, pairs.others_b, pairs.guessed_b)):
        assert all(theirs[there] == mine[path] for path, there in others.items())
        wanted = {path for path, content in mine.items() if content in theirs.values() and theirs.get(path) != content}
        assert set(twins) | set(others) == wanted and not set(twins) & set(others) and guessed <= wanted
    # Nobody is left alone who could have a twin.
    for content in set(a.values()):
        left = [sum(it == content and path not in other for path, it in mine.items()) for mine, other in ((a, b), (b, a))]
        assert sum(a[one] == content for one in twins_a) == min(left)
    # The other way round, it is the same question.
    back = pair_up(b, a, meaningless={EMPTY})
    assert set(back.others_a) == set(pairs.others_b) or len(back.twins) == len(pairs.twins)


def random_side(rng: random.Random) -> dict[str, int]:
    names = ["x", "y", "Day 2", "Day 10", "x y"]
    contents = rng.choice([6, 40])
    files = {}
    for _ in range(rng.choice([1, 8, 40])):
        folder = "/".join(rng.choice(names) for _ in range(rng.randrange(4)))
        files[f"{folder}/{rng.randrange(6)}.txt".lstrip("/")] = rng.randrange(contents)
    return files


# --- which folder is which one -------------------------------------------------------------------


def test_folder_that_was_moved_as_a_whole_is_one_row():
    """However many folders and files are in it: that is what makes it readable."""
    a = {path: number for day in range(1, 9) for path, number in photos(f"Norway/Day {day}", range(day * 100, day * 100 + 50)).items()}
    b = {f"Trips/2023/{path}": number for path, number in a.items()}
    made = structure({**a, "Letters/1": 1}, {**b, "Letters/1": 1})
    picture = made.picture(made.first_view())
    assert shown(picture) == [("*/", "*/"), ("  Letters", "  Letters"), ("  Norway", "  Trips/2023/Norway")]
    assert bands(picture) == {("Letters", "Letters", SAME_PLACE): (1, 1), ("Norway", "Trips/2023/Norway", OTHER_PLACE): (400, 400)}
    assert row(picture, A, "Norway").text == "All of them are in B, but in another place: in “Trips/2023/Norway”."
    assert row(picture, A, "Norway").best == "Trips/2023/Norway" and row(picture, B, "Trips/2023/Norway").best == "Norway"
    # Something else in one of the folders above it: they are open then, and Norway is still a single row, next to the one it was.
    made = structure({**a, "Letters/1": 1}, {**b, "Letters/1": 1, "Trips/2022/Rome/1": 2})
    assert shown(made.picture(made.first_view())) == [
        ("*/", "*/"), ("  Letters", "  Letters"), ("", "  Trips/"), ("  Norway", "    2023/Norway"), ("", "    2022/Rome"),
    ]  # fmt: skip


def test_only_folders_with_something_to_see_are_open():
    same = {f"{name}/{sub}/{number}": hash((name, sub, number)) for name in ("one", "two") for sub in "xy" for number in range(5)}
    made = structure({**same, "two/y/mine": 1}, same)
    picture = made.picture(made.first_view())
    assert shown(picture) == [("*/", "*/"), ("  one", "  one"), ("  two/", "  two/"), ("    x", "    x"), ("    y", "    y")]
    assert row(picture, A, "two/y").text == "5 in the same place in B, and 1 only in A (10 B)."
    assert row(picture, B, "two/y").text == "All of them are in the same place in A. A has 1 more file there."
    made = structure(same, same)
    assert shown(made.picture(made.first_view())) == [("*/", "*/"), ("  one", "  one"), ("  two", "  two")]


def test_heap_that_was_sorted_into_folders():
    a = photos("To sort", range(60))
    b = {**photos("Photos/Norway", range(30)), **photos("Photos/Garden", range(30, 50)), **photos("Photos/Party", range(50, 58))}
    made = structure({**a, "x/1": 1000}, {**b, "x/1": 1000, "y/1": 2000})
    assert made._trees[B].paths[made.partner(A, made.number(A, "To sort"))] == "Photos"
    picture = made.picture(made.first_view())
    assert bands(picture)["To sort", "Photos/Norway", OTHER_PLACE] == (30, 30)
    text = row(picture, A, "To sort").text
    assert text == "58 in another place in B: in “Photos”, and 2 only in A (20 B)." and row(picture, B, "y").text == "It isn’t in A."
    assert row(picture, B, "Photos/Party").text == "All of them are in A, but in another place: in “To sort”."


def test_folders_with_the_same_path_belong_together_without_a_common_file():
    made = structure({"2025/1": 1, "x/1": 9, "z/1": 4}, {"2025/1": 2, "2025/2": 3, "x/1": 9, "a/1": 4})
    picture = made.picture(made.first_view())
    assert shown(picture) == [("*/", "*/"), ("  2025", "  2025"), ("  x", "  x"), ("  z", "  a")]
    assert bands(picture)["2025", "2025", OTHER_CONTENT] == (1, 1)
    assert row(picture, A, "2025").text == "It isn’t in B. In the place of 1 that is only in A, B has another file with the same name."
    made = structure({"2025/1": 1}, {"2025/2": 2})
    assert row(made.picture(made.first_view()), A, "2025").best == "2025" and not made.picture(made.first_view()).bands


def test_same_folders_count_more_than_the_same_number_of_files():
    # P has the same folder x as Q. That Q has something new in it doesn't make x the partner of P.
    a, b = {**photos("P/x", range(100)), "P/list": 500}, {**photos("Q/x", range(100)), **photos("Q/new", range(200, 230))}
    made = structure(a, b)
    partners = {path: made._trees[B].paths[made.partner(A, made.number(A, path))] for path in ("P", "P/x")}
    assert partners == {"P": "Q", "P/x": "Q/x"}


def test_folder_that_should_be_compared_instead():
    photos_of_a = {**photos("2023", range(20)), **photos("2024", range(20, 40))}
    backup = {f"Backup/Photos/{path}": number for path, number in photos_of_a.items()} | {"Letters/1": 100}
    assert structure(photos_of_a, backup).better_pair == ("", "Backup/Photos")
    assert structure(backup, photos_of_a).better_pair == ("Backup/Photos", "")
    assert structure(photos_of_a, photos_of_a).better_pair is None
    assert structure(photos_of_a, {f"Old/{number}.jpg": number for number in range(40)}).better_pair is None  # nothing would be in the same place
    # Less than half of A is in there, or most of it is in the same place already.
    assert structure({**photos_of_a, **photos("new", range(200, 245))}, backup).better_pair is None
    assert structure({**photos_of_a, **photos("new", range(200, 235))}, backup).better_pair == ("", "Backup/Photos")
    both = {path: number for path, number in photos_of_a.items() if number >= 12} | {path: number for path, number in backup.items() if number < 12}
    assert structure(photos_of_a, both).better_pair is None


def test_too_many_folders():
    a = {f"Folder {number}/{file}": number * 100 + file for number in range(1, 201) for file in range(3)}
    b = {path: content for path, content in a.items() if path not in ("Folder 150/0", "Folder 7/1")}
    made = structure(a, b)
    opened = made.first_view()
    picture = made.picture(opened)
    names = [it.name for it in picture.rows[A]]
    assert len(names) == FOLDERS_AT_ONCE // 2 + 2 and names[-1] == "194 more folders, all the same" and names == [it.name for it in picture.rows[B]]
    assert {"Folder 7", "Folder 150"} <= set(names)  # those with a difference are always there
    assert names[1:-1] == sorted(names[1:-1], key=natural_key) and names.index("Folder 7") < names.index("Folder 150")
    rest = picture.rows[A][-1]
    assert rest.kind == MORE and rest.numbers.files == rest.numbers.same == 194 * 3 and rest.can_open and rest.text.startswith("All of them are in the same place")
    for shown_folders in (24, 96, 200):
        opened = made.show_more(opened, A, 0)
        picture = made.picture(opened)
        assert sum(it.kind == FOLDER for it in picture.rows[A]) == sum(it.kind == FOLDER for it in picture.rows[B]) == shown_folders + 1
    assert picture.rows[A][-1].kind == FOLDER and sum(it.numbers.files for it in picture.rows[A][1:]) == 600


def test_too_many_folders_with_differences():
    a = {f"Folder {number}/{file}": number * 100 + file for number in range(1, 101) for file in range(3)}
    made = structure(a, {path: content for path, content in a.items() if content % 100 or content > 6000})  # 60 of them have a difference
    picture = made.picture(made.first_view())
    assert len(picture.rows[A]) == FOLDERS_AT_ONCE + 2 and all(it.numbers.only for it in picture.rows[A])
    rest_a, rest_b = picture.rows[A][-1], picture.rows[B][-1]
    assert rest_a.name == rest_b.name == "88 more folders" and rest_a.numbers.only == 48  # so nobody misses them
    assert "48 only in A" in rest_a.text and rest_a.line == rest_b.line


def test_opening_and_closing():
    a = {"P/x/1": 1, "P/y/1": 2, "P/0": 3, "Q/1": 4}
    made = structure(a, {path.replace("P/", "New/"): content for path, content in a.items()})
    first = made.first_view()
    assert shown(made.picture(first)) == [("*/", "*/"), ("  P", "  New"), ("  Q", "  Q")]
    opened = made.toggle(first, A, made.number(A, "P"))  # its partner opens, too
    assert shown(made.picture(opened)) == [
        ("*/", "*/"), ("  P/", "  New/"), ("    1 file directly in it", "    1 file directly in it"), ("    x", "    x"), ("    y", "    y"), ("  Q", "  Q"),
    ]  # fmt: skip
    assert made.toggle(opened, B, made.number(B, "New")) == first
    assert made.toggle(first, A, made.number(A, "Q")) == first  # there is no folder in it
    assert [it.is_open for it in made.picture(made.toggle(first, A, 0)).rows[A]] == [False]


def test_all_the_same_is_only_said_if_it_is_true():
    a = {f"P/Album {number}/songs/{file}": number * 10 + file for number in range(30) for file in range(3)}
    for change, is_same in (({}, True), ({"P/Album 5/cover": 999}, False), ({"P/Album 5/songs/9": 999}, False)):
        made = structure(a, {**a, **change})
        opened = {(side, made.number(side, path)): 12 for side in (A, B) for path in ("", "P")}
        for shown_folders in (6, 7):  # whether Album 5 is shown or not
            picture = made.picture({it: 2 * shown_folders for it in opened})
            hidden = next(it for it in picture.rows[A] if it.kind == MORE)
            has_album_5 = not any(it.path.startswith("P/Album 5/") for it in picture.rows[A])
            assert hidden.name.endswith("all the same") == (is_same or not has_album_5)
            check_picture(made, picture, a, {**a, **change})


@pytest.mark.parametrize("count", [7, 8])
def test_a_few_folders_more(count):
    a = {f"{number}/1": number for number in range(count)}
    picture = structure(a, a).picture({(A, 0): 12, (B, 0): 12})
    assert [it.name for it in picture.rows[A][1:]] == (list("0123456") if count == 7 else [*"012345", "2 more folders, all the same"])


def test_renamed_folders_are_shown_on_both_sides():
    """All of them have a difference, and as many files. The other names must not lead to other folders on the right."""
    a = {f"a {number}/{file}": number * 10 + file for number in range(40) for file in range(3)}
    b = {f"z {99 - content // 10}/{path.split('/')[1]}": content for path, content in a.items()}
    picture = structure(a, b).picture({(A, 0): 12, (B, 0): 12})
    assert len(picture.bands) == 13 and all(picture.rows[A][it.row_a].kind == picture.rows[B][it.row_b].kind for it in picture.bands)
    assert all(picture.rows[A][it.row_a].line == picture.rows[B][it.row_b].line for it in picture.bands)  # and in the same order
    # A bigger one is more interesting.
    a |= {f"a 33/{file}": 1000 + file for file in range(9)}
    assert "a 33" in [it.name for it in structure(a, b).picture({(A, 0): 12}).rows[A]]


def test_folders_of_b_are_in_the_order_of_those_of_a():
    a = {**photos("1", range(10)), **photos("2", range(10, 20)), **photos("3", range(20, 30)), "3/x": 99}
    b = {**photos("p", range(4)), **photos("p", range(20, 26)), **photos("q", range(10, 14)), "r/new": 100, "a/new": 101}
    made = structure(a, b)
    # Most files of p are from 3, although it has some from 1. What is only in B comes last.
    assert [it.name for it in made.picture(made.first_view()).rows[B]] == ["", "q", "p", "a", "r"]


def test_partner_that_is_shown_together_with_the_only_folder_in_it():
    # No file in common, but the same path. On the right, there is only one more folder in it.
    made = structure({"0/1": 6, "P/1": 1, "P/2": 2, "z/1": 5}, {"P/x/3": 3, "a/1": 4, "z/1": 5})
    assert shown(made.picture(made.first_view())) == [("*/", "*/"), ("  0", ""), ("  P", "  P/x"), ("  z", "  z"), ("", "  a")]


def test_nearly_all_files_in_one_folder():
    a = photos("Heap", range(20))
    b = {**photos("X/p", range(10)), **photos("X/q", range(10, 19)), "Y/19.jpg": 19, **photos("z", range(500, 520))}
    made = structure(a, b)
    assert row(made.picture(made.first_view()), A, "Heap").text == "All of them are in B, but in another place: nearly all in “X”."
    assert "the top folder of B (1)" in row(structure({"H/1": 1, "H/2": 2}, {"1": 1, "x/2": 2}).picture({(A, 0): 12}), A, "H").text


def test_folder_to_compare_with_is_the_one_with_its_files():
    # There is a folder with the same name in the same place, but the files are in another one.
    made = structure({"x/1": 1, "x/2": 2, "old/3": 3, "old/4": 4, "old/5": 5}, {"x/9": 9, "all/1": 1, "all/2": 2, "all/3": 3, "all/4": 4, "all/5": 5})
    assert row(made.picture(made.first_view()), A, "x").best == "all"


def test_more_folders_only_where_somebody_clicked():
    a = {f"{name}/{number}/{file}": hash((name, number, file)) for name in "PQ" for number in range(60) for file in "12"}
    made = structure(a, a)
    opened = made.toggle(made.toggle(made.first_view(), A, made.number(A, "P")), B, made.number(B, "Q"))
    picture = made.picture(made.show_more(opened, B, made.number(B, "Q")))
    for side in (A, B):
        assert Counter(it.path[0] for it in picture.rows[side] if it.kind == FOLDER and "/" in it.path) == {"P": 6, "Q": 24}


def test_unknown_sizes():
    files = {"x/1": File(1, None, None, None, None)}  # from an imported list
    made = Structure(files, {"y/2": File(2, 5, None, 1, 1)}, Pairs())
    assert made.numbers(A, 0).size == 0 and made.picture({}).rows[A][0].text == "It isn’t in B." and made.numbers(B, 0).only_size == 5


def test_biggest_common_order():
    assert _longest_in_order([]) == [] and _longest_in_order([(0, 0), (1, 5), (2, 1), (3, 2), (5, 9)]) == [(0, 0), (2, 1), (3, 2), (5, 9)]


def test_numbers_in_names():
    names = ["Day 10", "day 2", "Day 1", "10", "9", "Übung", ""]
    assert sorted(names, key=natural_key) == ["", "9", "10", "Day 1", "day 2", "Day 10", "Übung"]


# --- is everything in the picture true? ----------------------------------------------------------


def check_picture(made: Structure, picture: Picture, in_a: dict[str, int], in_b: dict[str, int]) -> None:
    """Compare everything that can be seen with the files themselves."""
    pairs = pair_up(in_a, in_b, meaningless={EMPTY})
    sides = (
        (in_a, in_b, {**pairs.others_a, **dict(pairs.twins)}, pairs.guessed_a),
        (in_b, in_a, {**pairs.others_b, **{other: one for one, other in pairs.twins}}, pairs.guessed_b),
    )

    def files_of(side: int) -> list[set[str]]:
        """Which files each row is about."""
        rows, files = picture.rows[side], set(sides[side][0])
        found = []
        for it in rows:
            within = {path for path in files if is_within(split(path)[0], it.path)}
            if it.kind == FILES:
                within = {path for path in files if split(path)[0] == it.path}
            elif it.kind == MORE:
                for other in rows:
                    if other.kind == FOLDER and other.depth == it.depth and is_within(other.path, it.path):
                        within = {path for path in within if not is_within(split(path)[0], other.path)}
                within -= {path for path in files if split(path)[0] == it.path}
            found.append(within)
        return found

    of_rows = [files_of(A), files_of(B)]
    kinds: list[dict[str, tuple[str, str | None]]] = [{}, {}]  # {path: (kind, where the band goes)}
    for side, (mine, theirs, partners, guessed) in enumerate(sides):
        for path, content in mine.items():
            if theirs.get(path) == content:
                kinds[side][path] = SAME_PLACE, path
            elif content in theirs.values():
                kinds[side][path] = OTHER_PLACE, None if path in guessed else partners[path]
            else:
                kinds[side][path] = (OTHER_CONTENT, path) if path in theirs else (ONLY_HERE, None)
        rows = picture.rows[side]
        assert [it.line for it in rows] == sorted({it.line for it in rows}) and rows[0].line == 0
        leaves = [files for it, files in zip(rows, of_rows[side], strict=True) if not it.is_open]
        assert sorted(path for files in leaves for path in files) == sorted(mine)  # each file is in exactly one row
        for it, files in zip(rows, of_rows[side], strict=True):
            counts = Counter(kinds[side][path][0] for path in files)
            assert it.numbers.files == len(files) == counts.total() and it.numbers.same == counts[SAME_PLACE] and it.numbers.moved == counts[OTHER_PLACE]
            assert it.numbers.only == counts[ONLY_HERE] + counts[OTHER_CONTENT] and it.numbers.replaced == counts[OTHER_CONTENT]
            assert it.numbers.size == sum(10 for path in files if mine[path] != EMPTY)
            assert it.numbers.only_size == sum(10 for path in files if mine[path] != EMPTY and mine[path] not in theirs.values())
            in_parts = Counter()
            for part in it.parts:
                in_parts[part.kind] += part.files
            assert not it.is_open or not it.parts
            assert it.is_open or in_parts == counts
            assert all(part.files > 0 or part.band is not None for part in it.parts)
            check_words(it, {mine[path] for path in files}, set(theirs.values()), {path: theirs.get(path) == mine[path] for path in files}, "BA"[side])
            moved_to = Counter(split(there)[0] for kind, there in (kinds[side][path] for path in files) if kind == OTHER_PLACE and there is not None)
            check_places_in_words(it, moved_to, counts[OTHER_PLACE] - moved_to.total(), "BA"[side])
            has_folders = any(split(path)[0] != it.path for path in files)
            assert it.can_open == (it.kind == MORE or (it.kind == FOLDER and has_folders))
            folders_there = {""} | {path[:end] for path in theirs for end, letter in enumerate(path) if letter == "/"}
            assert it.best is None or it.best in folders_there
            assert it.kind == FOLDER or it.best is None
            assert it.kind != FOLDER or it.best is not None or not any(kinds[side][path][1] for path in files)
            if it.kind == MORE:
                tops = {f"{it.path}/{path[len(it.path):].lstrip('/').split('/')[0]}".lstrip("/") for path in files}
                here, there = ({path: content for path, content in one.items() if any(is_within(split(path)[0], top) for top in tops)} for one in (mine, theirs))
                assert it.name == f"{len(tops)} more folders{', all the same' if here == there else ''}"
    # The bands: exactly the files that belong together.
    wanted: dict[tuple[int, int, str], list[int]] = {}
    row_of = [{path: number for number, files in enumerate(of_rows[side]) if not picture.rows[side][number].is_open for path in files} for side in (A, B)]
    for side in (A, B):
        for path, (kind, there) in kinds[side].items():
            if there is not None:
                rows = (row_of[side][path], row_of[1 - side][there])
                wanted.setdefault((*(rows if side == A else rows[::-1]), kind), [0, 0])[side] += 1
    assert {(it.row_a, it.row_b, it.kind): [it.files_a, it.files_b] for it in picture.bands} == wanted
    for it in picture.bands:
        for files, top, bottom, of_row in ((it.files_a, it.top_a, it.bottom_a, picture.rows[A][it.row_a]), (it.files_b, it.top_b, it.bottom_b, picture.rows[B][it.row_b])):
            assert 0 <= top <= bottom <= 1.000001 and bottom - top == pytest.approx(files / of_row.numbers.files)


def check_places_in_words(it, moved_to: Counter, scattered: int, other: str) -> None:
    """Where are the files that are in another place? `moved_to`: {folder: files}."""
    text = it.text.replace(f"the top folder of {other}", "“”")
    named = [(folder, int(count.replace(",", ""))) for folder, count in re.findall(r"“([^”]*)” \(([\d,]+)\)", text)]
    if match := re.search(r"([\d,]+) of them in many folders", text):
        assert int(match[1].replace(",", "")) == scattered and moved_to
    else:
        assert not scattered or (not moved_to and ", in many folders" in text)
    if named:
        assert all(moved_to[folder] == count for folder, count in named) and len(named) == min(3, len(moved_to))
        assert min(count for _, count in named) >= max([count for folder, count in moved_to.items() if folder not in dict(named)], default=0)
        rest = re.search(r" and (\d+) more folders?", text)
        assert (int(rest[1]) if rest else 0) == len(moved_to) - len(named)
    elif match := re.search(r": (nearly all )?in “([^”]*)”", text):
        inside = sum(count for folder, count in moved_to.items() if is_within(folder, match[2]))
        assert 0.9 * moved_to.total() <= inside and (inside == moved_to.total()) == (not match[1])
        assert (len(moved_to) > 1 and match[2]) or match[2] in moved_to  # as exactly as possible
    else:
        assert not moved_to


def check_words(it, contents: set[int], others: set[int], is_same: dict[str, bool], other: str) -> None:
    text = it.text
    if re.match(r"(All of them are|It is) in the same place", text):
        assert all(is_same.values())
    if re.match(r"(All of them are|It is) in ", text):
        assert contents <= others  # somebody could delete it because of that
    if re.match(r"(None of them is|It isn’t) in ", text):
        assert not contents & others
    assert (f"only in {'BA'[other == 'B']}" in text) == bool(contents - others) or text.startswith(("None", "It isn’t"))
    assert "  " not in text and text.endswith(".") and " 0 " not in text and "“”" not in text


@pytest.mark.parametrize("seed", range(120))
def test_against_the_files_themselves(seed):
    rng = random.Random(seed)
    a = random_side(rng)
    if rng.random() < 0.6:  # B is A after somebody has tidied up
        b = dict(a)
        for _ in range(rng.randrange(1, 5)):
            old = rng.choice(["x", "y", "Day 2", "x/y", "y/x"])
            new = rng.choice(["z", "x/new", "Day 10", "", "y"])
            b = {(f"{new}{path[len(old):]}".lstrip("/") if path.startswith(f"{old}/") else path): content for path, content in b.items() if rng.random() < 0.95}
        b = b or random_side(rng)
        b |= {path: content + 100 for path, content in random_side(rng).items() if rng.random() < 0.1}
    else:
        b = random_side(rng)
    made = structure(a, b)
    for side in (A, B):
        for folder in range(1, len(made._trees[side].paths)):
            partner = made.partner(side, folder)
            assert partner is None or (partner and made.partner(1 - side, partner) == folder)
    opened = made.first_view()
    picture = made.picture(opened)
    assert max(map(len, picture.rows)) <= ROWS_AT_FIRST
    check_picture(made, picture, a, b)
    for _ in range(6):  # clicks at random
        it = rng.choice([row for rows in picture.rows for row in rows if row.can_open] or picture.rows[A])
        opened = made.show_more(opened, it.side, it.folder) if it.kind == MORE else made.toggle(opened, it.side, it.folder)
        picture = made.picture(opened)
        check_picture(made, picture, a, b)


@pytest.mark.parametrize("seed", range(8))
def test_many_folders_at_random(seed):
    """So many that not all of them are shown."""
    rng = random.Random(seed)
    a = {f"{rng.choice(['P', 'P/Q', ''])}/{rng.randrange(40)}/{number}".lstrip("/"): rng.randrange(1, 300) for number in range(300)}
    b = {path.replace("P/Q", rng.choice(["P/Q", "New"])): content for path, content in a.items() if rng.random() < 0.9}
    made = structure(a, b)
    opened = made.first_view()
    assert max(map(len, made.picture(opened).rows)) <= ROWS_AT_FIRST
    for _ in range(8):
        picture = made.picture(opened)
        check_picture(made, picture, a, b)
        it = rng.choice([row for rows in picture.rows for row in rows if row.can_open])
        opened = made.show_more(opened, it.side, it.folder) if it.kind == MORE else made.toggle(opened, it.side, it.folder)
    assert any(row.kind == MORE for row in made.picture(made.first_view()).rows[A])


def test_the_picture_counts_like_the_lists(db, tmp_path):
    write_files(tmp_path, {"a/Norway/1": "1", "a/Norway/2": "2", "a/x/3": "3", "a/x/4": "4", "a/e": "", "b/Trips/Norway/1": "1", "b/Trips/Norway/2": "2", "b/x/3": "3", "b/x/4": "!"})
    for name in "ab":
        scan_tree(db, tmp_path / name, name)
    comparison = compare_folders(db, *resolve_location(db, "a:"), *resolve_location(db, "b:"))
    made = structure_of(comparison)
    of_a, of_b = made.numbers(A, 0), made.numbers(B, 0)
    assert of_a.only == comparison.count(ONLY_IN_A) == 2 and of_b.only == comparison.count(ONLY_IN_B) == 1
    assert of_a.same == of_b.same == comparison.same_count == 1 and of_a.moved == of_b.moved == 2
    assert bands(made.picture(made.first_view()))["Norway", "Trips/Norway", OTHER_PLACE] == (2, 2)
