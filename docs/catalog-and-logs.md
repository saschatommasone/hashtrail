# The catalog and the logs

[← README](../README.md)

Everything hashtrail knows is in one folder, `.hashtrail` in your home folder. (The Finder hides it, because its name begins with a dot. The
button "Show log file in Finder" on the page "Logs" leads there.)

| File | What it is |
|---|---|
| `catalog.db` | the catalog: the names, sizes and hashes of all files, and every earlier state. A SQLite file. While hashtrail is running, `catalog.db-wal` and `catalog.db-shm` belong to it. |
| `hashtrail.log.jsonl` | the log: what hashtrail has done |
| `catalog.db.lock` | takes care that only one scan or import at a time writes to the catalog. Reading always works. |
| `catalog-….db` | copies of the catalog, see below |
| `hashtrail.backups` | a folder with the [backups](#backups) of the catalog and the log |
| `catalog.db.backups.json` | where the backups are, and when the last one was made |
| `catalog.db.notifications.json` | whether you want notifications, and what you were told already |
| `catalog.db.window` | tells that a window is open, so that a click in the [menu of the Finder](window.md#in-the-menu-of-the-finder) is answered there. Then, there is a file `catalog.db.request.json` for a moment. |
| `hashtrail.background.json` | only for scans with a closed window: when hashtrail looked last, and what didn't work |
| `hashtrail.background-errors.txt` | the same: empty, unless something unexpected happens |

If hashtrail is killed while it saves a copy, a backup or an export, something called `hashtrail-….unfinished` stays there: you can delete it. Next to
the catalog, and among the backups, hashtrail does that itself after a day, together with the next backup.

> [!IMPORTANT]
> The catalog and the log contain the names of all files in the folders you have scanned. Don't give them to anybody, and don't attach them to
> an issue.

Another catalog can be chosen with `--catalog FILE`, with the environment variable `HASHTRAIL_CATALOG`, or in the window with "Open other
catalog…". Its log is next to it. If the file is a symbolic link, the log and all of the above are next to the file it leads to. Keep the
catalog on a local disk, not on a network share.

## Nothing is ever deleted

hashtrail never deletes history or logs. There is no time limit, and nothing gets thinned out:

- Every scan and every version of a file stays in the catalog. Only changes are stored, so that takes little space.
- If you remove a root from the catalog, the whole catalog is copied first, to a file next to it such as
  `catalog-2026-01-31-154933-before-removing-pool.db`. If that isn't possible, nothing is removed. The copy is a catalog like any other: look
  at it with "Open other catalog…", or `hashtrail --catalog FILE scans`.
- Before the format of the catalog changes in a new version of hashtrail, it is copied in the same way.
- Which files could not be read, the catalog only knows for the last scan. For earlier ones, it is in the log.

## Backups

hashtrail makes a backup of the catalog and the log by itself: once a day, if something was scanned or imported since the last one, or if somebody has deleted that. Each one is
a folder with both files, e.g. `hashtrail.backups/2026-01-31-154933`.

**Choose a folder on another disk for them.** At first, they are next to the catalog. That helps if something goes wrong with it, but not if the disk
breaks, and the history can't be rebuilt. (Another volume of the same disk is no other disk.) In the window: click "Last backup: …" below the pages, then "Choose another folder…". On the command line:

```bash
hashtrail backup --folder /Volumes/usb-disk     # from now on, keep them in /Volumes/usb-disk/hashtrail.backups
hashtrail backup                                # list them, and say if something is wrong
hashtrail backup now                            # make one right now
hashtrail backup off                            # don't make any by itself
```

- **They can't be in a folder that you have scanned**, because hashtrail never writes there. If you have scanned a whole disk, choose another one.
- If the disk isn't connected when it is time for a backup, the window says so, and hashtrail tries again later. A scan never fails because of that.
- Every backup is checked before it counts: if the catalog is damaged, no backup is made of it, and the older ones stay. On another disk, it is read
  again after it was written.
- Several computers can use the same folder, e.g. on a NAS. Each gets a subfolder of its own. (Whoever can open that folder can see the names of all
  your files.)

**Which ones are kept:** the 5 newest ones, and the last one of each of the last 3 months. An older one is only deleted if a newer one has everything
that is in it: every scan, every version of a file, and the whole log. hashtrail compares them before. So if you have removed a root, have deleted the
log, or have begun a new catalog, the last backup from before that stays forever. Backups with something of your own in them are left alone, too.
A backup needs about 230 bytes for each file in the catalog, that is 23 MB for 100,000 files, plus the log.

**To look at a backup,** right-click it in the list and choose "Open it to look at it", or: `hashtrail --catalog BACKUP/catalog.db scans`.

**To go back to one,** select it in the list and click "Go back to it…", or: `hashtrail backup --restore 2026-01-31-154933` (or `--restore last`). The
catalog is then as it was at that time. What hashtrail has found out since then is saved first, as one more backup, so you can come back in the same way.
Your files are not touched. Scan again after that, so that the catalog knows how they are now. The log isn't replaced, because the current one says more.

**On a new computer,** or after the disk with the catalog has broken, hashtrail doesn't know where the backups are. Say it with the whole path, before the
first scan: `hashtrail backup --restore /Volumes/usb-disk/hashtrail.backups` takes the newest one in there. (Or give the path of a single backup.) Then
choose the folder for the backups again.

**If the catalog is damaged, or was deleted,** hashtrail offers the newest backup when you open the window. A damaged catalog isn't thrown away: it stays
next to the new one, as `catalog-…-damaged.db`.

To copy the catalog yourself, use `sqlite3 ~/.hashtrail/catalog.db ".backup copy.db"`. That works at any time, also during a scan. Don't just copy the
file while hashtrail is running, or if there is a `catalog.db-wal` next to it: that holds changes which aren't in `catalog.db` yet.

If the catalog was lost, the window offers the newest backup when it is opened, and the command line mentions it, as long as nothing was scanned in a new one.
If you have begun a new one by mistake: the backups of the old one are still in the list, with the name of their folder.

If the catalog is damaged, hashtrail says so and stops. If the disk with the catalog is full, a scan stops, too; what it stored before stays.

## The logs

hashtrail logs every scan with its numbers, every file that could not be read, changes of roots, exports and errors.

**The page "Logs"** shows the newest 2,000 entries, and searches the whole file while you type (⌘F leads to the search field):

- Words can be anywhere in an entry, in any order: `IMG_0042`, `permission denied`, `2026-01-31 15:1`.
- `error` finds everything that went wrong, whatever it is called there. Together with `scan_id=12`: what went wrong in that scan.
- `FIELD=VALUE` looks at one field: `scan_id=12`, `path=2019`, `reason=cloud`. (Every scan has a number of its own. It isn't used again if the
  root is removed.)
- The two lists next to it show only problems, scans, files or roots, and only one root.
- Select an entry to see all of it. With a right-click, you find similar ones, or copy it as JSON. At the end of a scan
  (`scan.finished`), it also shows what could not be read, if there is anything.
- New entries appear by themselves, so you can follow a scan. (Not while you have scrolled down.)

**For other programs**, every entry is one line: a JSON object with the name of the event and its fields.

```json
{"event": "scan.finished", "root": "pool", "scan_id": 7, "added": 12, "modified": 1, "removed": 3, "files_hashed": 13, "bytes_hashed": 52428800, "level": "info", "timestamp": "2026-01-31T16:06:01Z"}
```

```bash
jq 'select(.event == "path.unreadable") | .path' ~/.hashtrail/hashtrail.log.jsonl
```

The end of a scan says how many files and folders could not be read (`unreadable`), and how many files are `only_in_cloud`. Each of them has an
entry `path.unreadable` with the reason. (Older versions called the first number `errors`, and at first counted files that are only in the cloud
there, too.)

The terminal only shows warnings. `hashtrail -v COMMAND` shows everything there, and adds one event per added, changed and removed file.

**The log is never split or shortened.** That isn't necessary: an entry has about 300 bytes, so even 1,000 files that could not be read, every
day, make only 110 MB a year. The page "Logs" shows the newest entries at once, however big the file is, and searches a million entries in about
6 seconds. If the file disappears, a new one is begun with the next event.
