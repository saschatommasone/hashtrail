# Changelog

## Not released yet

- **Find files by hash:** the search on the page "Find a file" (and `hashtrail find`) also takes a SHA-256, together with other words or alone. The first 8 digits are enough, also for "Where
  else is this file?" and `hashtrail where`, which needed the whole one before. With a right-click, you copy the hash of a file. `hashtrail find -f json` has it, too.
- **Discarded on purpose:** say once that you have thrown away a file, a folder or a content (by its hash), and "Lost files" doesn't list it anymore. Right-click it in any list, or `hashtrail discard`.
  hashtrail recognises the contents wherever they turn up again, under any name, and no check asks for a copy of them. What still exists somewhere else isn't marked, because you may want that
  copy. A mark can be taken back. See [Discarded on purpose](docs/cleaning-up.md#discarded-on-purpose). (The catalog gets a new format for that. A copy of it is saved before, as always.)
- **You can see that a page is still working.** With a slow network disk or many files, "Similar folders", "Compare folders", the "Backup check" and others only said "Searching…" or "Checking…",
  sometimes for minutes, as if the window was frozen. Now something moves, and you see for how long it has been running and what it is doing, e.g. "Looking for copies: 12,400 of 38,212 files", or
  which disk doesn't answer yet. "Stop" ends it at once. And with very many files, the window doesn't stand still anymore for a moment when the answer arrives.
- **"Can I delete a folder?" is several times faster on network disks,** and so are "Copy these first…" and "Retire this disk…". Every file and every copy is still looked at, but now 8 at the same time, and
  not one after the other.
- **Network disks are listed faster:** several folders at the same time, and on a Mac, the details of all files in a folder at once. That shortens the first step of
  every scan ("Looking for changes"). How much depends on the NAS.
- **Scan with options…** in the menu of a root: only a folder in it, more or fewer files at the same time, and stop after some hours. The next scan goes on from
  there, so a big NAS can be read in several nights. (On the command line: `hashtrail scan nas --stop-after 6h`.)
- **Scans read files that may be duplicates first:** those whose size occurs more than once. During the first scan of a big, slow disk, the page "Duplicates" is
  complete long before the scan ends.
- **Retire a disk:** "Retire this disk…" on the tab "If a disk dies" (or `hashtrail retire`) checks all roots on a disk, makes scripts that copy what is only
  there, and then removes its roots from the catalog. See [Retiring a disk](docs/cleaning-up.md#retiring-a-disk). `hashtrail rescue --without ROOT` ignores copies
  in a root.
- **When was a disk last verified?** The page "Roots" (and `hashtrail roots`) shows it in the column "Verified", the "Backup check" says it about the copies, and
  "Damaged files" about all roots. The column "Only in cloud" only appears if there are such files.
- **Wanted copies:** mark a root as a backup (right-click it, or `hashtrail wanted usb on`), and "Duplicates" and "Similar folders" only show what is really too
  much. "Clean up" doesn't remove a file just because the backup has a copy, unless you say so. What the "Backup check" says doesn't change.
- **Notes about disks:** right-click a root, "Note, e.g. where its disk is…" (or `hashtrail note`). The note is shown whenever that disk is needed, but isn't
  connected, e.g. if you find a file on it. (The catalog gets a new format for that. A copy of it is saved before, as always.)
- **What if a disk dies?** The new tab "If a disk dies" on the page "Backup check" (or `hashtrail disks`) says for each disk, and each NAS, how much exists only
  there. A copy in another root on the same disk doesn't count. See [What if a disk dies?](docs/cleaning-up.md#what-if-a-disk-dies).
- **Can I empty this memory card?** "Can I delete a folder?" (and `hashtrail covered`) works for folders that aren't in the catalog, too. Their files are read right
  then, and nothing of that is stored. Before, you had to add every card first. "Copy these first…" and `hashtrail rescue` work there as well. See
  [Can I empty this memory card?](docs/cleaning-up.md#can-i-empty-this-memory-card).
- **Bring back a folder that is gone,** or as it was after an earlier scan: "Rebuild a folder…" on the page "Backup check", "Lost files" (or
  `hashtrail rebuild`) finds copies of its files on all disks, under any name, and makes a script that puts the folder together again. See
  [Bringing back a folder that is gone](docs/cleaning-up.md#bringing-back-a-folder-that-is-gone).
- **Replace damaged files:** the page "Backup check" has a new tab "Damaged files" (or `hashtrail damaged`). It lists the files that a verify has found damaged,
  also long after that, and makes a script that replaces them by intact copies. The damaged ones are kept under another name. See
  [Replacing damaged files](docs/cleaning-up.md#replacing-damaged-files).
- A verify doesn't say anymore that a file is damaged if it has its old content again, e.g. because you have replaced it by an intact copy.
- When you add a folder on this Mac, you can tick "Also download files that are only in the cloud". Before, that was only possible in the menu of the root,
  after a first scan. Without the tick, scans still leave these files alone.
- The page "Duplicates" says how many empty files it doesn't count. Before, a folder with 15 files and its copy had only 14 "contents that exist more than
  once" if one of the files was empty, and nothing said why.
- If another machine doesn't accept your SSH key although `ssh` works in the terminal, the message says why that can be: the key comes from an SSH agent
  that only the terminal knows, such as gpg-agent. Before, it only said that `ssh` has to work in a terminal. See
  [what to do then](docs/other-machines.md#ssh-works-in-the-terminal-but-hashtrail-says-permission-denied).
- The page "Compare folders" shows "Only in A", "Only in B", "Different" and "In another place" as tabs, each with the number of files. Before, they were
  hidden in a list next to "Show".
- "Only in A" also shows files whose name is in B, too, but whose content isn't, e.g. two photos that a camera has called `IMG_0001.JPG`. Before, they were only
  "different", so this list could be empty, as if A had nothing of its own. The answer above it was right. The same goes for B, and for
  `hashtrail compare --only a` and `--only b`.
- **Which of two similar folders to clean up?** If one of them is sorted, and the other one is a heap such as a folder with downloads, the page "Similar folders"
  says so now, and "Clean up B…" leads to the page that does it. Before, the page said that A could be deleted if all of it is also in B, even if A was the
  sorted one. `hashtrail dirs` says it, too. See [A sorted folder and a heap](docs/cleaning-up.md#a-sorted-folder-and-a-heap).
- In the lists of the window, the name of the root is bold now, e.g. **nas**:Photos/2024. If a path is too long, only the part after the name is shortened.
- If you open a backup of the catalog to look at it, but its disk isn't connected anymore, the window says so. Before, it made an empty catalog in that place, as if
  there was nothing in the backup.
- **Cleaning up a disk without a Trash,** as many network disks are: the script notices that at the first file, and asks whether to delete the files for good, skip
  this one, or stop. Before, it compared all files, which can take hours, only to leave each of them alone. And after a double-click, there was no way to tell
  it to delete them. Scripts that you have saved before don't know that: save them again, or run them with `--delete`.
- Ctrl-C ends the scripts of hashtrail at once while they ask something. Before, a Mac first waited for Enter.
- If a network disk doesn't answer anymore while a file is read, pressing Ctrl-C twice ends a scan right away. Before, it had to be pressed a third time.
- **A file that can't be read anymore doesn't count as a copy.** That was only true until the next ordinary scan: it doesn't read unchanged files, so it forgot
  what a verify had found out. After that, "Can I delete a folder?" could be green because of a copy that nobody can read. Now every scan tries these files again.
- **A file that can't be read anymore** is also remembered if its folder is moved or renamed. Before, the next scan recognised it by its number, didn't read it, and it counted as a good
  copy again.
- **A damaged file stays damaged if it is moved,** and so is a copy of it. Before, renaming its folder was enough, and "Damaged files" said "No damaged files are known", in green, even
  after another verify.
- "Similar folders" and `hashtrail dirs` say if one of the two folders is only known from an imported list. Before, "all of A is also in B" sounded as if A could go.
- "Retire this disk…" notices a root with nothing but files that scans skip because of your own patterns. Before, it counted as empty.
- "Lost files" also mentions what is only left in a recycle bin or a cache if the original is still there, but can't be read anymore. And "Damaged files" says that nobody has verified files
  that scans skip because of your own patterns.
- "Copy these first…" gives an answer again if there is a file in the target folder that can't be read. Before, there was only an error.
- The lists of files without a backup, of lost files and so on are now about the same moment as the doubts that are mentioned with them. If a scan got to its end right in between, the list
  was from before that, but the hint that this scan isn't complete was gone.
- Before you delete an old home folder, "Can I delete a folder?" says if the catalog of another hashtrail is in it. Scans skip that, so before, nobody was told. The same goes for files in
  `lost+found`, where Linux puts what it has found after a crash.
- **Copies that are really on the disk:** after "Copy these first…", hashtrail advises to eject the disk with the copies and connect it again before the next scan. Else, the system answers
  from its memory, and nobody notices if the disk hasn't stored them well. And all scripts wait until everything is written.
- If only a folder of a root was scanned, the result says so: "nas:Photos is scanned", and not "nas is scanned".
- **Placeholders aren't files:** before macOS 14, iCloud Drive left small hidden files such as `.photo.jpg.icloud` for what was only in the cloud. A copy of the placeholder on a NAS
  seemed to be a copy of the photo. Now they count as "only in the cloud", and so do those of Nextcloud. And a `.gdoc` of Google Drive or a `.paper` of Dropbox is only a link to a
  document: "Can I delete a folder?" says that the document would be gone, too, although there is a copy of the link.
- **Dropbox, iCloud Drive and other clouds:** if the same folder of a cloud was scanned on two computers, each file seemed to have a copy on the other one. But as soon as it is deleted on
  one of them, the cloud deletes it on the other one, too. Now "Can I delete a folder?" isn't green then, "Clean up" leaves such files alone, and "Where else is this file?" says it.
- **Two folders that only have each other:** "Can I delete a folder?" was green for the first one, and for the second one, too. Whoever deleted both had lost everything. Now each
  answer says in which folder the copies are, and that they have to stay. The window also remembers what it has said, and answers "Either … can go or …, but not both". The same goes
  for "Retire this disk…".
- **Automatic scans while hashtrail is closed:** if macOS hasn't started them for more than 3 days, e.g. because hashtrail was moved, the page "Roots" and `hashtrail background` say so. Before,
  there was only the date of the last look.
- **Backups of the catalog:** if somebody has deleted them, hashtrail makes a new one the next day. Before, it waited until something new was scanned, and the window went on saying
  "Last backup: …", although there was none. And it also says that they are on the same disk as the catalog if that disk has several volumes, or if both are on one NAS.
- "Where else is this file?" was green even if the only place was the file itself. Now it says that the content is in only 1 place, and is only green if there are two.
- In the window, good answers of "Can I delete a folder?", "Where else is this file?" and "Retire this disk…" are replaced after 10 minutes. Before, they stayed green for days, although
  somebody could have deleted the copies since.
- "Can I delete a folder?" says if the copies were read only once, a long time ago.
- **CSV and JSON have all rows now.** Before, most commands wrote only the first 50 or 100, and nothing said so: a script that counted the files without a backup never got more than
  100. With `--limit`, you still get fewer. `covered`, `rescue`, `retire`, `rebuild`, `damaged` and `cleanup` also say their answer in words then, on stderr: an empty
  list can also mean that nothing is known about a folder.
- `hashtrail compare` ends with exit code 3 if two folders seem to be the same, but there is a reason to doubt that, e.g. because both are probably one and the same folder, reached in
  two ways. Before, it was 0, as if one of them could go.
- **Files without backup:** it was good news even if the only copy was on the same disk, or in a root that nobody has scanned for years. Now it says how many files that is about. "Lost files",
  "Duplicates", "Similar folders", "Compare folders" and "If a disk dies" also mention scans that are older than 90 days. "If a disk dies" shows when each disk was scanned.
- **Files that were changed, but have their old date:** a few programs do that, above all VeraCrypt with the containers of encrypted disks. No normal scan notices it, so a copy that
  is a year old still counted as a copy. "Can I delete a folder?" and "Where else is this file?" now read files once more that were touched since hashtrail has read them.
- Old files of a Mac can seem to be empty, although everything is in them, only in the resource fork, e.g. fonts and clippings of Mac OS 9. A folder with such files isn't
  safe to delete anymore: before, empty files didn't count at all.
- **A verify that is stopped tells you which damaged files it has found so far.** Before, nobody heard of them, because the next verify doesn't report them again. (They were only
  on the tab "Damaged files".) It also doesn't claim anymore that the next one goes on from there: a verify always begins from the start. To verify a big NAS on several days,
  do one folder after the other ("Scan with options…"): the column "Verified" counts that now. `hashtrail scan --verify --stop-after` ends with exit code 1 if the time was up.
- **"Damaged files" is only green if somebody has looked:** not if a root was never verified, or if its last verify was more than a year ago. It also mentions files that
  can't be read (anymore): a disk that fails mostly begins with that. And the page "Roots" shows in the column "State" if there are damaged files, not only when the
  root was verified.
- "Compare folders", "Similar folders", "Duplicates" by folder and "If a disk dies" say so if files could not be read, or if scans skip names that you have chosen:
  nobody knows whether these are also somewhere else. Before, two folders could be "the same" in green, although a file that scans skip was only in one of them.
- **"Lost files" lists what a damaged file contained,** if no intact copy is left. Before, that only counted as "changed", so the answer could be "Nothing is lost" although a
  verify had found the damage. It also says if old contents of changed files are gone, and if something is only left in a recycle bin.
- **More places where a copy doesn't last:** the recycle bins of Linux, Samba (e.g. TrueNAS), Unraid and others, more kinds of snapshots, the former versions that Syncthing
  and Nextcloud keep for a while, caches, and backups of Time Machine, which deletes the oldest ones by itself. Before, a folder could seem safe to delete because of a
  copy in there. "Where else is this file?" says so, too.
- "Copy these first…" (and `hashtrail rescue`) said "Nothing has to be copied" in green, although there were new or unreadable files in the folder, or some with a
  line break in the name: only a remark below mentioned them. Now the answer is "Don't delete … yet". It also notices if both folders are on two volumes of
  one disk, or on two shares of one NAS.
- **"With copies in ROOT" warns you, too,** if that root looks like the same folder, only reached in another way (e.g. a disk that has another name now), or only comes
  from an imported list. These copies count because you have named the root. But before, nothing said why they are probably none, and "Files without backup" was
  green. The same goes for `hashtrail covered --in` and `hashtrail unique --other`.
- If a network disk lists a file, but can't open it, hashtrail says what that mostly means: an umlaut in its name was written in another way by another program.
  Such a file counts as unreadable, so a folder with it is never safe to delete.
- If there are too many differences to list all of them, there are some of each kind. Before, thousands of files that are only in A hid everything else. The
  same goes for `hashtrail compare`, which lists 200.

## 1.1.0

- **Clean up many duplicates at once:** the new page "Clean up" (and `hashtrail cleanup FOLDER`) lists the files of a folder that could go, each with the
  copy that stays, and writes a script that you look through and run yourself. hashtrail still deletes nothing. The script compares each file with its
  copy, byte by byte, right before it moves it to the Trash. See [Many files at once](docs/cleaning-up.md#many-files-at-once).
- **Files that are only in the cloud** can be downloaded by a scan now, if you want that: `hashtrail scan FOLDER --download`, or "Download from the cloud
  and scan…" in the menu of a root. Normal scans still leave them alone.
- **In the menu of the Finder:** "Where else is this file?", "Can this folder be deleted?", "Compare folders in hashtrail" and "Add to hashtrail", after a
  right-click on a file or folder. See [In the menu of the Finder](docs/window.md#in-the-menu-of-the-finder).
- **Go back to a backup of the catalog** in the window ("Go back to it…" in the list of backups), or with `hashtrail backup --restore`. What is in the
  catalog now is saved before. If the catalog is damaged or gone, the window offers the newest backup when it is opened. On a new computer, give the
  command the path of the backups.
- **Notifications:** a Mac tells you if a scan fails, if files are damaged or can't be read anymore, and if there was no backup of the catalog for a week. Only
  if you aren't looking at the window, and not again and again. See [Notifications about problems](docs/window.md#notifications-about-problems).
- **Compare two folders:** the new page "Compare folders" (and `hashtrail compare FOLDER_A FOLDER_B`) lists what is only in one of them, what is
  different, and what is in another place. The disks don't have to be connected. If both could be one folder that is reached in two ways, it warns you:
  these are no copies.
- **Which folders waste the most space?** The page "Duplicates" can show that now ("by folder", or `hashtrail dupes --by-folder`), so you know where to
  begin cleaning up.
- **Copy the last few files first:** if a folder can't be deleted because of some files that exist nowhere else, "Copy these first…" on the page "Backup
  check" (or `hashtrail rescue FOLDER OTHER_FOLDER`) makes a script that copies them. It never replaces a file, and compares each copy byte by byte. See
  [When a few files have to be copied first](docs/cleaning-up.md#when-a-few-files-have-to-be-copied-first).
- **Find files by name, size or date** on all disks, also on those that aren't connected, and files that are gone: on the page "Find a file", or with
  `hashtrail find`.
- **Automatic backups** of the catalog and the log: once a day, after a scan or an import. Best choose a folder on another disk for them
  (`hashtrail backup --folder FOLDER`, or click "Last backup: …" in the window). Old backups are deleted, but only if a newer one has everything that is
  in them. See [Backups](docs/catalog-and-logs.md#backups).
- **The check of a folder** ("Can this folder be deleted?") says no if the catalog of hashtrail itself is in it, e.g. for the home folder. Before, it didn't
  mention that the catalog and its backups would be deleted, too.
- What a scan could not read is easier to find in the log: the word "error" finds it now, and a right-click on a scan (on the pages "History" and
  "Logs") leads right to it. Before, the log said `errors=3` at the end of a scan, but the entries of these files had another name, and thousands of
  files that are only in the cloud could hide them. The number is called `unreadable` in the log now, like the entries.

Fixed:

- If you said that a root is in another folder now, and that was the wrong one, hashtrail left the root where it was, but noted what it could not read in the
  wrong folder. Files of the root with the same names didn't count as copies anymore, until the next scan.
- "Show in Finder", or a double-click on a file, showed a file on this Mac if the one that was meant is on another machine and has the same path there, as on
  two Macs of the same person. Now, hashtrail says where the file is.
- A file in a recycle bin or in a snapshot doesn't count as a copy anymore, when you check a folder or look for files without a backup. That was only possible
  if you had scanned a recycle bin itself, or without the usual exceptions.
- "Every place and version of this file" (`hashtrail where`) counted one file as two places if it can be reached in two ways, e.g. through a link that was
  left where a folder was, or because a share is connected twice. So it seemed that one of them can be deleted.
- "Duplicates" and "Similar folders" (`hashtrail dupes` and `dirs`) warn you if two roots look like one and the same folder, e.g. a share that is connected
  twice, or a folder that was moved and has left a link in its old place. Before, only the first scan of the second one said so, and after that, everything
  in there looked like a copy that can go.
- If files were moved, and then only their new folder was scanned, or if the scan was stopped, the catalog had them in both places. So they looked like
  duplicates, although each of them exists only once. Now, a scan looks right away whether such a file is still in its old place. (What is in the catalog
  twice because of that disappears with the next scan of the whole root.) "Duplicates" also recognises files that were moved to another root on the same
  disk, if only that one was scanned since, and "Similar folders" mentions them.
- If something else has scanned a root while the window was open, e.g. a scan in the Terminal or in the background, the window sometimes went on showing what
  was in the catalog in the middle of that scan. Now it always notices the end of such a scan within a minute, and also if a root was changed.
- If a scan stored something in the very moment of an answer, that could be a mixture of what was in the catalog before and after that. Now, every answer is
  about one moment.
- An address such as `ssh://@-…/photos` was taken for an option of the program `ssh`.
- Folders whose path isn't valid UTF-8, as on some old disks and NAS boxes, led to an unexpected error. If they are below a scanned folder, they can be scanned
  on their own now, too. Only the folder of a root itself can't have such a path, and hashtrail explains that.
- If the file `catalog.db` is a symbolic link, the log is next to the file it leads to from now on, like everything else that belongs to the catalog. The log
  so far is copied there.
- The check of a folder on a cloned disk took very long: 20 minutes for 100,000 files. It asked macOS about its disks again for each file.

## 1.0.0

The first version.

- Scans folders on the Mac, on disks, on network shares, and on other machines over SSH. Scanning again only reads new and changed files, and every earlier
  state is kept.
- Finds duplicate files and similar folders.
- Checks whether a folder can be deleted, which files have no backup, and which got lost.
- Verifies files, to find damaged ones.
- Shows the history of scans and of single files.
- Automatic scans every day, week or month, on a Mac also while the window is closed.
- A window, a command line, and an app for the Mac.
- Searchable, structured logs.
- Imports and exports lists in the format of `sha256sum`.
