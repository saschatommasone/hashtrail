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
| `hashtrail.background.json` | only for scans with a closed window: when hashtrail looked last, and what didn't work |
| `hashtrail.background-errors.txt` | the same: empty, unless something unexpected happens |

If hashtrail is killed while it saves a copy or an export, a file `hashtrail-….unfinished` stays there: you can delete it.

> [!IMPORTANT]
> The catalog and the log contain the names of all files in the folders you have scanned. Don't give them to anybody, and don't attach them to
> an issue.

Another catalog can be chosen with `--catalog FILE`, with the environment variable `HASHTRAIL_CATALOG`, or in the window with "Open other
catalog…". Its log is next to it. Keep the catalog on a local disk, not on a network share.

## Nothing is ever deleted

hashtrail never deletes history or logs. There is no time limit, and nothing gets thinned out:

- Every scan and every version of a file stays in the catalog. Only changes are stored, so that takes little space.
- If you remove a root from the catalog, the whole catalog is copied first, to a file next to it such as
  `catalog-2026-01-31-154933-before-removing-pool.db`. If that isn't possible, nothing is removed. The copy is a catalog like any other: look
  at it with "Open other catalog…", or `hashtrail --catalog FILE scans`.
- Before the format of the catalog changes in a new version of hashtrail, it is copied in the same way.
- Which files could not be read, the catalog only knows for the last scan. For earlier ones, it is in the log.

## Backing it up

A disk can break, and the history can't be rebuilt. So back up both files from time to time:

```bash
sqlite3 ~/.hashtrail/catalog.db ".backup catalog-backup.db"
cp ~/.hashtrail/hashtrail.log.jsonl log-backup.jsonl
```

That works at any time, also during a scan. Don't just copy `catalog.db` like the log while hashtrail is running, or if there is a
`catalog.db-wal` next to it: that holds changes which aren't in `catalog.db` yet.

**To go back to a copy**, close hashtrail (and if scans also run with a closed window: `hashtrail background off`, as one may be running right
now). Move `catalog.db` together with `catalog.db-wal` and `catalog.db-shm` (if they are there) to another folder, and put the copy in its place.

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
