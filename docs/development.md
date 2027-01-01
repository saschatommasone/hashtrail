# Development

[← README](../README.md)

## Getting started

```bash
python3 -m venv .venv                                       # Python 3.11 or newer
.venv/bin/pip install -e '.[gui,dev]'                       # -e: changes of the code count right away
export HASHTRAIL_CATALOG=/tmp/hashtrail-dev/catalog.db      # a catalog for trying things out
.venv/bin/hashtrail gui
```

**Don't develop with your real catalog.** A new version may change its format, and then the installed hashtrail can't open it anymore. And if
automatic scans run with a closed window, macOS would run your unfinished code every hour from then on.

The tests don't touch it. They run without a screen:

```bash
.venv/bin/python -m pytest
```

## Rules for changes

People delete folders because of what hashtrail says. So:

- hashtrail never writes to scanned folders, and never deletes a file of the user. The scripts for cleaning up and for copying do, but only the user runs
  them, and they rely on nothing: they compare the files themselves. Whatever happens to the disks before that, no content may get lost.
- When in doubt, a check says "Don't delete".
- History and logs are never deleted or shortened. A backup of them is only deleted if a newer one has everything that is in it.
- Every fixed bug gets a test that fails without the fix.
- Code should be easy to read and to change: small modules, clear names, comments that say why. The simplest way that is correct is the best one.
- Every function has type hints for all of its parameters and its result. Lines have at most 150 characters. If a function does something that its name
  doesn't tell, a docstring says so.
- Paths of files on this computer are `Path` objects. Paths in the catalog are plain text, relative to their root, and `paths.py` has all that is needed for
  them. To ask whether something is there, use `os.path.isdir` and the like if its disk could refuse the answer: up to Python 3.13, `Path.is_dir()` raises an
  error then. And use `os.scandir` to list a folder of the user: it can tell the kind of each entry without asking the disk again.
- The documentation is kept up to date, in plain words. If the window looks different after a change, run
  [`make_screenshots.py`](make_screenshots.py).
- Code, tests, pictures and examples only contain invented names, paths and hashes.
  [`test_nothing_private.py`](../tests/test_nothing_private.py) looks for traces of the person who runs the tests.

## Map of the code

All paths are in [`src/hashtrail/`](../src/hashtrail). Every module begins with a description of what it does.

| Where | What |
|---|---|
| `cli/` | the commands, one module per topic; they only parse options, call the modules below and print |
| `catalog/` | the SQLite file: schema, upgrades and lock, and the basic queries (`roots`, `scans`, `files`, `unreadable`) |
| `catalog/lookalikes.py`, `mounted_disks.py` | are two roots the same folder, reached in two ways? On what kind of disk is a folder? |
| `scan/walker.py` | lists the folders on disk |
| `scan/workers.py` | threads that list folders and read files, and never keep the program from ending |
| `scan/compare.py` | decides per folder what is unchanged, new, changed or gone (no database) |
| `scan/known_files.py` | is this a file that the catalog knows under another name, or does it have to be read? |
| `scan/recorder.py` | stores a scan: look, read, finish; hashing threads, commits, removal safety |
| `scan/progress.py`, `scan/results.py` | how far a scan is, and what came of it |
| `scan/targets.py` | which root a scanned folder belongs to, and what a typed path means |
| `scan/scanner.py` | scanning a folder: on this computer, or over SSH; recording that a folder was deleted |
| `scan/schedule.py` | how often a root is scanned automatically, and whether that is due |
| `background_scans.py`, `launch_agent.py` | scanning with a closed window: what is done every hour, and letting macOS do it |
| `finder_actions.py`, `gui/requests.py` | entries in the menu of the Finder, and the way from there to an open window |
| `notifications.py` | telling the user about problems that nobody would notice otherwise |
| `installation.py` | is this the app or Python, and how can it be started once more? |
| `steps.py` | what a long check is doing right now, for whoever waits for it: `tell` in the analysis, `BusyLine` in the window |
| `silent_disks.py`, `watchdog.py` | disks that don't answer anymore: asking without waiting forever, and noticing that a scan hangs |
| `remote/` | the SSH helper (runs on the other machine) and the connection to it. The scanner on this computer uses two parts of the helper, too, so that both judge alike |
| `analysis/duplicates.py`, `analysis/wasted_space.py` | duplicate files, and the folders with the most of them |
| `analysis/similar_folders.py`, `analysis/comparing.py` | similar folders, and what is different in two folders |
| `analysis/pairing.py`, `analysis/structure.py`, `gui/structure_view.py` | which file and which folder of A is which one in B, what the picture of them shows, and painting it |
| `analysis/disk_risks.py`, `mounted_disks.py` | what exists only on one disk, and which folders are on the same one |
| `analysis/retiring.py` | whether a whole disk can go, with all roots on it |
| `analysis/outside.py` | reading a folder that isn't in the catalog, e.g. a memory card, so that `coverage.py` can check it |
| `analysis/rebuilding.py`, `rebuild_script.py` | bringing back a folder as it was after an earlier scan, and the script for that |
| `analysis/damage.py`, `repair_script.py` | damaged files, and the script that replaces them by intact copies |
| `analysis/skipped.py` | what scans have skipped, and how many files are in the skipped folders |
| `analysis/asked_ahead.py` | on network disks: asks about the next files and copies while the check still works on earlier ones. The check itself stays one file after the other |
| `catalog/discards.py`, `analysis/discarding.py` | what was discarded on purpose: the marks in the catalog, and what a new one would stand for |
| `analysis/heaps.py` | the hint which of two similar folders to clean up: the one that isn't sorted |
| `analysis/coverage.py` | can this folder be deleted? |
| `analysis/cleanup.py`, `cleanup_script.py` | which files of a folder could go because a copy stays, and writing a script for that |
| `analysis/copying.py`, `copy_script.py` | what has to be copied first so that a folder can go, and writing a script for that |
| `shell_scripts.py` | what all scripts have in common: names in quotes, the texts at their beginning, and never replacing another file |
| `analysis/disk_check.py` | looks at the disks right now, for the backup check, for cleaning up, and for the places of a file: are the copies still there, and still the same? |
| `analysis/synced_folders.py` | folders that a cloud keeps the same on several computers, e.g. Dropbox: no copy there lasts if the original is deleted |
| `analysis/touched_files.py` | files that were changed, but have their old size and date, as the containers of encrypted disks |
| `analysis/backup_checks.py` | files without a backup, and lost files |
| `analysis/blind_spots.py` | what the catalog can't know: reasons to doubt an answer |
| `analysis/file_search.py` | finding files by name, size, date or hash |
| `analysis/changes.py`, `analysis/file_history.py` | diff, history and where |
| `export.py`, `importing/manifest.py` | writing and reading lists of hashes (`sha256sum` format) |
| `gui/` | the window; one module per page in `gui/pages/`, see [`gui/__init__.py`](../src/hashtrail/gui/__init__.py) |
| `backups.py`, `restoring.py` | the backups of the catalog and the log: making them, deleting old ones without losing anything, and going back to one |
| `settings.py`, `paths.py`, `timestamps.py` | where hashtrail's own files are; how names and times are written in the catalog |
| `errors.py`, `output.py`, `units.py` | error messages with hints, tables/CSV/JSON, "1.2 GB" and the like |
| `logging_setup.py`, `log_search.py` | structured logging (structlog), and searching the log file |
| `keep_awake.py` | no falling asleep during a scan |

## The most important tests

- [`test_random_changes.py`](../tests/test_random_changes.py) makes random changes to a folder and checks that every scan's state can be read back exactly,
  also if the root is extended or moved, if scans are stopped, and on disks that give the inode numbers of deleted files to new ones.
- [`test_queries.py`](../tests/test_queries.py) checks every query. It makes up whole catalogs, row by row, also with what real folders on one disk never have together: imported
  lists, unknown sizes, unreadable files, recycle bins, scans that were stopped, names that mean something in SQL. Each answer is worked out a second time in plain Python, without SQL. **A new
  query belongs in there.** It also counts the steps of SQLite if one content exists thousands of times.
- [`test_against_brute_force.py`](../tests/test_against_brute_force.py) compares every analysis with a simple and slow calculation from the files themselves,
  after random changes.
- [`test_traps.py`](../tests/test_traps.py) lets something happen after the last scan, at random and full of traps: links are left behind, files change
  places, disks get other names, inode numbers are given to new files. Then it compares every green answer, and every file that could go, with what is
  really on the disks.
- [`test_green_answers.py`](../tests/test_green_answers.py) asks every question, not only whether a folder can go: is there a backup of everything, is anything lost, what if a disk
  dies, are two folders the same, are there damaged files? Before that, files can't be read anymore, are damaged silently, are in caches and clouds, scans are stopped, and disks unplugged.
  If an answer is good, and no doubt is mentioned, it must be true. A new kind of good news belongs in there, too.
- [`test_structure.py`](../tests/test_structure.py) makes up two folders, where the second one is mostly the first one after somebody has tidied up, and clicks at random in the picture of them. Each file must
  be in exactly one row, and every number, band and sentence must be true.
- [`test_skipped.py`](../tests/test_skipped.py) counts the files in random folders: those in the catalog and those that were skipped must be all of them, however the folders are listed.
- [`test_asked_ahead.py`](../tests/test_asked_ahead.py) checks folders in random worlds twice: with one question after the other, and with several at the same time. Both answers must be the same.
- [`test_discards.py`](../tests/test_discards.py) marks and takes back at random what was discarded on purpose. Every content that is gone is either listed as lost, or somebody has marked it.
- [`test_one_moment.py`](../tests/test_one_moment.py) lets another program change the catalog in the middle of an answer. The answer must be about the moment
  before that or after it, never a mixture. Whoever asks the catalog several questions for one answer needs `@about_one_moment` (in `catalog/database.py`).
- [`test_cleanup.py`](../tests/test_cleanup.py) runs the scripts for cleaning up after random changes, in every shell it finds, and checks that every
  content that was on the disks before is still there. No test may use the real Trash.
- [`test_copying.py`](../tests/test_copying.py) does the same with the scripts that copy files: they never change a file, and if the check says after that
  that a folder can go, nothing is lost without it.
- [`test_failing_commands.py`](../tests/test_failing_commands.py) runs all four kinds of scripts, while one of their commands fails at one moment: the disk is full, the computer
  crashes, somebody else has just taken a name. No content may get lost, the script must say what has really happened, and the next run must finish the work. A
  new script, and a new command in one of them, belongs in there.
- [`test_upgrade.py`](../tests/test_upgrade.py) upgrades catalogs of older versions, and compares every row, and the structure of every table, with a new catalog. Every step
  fails once in the middle, and several programs begin at the same time. A new step needs no new test there. But after a release with a
  new format, add its tables (`TABLES`), and never change a step that a release had.
- [`test_backups.py`](../tests/test_backups.py) removes roots, deletes the log, begins new catalogs and goes back to old ones, all at random, and checks
  that whatever was in a backup of the catalog once is always in one of them.

GitHub runs all tests after every push (see [`tests.yml`](../.github/workflows/tests.yml)). The tests of the window are skipped if PyQt6 isn't installed.
They all use the fixture `qt_app`: with a second QApplication, other tests crash now and then (see [`conftest.py`](../tests/conftest.py)).

The tests also run on Linux, and some things are different there: a new file gets the inode number of a deleted one at once, `/Volumes` and `os.chflags`
don't exist, and `sh` is another program. So a test that puts another file in the place of a file makes the new one first, and then replaces the old one.
GitHub's computers are in the time zone UTC.

## The app for the Mac

[`packaging/build_mac_app.sh`](../packaging/build_mac_app.sh) builds it with [PyInstaller](https://pyinstaller.org): `hashtrail.app` contains Python, Qt and
hashtrail, so nothing else has to be installed.

| In `packaging/` | What |
|---|---|
| `build_mac_app.sh` | builds the app and the disk image; `--install` puts the app in "Applications" |
| `hashtrail.spec` | the recipe for PyInstaller: what is in the app, and what macOS shows when it asks for permission |
| `start.py` | what the app starts: the window, or with arguments the command line |
| `licenses.py` | finds the license texts of the other software in the app |
| `icon.svg`, `make_icon.py` | the icon, and the script that turns it into `hashtrail.icns` |

The text of the [license](../LICENSE) is in the app and in the disk image, because the GPL demands that. The app also has a folder `licenses`
(in `Contents/Resources`) with those of Python, Qt and all other packages in it. They are found by themselves, also for a new package. Only a
few small libraries that come with Python, such as OpenSSL, have no text of their own there.

PyInstaller finds modules by itself, but no other files. If hashtrail reads a new file at runtime (as the icons, or the source of the SSH helper), add it to
`datas` in the recipe.

## Releasing a new version

1. Change the version in [`src/hashtrail/__init__.py`](../src/hashtrail/__init__.py), and write in the [changelog](../CHANGELOG.md) what is new: its section
   "Not released yet" gets the number of the version.
2. After a commit, push it, and wait until GitHub has run [the tests](../.github/workflows/tests.yml), also with the oldest Python that hashtrail supports. If
   a job for the Mac was cancelled, GitHub had no Mac free: start it again there.

   ```bash
   git push origin master
   ```

3. Only then, push a tag. (`-s` signs it. Without a key: `-a`.)

   ```bash
   git tag -s v1.2.0 -m "hashtrail 1.2.0" && git push origin v1.2.0
   ```

4. GitHub builds the app on one of its Macs, and prepares a release that only you can see (see [`mac-app.yml`](../.github/workflows/mac-app.yml)).
5. Download the app from there and try it. Then write what is new, and publish the release.

Better don't upload an app that was built on your own Mac: with a Python from Homebrew, it only runs on your version of macOS and newer ones.

## Tested by hand

All automatic tests pass with Python 3.13, 3.14 and 3.15. This was tested beyond them, on a Mac with an Apple chip and macOS 27:

- Real disks (images) with APFS, case-sensitive APFS, HFS+, exFAT and FAT: mounted again, unplugged in the middle of a scan, cloned and damaged. Photos that
  were restored in another order: FAT and exFAT then really give them each other's inode numbers. A root that was extended beyond its disk. A catalog on a
  disk that got full: during a scan, when a root was removed, and when the catalog was upgraded.
- SSH with a real server on the same Mac: odd names, verify, a lost connection, a disk that was unplugged there, extending a root. A key that only an SSH
  agent has (`ssh-agent`, not gpg-agent): refused without `IdentityAgent`, accepted with it.
- 1,700 programs that were killed at random moments, during scans (also with a closed window), upgrades of the catalog, and removals of a root. Ten scans at
  the same time.
- Catalogs made by all older versions (formats 1 to 4), also while such a version was still scanning.
- Automatic scans on 15,000 simulated days, with files that changed, disks that came and went, and scans that were stopped.
- 39,000 random clicks in the window, while files were changing and scans were running, and the random tests above with 3,800 other random numbers.
- 75,000 more random actions in the window while automatic scans were running, another program changed the catalog, other catalogs were opened, and dialogs
  stayed open for a while.
- 120,000 more of them with the pages that are new since version 1.0.0, while other programs were scanning slowly, went back to backups, and renamed, removed
  or extended roots. 1,600 times, a page was compared with a fresh calculation.
- 4,000 simulated users who did what hashtrail told them: they deleted folders after a green answer, and ran the scripts for cleaning up and for copying. No
  content got lost. And 30,000 other small worlds as in `test_traps.py`, until every green answer was true.
- 3,800 more of these users with the features that are new since version 1.1.0: they also emptied memory cards, retired whole disks, rebuilt folders and replaced
  damaged files, while disks came and went. Again, nothing got lost. And 50,000 random actions in the window that prefer the new tabs and dialogs.
- Upgrading 520 catalogs with a random history that the real versions 1.0.0 and 1.1.0 had made, and comparing them with those of the new version, also after more scans. The upgrade
  was killed 63 times, had too little space 61 times, and 1.1.0 went on scanning meanwhile. Nothing got lost. Also going back to a backup of 1.1.0, and a million files.
- Catalogs made by versions 1.0.0 and 1.1.0, with every new command. A real disk image: what is in it counts to the disk that it is on.
- 560 programs that were killed while they made backups, went back to one, scanned, or removed a root, and 87 scripts. Nothing got lost.
- Lists of hashes for files with odd names, made by `shasum` and `sha256sum` of macOS and imported, or exported and checked by `shasum`.
- The page "Logs": 27,000 random actions during scans, while the log file was deleted or damaged, compared with a simple reading of the file. A log with a
  million entries. A scan of 30,000 files that are only in the cloud. (Only macOS can really put a file there, so another mark on the files stood in for it.)
- Backups of the catalog on real exFAT and FAT disks (images): made, looked at, and old ones deleted. (A Mac adds files such as `._catalog.db` there.) A
  scan while that disk was gone. And 200 more random sequences of scans, removed roots, deleted logs, and catalogs that were replaced.
- Scripts for cleaning up: on the same disks (there only in bash), and in bash, dash and zsh after 480 more random changes, and with files whose names
  are commands.
- The questions of the script for cleaning up, in a real terminal: every answer, Ctrl-C and Ctrl-D, in bash, dash and zsh. The disk without a Trash was
  simulated (a stand-in for `trash` that does nothing).
- The scripts that rebuild folders and replace damaged files: killed at random moments in about 100 more random worlds each, and in bash, dash and zsh. No content got
  lost, and every new file had the right one.
- The test with failing commands (`test_failing_commands.py`), which only uses `sh`, also in bash, dash and zsh. And 250 mistakes, planted one by one into the shell code of
  the scripts: what no test notices now is harmless, e.g. a message, or a check that a later line repeats.
- Finding files by name in a catalog with a million files (1 second), and adding up the waste of its folders (2 seconds).
- The app: every page of its window looks the same as with Python, pixel by pixel. Scans, SSH, the background job, and starting it from the disk image and
  through a link. The automatic tests inside of it (apart from those that start Python itself or read the source code), and 30,000 random clicks there,
  without a screen. For version 1.2.0, the tests inside of it again, a catalog of version 1.1.0 that it has opened, and starting it from the disk image.

- All tests on the slow cores of a Mac, with the lowest priority (`taskpolicy -b`), because the computers of GitHub are slow, too.
- All tests on a Mac that behaved like Linux, as far as the tests had noticed the difference on GitHub: new files got the numbers of deleted ones, `/Volumes` and
  `os.chflags` were missing, and `sh` was a shell that starts every command as a program of its own.
- The pages while they wait, without a screen. With an invented slow disk (a library that delays every question to it by 5 to 100 milliseconds), the window never stood still for more
  than 0.03 seconds, and with a million files for 0.13 seconds.
- The tab "Structure": 6,800 more invented pairs of folders as in `test_structure.py`, and 5,300 random clicks, keys and changes while pictures were made in the background. With
  half a million files in each folder, comparing them takes 10 seconds instead of 6, and the window never stood still for more than 0.05 seconds.
- Checking a folder on the same slow disk: 6 to 11 times faster with several questions at the same time. All tests of that check, and 1,100 more random worlds as in `test_green_answers.py`, as if every disk
  was a network disk. For version 1.2.0, 3,000 others.

**Not tested yet:**

- How much faster a folder on a real network disk is checked now (`asked_ahead.py`).
- How much faster a network disk is listed now (`bulk_listing.py`, and several folders at a time). Folders on the Mac's own disk stood in for it. See
  [`measure_listing.py`](measure_listing.py).
- A real NAS, over SSH, as a network disk, or as the place for backups. One that doesn't answer was only simulated.
- Real notifications of macOS. The tests use a stand-in for them.
- The entries in the menu of the Finder itself, and what happens after a click there in the app. Apple's program `automator` was used to run them, with a
  stand-in for hashtrail.
- Real memory cards, and which volumes are on the same disk (`disk_behind`) on a Mac with several disks, or on Linux.
- Downloading real files from iCloud or another cloud (`--download`). Other files stood in for them.
- Moving files to the real Trash with a script for cleaning up, what `trash` does on a real network disk without one, and starting the script with a
  double-click. The tests use a stand-in for the Trash.
- The pages and dialogs of the app that are new since version 1.0.0, on a real screen and by a person.
- Version 1.2.0 with Python 3.11 (3.10 stood in for it, with what it lacks added by a small plugin).
- Automatic scans on several real days in a row, and scans with a closed window that macOS itself has started. (The same command was run the way macOS does
  it: without a terminal, and with an almost empty environment.)
- The questions of macOS about protected folders and the local network.
- Python 3.11 and 3.12, Linux, and Macs with an Intel chip. (GitHub runs the tests with Python 3.11 and on Linux, too: see there.) Windows isn't
  supported.
