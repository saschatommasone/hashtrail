"""Which file in A belongs to which one in B, if the same content is in another place?

Mostly that is clear: a photo is once in A and once in B, only in another folder. But many contents are in several places: a cover picture in
each album, a licence in each project. Then any copy would be right, but only one of them helps to understand what somebody has done. If the
folder "Norway" of A is "Trips/Norway" in B, its cover belongs to the one in there, and not to the first one in the alphabet.

So the clear cases come first, and say where the files of each folder went. The others follow their folder, if they can.
"""

from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field

from hashtrail.paths import put_into, split

# A content that is in more places than this says nothing about which folders belong together, unless the folders do already.
MANY_PLACES = 10


@dataclass(frozen=True)
class Pairs:
    """For files whose content is also in the other folder, but not in the same place."""

    # One file in A, and one in B. Neither of them belongs to another one, and in neither place the other folder has a file.
    twins: list[tuple[str, str]] = field(default_factory=list)
    # The rest: {place in A: a place in B with its content}, and the other way round. Several can lead to the same place.
    others_a: dict[str, str] = field(default_factory=dict)
    others_b: dict[str, str] = field(default_factory=dict)
    # Places in A and in B for which any other copy would be as good, e.g. an empty file, or one of 500 licences.
    guessed_a: set[str] = field(default_factory=set)
    guessed_b: set[str] = field(default_factory=set)


def pair_up(in_a: Mapping[str, int], in_b: Mapping[str, int], meaningless: Collection[int] = ()) -> Pairs:
    """Both are {place: content}. `meaningless` are contents that never say that two places belong together: the empty one."""
    places_a, places_b = _places(in_a), _places(in_b)
    pairs = Pairs()
    votes: Counter[tuple[str, str]] = Counter()
    unclear = []
    for content in places_a.keys() & places_b.keys():
        here, there = places_a[content], places_b[content]
        if len(here) == len(there) == 1 and content not in meaningless:
            if here == there:
                continue  # in the same place
            if here[0] not in in_b and there[0] not in in_a:
                pairs.twins.append((here[0], there[0]))
                votes[split(here[0])[0], split(there[0])[0]] += 1
                continue
        unclear.append(content)
    for path, content in in_a.items():
        if in_b.get(path) == content:
            folder = split(path)[0]
            votes[folder, folder] += 1

    votes = _also_for_folders_above(votes)
    a_to_b = _FolderMap(votes)
    b_to_a = _FolderMap({(there, here): count for (here, there), count in votes.items()})
    for content in unclear:
        here = [path for path in places_a[content] if in_b.get(path) != content]
        there = [path for path in places_b[content] if in_a.get(path) != content]
        is_common = content in meaningless or max(len(places_a[content]), len(places_b[content])) > MANY_PLACES
        twins, guessed = _pair_in_turn([path for path in here if path not in in_b], [path for path in there if path not in in_a], a_to_b)
        pairs.twins.extend(twins)
        with_twin_a, with_twin_b = {one for one, _ in twins}, {other for _, other in twins}
        others_a, guessed_a = _find_others([path for path in here if path not in with_twin_a], places_b[content], a_to_b)
        others_b, guessed_b = _find_others([path for path in there if path not in with_twin_b], places_a[content], b_to_a)
        pairs.others_a.update(others_a)
        pairs.others_b.update(others_b)
        if is_common:
            pairs.guessed_a.update(guessed_a, (one for one, _ in guessed))
            pairs.guessed_b.update(guessed_b, (other for _, other in guessed))
    pairs.twins.sort()
    return pairs


def _places(files: Mapping[str, int]) -> dict[int, list[str]]:
    places = defaultdict(list)
    for path in sorted(files):
        places[files[path]].append(path)
    return dict(places)


def _also_for_folders_above(votes: Mapping[tuple[str, str], int]) -> Counter[tuple[str, str]]:
    """If the files of Norway/day 1 went to Trips/Norway/day 1, Norway went to Trips/Norway, too."""
    all_votes = Counter(votes)
    for (here, there), count in votes.items():
        while here and there:
            (here, name), (there, other_name) = split(here), split(there)
            if name != other_name:
                break
            all_votes[here, there] += count
    return all_votes


class _FolderMap:
    """Where are the files of a folder in the other one? Asked for a folder without a clear answer, it follows the one above it."""

    def __init__(self, votes: Mapping[tuple[str, str], int]):
        best: dict[str, tuple[int, str]] = {}
        for (here, there), count in votes.items():
            known = best.get(here)
            if known is None or count > known[0] or (count == known[0] and there < known[1]):
                best[here] = (count, there)
        self._known = {here: there for here, (_, there) in best.items()}
        self._known.setdefault("", "")

    def where(self, folder: str) -> str:
        steps = []
        while folder not in self._known:
            folder, name = split(folder)
            steps.append(name)
        there = self._known[folder]
        for name in reversed(steps):
            folder, there = put_into(folder, name), put_into(there, name)
            self._known[folder] = there
        return there


def _pair_in_turn(left_a: list[str], left_b: list[str], folders: _FolderMap) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Pairs of places with the same content, the most convincing ones first. The second list has those of them that are only guessed."""
    if not left_a or not left_b:
        return [], []

    def followed(path: str) -> str:
        folder, name = split(path)
        return put_into(folders.where(folder), name)

    def folder_of(path: str) -> str:
        return split(path)[0]

    def last_two(path: str) -> str:
        return "/".join(path.split("/")[-2:])

    def name_of(path: str) -> str:
        return split(path)[1]

    ways: list[tuple[Callable[[str], str], Callable[[str], str], bool]] = [
        (followed, lambda path: path, False),  # it went with its folder
        (lambda path: folders.where(folder_of(path)), folder_of, False),  # ... and was renamed
        (last_two, last_two, False),
        (name_of, name_of, True),
        (lambda path: "", lambda path: "", True),  # in the order of the alphabet
    ]
    twins, guessed = [], []
    for key_a, key_b, is_guess in ways:
        free = defaultdict(list)
        for path in reversed(left_b):
            free[key_b(path)].append(path)
        rest_a, taken = [], set()
        for path in left_a:
            candidates = free.get(key_a(path))
            if candidates:
                other = candidates.pop()
                taken.add(other)
                twins.append((path, other))
                if is_guess:
                    guessed.append((path, other))
            else:
                rest_a.append(path)
        left_a, left_b = rest_a, [path for path in left_b if path not in taken]
        if not left_a or not left_b:
            break
    return twins, guessed


def _find_others(paths: list[str], there: list[str], folders: _FolderMap) -> tuple[dict[str, str], set[str]]:
    """For each of these places: one in the other folder, although it belongs to another file already. And those that are only guessed."""
    others: dict[str, str] = {}
    guessed: set[str] = set()
    if not paths:
        return others, guessed
    in_folder: dict[str, str] = {}
    for other in there:
        in_folder.setdefault(split(other)[0], other)
    places = set(there)
    for path in paths:
        folder, name = split(path)
        followed = folders.where(folder)
        if (other := put_into(followed, name)) in places:
            others[path] = other
        elif followed in in_folder:
            others[path] = in_folder[followed]
        else:
            others[path] = there[0]
            guessed.add(path)
    return others, guessed
