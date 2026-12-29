<img src="packaging/icon.svg" width="110" align="right" alt="">

# hashtrail

**Finds duplicate files and folders on all your disks, and checks whether a folder can be deleted without losing
anything.**

hashtrail reads the folders you choose, on your Mac, on USB disks or on a NAS, and remembers a fingerprint of
every file (its SHA-256 hash) in a catalog. With that, it can answer:

- **What do I have twice?** Duplicate files, and folders that are copies of each other or lie inside another
  one. Also on disks that aren't connected right now.
- **Can I delete this folder?** For every single file in it, hashtrail looks for a copy somewhere else, and checks
  on the disk that this copy is still there.
- **Can I empty this memory card?** The same for a card or a USB stick that isn't in the catalog: its files are read right then.
- **How do I get rid of the duplicates?** hashtrail lists the files of a folder that could go, each with the copy that stays, and writes a script for
  that. You look through it and run it yourself.
- **What is still in the way?** If a folder has to stay because of a few files, hashtrail writes a script that copies them to another folder first.
- **What has no backup?** Files that exist in only one place, and files that got lost everywhere. And what would be gone if a disk, or the whole NAS, died?
- **Where was that file again?** Search all disks by name, size, date or hash, also those in the drawer.
- **Can I get this folder back?** If a folder was deleted, or its disk is broken, hashtrail makes a script that puts it together again from copies on other disks.
- **What has changed?** Every scan is kept: what was new, changed, moved or removed, and every version of a file.
- **Are my files still intact?** hashtrail can read all of them again, and finds those that were damaged without
  being saved (bit rot). It then makes a script that replaces them by intact copies.

It has a window, and a command line that can do the same.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/backup-check-dark.png">
  <img src="docs/images/backup-check-light.png" alt="The page “Backup check”: “Don't delete documents:Letters: 5 of its 43 files can't be found anywhere else.”">
</picture>

**hashtrail never changes or deletes your files.** What to delete is up to you. And everything stays with you:
there is no account and no server, and nothing is sent anywhere. hashtrail only connects to another machine if you
add a folder there (over SSH).

> [!NOTE]
> **Disclaimer.** hashtrail is based on an older tool of mine: a script that listed the hashes of my files, and a C++
> program that compared the folders in these lists. It was extended and improved by
> [Claude Code](https://claude.com/claude-code), the AI coding agent by Anthropic.
>
> It has been tested a lot (see [Status](#status)), but there is no warranty. Keep backups, and read
> [Cleaning up safely](docs/cleaning-up.md) before you delete anything because of an answer.

## Install

**The app for the Mac:** download the `.dmg` file from the [releases](../../releases), open it, and drag hashtrail to
"Applications". It needs a Mac with an Apple chip, and macOS 15 or newer. When you open it for the first time, macOS says that it couldn't
check the app, because hashtrail isn't registered with Apple. Then go to System Settings > Privacy & Security, scroll
down, and click "Open Anyway".

**Or build the app yourself**, for any Mac and without that warning. This needs [Python](https://www.python.org/downloads/)
3.11 or newer, and takes about a minute. In the folder with the code:

```bash
packaging/build_mac_app.sh --install
```

**Only the command line, or another system:** install it [with pip](docs/installation.md#with-pip).

More about all three, updates, and how to get rid of it again: [Installing hashtrail](docs/installation.md).

## First steps

1. Click "Add folder…" and choose a folder, e.g. your photos. hashtrail reads all files in it once. That can take a
   while; later scans only read what is new or changed.
2. Do the same for the other places where your files are: USB disks, shares of a NAS, old backups. Every folder that
   you add gets a name, and is called a *root* from then on.
3. Look at "Similar folders": "all of A is also in B" means that you don't need both. Decide which one you want to keep. If it is B,
   select the pair, and click "Can A be deleted?". If A is the sorted one, and B a big heap such as your downloads,
   [clean up B](docs/cleaning-up.md#a-sorted-folder-and-a-heap) instead.
4. If the answer is green, delete the folder yourself, in the Finder. Never delete both folders of a pair! Then scan
   again. If only some files have to stay, click "Clean up the others…": that makes a
   [script for the rest](docs/cleaning-up.md#many-files-at-once).

The same on the command line:

```bash
hashtrail scan ~/Pictures            # reads everything, creates the root "Pictures"
hashtrail scan /Volumes/usb-disk
hashtrail dirs                       # similar folders
hashtrail dupes                      # duplicate files
hashtrail covered ~/Pictures/old     # can this folder be deleted?
hashtrail cleanup ~/Pictures/old     # if not: which of its files could go?
```

## Documentation

| | |
|---|---|
| [Installing hashtrail](docs/installation.md) | the app, the command line, what macOS asks, updates |
| [The window](docs/window.md) | its pages, adding folders, automatic scans |
| [The command line](docs/command-line.md) | all commands, exit codes for scripts, importing lists of hashes |
| [Cleaning up safely](docs/cleaning-up.md) | removing many duplicates at once, what counts as a copy, what the answers mean, and what hashtrail doesn't notice |
| [Folders on other machines](docs/other-machines.md) | scanning a NAS or a server over SSH |
| [The catalog and the logs](docs/catalog-and-logs.md) | where everything is stored, its automatic backups, searching the logs |
| [How it works](docs/how-it-works.md) | roots, scans, versions, and what keeps your data safe |
| [Development](docs/development.md) | a map of the code, the tests, building and releasing the app |

What is new in each version is in the [changelog](CHANGELOG.md).

## Status

hashtrail is used and tested on a Mac with an Apple chip and macOS 27. More than 1,000 automatic tests check it, among
them random changes to files that are compared with a simple calculation of the right answer. Besides, it was tested
with real disks in five formats, with disks that were unplugged in the middle of a scan, and with programs that were
killed at random moments.

**Not tested yet:** a real NAS, Linux, and automatic scans over many days. The [full list](docs/development.md#tested-by-hand)
is in the documentation. Windows isn't supported.

## Questions, bugs and ideas

Please open an [issue](../../issues). **Don't attach your catalog or your log:** they contain the names of all your
files. If you want to help with the code, see [Contributing](CONTRIBUTING.md).

## License

hashtrail is free software under the [GNU General Public License, version 3](LICENSE). You may use, change and share
it. If you share it, changed or not, its source code has to come with it, under the same license.
