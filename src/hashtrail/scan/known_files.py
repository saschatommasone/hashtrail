"""Is a file one that the catalog knows already, only under another name? Then it needn't be read.

A disk gives every file a number (the inode), and the file keeps it when it is moved or renamed. So
a file with the number, size and modification time of a file in the catalog seems to be that file.

But many disks (FAT, and on most NAS boxes ext4 or ZFS) give the number of a deleted file to a new
one. If that also has the same size and time, the two look alike, and the new file would get the hash
of the deleted one. This does happen: uncompressed photos of a burst all have the same size and were
taken in the same second. If one of them is deleted and another one copied to the disk, or if all are
restored from a backup, their numbers get mixed up. So the number only counts if size and time
really say which file it is (see `KnownFiles._compare`). In any doubt, the file has to be read.
"""

import sqlite3
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from functools import cached_property

from hashtrail.catalog.files import (
    CatalogFile,
    KnownName,
    find_same_file,
    sizes_and_times_of_several_contents,
    times_of_many_contents,
)
from hashtrail.scan.listing import FileIdentity, ObservedFile, SizeAndTime

# A time that so many contents have says nothing about a single file. Some programs give all files that
# they unpack the same one (e.g. npm: October 26, 1985). A photo often has a few companions, though: a raw
# version, a short video, a file with edits.
MANY_CONTENTS = 10

# If no more files than this have a new inode number, they may well have been replaced by other files, even if
# these are all files of the disk. If there are more, and most files have one, the disk has changed its numbers.
FEW_FILES = 10

# Times that can be divided by this were probably rounded: FAT and most cameras count in seconds, exFAT in
# hundredths. Then different files can easily have the same time. Other disks count in nanoseconds.
ROUNDED_TO_NS = 10_000_000


@dataclass(frozen=True, slots=True)
class KnownFile:
    """What the catalog knows about a file that it seems to have under other names."""

    other_names: Sequence[KnownName]
    sha256: bytes | None  # its hash. None if it could be another file: then it has to be read
    can_be_chance: bool  # nothing says that it was moved: another file can easily have the same number, size and time


class KnownFiles:
    """The files of a root, as the catalog knows them from the scans before."""

    def __init__(self, db: sqlite3.Connection, root_id: int):
        self._db = db
        self._root_id = root_id
        self._hashes_of_linked_files: dict[FileIdentity, bytes] = {}

    def note_still_there(self, observed: ObservedFile, known: CatalogFile) -> None:
        """Tell that a file with several names (hard links) is still there, unchanged, under this name.

        Then its number can't have been given to another file, so its other names are certain.
        """
        if observed.inode and observed.inode == known.inode:
            self._hashes_of_linked_files[observed.identity] = known.sha256

    def recognise(
        self, files: Sequence[ObservedFile], keep_going: Callable[[], None] = lambda: None
    ) -> dict[int, KnownFile]:
        """Which of these files does the catalog know under other names? {place in `files`: what it knows}.

        `files` must be all files on a disk that aren't simply still there: also the unknown ones matter.
        `keep_going` is called for each file, because this can take a while.
        """
        other_names: dict[int, Sequence[KnownName]] = {}
        for place, file in enumerate(files):
            if file.inode:  # some disks don't have inode numbers
                names = find_same_file(self._db, self._root_id, *file.identity)
                if names:
                    other_names[place] = names
            keep_going()

        # Unknown files with the size and time of a known one: for example, a program has rewritten a file and kept
        # its time. Then the former number of that file is free, and a copy of the new file can have got it.
        known = {files[place].size_and_time for place in other_names}
        doubtful = {
            file.size_and_time
            for place, file in enumerate(files)
            if file.size_and_time in known and place not in other_names
        }
        return {
            place: self._compare(files[place], names, doubtful)
            for place, names in other_names.items()
        }

    def _compare(self, file: ObservedFile, other_names: Sequence[KnownName], doubtful: Collection[SizeAndTime]) -> KnownFile:
        """Is a file certainly the one that the catalog knows as `other_names`? Then its hash is known.

        It isn't certain if

        - there is another content with the same size and time (or could be): which of them is it?
        - many files have this time, so it isn't characteristic
        - the time was rounded, and the name is a new one. (If a whole folder was moved or renamed, the
          names of its files are the same.)
        """
        if file.identity in self._hashes_of_linked_files:
            return KnownFile(other_names, self._hashes_of_linked_files[file.identity], can_be_chance=False)
        hashes = {known.sha256 for known in other_names}
        others_look_the_same = (
            file.size_and_time in doubtful or file.size_and_time in self._ambiguous or file.mtime_ns in self._common_times
        )
        has_exact_time = file.mtime_ns % ROUNDED_TO_NS != 0
        has_same_name = any(known.name == file.name for known in other_names)
        is_certain = len(hashes) == 1 and not others_look_the_same and (has_exact_time or has_same_name)
        return KnownFile(other_names, hashes.pop() if is_certain else None, others_look_the_same and not has_same_name)

    # Looking through all files of the root takes a moment, so this is only done if it is needed.

    @cached_property
    def _ambiguous(self) -> set[SizeAndTime]:
        return sizes_and_times_of_several_contents(self._db, self._root_id)

    @cached_property
    def _common_times(self) -> set[int]:
        return times_of_many_contents(self._db, self._root_id, MANY_CONTENTS)
