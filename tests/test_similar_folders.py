"""Tests for finding folders that are copies of, or lie inside, other folders."""

from hashtrail.analysis import similar_folders
from hashtrail.analysis.similar_folders import find_similar_folders
from hashtrail.importing.manifest import import_manifests

from helpers import scan_tree, sha256, write_files


def scan(db, tmp_path, files: dict[str, str], root: str = "pool") -> None:
    folder = tmp_path / root
    write_files(folder, files)
    scan_tree(db, folder.resolve(), root)


def summary(results) -> list[tuple]:
    """(folder A, folder B, A in B, B in A) per result, rounded, for readable comparisons."""
    return [
        (result.folder_a.label, result.folder_b.label, round(result.a_in_b, 2), round(result.b_in_a, 2))
        for result in results
    ]


def test_imported_list_is_no_folder_with_files(db, tmp_path):
    """"All of A is also in B" sounds as if A could go. But if B is only an old list, nobody knows whether anything of it still exists."""
    scan(db, tmp_path, {"1": "1", "2": "2"})
    (tmp_path / "list").write_text("".join(f"{sha256(text).hex()}  /old/{text}\n" for text in "123"))
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    [pair] = find_similar_folders(db)
    assert (pair.folder_b.label, pair.relation) == ("old:/", "all of A is also in B (B only according to an imported list)")
    scan(db, tmp_path, {"1": "1", "2": "2", "3": "3"}, root="usb")
    relations = {pair.folder_b.root_name: pair.relation for pair in find_similar_folders(db) if pair.folder_a.root_name == "pool"}
    assert relations["usb"] == "all of A is also in B" != relations["old"]


def test_copied_backup_is_one_pair_even_if_it_holds_only_subfolders(db, tmp_path):
    # The backup folders hold no files directly: the C++ tool never compared such folders.
    photos_and_docs = {"photos/a.jpg": "a", "photos/b.jpg": "b", "photos/c.jpg": "c", "docs/d.txt": "d"}
    scan(db, tmp_path, {f"{backup}/{path}": text for backup in ("backup", "copy") for path, text in photos_and_docs.items()})

    assert summary(find_similar_folders(db)) == [("pool:backup", "pool:copy", 1.0, 1.0)]
    # The photo folders inside are copies too; only shown when asked for.
    assert ("pool:backup/photos", "pool:copy/photos", 1.0, 1.0) in summary(find_similar_folders(db, include_nested=True))


def test_copy_of_a_subfolder_is_shown_as_such(db, tmp_path):
    scan(
        db,
        tmp_path,
        {
            "archive/photos/1.jpg": "1",
            "archive/photos/2.jpg": "2",
            "archive/docs/3.txt": "3",
            "archive/docs/4.txt": "4",
            "stick/1.jpg": "1",
            "stick/2.jpg": "2",
        },
    )
    # "stick lies inside archive" is true, but "stick is a copy of archive/photos" says more.
    assert summary(find_similar_folders(db)) == [("pool:archive/photos", "pool:stick", 1.0, 1.0)]


def test_folder_that_only_wraps_a_subfolder_is_shown_instead_of_it(db, tmp_path):
    scan(db, tmp_path, {"Backup 2021/data/1.txt": "1", "Backup 2021/data/2.txt": "2", "restore/1.txt": "1", "restore/2.txt": "2"})
    assert summary(find_similar_folders(db)) == [("pool:Backup 2021", "pool:restore", 1.0, 1.0)]


def test_older_backup_lying_inside_a_newer_one(db, tmp_path):
    older = {f"2015/{number}": str(number) for number in range(3)}
    newer = {f"2016/{number}": str(number) for number in range(5)}
    scan(db, tmp_path, older | newer)

    [result] = find_similar_folders(db)
    assert (result.folder_a.label, result.folder_b.label) == ("pool:2015", "pool:2016")
    assert (result.a_in_b, result.b_in_a, result.common_files) == (1.0, 0.6, 3)
    assert round(result.jaccard, 2) == 0.6  # the C++ tool's measure: 3 of 5 contents


def test_backup_of_part_of_a_tree_is_one_pair_not_one_per_subfolder(db, tmp_path):
    files = {}
    for year in ("2019", "2020", "2021"):
        for album in ("a", "b"):
            for photo in ("1", "2"):
                files[f"photos/{year}/{album}/{photo}.jpg"] = f"{year}{album}{photo}"
                if year != "2021":  # the backup has the first two years only
                    files[f"backup/photos/{year}/{album}/{photo}.jpg"] = f"{year}{album}{photo}"
    scan(db, tmp_path, files)

    # Where each year and album of the backup is inside "photos" is just detail.
    [result] = find_similar_folders(db)
    assert (result.folder_a.label, result.folder_b.label, result.a_in_b, result.common_files) == (
        "pool:backup",
        "pool:photos",
        1.0,
        8,
    )


def test_a_folder_is_never_paired_with_its_own_subfolder(db, tmp_path):
    scan(db, tmp_path, {"a/1": "1", "a/2": "2", "a/b/1": "1", "a/b/2": "2"})
    assert find_similar_folders(db) == []


def test_pairs_need_enough_contents_in_common(db, tmp_path):
    scan(db, tmp_path, {"x/1": "1", "y/1": "1"})
    assert find_similar_folders(db) == []
    assert len(find_similar_folders(db, min_common=1)) == 1


def test_only_across_roots(db, tmp_path):
    scan(db, tmp_path, {"a/1": "1", "a/2": "2", "b/1": "1", "b/2": "2"}, root="laptop")
    scan(db, tmp_path, {"c/1": "1", "c/2": "2"}, root="nas")

    assert ("laptop:a", "laptop:b", 1.0, 1.0) in summary(find_similar_folders(db))
    # Across roots, the two roots as a whole are copies; nothing more specific is needed.
    assert summary(find_similar_folders(db, across_roots=True)) == [("laptop:/", "nas:/", 1.0, 1.0)]


def test_only_within_roots(db, tmp_path):
    scan(db, tmp_path, {"a/1": "1", "a/2": "2", "b/1": "1", "b/2": "2"}, root="laptop")
    scan(db, tmp_path, {"c/1": "1", "c/2": "2", "d/e/3": "3", "d/e/4": "4", "f/3": "3", "f/4": "4"}, root="nas")

    within = summary(find_similar_folders(db, within_roots=True))
    assert within == [("laptop:a", "laptop:b", 1.0, 1.0), ("nas:d", "nas:f", 1.0, 1.0)]
    # Together with those in different roots, that is all there is.
    across = summary(find_similar_folders(db, across_roots=True))
    assert sorted(within + across) == sorted(summary(find_similar_folders(db)))
    assert find_similar_folders(db, root_names=["nas"]) == find_similar_folders(db, root_names=["nas"], within_roots=True)


def test_measuring_by_size_lets_big_files_count_more(db, tmp_path):
    big = "B" * 1000
    scan(
        db,
        tmp_path,
        {
            "x/big": big, "x/s": "s", "x/x1": "x1", "x/x2": "x2", "x/x3": "x3",
            "y/big": big, "y/s": "s", "y/y1": "y1", "y/y2": "y2", "y/y3": "y3",
        },
    )
    assert find_similar_folders(db) == []  # only 2 of 5 files in common
    [result] = find_similar_folders(db, by_bytes=True)  # but nearly all of the bytes
    assert result.a_in_b > 0.99 and result.common_bytes == 1001


def test_contents_found_in_very_many_folders_are_ignored(db, tmp_path):
    scan(db, tmp_path, {f"folder{number}/{name}": name for number in range(5) for name in ("icon.png", "logo.png")})
    assert len(find_similar_folders(db)) == 10  # every pair of the 5 folders shares both
    assert find_similar_folders(db, max_folders=4) == []


def test_contents_found_in_very_many_folders_count_if_two_folders_are_compared(db, tmp_path):
    """It was "same contents", although one file is only in A. Whoever deleted A because of that has lost it."""
    photos = {f"{number}.jpg": str(number) for number in range(9)}
    scan(db, tmp_path, photos | {f"{number}/only here.txt": "only here" for number in range(51)}, "a")
    scan(db, tmp_path, photos, "b")
    [pair] = find_similar_folders(db)
    assert summary([pair]) == [("b:/", "a:/", 1, 0.9)] and (pair.only_in_a, pair.only_in_b) == (0, 1)
    assert pair.relation == "all of A is also in B"
    scan(db, tmp_path, {"another one": "another one"}, "b")
    [pair] = find_similar_folders(db)
    assert pair.relation == "90.0% of A is also in B" and (pair.only_in_a, pair.only_in_b) == (1, 1)


def test_sizes_that_nobody_knows(db, tmp_path):
    """By size, a file that only an imported list knows counts as nothing. But then not all of A is in B."""
    scan(db, tmp_path, {"1": "1", "2": "2"}, "nas")
    (tmp_path / "list").write_text("".join(f"{sha256(text).hex()}  /old/{text}\n" for text in ("1", "2", "3")))
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    [pair] = find_similar_folders(db, by_bytes=True)
    assert (pair.a_in_b, pair.b_in_a) == (1, 1) and {pair.only_in_a, pair.only_in_b} == {0, 1}
    assert "same contents" not in pair.relation


def test_flat_folder_that_lies_inside_a_sorted_one_is_shown_once(db, tmp_path):
    # All photos of "camera" are also in "sorted", spread over its subfolders.
    years = {f"sorted/{year}/{number}.jpg": f"{year}-{number}" for year in range(2015, 2020) for number in range(3)}
    flat = {f"camera/{text}.jpg": text for text in years.values()}
    scan(db, tmp_path, years | flat | {"sorted/2021/new.jpg": "new"})
    # Not also "sorted/2015 lies inside camera", ...: that could mislead into deleting both.
    [result] = find_similar_folders(db)
    assert (result.folder_a.label, result.folder_b.label) == ("pool:camera", "pool:sorted")
    assert result.relation == "all of A is also in B"


def test_folder_copied_into_two_places_of_another_one(db, tmp_path):
    photos = {"1.jpg": "1", "2.jpg": "2"}
    files = {f"{place}/{name}": text for place in ("archive/x", "archive/y", "stick") for name, text in photos.items()}
    scan(db, tmp_path, files | {"archive/docs/3.txt": "3"})
    assert summary(find_similar_folders(db)) == [
        ("pool:archive/x", "pool:archive/y", 1.0, 1.0),
        ("pool:archive/x", "pool:stick", 1.0, 1.0),
        ("pool:archive/y", "pool:stick", 1.0, 1.0),
    ]


def test_many_copies_of_a_big_tree_are_compared_quickly(db, tmp_path, monkeypatch):
    copies, subfolders = 12, 40
    files = {f"copy{copy}/{sub}/{n}": f"{sub}-{n}" for copy in range(copies) for sub in range(subfolders) for n in range(2)}
    scan(db, tmp_path, files)

    compared = []
    original = similar_folders._PairSearch._compare
    monkeypatch.setattr(similar_folders._PairSearch, "_compare", lambda *args: compared.append(args) or original(*args))
    results = find_similar_folders(db)
    pair_count = copies * (copies - 1) // 2
    assert len(results) == pair_count
    # Each pair of copies is compared once, but none of their subfolders.
    assert len(compared) == pair_count


def test_relation_in_words(db, tmp_path):
    scan(db, tmp_path, {**{f"a/{n}": str(n) for n in range(10)}, **{f"b/{n}": str(n) for n in range(1, 12)}, "c/x": "x", "c/y": "y", "d/x": "x", "d/y": "y"})
    relations = {(pair.folder_a.path, pair.folder_b.path): pair.relation for pair in find_similar_folders(db)}
    assert relations == {("a", "b"): "90.0% of A is also in B", ("c", "d"): "same contents"}


def test_small_folder_beside_a_bigger_one_is_found_on_the_other_disk(db, tmp_path):
    # usb:big holds everything the disks have in common, but isn't similar to nas:all. usb:small lies
    # inside nas:all completely, and must not be left out because of that.
    def others(name: str) -> dict[str, str]:
        return {f"{number}": f"{name} {number}" for number in range(20)}

    shared = {"x": "X", "y": "Y", "z": "Z"}
    usb = {f"big/{name}": text for name, text in (others("usb") | shared).items()}
    scan(db, tmp_path, usb | {"small/x": "X", "small/y": "Y", "odds/1": "1", "odds/2": "2"}, root="usb")
    scan(db, tmp_path, {f"all/{name}": text for name, text in (others("nas") | shared).items()} | {"else/3": "3"}, root="nas")
    assert summary(find_similar_folders(db, across_roots=True)) == [("usb:small", "nas:all", 1.0, 0.09)]


def test_same_pair_is_not_shown_again_under_the_name_of_a_folder_that_only_wraps_it(db, tmp_path):
    scan(db, tmp_path, {**{f"big/{n}": f"b{n}" for n in range(9)}, "part/1": "x", "part/2": "y"}, root="usb")
    scan(db, tmp_path, {**{f"wrap/all/{n}": f"n{n}" for n in range(9)}, "wrap/all/1x": "x", "wrap/all/2y": "y"}, root="nas")
    for include_nested in (False, True):
        assert summary(find_similar_folders(db, include_nested=include_nested)) == [("usb:part", "nas:/", 1.0, 0.18)]
