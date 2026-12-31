# The command line

[← README](../README.md)

`hashtrail COMMAND --help` explains every option.

```bash
hashtrail scan /Volumes/pool                    # first scan: reads everything, creates the root "pool"
hashtrail scan pool                             # later: only reads what changed
hashtrail scan pool:Photos                      # just one part of it
hashtrail scan --all                            # everything that is connected
hashtrail schedule pool week                    # how often to scan it: day, week, month or off
hashtrail scan --due                            # only what is due, e.g. for a cron job
hashtrail background on                         # a Mac scans what is due, also while the window is closed
hashtrail notifications test                    # ... and tells you about problems. on, off: whether it should
hashtrail scan ssh://nas/volume1/photos         # a folder on another machine
hashtrail scan pool --verify                    # read everything again, find damaged files
hashtrail scan pool --stop-after 6h             # stop then, and go on with the next scan. (--jobs 1: only one file at a time)
hashtrail scan drive --download                 # also files that are only in the cloud: they are downloaded

hashtrail dupes --across-roots --min-size 1MB   # duplicate files
hashtrail dupes --by-folder                     # which folders waste the most space
hashtrail dirs                                  # similar folders
hashtrail compare pool:Photos usb:Photos        # what is different in two folders
hashtrail covered pool:old-backups/2015         # can this folder be deleted?
hashtrail covered /Volumes/CARD                 # the same for a folder that isn't in the catalog, e.g. a memory card
hashtrail cleanup usb:old                       # which of its files could go, because a copy stays elsewhere
hashtrail cleanup usb:old --keep pool -o cleanup.sh   # a script for that, which you run yourself
hashtrail rescue usb:old /Volumes/nas/old -o copy.sh   # a script that copies what exists only there, so that it can go
hashtrail disks                                 # what if a disk dies: how much exists only there?
hashtrail retire usb-disk                       # can this disk go, with all roots on it? And what has to be copied before?
hashtrail unique laptop                         # files without a copy in another root
hashtrail lost                                  # contents that exist nowhere anymore
hashtrail discard usb:Old                       # that was on purpose: nobody has to miss it
hashtrail rebuild usb:Photos                    # the former states of a folder, also of one that is gone
hashtrail rebuild usb:Photos /Volumes/new -o rebuild.sh   # a script that brings it back, from copies on all disks
hashtrail damaged                               # files that a verify has found damaged, and where intact copies are
hashtrail damaged -o repair.sh                  # a script that replaces them by these copies

hashtrail find invoice 2024                      # files by name, on all disks, also on those that aren't connected
hashtrail find '*.mov' --min-size 1GB --until 2020   # or by size and date
hashtrail find letter --gone                    # also files that are gone
hashtrail find 9f86d081                         # or by hash: the first 8 digits of the SHA-256 are enough
hashtrail where ~/Downloads/a.jpg               # every place this content is, or was

hashtrail diff pool                             # what the latest scan changed
hashtrail history pool:Photos/2019/a.jpg        # every version of a file

hashtrail roots                                 # what is in the catalog
hashtrail roots --unreadable                    # files that couldn't be read
hashtrail scans pool                            # every scan of a root
hashtrail excludes pool --add '*.tmp'           # names that scans skip
hashtrail skipped pool --look                   # what was skipped, and how many files that are
hashtrail rename pool nas                       # give a root another name
hashtrail wanted usb on                         # usb is a backup: its copies are no waste, so `dupes` and `dirs` leave them out
hashtrail note usb "the blue one, in the drawer"    # shown whenever this disk is needed, but isn't connected
hashtrail forget pool                           # remove a root from the catalog (not its files; its history is kept)
hashtrail export pool --at 2026-01-31 -o pool-then.sha256   # all hashes, as they were then
hashtrail backup                                # the backups of the catalog and the log
hashtrail backup --folder /Volumes/usb-disk     # keep them on another disk
hashtrail backup --restore last                 # go back to the last one, e.g. if the catalog is damaged
hashtrail backup --restore /Volumes/usb-disk/hashtrail.backups    # the same on a new computer

hashtrail scan old-copy --allow-mass-removal    # you have deleted this whole folder: record that
hashtrail gui                                   # open the window
hashtrail gui --do compare pool-copy pool       # let the window do something: where, check, compare or add
hashtrail finder on                             # entries in the menu that the Finder shows after a right-click
```

A *root* is a folder that you have scanned, with everything in it, under a short name. Files and folders in the catalog are
written as `ROOT:PATH`, e.g. `pool:Photos/2019`, but normal paths work, too. Reports can be printed as a table, or as CSV or
JSON for other programs (`-f csv`, `-f json`). Then they have all rows, unless you give `--limit`, and the answer in words goes to stderr: an empty list alone
doesn't tell whether that is good news.

Ctrl-C stops a scan in good order; everything read so far is kept. `-v` shows everything that is logged (see
[the logs](catalog-and-logs.md#the-logs)). Like `--catalog`, it comes before the command: `hashtrail -v scan pool`.

## Exit codes for scripts

| Command | 0 | 1 | Other |
|---|---|---|---|
| all | done | an error, explained on stderr | 2: wrong options |
| `covered` | every file has a copy that is there right now | a file has no copy, or nothing can be said about it | 3: every file has a copy, but only according to the last scans, or in a root that you have named (`--in`), and that is probably no real copy. Or you have discarded the others on purpose |
| `retire` | everything on the disk is also on others, and was seen there right now | something is only there, or nothing can be said about it | 3: it is on others, but only according to the last scans |
| `compare` | the same files in the same places | there are differences | 3: they seem to be the same, but there is a reason to doubt that ("But: …"), e.g. because both are probably one and the same folder |
| `scan --verify` | every file was read and is unchanged, or was saved normally | a file is damaged, could not be read (also because it is only in the cloud), or disappeared during the scan. Or `--stop-after` has stopped it | 130: stopped with Ctrl-C |
| `scan`, `import` | done, also if some files could not be read (they are listed) | | 130: stopped with Ctrl-C |

`covered X && rm -r X` therefore only deletes X if all copies were seen just now.

## Importing lists of hashes

`hashtrail import` (in the window: the page "Import") reads lists in the format of `sha256sum`, one line per file:

```bash
hashtrail import old-lists/*.sha256 --root nas --prefix /share
```

- `--prefix` is the folder in the lists' paths that is the root's folder. Here, `/share/Photos/a.jpg` becomes `Photos/a.jpg` in
  the root `nas`.
- Each list becomes one scan of the part it covers: the deepest folder that contains all its files. What a newer list of the
  same part doesn't contain anymore is recorded as removed.
- The date of that scan is the modification time of the list.
- Import all lists of a root in one go, so they can be put in the order of their dates.
- An import that stopped in the middle can be repeated with the same lists: those that were imported already are left out.
  (Only the newest of them may be imported once more, which changes nothing.)
- Names that scans skip (see [How it works](how-it-works.md#skipped-names)) are left out here, too.
- Lists have no file sizes. The catalog learns the size of a content as soon as a scan finds a file with the same content.
- Files that are only known from a list don't count as copies: they may be gone. See
  [What counts as a copy](cleaning-up.md#what-counts-as-a-copy).

The older tool that hashtrail is based on wrote a header before the hashes. If a list begins with one, it is used, too:

```
 Fri Jan 30 10:00:00 GMT 2026
 *** Photos ***
 + files: 1234
 + directories: 56
 + size: 500G

<64 hex digits>  /share/Photos/2019/a.jpg
```

- The date, written like `date` does in English, is the date of the scan, in local time. If it is missing or can't be understood,
  the modification time of the list is used, and the import mentions that.
- The title is the share that the list covers. Without a title, it is the deepest folder that contains all files.
- If the list doesn't have as many files as the header says, the import mentions that: maybe it isn't complete.
