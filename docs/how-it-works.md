# How it works

[← README](../README.md)

## Roots

A root is one folder with everything in it, under a short name that no other root has. Roots can't overlap, because a file in two of them would
count as its own backup. Paths inside a root are stored relative to its folder, so it doesn't matter where a disk is mounted. Best make every disk
or share a root of its own, not a folder with several of them such as `/Volumes`. In a name, upper and lower case matter, but not how an umlaut is
written (the Finder and the keyboard do that differently). If a root's folder isn't there, hashtrail tells two cases apart:

- "not connected": the disk is missing, too. Nothing changes until it is back. If it has another name or place now, scan the new place with
  `--root NAME --moved` (in the window: "More → Folder is somewhere else now…").
- "folder is gone": the folder above it is there, so this one was deleted or moved. Its files don't count as copies anymore. If you deleted it, scan
  it again and confirm that; if you moved it, use `--moved`.

A disk that is gone for good: `hashtrail unique NAME` lists the files that were only there. After that, `hashtrail forget NAME` removes it from the
catalog. Its history is kept in a copy (see [Nothing is ever deleted](catalog-and-logs.md#nothing-is-ever-deleted)).

## Scans

A scan first looks at all folders, then reads what is new or changed (that is why it knows how much is left), and finally records what is gone. Of the files that
it has to read, those that may be duplicates come first: their size occurs more than once, in this scan or in the catalog. So during a long first scan, the page
"Duplicates" is complete long before the end. A file
is new or changed if its size or modification time is different, or if another file has taken its place (then it has a new inode number, while most
files on the disk still have theirs, or there are only a few files).

On a network disk, a scan looks at several folders at the same time, and a Mac is asked for the details of all files in a folder at once, instead of one after the
other. hashtrail first compares both ways with each other, and goes back to the usual one if the answers differ. (To measure what that brings on your NAS:
[`docs/measure_listing.py`](measure_listing.py).)

Until it has looked at all folders, a scan reads no file: it only compares names, sizes, dates and inode numbers with the catalog. Unchanged files are never
opened. The others are read then, four at the same time. The hash is stored together with the size and the date that the file had while it was read. If it was
changed or deleted in the meantime, the next scan sees that.

A file that was moved or renamed is recognised by its inode number, size and modification time. But many disks (FAT, ext4, ZFS) give the number of a
deleted file to a new one. So hashtrail only relies on that if no other file has the same size and time, if few files have that time, and if the time has
fractions of a second or the file still has its name. Otherwise it reads the file. This matters e.g. for uncompressed photos of a burst: they all have
the same size, and were taken in the same second.

If only a part of a root is scanned, and there is a file in it that was in another part before, hashtrail also looks whether it is still there. So a file
that was moved isn't in the catalog twice, as if there were two copies.

## Versions

The catalog is a SQLite file. Every version of a file is one row, valid from the scan that first saw it until the scan that no longer saw it
(`added_in_scan_id`, `removed_in_scan_id`). A rescan writes rows only for files that changed, and the state after any scan is a simple query. See
[`catalog/schema.py`](../src/hashtrail/catalog/schema.py).

A catalog made by an older version of hashtrail is upgraded when it is opened, after saving a copy of it. The older version can't read it anymore after
that.

## What keeps your data safe

- hashtrail never changes or deletes your files; it only reads them. It also doesn't write anything else to the folders that you scan. If you want to
  remove [many duplicates at once](cleaning-up.md#many-files-at-once), it writes a script that you look through and run yourself. That compares each file
  with the copy that stays, byte by byte, right before it moves it to the Trash.
- It makes [backups](catalog-and-logs.md#backups) of its own catalog and log, once a day.
- A folder or file that can't be read is not counted as deleted. It is remembered, and shown by `hashtrail roots --unreadable`. It doesn't count as a copy of
  anything, and every scan tries it again. If macOS protects a folder, see [What macOS asks](installation.md#what-macos-asks).
- If more than 10% of the files (and at least 100) are missing, or if not a single file is left, a scan stops before it changes anything, because that
  usually means a disk isn't connected. The window asks what to do; on the command line, confirm with `--allow-mass-removal`. Moved files don't count as
  missing. ([Automatic scans](window.md#automatic-scans) are stricter.) In a new place (`--moved`), at least half of the files must be there. Otherwise
  it looks like a different folder, and nothing is changed.
- A scan that was stopped keeps everything it read. After a crash or a power failure, only the last moments are missing. The next scan continues from
  there.
- If a disk is unplugged during a scan, the scan ends with an error. It never says that all is well after reading only a part.
- If a file changes while it is read, or if less can be read than its size says, it gets no hash, and is listed as unreadable.
- Some network disks list files that they can't open ("No such file or directory"), mostly because of an umlaut that was written in another way by another
  program. They are listed as unreadable, too. Scan such a folder [over SSH](other-machines.md), or rename the files on the NAS itself.

## Skipped names

What a NAS keeps for itself is skipped, on a network disk as well as over SSH: on a QNAP the recycle bin `@Recycle`, the snapshots in
`@Recently-Snapshot` and the thumbnails in `.@__thumb`, on a Synology `#recycle`, `#snapshot` and `@eaDir`. hashtrail doesn't even look into these
folders. `.DS_Store`, `._*`, `Thumbs.db`, `desktop.ini` and similar files are skipped, too. You can switch all of that off. Add your own patterns with
`--exclude`, or later with `hashtrail excludes`. Every root remembers its patterns. See [`scan/excludes.py`](../src/hashtrail/scan/excludes.py).

### Does my NAS count more files than hashtrail?

That is mostly because of these names: a NAS can have several thumbnails for each photo. You don't have to take that on trust:

- **After each scan,** hashtrail says how many folders and files it has skipped, e.g. "Skipped on purpose: 1,204 folders and 3,310 files (`.@__thumb`, `._*`, `.DS_Store`)".
- **How many files are in the skipped folders?** Scans don't look into them, because that would take long. If you want to know, right-click the root, "What was skipped…", and click "Look at the disk" (or
  `hashtrail skipped nas --look`). Then you see for each name how many files that are, how big they are, and where. Together with the files in the catalog, that is what your NAS should count, too.
- **Symbolic links** and special files such as sockets are listed there as well. They are no files of their own, so they don't count.
- **Snapshots** are not counted: they have every file many times.
- What could not be read was not skipped on purpose. See "Files that could not be read…" (or `hashtrail roots --unreadable`).

If your NAS still counts far more files, it may not show all of them over the network, or you aren't allowed to see some folders. For a root over SSH, only the first of these numbers is known: hashtrail
can't look into the folders there.
