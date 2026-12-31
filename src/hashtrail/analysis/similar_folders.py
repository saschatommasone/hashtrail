"""Finding folders that are copies of each other, or lie (mostly) inside each other.

A folder is compared by its contents: the distinct contents (hashes) in the folder and
all of its subfolders. For two folders A and B:

    common    contents that are in both
    A in B    the share of A's contents that are also in B (1.0 = all of A is also in B)
    B in A    the same, the other way round
    Jaccard   common / all contents in A or B (1.0 = exactly the same contents)

For cleaning up, "A in B = 100%" is what counts: A could be deleted without losing
anything that isn't also in B. (Whether B should rather be cleaned up, because A is sorted
and B is a heap, is answered by heaps.py.) So a pair is shown when one folder lies mostly inside
the other (`min_overlap`), not only when both are nearly identical (which is all that
the Jaccard index alone can find).

How the pairs are found
-----------------------
Comparing every folder with every other folder would take very long. Instead:

1. Contents that are in exactly the same set of folders form a group: a folder with 500
   photos that are also in one other folder makes one group of 500, not 500 entries.
2. If a group is in two subfolders of the same folder (or in two roots), these two are
   compared first. For example, backup/photos and copy/photos have photos in common, so
   the search starts with backup and copy. Folders that share nothing are never compared.
3. If one of the two lies (mostly) inside the other, the pair is shown, and the search
   stops there: when two backups are copies, their photo folders are copies too, but
   that's just detail. (`include_nested` asks for the details as well.)
4. Otherwise the search goes on in the subfolders of both.

Before comparing, each side is narrowed down to the folder that really matters: when B is
a copy of A/photos, "B lies inside A" is true, but "B is a copy of A/photos" says more. But
when "Backup 2021" holds nothing but "Backup 2021/data", the pair is shown with "Backup
2021", the folder one would delete. Folders that this leaves out are compared on their own, if
they hold some of the common contents: A/best-of can lie inside B, too.

Contents found in very many folders (`max_folders`) are no reason to compare two of them, like the most
common words in a search engine: a standard icon says nothing about which folders belong together. But as
soon as two folders are compared, they count like all others. Otherwise, "all of A is also in B" could be
wrong. Only empty files never count: there is nothing in them.
"""

import posixpath
import sqlite3
import time
from array import array
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import combinations, product

import structlog

from hashtrail.analysis.cleanup import why_needed_there
from hashtrail.analysis.heaps import Heap, find_heap
from hashtrail.analysis.locations import Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.roots import Root, list_roots
from hashtrail.catalog.sql import named_list
from hashtrail.paths import join
from hashtrail.scan.results import ScanCancelled
from hashtrail.steps import StopCheck
from hashtrail.units import format_share

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class SimilarFolders:
    """Two folders with contents in common. A is the one that lies more inside the other."""

    folder_a: Location
    folder_b: Location
    common_files: int  # contents in both folders (including their subfolders)
    common_bytes: int  # the size of those contents (unknown sizes count as 0)
    a_in_b: float  # share of A that is also in B: 1.0 means all of A is also in B
    b_in_a: float
    jaccard: float  # common / all contents in A or B: 1.0 means the same contents
    only_in_a: int  # contents of A that aren't in B. If the shares are measured by size, some of these can have no known size
    only_in_b: int
    heap: Heap | None = None  # which of the two should rather be cleaned up, if that is clear

    @property
    def relation(self) -> str:
        """The relation of A and B in words."""
        if not self.only_in_a:
            text = "all of A is also in B" if self.only_in_b else "same contents"
        else:
            text = f"{'nearly all' if self.a_in_b == 1 else format_share(self.a_in_b)} of A is also in B"
        listed = [name for name, folder in (("A", self.folder_a), ("B", self.folder_b)) if folder.only_in_manifest]
        return f"{text} ({' and '.join(listed)} only according to an imported list)" if listed else text

    @property
    def advice(self) -> str:
        """Which of the two to clean up, and why. "" if that isn't clear."""
        return self.heap.describe() if self.heap else ""

    @property
    def heap_folder(self) -> Location | None:
        return (self.folder_a if self.heap.is_a else self.folder_b) if self.heap else None

    @property
    def sorted_folder(self) -> Location | None:
        return (self.folder_b if self.heap.is_a else self.folder_a) if self.heap else None


@about_one_moment
def find_similar_folders(
    db: sqlite3.Connection,
    *,
    root_names: Sequence[str] = (),
    across_roots: bool = False,
    within_roots: bool = False,
    min_overlap: float = 0.8,
    min_common: int = 2,
    by_bytes: bool = False,
    min_size: int = 1,
    max_folders: int = 50,
    include_nested: bool = False,
    should_stop: StopCheck = lambda: False,
) -> list[SimilarFolders]:
    """Pairs of folders with contents in common, the ones sharing the most first.

    root_names      only look at these roots (all if empty)
    across_roots    only pairs of folders in different roots
    within_roots    only pairs of folders in the same root (both together: there are no such pairs)
    min_overlap     show a pair if A in B (or B in A) is at least this, e.g. 0.8 = 80%
    min_common      ... and they have at least this many contents in common
    by_bytes        measure shares and order by size instead of by number of contents
    min_size        ignore smaller files; the default of 1 ignores empty files
    max_folders     contents found in more folders than this are no reason to compare two folders. (But they count if these are compared)
    include_nested  also show pairs that lie inside a pair that is shown already
                    (e.g. the photo folders of two backups that are copies of each other)
    should_stop     asked regularly; if it returns True, ScanCancelled is raised
    """
    started = time.monotonic()
    roots = [root for root in list_roots(db) if not root_names or root.name in root_names]
    tree = _FolderTree(db, roots)
    groups, common_ones = _group_contents(db, tree, min_size, max_folders, should_stop)

    search = _PairSearch(tree, common_ones, min_overlap, min_common, by_bytes, include_nested, should_stop)
    results = search.run(_pairs_to_start_with(groups, tree, across_roots, within_roots))
    results.sort(
        key=lambda pair: (
            -(pair.common_bytes if by_bytes else pair.common_files),
            -pair.a_in_b,
            -pair.jaccard,
            pair.folder_a.label,
            pair.folder_b.label,
        )
    )
    log.info(
        "dirs.compared",
        content_groups=len(groups),
        contents_in_many_folders=common_ones.count,
        compared_pairs=search.compared_count,
        similar_pairs=len(results),
        duration_s=round(time.monotonic() - started, 1),
    )
    return results


# --- folders and their contents ------------------------------------------------------------


@dataclass(frozen=True, eq=False, slots=True)
class _ContentGroup:
    """Contents that are in exactly the same set of folders."""

    files: int  # number of (distinct) contents
    bytes: int
    folders: tuple[int, ...]  # the nodes of these folders
    holders: frozenset[int]  # ... and of all folders above them, too


class _CommonContents:
    """Contents that are in very many folders (see `max_folders`). There can be many of them, so this takes as little memory as possible."""

    def __init__(self):
        self.count = 0
        self._files: list[int] = []  # of each group of contents that are in the same folders
        self._bytes: list[int] = []
        self._groups_in: dict[int, array] = {}  # node -> the numbers of the groups that are in it or below it

    def add(self, files: int, size: int, holders: Iterable[int]) -> None:
        for node in holders:
            self._groups_in.setdefault(node, array("I")).append(len(self._files))
        self.count += files
        self._files.append(files)
        self._bytes.append(size)

    def in_both(self, first: int, second: int) -> tuple[int, int]:
        """How many of these contents are in both folders, and their size."""
        in_first, in_second = self._groups_in.get(first), self._groups_in.get(second)
        if in_first is None or in_second is None:
            return 0, 0
        groups = set(in_first).intersection(in_second)
        return sum(self._files[group] for group in groups), sum(self._bytes[group] for group in groups)


class _FolderTree:
    """Numbers all folders ("nodes"), including parents that hold no files themselves."""

    def __init__(self, db: sqlite3.Connection, roots: list[Root]):
        self._roots_by_id = {root.id: root for root in roots}
        self._nodes: dict[tuple[int, str], int] = {}  # (root id, folder path) -> node
        self._keys: list[tuple[int, str]] = []  # node -> (root id, folder path)
        self.parent: list[int | None] = []  # node -> its parent node; None for a root's top folder
        self.children: list[list[int]] = []  # node -> the nodes directly below it
        self.node_of_folder: dict[int, int] = {}  # folder id in the catalog -> node
        placeholders, params = named_list("root", list(self._roots_by_id))
        for row in db.execute(f"SELECT id, root_id, path FROM folder WHERE root_id IN ({placeholders})", params):
            self.node_of_folder[row["id"]] = self._get_or_create_node(row["root_id"], row["path"])
        self.files_in = [0] * len(self._keys)  # node -> distinct contents in it and below it
        self.bytes_in = [0] * len(self._keys)  # node -> their size
        self._can_be_cleaned: dict[int, bool] = {}  # see can_be_cleaned
        # Nodes with files that are only known from an imported list, in the folder or below it. Nobody knows whether they still exist.
        self._only_listed: set[int] = set()
        if db.execute("SELECT EXISTS (SELECT 1 FROM scan WHERE kind = 'import')").fetchone()[0]:  # else, that would be a waste of time
            for (folder_id,) in db.execute("SELECT DISTINCT folder_id FROM file_version WHERE removed_in_scan_id IS NULL AND mtime_ns IS NULL"):
                self._only_listed.update(self.with_parents(self.node_of_folder.get(folder_id)))

    def location(self, node: int) -> Location:
        root_id, path = self._keys[node]
        root = self._roots_by_id[root_id]
        return Location(root.name, root.path, path, only_in_manifest=node in self._only_listed)

    def can_be_cleaned(self, node: int) -> bool:
        """False for folders whose files are always left alone, such as those in a photo library (see cleanup.py)."""
        if node not in self._can_be_cleaned:
            folder = self.location(node)
            self._can_be_cleaned[node] = not why_needed_there(replace(folder, path=join(folder.path, "file")))
        return self._can_be_cleaned[node]

    def with_parents(self, node: int | None) -> Iterator[int]:
        """The node and all folders above it, up to the root's top folder."""
        while node is not None:
            yield node
            node = self.parent[node]

    def holders(self, folders: Iterable[int]) -> frozenset[int]:
        """These nodes, and all folders above them."""
        return frozenset(holder for node in folders for holder in self.with_parents(node))

    def count_contents(self, files: int, size: int, holders: Iterable[int]) -> None:
        """Add to files_in and bytes_in. Each content counts once per folder, even if it's there twice."""
        for node in holders:
            self.files_in[node] += files
            self.bytes_in[node] += size

    def _get_or_create_node(self, root_id: int, path: str) -> int:
        key = (root_id, path)
        if key not in self._nodes:
            parent = None if path == "" else self._get_or_create_node(root_id, posixpath.dirname(path))
            node = self._nodes[key] = len(self._keys)
            self._keys.append(key)
            self.parent.append(parent)
            self.children.append([])
            if parent is not None:
                self.children[parent].append(node)
        return self._nodes[key]


def _group_contents(
    db: sqlite3.Connection, tree: _FolderTree, min_size: int, max_folders: int, should_stop: StopCheck
) -> tuple[list[_ContentGroup], _CommonContents]:
    """Group the current contents by the set of folders they are in (see step 1 above), and count them in the tree.

    Returns the groups, and, on their own, those contents that are in more than `max_folders` folders.
    """
    rows = db.execute(
        """
        SELECT c.size, group_concat(DISTINCT v.folder_id) AS folder_ids
        FROM file_version AS v
        JOIN content AS c ON c.id = v.content_id
        WHERE v.removed_in_scan_id IS NULL AND (c.size IS NULL OR c.size >= ?)
        GROUP BY v.content_id
        """,
        (min_size,),
    )
    totals: dict[tuple[int, ...], list[int]] = defaultdict(lambda: [0, 0])  # nodes -> [files, bytes]
    for size, folder_id_list in rows:
        folder_ids = map(int, folder_id_list.split(","))
        # Folders of roots that aren't looked at have no node.
        nodes = sorted(tree.node_of_folder[folder_id] for folder_id in folder_ids if folder_id in tree.node_of_folder)
        if not nodes:
            continue
        total = totals[tuple(nodes)]
        total[0] += 1
        total[1] += size or 0
    groups, common_ones = [], _CommonContents()
    for nodes, (files, size) in totals.items():
        if should_stop():
            raise ScanCancelled("The search was cancelled.")
        holders = tree.holders(nodes)
        tree.count_contents(files, size, holders)
        if len(nodes) > max_folders:
            common_ones.add(files, size, holders)
        else:
            groups.append(_ContentGroup(files, size, nodes, holders))
    return groups, common_ones


# --- finding the pairs ---------------------------------------------------------------------


def _pairs_to_start_with(
    groups: list[_ContentGroup], tree: _FolderTree, across_roots: bool, within_roots: bool
) -> dict[tuple[int, int], list[_ContentGroup]]:
    """Pairs of folders right below the same folder that share something (step 2 above).

    Returns {(node, node): the groups that are in both}. Two roots also make a pair. Every
    pair of folders that isn't about a folder and its own subfolder lies below exactly one
    of these pairs, so nothing is missed. The two folders are in different roots if they lie
    below a pair of roots, and in the same root otherwise.
    """
    common_groups = defaultdict(list)
    for group in groups:
        holders_by_parent = defaultdict(list)
        for node in group.holders:
            holders_by_parent[tree.parent[node]].append(node)
        for parent, siblings in holders_by_parent.items():
            are_roots = parent is None
            if (across_roots and not are_roots) or (within_roots and are_roots):
                continue
            for pair in combinations(sorted(siblings), 2):
                common_groups[pair].append(group)
    return common_groups


@dataclass(frozen=True, slots=True)
class _Candidates:
    """Two folders to look at next, together with everything below them."""

    first: int
    second: int
    common: list[_ContentGroup]  # the groups that are in both
    # The pair of step 2 that they lie in. They can be widened up to these (see _PairSearch._narrow_down).
    top_of_first: int
    top_of_second: int


# The narrowest folders that hold everything two folders have in common: {folder: the wider one it is shown as}
_Narrowed = dict[int, int]


class _PairSearch:
    """Steps 3 and 4 above: finds the pairs worth showing, from the top down."""

    def __init__(
        self,
        tree: _FolderTree,
        common_ones: _CommonContents,
        min_overlap: float,
        min_common: int,
        by_bytes: bool,
        include_nested: bool,
        should_stop: StopCheck,
    ):
        self._tree = tree
        self._common_ones = common_ones
        self._min_overlap = min_overlap
        self._min_common = min_common
        self._by_bytes = by_bytes
        self._include_nested = include_nested
        self._should_stop = should_stop
        self._visited: set[tuple[int, int]] = set()
        self._compared: set[tuple[int, int]] = set()
        self._found: dict[tuple[int, int], SimilarFolders] = {}

    @property
    def compared_count(self) -> int:
        return len(self._compared)

    def run(self, start_pairs: dict[tuple[int, int], list[_ContentGroup]]) -> list[SimilarFolders]:
        to_visit = [_Candidates(*pair, common, *pair) for pair, common in start_pairs.items()]
        while to_visit:
            if self._should_stop():
                raise ScanCancelled("The search was cancelled.")
            to_visit += self._visit(to_visit.pop())
        return [result for pair, result in self._found.items() if not self._is_detail(*pair)]

    def _visit(self, pair: _Candidates) -> list[_Candidates]:
        """Compare two folders. Returns which pairs of folders below them to look at after that."""
        if (pair.first, pair.second) in self._visited or self._is_detail(pair.first, pair.second):
            return []
        self._visited.add((pair.first, pair.second))
        if sum(group.files for group in pair.common) < self._min_common:
            return []
        firsts = self._narrow_down(pair.first, pair.top_of_first, pair.common)
        seconds = self._narrow_down(pair.second, pair.top_of_second, pair.common)
        for shown_pair in product(set(firsts.values()), set(seconds.values())):
            if shown_pair not in self._compared:
                self._compared.add(shown_pair)
                result = self._compare(*shown_pair, pair.common)
                if result is not None and result.a_in_b >= self._min_overlap:
                    self._found[shown_pair] = result
        return self._pairs_below(pair, firsts, seconds)

    def _is_detail(self, first: int, second: int) -> bool:
        """True if two folders lie inside a pair that is shown already, so that they aren't worth showing, too."""
        if self._include_nested or not self._found:
            return False
        seconds = list(self._tree.with_parents(second))
        pairs_around = product(self._tree.with_parents(first), seconds)
        return any(pair in self._found for pair in pairs_around if pair != (first, second))

    def _narrow_down(self, folder: int, top: int, common: list[_ContentGroup]) -> _Narrowed:
        """The most telling folder inside `folder` that holds everything in `common`.

        There can be several of them, if `common` is in several subfolders completely. Each is shown
        as the widest folder that holds nothing else, at most `top`. So the same two folders always
        have the same names.
        """
        return {node: self._outermost_with_same_files(node, top) for node in self._lowest_holding_all(folder, common)}

    def _pairs_below(self, pair: _Candidates, firsts: _Narrowed, seconds: _Narrowed) -> list[_Candidates]:
        """What is left to compare: each subfolder of one side with the other side, if they share something.

        "Subfolders" are those of the narrowed-down folders, and also those beside them, which don't hold
        everything in common, but some of it. Subfolders inside a pair that was found are just detail.
        """
        below = []
        for branch, groups in self._branches(pair.first, firsts, pair.common).items():
            around = self._shown_folder_around(branch, firsts)
            if not all((around, second) in self._found for second in seconds.values()) or self._include_nested:
                below.append(replace(pair, first=branch, common=groups))
        for branch, groups in self._branches(pair.second, seconds, pair.common).items():
            around = self._shown_folder_around(branch, seconds)
            for narrowest, shown_as in firsts.items():
                if (shown_as, around) not in self._found or self._include_nested:
                    below.append(replace(pair, first=narrowest, second=branch, common=groups))
        return below

    def _branches(self, folder: int, narrowed: _Narrowed, common: list[_ContentGroup]) -> dict[int, list[_ContentGroup]]:
        """The folders that branch off the way from `folder` down to the narrowed ones, or from these.

        Returns {branch: the groups in `common` that it holds}, for those that hold any.
        """
        on_the_way = {node for narrowest in narrowed for node in self._tree.with_parents(narrowest)}
        branches: dict[int, list[_ContentGroup]] = {}
        to_open = [folder]
        while to_open:
            for child, groups in self._split_by_child(to_open.pop(), common).items():
                if child in on_the_way:
                    to_open.append(child)
                else:
                    branches[child] = groups
        return branches

    def _shown_folder_around(self, branch: int, narrowed: _Narrowed) -> int | None:
        """The folder that is shown and contains `branch`, if there is one."""
        shown = set(narrowed.values())
        return next((node for node in self._tree.with_parents(branch) if node in shown), None)

    def _lowest_holding_all(self, node: int, common: list[_ContentGroup]) -> list[int]:
        """The lowest folders in `node` (or itself) that hold all groups in `common`."""
        lowest, to_check = [], [node]
        while to_check:
            node = to_check.pop()
            children = [
                child
                for child in self._children_holding(node, common[0])
                if all(child in group.holders for group in common)
            ]
            if children:
                to_check += children
            else:
                lowest.append(node)
        return lowest

    def _outermost_with_same_files(self, node: int, limit: int) -> int:
        """Go up from `node` while the folder above holds nothing else, but not above `limit`."""
        files_in = self._tree.files_in
        while node != limit and files_in[self._tree.parent[node]] == files_in[node]:
            node = self._tree.parent[node]
        return node

    def _split_by_child(self, node: int, common: list[_ContentGroup]) -> dict[int, list[_ContentGroup]]:
        """The groups in `common` that each subfolder of `node` holds."""
        groups_by_child = defaultdict(list)
        for group in common:
            for child in self._children_holding(node, group):
                groups_by_child[child].append(group)
        return groups_by_child

    def _children_holding(self, node: int, group: _ContentGroup) -> list[int]:
        """The folders directly in `node` that hold the group, there or further below."""
        children = self._tree.children[node]
        if len(children) <= len(group.holders):
            return [child for child in children if child in group.holders]
        return [holder for holder in group.holders if self._tree.parent[holder] == node]

    def _compare(self, first: int, second: int, common: list[_ContentGroup]) -> SimilarFolders | None:
        """The two folders as a result, with A as the one that lies more inside the other."""
        common_files, common_bytes = self._common_ones.in_both(first, second)
        common_files += sum(group.files for group in common)
        common_bytes += sum(group.bytes for group in common)
        if self._by_bytes:
            shared, sizes = common_bytes, self._tree.bytes_in
        else:
            shared, sizes = common_files, self._tree.files_in
        if sizes[first] == 0 or sizes[second] == 0:  # by bytes, when no size is known (imports)
            return None
        # The smaller folder is the one that lies more inside the other. If both are equal: by name.
        node_a, node_b = sorted((first, second), key=lambda node: (sizes[node], self._tree.location(node).label))
        a_in_b = shared / sizes[node_a]
        return SimilarFolders(
            folder_a=self._tree.location(node_a),
            folder_b=self._tree.location(node_b),
            common_files=common_files,
            common_bytes=common_bytes,
            a_in_b=a_in_b,
            b_in_a=shared / sizes[node_b],
            jaccard=shared / (sizes[node_a] + sizes[node_b] - shared),
            only_in_a=self._tree.files_in[node_a] - common_files,
            only_in_b=self._tree.files_in[node_b] - common_files,
            heap=self._find_heap(node_a, node_b, common) if a_in_b >= self._min_overlap else None,  # the others aren't shown
        )

    def _find_heap(self, node_a: int, node_b: int, common: list[_ContentGroup]) -> Heap | None:
        """Which of the two is a heap. The hint must also be true without the folders that are always left alone."""

        def folders_in(top: int, group: _ContentGroup) -> list[int]:
            return [node for node in group.folders if top in self._tree.with_parents(node)]

        spread = [(group.files, folders_in(node_a, group), folders_in(node_b, group)) for group in common]
        if find_heap(spread) is None:  # mostly. To ask about every folder takes long
            return None
        can_be_cleaned = self._tree.can_be_cleaned
        return find_heap((files, list(filter(can_be_cleaned, in_a)), list(filter(can_be_cleaned, in_b))) for files, in_a, in_b in spread)
