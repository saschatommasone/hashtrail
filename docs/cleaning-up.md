# Cleaning up safely

[← README](../README.md)

hashtrail never deletes anything. It tells you what you could delete, and this page says how far you can rely on that.

1. Scan all disks, then look at "Similar folders" (`hashtrail dirs`). "All of A is also in B" means A could be deleted. But first decide which of the
   two you want to keep: maybe A is the one that you have [sorted](#a-sorted-folder-and-a-heap).
2. "Can A be deleted?" (`hashtrail covered FOLDER`) checks every single file, and lists those that can't be found anywhere else.
3. Delete the folder yourself. Delete one folder at a time: if A and B are copies of each other, each of them can be deleted, but
   not both.
4. Scan again, also if you deleted the whole folder of a root. Then hashtrail asks whether to record its files as removed. Without
   that, they would still be listed as if they existed.
5. "Lost files" (`hashtrail lost`) confirms that nothing disappeared from everywhere. It says if something is only known from an imported list, and no scan
   has ever found it on a disk. It also lists what a [damaged file](#replacing-damaged-files) contained, if no
   intact copy is left, and mentions what is only left in a recycle bin.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/backup-check-dark.png">
  <img src="images/backup-check-light.png" alt="“Don't delete documents:Letters: 5 of its 43 files can't be found anywhere else.” Below that, the files are listed.">
</picture>

## Single files

Before you delete a single file, e.g. from the list of duplicates, look where its content is right now, with
`hashtrail where FILE` (in the window: right-click it, "Every place and version of this file"). The lists of duplicates and of similar
folders only know what the last scans have found. For each place, the answer says whether the file is

- "there": hashtrail has just seen it on the disk.
- "the same file": it is one of the others, only reached in another way, e.g. through a link. So it is no copy.
- "there at the last scan": its disk isn't connected, or it is on another machine.
- "gone or changed" since the last scan, or "can't be read".
- "there, but maybe changed": it was touched since hashtrail has read it, and is too big to read it now.
- "there, but in a recycle bin or the like": it can be gone tomorrow.
- "there, but maybe kept the same by a cloud": it is in the same place of e.g. Dropbox on another computer. If you delete one of the two, the other one may be deleted, too.
- "only in the cloud", and not on this Mac.
- "in a manifest": only an imported list says so.
- "gone": it was there once, but a scan has already recorded that it isn't anymore.

## Many files at once

Often, a folder has to stay because of a few files, but all others in it could go. Or there are duplicates all over a disk. You don't have to go
through them one by one. (Where is that worth the most? On the page "Duplicates", choose "by folder", or: `hashtrail dupes --by-folder`.)

1. **Say which folder to clean up:** on the page "Clean up", or with `hashtrail cleanup usb:old`. (A right-click on a duplicate, or on a pair of similar
   folders, leads there, too.) hashtrail lists every file in it that could go, each with a copy that stays. It looks at both on the disk right now.
2. **Save the script, and look through it** (on the command line: add `-o cleanup.sh`). It is a text file with one line for each file. If you want to
   keep a file, delete its line.
3. **Run it yourself:** on a Mac with a double-click, or with `sh cleanup.sh`. It asks before it does anything. Then scan the folder again.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/clean-up-dark.png">
  <img src="images/clean-up-light.png" alt="The page “Clean up”: “369 of the 369 files in usb-disk:Old backup could go.” Below that, each file is listed with the copy that stays.">
</picture>

So hashtrail itself still deletes nothing. The script does, but it doesn't rely on what hashtrail knows: right before it removes a file, it compares it
with the copy that stays, byte by byte. If they are different, or if one of them is gone, the file is left alone. You can run it later, or twice. Even
two scripts that clean up two folders in both directions do no harm: the second one finds no copies anymore.

- **The files go to the Trash**, so you can take them back. (Their space is only free when you empty it.) The Trash needs macOS 15 or newer, or a Linux with
  `gio` or `trash`. `sh cleanup.sh --check` only compares the files.
- **Many network disks have no Trash.** The script notices that at the first file, and asks what to do: type `delete` to delete the files for good, each only after
  it was compared with its copy. If you only press Enter, nothing is changed. To delete them for good from the start, use `sh cleanup.sh --delete`. (Some NAS have
  a recycle bin of their own. If it is switched on, the files may still be there afterwards, with `.hashtrail-delete` at the end of their names.)
- **While a file is deleted for good, it has this ending for a moment.** If the script is killed right then, or if the disk refuses to give the file its old name
  back, run the script again: it puts the file back first.
- **Nothing outside of the folder is ever removed.** With `--keep nas:Photos` (in the window: "if there is a copy"), only copies in that folder count.
- Copies in a root that you have marked as a backup ("Backup: copies in here are wanted") only count if you name that root as the place of the copies. A backup is
  meant to be the second copy, not the only one.
- If all copies are in the folder itself, they are left alone, unless you add `--inside`. Then the one with the shortest path stays, e.g. `a.jpg` and not
  `a (1).jpg`.
- **Some files are left alone, although there is a copy,** because they may be needed exactly where they are: everything in apps, photo libraries and
  other packages, in hidden folders, in the folders of the system and of programs (such as `node_modules`), and in backups
  of hashtrail's catalog. They don't count as the copy that stays
  either, nor do files on other machines, on disks that aren't connected, in recycle bins, snapshots, caches and backups of Time Machine, or that are only in the
  cloud.
- Hard links are left alone. They take no extra space.

hashtrail can't know whether a program needs a file in its place, e.g. a music player whose collection is a normal folder. So only clean up folders that
you have filled yourself.

## Can I empty this memory card?

You don't have to add a card or a USB stick to the catalog, just to know whether all that is on it was copied. On the page "Backup check", "Can I delete a
folder?", choose the card, or drag it there (or: `hashtrail covered /Volumes/CARD`). hashtrail reads its files right then, and stores nothing of that. The answer
follows the same rules as for a scanned folder, see [What counts as a copy](#what-counts-as-a-copy).

- Scan the folder with the copies first. Only what is in the catalog counts.
- If something wasn't copied yet, "Copy these first…" (`hashtrail rescue /Volumes/CARD /Volumes/nas/Photos -o copy.sh`) makes
  [a script for that](#when-a-few-files-have-to-be-copied-first). Run it, scan the folder with the copies, and check the card once more.
- It is mostly fast: a file that has another size than all files in the catalog can't have a copy, so it isn't read. (Only if you ask for copies in an
  imported list, all files are read, because most lists don't say how big their files are.)
- To check the copies themselves, and not what the Mac remembers of them, eject the disk with the copies and connect it again before you scan it.

## A sorted folder and a heap

You have sorted your photos into folders, but they are also still in a big folder with downloads. Then "Similar folders" says that all of the sorted folder is
also in the downloads. But of course, the sorted one should stay, and the files should go from the heap.

hashtrail notices that: select the pair, and it says e.g. "B is probably the one to clean up: A sorts these files into 12 folders, in B they are all in one."
"Clean up B…" leads to the page "Clean up" (see [above](#many-files-at-once)): only files with a copy in A can go from B, and everything that is only in B stays.
(`hashtrail dirs` says it below the list, with the command for that.)

- **It is only a hint.** hashtrail looks where the files are that both folders have. In a heap, at least 80% of them are in one single folder. In the sorted one,
  they are in three or more folders, with three or more files in each on average, and at most half of them in the same one. It can't know who has made these
  folders: maybe it was a program. The hint never changes what counts as a copy, or what can be deleted.
- **If it isn't clear, there is no hint**, e.g. if both are sorted, or if the files are in a photo library, where hashtrail never cleans up. You can still clean
  up either one: right-click the pair.

## When a few files have to be copied first

Sometimes a whole folder could go, if it weren't for a few files that exist nowhere else. hashtrail makes a list of them, and a script that copies them to
a folder of your choice:

1. **Check the folder** (page "Backup check"). If the answer is "Don't delete …", click "Copy these first…", and choose where the copies should go. Best is
   a folder on another disk that you have scanned, too. (On the page "Similar folders", right-click a pair: "Copy to B what is only in A…". On the command
   line: `hashtrail rescue usb:old /Volumes/nas/old -o copy.sh`.)
2. **Save the script, look through it, and run it yourself.** It is made like the one for [cleaning up](#many-files-at-once).
3. **Scan the folder with the copies, and check the first one once more.** Only then the copies count. If the answer is green now, you can delete it. If the copies are on a
   disk that can be ejected, eject it and connect it again before the scan. Until then, the system still remembers what was written, and doesn't read it from the disk: so nobody would
   notice if the disk hasn't stored it well.

- **The script never replaces or deletes a file.** If there is something else with the same name, the copy is called e.g. `a (from usb).jpg`. The same goes for
  a folder, if there is a file or a link with its name. Each copy is compared with the file, byte by byte, and only then gets its name. So you can also stop
  the script, and run it again.
- The files keep their places in the folder, their dates, and on a Mac their tags.
- Of several files with the same content, one is copied. That is enough so that nothing gets lost.
- If there are files in the folder that hashtrail can't judge (new, changed, not readable, or skipped by scans), or that a script can't copy because of their names,
  the answer says so first: then the folder can't go yet, even if the script was run.
- `sh copy.sh --check` only says what it would do.

## Bringing back a folder that is gone

hashtrail knows what was in a folder after every scan, and where the same contents are now, under any name. So a folder that was deleted, or that was on a disk
that is broken, can often be put together again from what is on other disks: on the page "Backup check", "Lost files", click "Rebuild a folder…", or right-click a
scan on the page "History". (On the command line: `hashtrail rebuild usb:Photos` lists the former states, and
`hashtrail rebuild usb:Photos /Volumes/new/Photos -o rebuild.sh` makes the script.)

1. **Say which folder you want back,** and as it was when. At first, that is when it had the most files.
2. **Choose a folder for the new files.** It can also be the old one, if only some files in it are gone.
3. **Look through the list.** It says for each file where a copy is, and which ones exist nowhere anymore. If a disk isn't connected, it says which one could help.
4. **Save the script, look through it, and run it yourself.** It is made like the one for [cleaning up](#many-files-at-once).

- **The script never replaces or deletes a file.** Something else with the same name stays, and the new file is called e.g. `a (from usb).jpg`.
- **Each new file is checked by its hash.** If a copy has another content by now, no file is made of it.
- The files get the names, folders and dates that they had. Tags, comments and empty folders don't come back: hashtrail doesn't know them.

## Discarded on purpose

If you have thrown something away on purpose, say so once, and nobody has to miss it anymore. In the window: right-click a file or folder in any list, "Discarded on purpose…", or click that button on the
tab "Lost files". On the command line:

```bash
hashtrail discard usb:Old/2019 --note "all blurred"   # a folder or file, also if it is gone already
hashtrail discard 9f86d081                            # or a content, by its hash
hashtrail discard                                     # what was discarded so far
hashtrail discard --undo 3                            # take a mark back
```

- **hashtrail remembers the contents, not the folder.** So it recognises them wherever they turn up again: on an old disk, under other names, or mixed with other files. (One hash for a whole
  folder would be another one as soon as a single file is missing or new.)
- **Only what exists nowhere else is marked.** If you throw away an old backup, most of its photos are also in your sorted folder, and those you still want. If they were marked, too, nobody
  would tell you when the last copy of one gets lost. To mark them nevertheless, tick "also what still exists somewhere else" (`--also-copies`). A hash is always marked.
- Of what is gone, only what was seen in that folder last belongs to it.
- hashtrail deletes nothing. The list of marks says how much of it is still there.

What changes:

- "Lost files" doesn't list these contents anymore, and says how many that are.
- "Can I delete a folder?" and "Retire this disk…" don't ask for a copy of them, and "Copy these first…" doesn't copy them. But the answer is never green because of that, and says which files it is about
  (exit code 3).
- "Files without backup" and "If a disk dies" don't count them, and say so.
- "Where else is this file?" says when you have discarded it.

A mark stays if you remove the root, and one that you take back stays in the history. On a memory card that isn't in the catalog, hashtrail only reads files whose size it knows. So it can't recognise a
content there of which it only knows the hash.

## If the catalog itself is in the folder

The catalog, the log, and the backups next to them are in `.hashtrail` in your home folder, unless you chose another place. Scans skip them. If they are in a
folder that you check, the answer is "Don't delete …: the catalog of hashtrail is in it", because the whole history would be gone.

## What counts as a copy

Because folders get deleted because of the answer, the check of a folder is careful. A copy is a file with the same SHA-256 hash outside of
the folder, that a scan has seen on a disk. If its disk is connected, it must still be there right now, and not have been changed or
replaced. If it was touched since hashtrail has read it, it is read once more. These are *not* copies, and the answer says why:

- Files that are gone or were changed since the last scan, or whose root was deleted.
- Files that the last scan couldn't read anymore, e.g. because the disk is failing.
- Files that are only in the cloud, and not on this Mac.
- Files in a recycle bin, in a snapshot, in a cache, or among the former versions that Syncthing or Nextcloud keep for a while: they can be gone tomorrow. (Scans
  skip the most common ones, unless you have switched that off. The full list is in [`scan/excludes.py`](../src/hashtrail/scan/excludes.py).)
- Files in a backup of Time Machine. It is a good backup, but it deletes the oldest ones by itself when its disk is full. So what you delete from the Mac is gone
  there some day, too. (If you name that root, they count, but the answer isn't green.)
- Files that are only known from imported lists: they may be gone.
- The same file, reached in another way: through a symbolic link, or because a share was scanned both as a network disk and over SSH, or is
  mounted twice. This is judged by the inode numbers and places of the files. If hashtrail is wrong about that, name the root whose copies
  count: `--in ROOT` (in the window: "with copies in ROOT"). Then they count, as do those from an imported list. But the answer is never green because of them,
  and says why: maybe you only wanted to know whether everything is in that root.

Two folders with the same files are copies of each other. So the answer is good for both of them, but if you delete both, everything is gone. Each answer says in which
folder the copies are. **Delete only one folder, and check the next one after that.** The window remembers for which folders the answer was good, until you quit hashtrail. If the
next one only has copies in there, the answer is "Either … can go or …, but not both". On the command line, each answer stands alone.

**Dropbox, iCloud Drive and other clouds** keep a folder the same on several computers. What you delete on one of them is deleted on the others, too, some seconds later. So if the
only copy of a file is in the same place of the same cloud on another computer, the answer is "… also exists somewhere else, but maybe not for long!". hashtrail recognises such
folders only by their usual names (Dropbox, OneDrive, Google Drive, Nextcloud, Synology Drive and so on). It doesn't know that Syncthing keeps a folder the same, or that iCloud does
that with "Desktop" and "Documents": then remember it yourself.

Hard links do count: if one of the names is deleted, the content stays under the other one. So do the files of a cloned disk, as long as
both disks are connected (otherwise they can't be told apart).

## What the answers mean

The window shows it in color, the command line also by its [exit code](command-line.md#exit-codes-for-scripts).

| Answer | Meaning |
|---|---|
| "Everything in … also exists somewhere else." (green) | The folder and all copies were looked at just now. |
| "Either … can go or …, but not both", or "Delete only one of these: …" (not green) | The only copies are in a folder that you have checked before, and that could go as well. |
| "… apart from … that you have discarded on purpose." (not green) | These files exist nowhere else, but you have [said before](#discarded-on-purpose) that you don't need them. |
| "… also exists somewhere else, but maybe not for long!" (not green) | The only copies are in the same place of the same cloud on another computer, e.g. in Dropbox. |
| "According to the last scans, …" (not green) | Some copies can't be looked at right now: their disk isn't connected, or they are on another machine. They may be gone. If the disk only has another name now, they may even be the files you are about to delete; the answer mentions that. |
| "Don't delete …" (red) | Some files have no copy, are new or changed since the last scan, can't be read, or are skipped because of your own patterns. (The usual clutter such as thumbnails and `.DS_Store` is not reported.) Or the folder can't be looked at right now, and no scan has ever seen all of it. |

In the window, a good answer is only valid for 10 minutes. After that, it says when it was true: somebody could have deleted the copies since. If the copies were read
only once, more than 90 days ago, the answer also says when that was. Whether a disk can still read them, only a [verify](#replacing-damaged-files) tells.

"Files without backup" (`hashtrail unique`) uses the same rules, but doesn't look at every copy on the disk. Hard links are no backup there:
if the disk fails, both names are gone. But a copy in any other root counts, even if that root is on the same disk or NAS: then the answer isn't green, and
says how many files that is about. To leave such copies out, name a root on another device: `--other ROOT` (in the window: "without a copy in ROOT").

"Files without backup", "Lost files", "If a disk dies", "Duplicates", "Similar folders" and "Compare folders" are as good as the last scans. If there is a reason to doubt the
answer, a sentence with "But: …" says so (with `-f json` and `-f csv`, it goes to stderr):

- The last scan of a root was stopped or refused, or no scan has looked there for more than 90 days.
- The folder of a root is gone, or files can't be read.
- Scans skip names because of your own patterns.
- Files were moved to another root on the same disk since their own root was scanned, or two roots look like one and the same folder that is reached in two
  ways. In both cases, these files aren't duplicates, although they look like it.

## What if a disk dies?

The page "Backup check", "If a disk dies" (`hashtrail disks`) counts for each disk what exists only there, and lists these files. Here, all roots on one disk
belong together, and so do all shares and SSH folders of one NAS: a copy on the same disk is gone with it, too. ("Files without backup" lists only what is in no other root at all.)

- To make copies of these files, use "Copy these first…" on the tab "Can I delete a folder?": [here](#when-a-few-files-have-to-be-copied-first) is how.
- hashtrail asks the system which volumes are on the same disk. If a disk isn't connected, it only knows its name. And a NAS with two names, e.g. `nas` and its
  IP address, counts as two machines. The answer says so if that is possible.
- Only what was scanned is counted. hashtrail doesn't know about other folders on these disks.
- What is in a disk image (`.dmg`, `.sparsebundle`) belongs to the disk that the image is on, and so do the backups of Time Machine.
- The disks inside of a NAS count as one. Whether it survives if one of them breaks depends on how it was set up.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/disks-dark.png">
  <img src="images/disks-light.png" alt="“2 disks hold something that exists nowhere else.” Below that, three disks with the number of contents that are only there, and the files on the selected one.">
</picture>

### Retiring a disk

An old disk shall go, or it is broken already? Select it there, and click "Retire this disk…" (or: `hashtrail retire usb-disk`).

1. **Copy what is only there:** hashtrail checks every root on it, and copies in the other roots on the same disk don't count: they go, too. "Copy these first…"
   makes [a script](#when-a-few-files-have-to-be-copied-first). Run it, and scan the folder with the copies.
   hashtrail also looks for folders and volumes on the disk that were never scanned, and names them: nobody knows whether they are anywhere else. The same goes for
   volumes that aren't mounted right now, e.g. an encrypted one or a partition of Linux. If the disk isn't connected, or is another machine, it can't do that. Then
   look yourself. If hashtrail's own catalog or its backups are on the disk, it says so, too.
2. **When all roots are fine,** erase the disk, or put it away. hashtrail doesn't do that.
3. **Remove its roots from the catalog.** Otherwise, hashtrail would go on counting its files as copies "according to the last scans". The history is kept in a
   copy of the catalog.

If the disk is broken, nothing can be copied from it anymore. But you see what was only there, and can look for it, e.g. with "Rebuild a folder…".

## Similar folders

Before you delete one of two folders because `compare` says that they are the same, read the lines with "But:" below that. They say if both could be one
and the same folder, reached in two ways (e.g. a share that is connected twice), or if one of them is only known from an imported list. And check the
folder on the page "Backup check": only that looks at the disks right now.

A folder is compared by the distinct contents in it and in all its subfolders, so a folder that only holds subfolders (like a whole
backup) is compared too. A pair is shown if at least 80% of one folder is also in the other (`--min-overlap`).

You can show only pairs in different roots (`--across-roots`), e.g. to see what two disks have in common, or only pairs in the same root
(`--within-roots`), e.g. to clean up one disk.

The search goes from the top down and stops at the first match: if two backups are copies of each other, their photo folders are, too, but
that is just detail (`--all` shows it). That also makes it fast. `--by bytes` weighs big files more than small ones. Contents found in more
than 50 folders (`--max-folders`), such as icons and licences, are no reason to compare two folders. But as soon as two are compared, all files
count, except empty ones. "All of A is also in B" is still only what the last scans have found: before you delete a folder, always check it with
`hashtrail covered`. The exact rules are described in [`analysis/similar_folders.py`](../src/hashtrail/analysis/similar_folders.py).

## Verifying: are the copies still intact?

A copy can get damaged on the disk, without anybody saving it (bit rot). A normal scan doesn't notice that, because it doesn't read
unchanged files again. `hashtrail scan FOLDER --verify` (or "Verify every file…" in the window) does. A file whose content changed while its
size and modification time stayed the same was not saved by anyone: it may be damaged, e.g. by a failing disk, or a program kept the old
time on purpose. Such files are listed with intact copies of their old content elsewhere in the catalog, and the command ends with
exit code 1. (To look for such copies again later: `hashtrail where OLD_HASH`. `hashtrail history FILE -f json` shows
the hash.) A verify takes as long as a first scan.

- Verify your backups from time to time, and always before you delete the original because of them: only a verify notices that a copy has
  been damaged since it was read. When that was done last is on the page "Roots", in the column "Verified", and the answer of the "Backup check" says it for the
  copies.
- To check files right after copying them, eject the disk and connect it again first. Otherwise the system may answer from its memory,
  without reading the disk.

### Replacing damaged files

The page "Backup check", "Damaged files" (`hashtrail damaged`) lists the files that a verify has found damaged, also long after that, each with the places of
intact copies. "Replace them by intact copies…" (`hashtrail damaged -o repair.sh`) makes a script for that, which you look through and run yourself. It is made
like the one for [cleaning up](#many-files-at-once).

"No damaged files are known" is only green if every root was verified within a year, and if everything in it could be read: a disk that fails mostly begins with files that
can't be read anymore. The number of damaged files is also on the page "Roots", in the column "State".

- **The damaged file isn't deleted.** It is called e.g. `a (damaged).jpg` after that. Look at the new one, and then delete the old one yourself. Maybe it wasn't
  damaged at all: a few programs keep the old date of a file on purpose, e.g. for the container of an encrypted disk.
- **The script checks both files by their hashes** right before it replaces one. If the copy isn't intact anymore, or if you have changed the file since, it is left
  alone. The new file gets the date of the old one.
- If the new file can't get its name, e.g. because the disk can't be written to anymore, the damaged one gets its old name back. If that isn't possible either, the
  script says what it is called now. Run it again when the disk is all right: it puts the file back first.
- **Scan the folder again after that.** Many network disks and disks with FAT or exFAT don't tell hashtrail that the file is another one now. Then only
  `--verify` notices that it is all right again.
- If a disk damages files again and again, replace the disk.

## What hashtrail doesn't notice

- **Changes inside a file that keep its size and modification time.** A normal scan trusts these two, like rsync and most backup tools. It
  usually notices if a file was replaced by another one (as programs do that write a new file and give it the old name), because that has
  another inode number. Only `--verify` reads every file. A few programs change a file like that, above all VeraCrypt: the container of an encrypted disk keeps its
  date, unless you change that in the settings. So its copy on the NAS can be a year old, and nobody notices. "Can I delete a folder?" and "Where else is
  this file?" do: disks remember when a file was touched, and if that was after hashtrail had read it, it is read once more, up to 1 GB in all. If a file that is too big
  for that could be a container (its size can be divided by 512, as that of a disk image), the answer isn't green, and says what to verify.
- **Damage since a file was read.** See above.
- **Anything but the content of files.** Names, dates, permissions, Finder tags and comments, and the resource forks of very old Mac files
  are not compared. Two files with the same content are copies, even if only one of them has your tags. (Only if a file seems to be empty, because everything in it is in
  the resource fork, as in fonts of Mac OS 9, the check of a folder on a Mac says that it can't judge it.)
- **Symbolic links, empty folders, sockets and the like.** They are not recorded, and symbolic links are not followed. If you delete a
  folder, they are gone, without a warning.
- **Names that scans skip.** The usual clutter isn't reported by the backup check. Neither are files in
  a recycle bin such as `@Recycle`, or in snapshots such as `@Recently-Snapshot`. But two of these folders are: `.hashtrail`, if it has the catalog of another computer, and
  `lost+found`, if Linux has put files there after a crash.
- **Files that are only in the cloud**, and not on the Mac: in iCloud, or in another cloud that shows its files in the Finder, such as Dropbox or
  OneDrive. They are not read, because that would download them. Every scan counts them. Which ones they are: right-click the root, "Files that could
  not be read…" (or `hashtrail roots --unreadable`). To include them, download them first, then scan again. Or let a scan do that: right-click the
  root, "Download from the cloud and scan…", tick the box when you add the folder, or `hashtrail scan FOLDER --download`. That can take long, and the
  files take space on the Mac after that. If there isn't enough, nothing is downloaded. (Stopping such a scan can take until the files it has begun
  are downloaded.) If a file was scanned before, and the Mac has removed it from its disk since, the catalog still has its hash.
- **Placeholders and links of a cloud** aren't the real files. Before macOS 14, iCloud Drive left small hidden files such as `.photo.jpg.icloud`, and Nextcloud leaves `photo.jpg.nextcloud`
  on Linux. They count as "only in the cloud", also if somebody has copied them to a NAS. A `.gdoc` of Google Drive or a `.paper` of Dropbox is only a link to a document that is
  online. A copy of the link is no copy of the document, so a folder with such files isn't safe to delete in the folder of the cloud.
- **Photos that are only in iCloud:** with "Optimize Mac Storage", the library of the app Photos only has small versions of most photos. hashtrail sees the files in the library, but not
  what is missing there. So a copy of such a library isn't a copy of your photos. Choose "Download Originals to this Mac" in the settings of Photos before you make one.
