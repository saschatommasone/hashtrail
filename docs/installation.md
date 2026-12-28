# Installing hashtrail

[← README](../README.md)

There are three ways. All of them use the same catalog, so you can change from one to another at any time.

| | For whom | Needs |
|---|---|---|
| [Download the app](#download-the-app) | everybody with a newer Mac | an Apple chip, macOS 15 or newer |
| [Build the app yourself](#build-the-app-yourself) | any Mac, and no warning when you open it | Python 3.11 or newer |
| [With pip](#with-pip) | only the command line, another system, or changing the code | Python 3.11 or newer |

## Download the app

1. Download the `.dmg` file from the [releases](../../../releases), and open it.
2. Drag hashtrail to "Applications", next to it. Please don't open it before that: macOS would run it from a
   temporary place, and scans with a closed window wouldn't be possible.
3. Open hashtrail. macOS says that it couldn't check whether the app is safe. Click "Done".
4. Open System Settings > Privacy & Security, scroll down to the message about hashtrail, and click "Open Anyway".

This is only necessary once for each version. The reason: Apple only checks apps of developers who are registered there,
which costs 99 dollars a year. (What Apple says about it: [Open apps safely on your Mac](https://support.apple.com/102445).)

## Build the app yourself

macOS doesn't warn about an app that was made on the same Mac. You need Python 3.11 or newer, from
[python.org](https://www.python.org/downloads/) or with `brew install python`. The Python that comes with macOS is
too old. Then, in the folder with the code:

```bash
packaging/build_mac_app.sh --install
```

It takes about a minute, and puts hashtrail in "Applications". Without `--install`, the app and a disk image to give
to others are only in the folder `dist/`. Such an app needs at least the version of macOS that it was built on.

## With pip

In the folder with the code:

```bash
python3 -m venv .venv
.venv/bin/pip install '.[gui]'      # without the window, e.g. on a NAS: '.'
.venv/bin/hashtrail gui
```

There are two programs then: `hashtrail` (the command line) and `hashtrail-gui` (the window). To change the code, see
[Development](development.md).

## The command line of the app

The app contains the command line, too. To call it `hashtrail` in the terminal, create a link once:

```bash
sudo mkdir -p /usr/local/bin && sudo ln -s /Applications/hashtrail.app/Contents/MacOS/hashtrail /usr/local/bin/hashtrail
```

## What macOS asks

macOS protects some folders: the desktop, Documents, Downloads, iCloud Drive, and USB and network disks. When hashtrail
wants to read one of them for the first time, macOS asks whether "hashtrail" may do that. (With pip, it is called
"Python", or like the program you started it with, e.g. "Terminal".)

- **You said no, or a folder can't be read:** allow it in System Settings > Privacy & Security > Files and Folders.
  For a whole disk or your whole home folder, "Full Disk Access" is better.
- **A machine in your own network can't be reached over SSH:** allow it under "Local Network", in the same place. (If
  hashtrail says "Permission denied", the machine was reached, but
  [didn't accept your key](other-machines.md#ssh-works-in-the-terminal-but-hashtrail-says-permission-denied).)
- **After an update**, macOS may ask again, because it can't tell that the new app is from the same developer. If a
  folder can't be read although hashtrail is switched on in the settings, remove it from the list there with "–", and
  add it again.

## Updating

Close hashtrail, and replace the app by the new one (or build it again). Your catalog stays. If its format has changed,
hashtrail saves a copy of it first, and then upgrades it. After that, an older version of hashtrail can't open it anymore.

## Getting rid of it

1. If automatic scans also run with a closed window, switch that off first: "Only while it is open", below the roots,
   or `hashtrail background off`. If you have switched on the entries in the menu of the Finder, switch them off, too: in the menu "Roots", or
   `hashtrail finder off`.
2. Move the app to the trash.
3. If you have created the [link for the terminal](#the-command-line-of-the-app), delete it: `sudo rm /usr/local/bin/hashtrail`

The catalog with its history and the log stay in the folder `.hashtrail` in your home folder. hashtrail never deletes them.
If you are sure that you don't need them anymore, delete that folder yourself, and the folder `hashtrail.backups` if you
have chosen another place for the [backups](catalog-and-logs.md#backups). A small file with the size and place of the
window stays, too: `~/Library/Preferences/com.hashtrail.hashtrail.plist`.
