# The window

[← README](../README.md)

Open the app, or start the window with `hashtrail gui`.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/roots-dark.png">
  <img src="images/roots-light.png" alt="The page “Roots” with three folders: their files, sizes, last scans and schedules.">
</picture>

| Page | What it is for |
|---|---|
| **Roots** | The scanned folders. Add folders (or drag them into the window), scan them again (also automatically), verify, rename or remove them. Scans show percent, speed and time left. Folders added during a scan wait in line. "Verified" is when all files were last read again: only that finds damage. The column "Only in cloud" appears if there are files that aren't on this Mac, so they were not read. "State" shows what is not connected, gone, could not be read, or was not scanned to the end, and disks that don't answer. |
| **Duplicates** | Files with the same content, the ones that waste the most space first. Or, with "by folder", the folders where cleaning up is worth the most. Empty files waste no space, so they aren't counted. The page says how many there are. |
| **Similar folders** | Folders that are copies of each other, or lie inside another one. "Compare…" and "Can A be deleted?" lead to the next two pages. If one of the two is sorted, and the other one a heap, it says which one to clean up. See [A sorted folder and a heap](cleaning-up.md#a-sorted-folder-and-a-heap). |
| **Compare folders** | Two folders. The tab "Structure" shows [their folders next to each other](#the-structure-of-two-folders), and where the files of each one are on the other side. The other tabs have lists of single files: what is only in A, only in B, different, or in another place. Files with the same name and another content, such as two photos called `IMG_0001.JPG`, are "different", and also "only in A" if B has that content nowhere. Also on disks that aren't connected. You can drag both folders into the window. |
| **Backup check** | Can I delete a folder? Also one that was never scanned, e.g. [a memory card](cleaning-up.md#can-i-empty-this-memory-card). If only a few files are in the way: "Copy these first…" makes [a script for that](cleaning-up.md#when-a-few-files-have-to-be-copied-first). Which files have no backup? Which files got lost? "Rebuild a folder…" brings back what still exists somewhere, see [Bringing back a folder that is gone](cleaning-up.md#bringing-back-a-folder-that-is-gone). Which ones are damaged, and where is an intact copy? "Replace them by intact copies…" makes [a script for that](cleaning-up.md#replacing-damaged-files). And [what would be gone](cleaning-up.md#what-if-a-disk-dies) if a disk died? "Retire this disk…" helps if one shall go. |
| **Clean up** | Which files of a folder could go, because a copy of them stays somewhere else? hashtrail writes a script that you look through and run yourself. See [Many files at once](cleaning-up.md#many-files-at-once). |
| **Find a file** | By name, size, date or hash: files on all disks, also on those that aren't connected, and files that are gone. And: where else is this file? Drag a file into the window to see every place where it is, or was, under any name. Connected disks are looked at right now. |
| **History** | Every scan: what it changed, how much it read, and how many files were only in the cloud or unreadable. |
| **Logs** | What hashtrail has done: scans, files that could not be read, errors. Search it (`error` finds all that went wrong), or show only problems. |
| **Import** | Lists of hashes made by an older tool. |

Before you delete something because of an answer, read [Cleaning up safely](cleaning-up.md).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/compare-dark.png">
  <img src="images/compare-light.png" alt="The page “Compare folders”: “All of B is also in A. A has 19 contents more.” Below that, the files that are only in A.">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/find-dark.png">
  <img src="images/find-light.png" alt="The page “Find a file”: the photos from Norway on two disks, found by “norway *.jpg”.">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/similar-folders-dark.png">
  <img src="images/similar-folders-light.png" alt="The page “Similar folders” with three pairs, e.g. “all of A is also in B”.">
</picture>

## The structure of two folders

If somebody has renamed or moved a few folders, "In another place" can be a list with thousands of files. The tab "Structure" on the page "Compare folders"
shows the same as a picture: the folders of A on the left, those of B on the right, and a band from each folder to the ones with its files.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/structure-dark.png">
  <img src="images/structure-light.png" alt="The tab “Structure”: the folders of a NAS on the left, those of a USB disk on the right. “2023 Norway” is “Old backup/Norway” there, and all 89 files of “2025 Birthday” are only in A.">
</picture>

- **Gray** files are in the same place on both sides, **blue** ones in another place, and **orange** ones are only on this side. If an orange part has a band,
  there is a file with the same name in the same place on the other side, but with another content.
- **The bar of a folder stands for all of its files,** whether there are 5 or 50,000. The number is next to it.
- **Folders that belong together are next to each other,** also if they have other names. hashtrail recognises them by their files. Therefore, the folders of B
  aren't always in the order of the alphabet.
- **Only folders with something to see are open at first.** A folder that was moved with everything in it is one row, however many folders are in it. If a folder has
  very many others in it, you see those with the most differences, and a row such as "24 more folders, all the same". Nothing is left out: click on that row to
  see more. A double-click, or the arrow, opens and closes a folder, on both sides at once.
- **Click on a folder** to read below the picture where its files are. "Compare only these two" compares it with the folder that has most of its files.
  Right-click it for more, e.g. "Can this folder be deleted?".
- With the keyboard: the arrow keys go from folder to folder and to the other side, and Return opens one.

If A is e.g. `nas:Photos`, and B a whole disk with the folder `Backup/Photos`, every file is in another place. Then the page suggests to compare A with that folder.

A file that exists in very many places, such as a licence, has no band, because any of its copies would do. It is still counted, and blue. Like the lists, the picture shows what
the last scans have found. Before you delete a folder, always use "Can this folder be deleted?".

## Adding a folder

Every folder you add gets a name, and is called a *root* from then on: this one folder, with everything in it. The name
doesn't stand for a whole device, so two folders on the same NAS need two names, e.g. `nas-photos` and `nas-docs`. For
finding duplicates that makes no difference: all roots are compared with each other. The dialog says right away if a name
is taken, and suggests a free one. Two boxes to tick appear when they are needed:

- "This is the same folder as …, in a new place": you have added this folder before, but its disk has another name now,
  or you have moved it.
- "Extend … to this whole folder": the folder contains a root, and you want all of it now, e.g. the whole share instead of
  only `Photos`.

Don't tick the first one for a copy of the folder, e.g. a backup of `Photos` on a second disk: that needs a name of its
own. Otherwise, hashtrail would forget the first one. (It warns you if the folder is still in its old place.)

Both ways, the root keeps its name and its history, and only new and changed files are read. (On the command line, both are
`hashtrail scan FOLDER --root NAME --moved`.) If a root is extended, its files get longer paths, also in the history:
`pool:2019/a.jpg` becomes `pool:Photos/2019/a.jpg`.

Are some of the files only in iCloud, or in another cloud, and not on this Mac? Scans leave them alone, unless you tick "Also download files that are only
in the cloud". macOS then downloads all of them, see [what hashtrail doesn't notice](cleaning-up.md#what-hashtrail-doesnt-notice). You can also do that
later: right-click the root, "Download from the cloud and scan…". (If you add several folders at once, there is mostly no dialog, so only that way is left.)

A folder on another machine can be added, too: "Add remote folder…", see [Folders on other machines](other-machines.md).

## Automatic scans

Right-click a root, "Scan automatically": every day, every week, every month, or off (as at the beginning). The column
"Schedule" shows it.

- **While the window is open**, hashtrail looks every minute what is due. What was missed is made up when you open it again.
- **While it is closed**, macOS can do that: click "Also while it is closed…" below the roots (or `hashtrail background
  on`). It then starts hashtrail every hour, or when the Mac wakes up. The line below the roots says when it looked last,
  and what didn't work, e.g. that a NAS could not be reached. If macOS hasn't started it for more than 3 days, it says that, too. On other systems, let cron or the like run
  `hashtrail scan --due`.

What you should know about them:

- **macOS asks for permission**, usually right after you have switched on scans with a closed window: whether "hashtrail"
  (or "Python", if you have installed it with pip) may read your folders. If you don't allow it, they can't be scanned with
  a closed window. See [What macOS asks](installation.md#what-macos-asks).
- **There is one background job, for one catalog:** `~/Library/LaunchAgents/hashtrail.automatic-scans.plist`. If you want to
  get rid of hashtrail, switch it off first.
- **Days on the calendar count:** "every day" means once on each day, no matter who started the scan.
- **A root whose disk isn't connected** is scanned as soon as it is. A machine that can't be reached over SSH is tried again
  after an hour. A scan that failed or was stopped is tried again on the next day. If several are due, the one that was tried
  the longest time ago comes first.
- **If you stop a scan**, the window starts no other one by itself on that day (or until you open it again). If scans also
  run with a closed window, macOS goes on with the others within the next hour.
- **Nobody watches these scans.** So they stop and change nothing if more than half of the files are missing, however few
  there are: another USB stick can have the same name. The window then says what to do.
- **They only keep the Mac awake** while it is plugged in.
- **A Mac waits for a network disk that is gone** as long as it takes, e.g. if a laptop has left home while a share of the
  NAS was mounted. After 20 seconds, hashtrail treats such a disk as not connected, so the other roots are scanned
  nevertheless. If it disappears during a scan with a closed window, that is given up after an hour without progress,
  because nothing else can be scanned meanwhile. In the window, you see that yourself: just close it.
- **They only happen in the catalog that the window was opened with**, not in one that you open with "Open other catalog…",
  e.g. to look at an old copy. (That isn't possible during a scan.)

## In the menu of the Finder

A Mac can show entries for hashtrail when you right-click something in the Finder, under "Quick Actions". Switch them on in the menu "Roots", "Entries in
the menu of the Finder", or with `hashtrail finder on`:

- **Where else is this file?** Every place where it is, or was, under any name.
- **Can this folder be deleted?** The answer of the page "Backup check".
- **Compare folders in hashtrail:** select two folders before. With one, you choose the other one in the window.
- **Add to hashtrail:** scans the folder.

The answer comes in the window that is open, or in a new one. If the entries aren't there, look in System Settings > Keyboard > Keyboard Shortcuts >
Services > Files and Folders. They are four small folders in `~/Library/Services`; `hashtrail finder off` removes them.

## Notifications about problems

If nobody is looking at the window, or if it is closed, a Mac tells you when something is wrong: when a scan failed, when files are damaged (found by
"Verify every file…") or can't be read anymore, and when there was no backup of the catalog for a week, e.g. because its disk isn't connected. The same
problem is told once a week, until it is solved. You can switch that off in the menu "Roots", "Notifications about problems", or with `hashtrail
notifications off`.

macOS shows these notifications in the name of "Script Editor", because hashtrail isn't registered with Apple. If you don't see any, allow them in System
Settings > Notifications > Script Editor. `hashtrail notifications test` shows one.

## Backups of the catalog

Once a day, hashtrail saves a copy of its catalog and its log. The line "Last backup: …", at the bottom left, says when it did that, and turns orange if
it didn't work. Click it to see all backups, to make one now, to go back to one, or to choose a folder on another disk for them, which is better: see
[Backups](catalog-and-logs.md#backups).

## Handy

- **Scan with options:** right-click a root, "Scan with options…", to scan only one folder in it, to read more or fewer files at the same time, or to stop after some
  hours. What was read until then is kept, and the next scan goes on from there: so a big NAS can be read in several nights. (Not if every file is verified: that
  begins from the start each time. Do one folder after the other instead.)
- **Copies that you want:** right-click a root that is a backup, "Backup: copies in here are wanted". Then "Duplicates" and "Similar folders" leave it out, and only
  show what is really too much. "Clean up" doesn't take its copies as a reason to remove a file, unless you name that root. It never changes the answers of the
  "Backup check". (Or: `hashtrail wanted usb on`.)
- **Where is that disk?** Right-click a root, "Note, e.g. where its disk is…", and write "the blue one, in the drawer". It is shown whenever this disk is needed, but
  isn't connected: when you find a file on it, or when copies on it would have to be looked at. (Or: `hashtrail note usb "the blue one, in the drawer"`.)
- **Does your NAS count more files than hashtrail?** Right-click a root, "What was skipped…": how many folders and files, because of which name, and where. "Look at the disk" also counts the files in the
  skipped folders. See [Skipped names](how-it-works.md#skipped-names).
- **A check that takes long** shows for how long it has been running and what it is doing, e.g. "Looking for copies: 12,400 of 38,212 files", or that a disk doesn't
  answer yet. On a slow network disk, that can take minutes. You can go on working on other pages meanwhile, or press "Stop": nothing is changed by that, there is
  just no answer.
- **Thrown away on purpose?** Right-click a file or folder in any list, "Discarded on purpose…", or click that button on the tab "Lost files". Then "Lost files" doesn't
  list it anymore, and no check asks for a copy of it. The menu "Roots", "Discarded on purpose…", shows what was marked, and takes marks back. See
  [Discarded on purpose](cleaning-up.md#discarded-on-purpose).
- In all lists, files and folders are written as `ROOT:PATH`, with the name of the root in bold: so you see at once on which disk they are.
- Right-click a row to see it in the Finder, copy its path, and more. Click on a heading to sort.
- ⌘N adds a folder, ⌘R scans the selected root again, ⇧⌘R scans all, ⌘1–⌘9 and ⌘0 switch between the pages, ⌘B shows the backups of the
  catalog, and ⌘L shows below every page what is being logged right now. (On other systems: Ctrl instead of ⌘.)
- When you look for a file, every word you type has to be in its name or in the names of the folders above it: `norway jpg` finds
  `Photos/Norway/IMG 1.jpg`. With `*` or `?`, a word stands for the whole name: `*.jpg`, `IMG_202?.*`. ⌘F leads to the search field.
- Which files could a scan not read, and why? On the page "History", right-click it: "Show what could not be read".
- Scans can be stopped at any time. The next scan continues from there. (To stop one that runs with a closed window, click
  "Only while it is open".)
