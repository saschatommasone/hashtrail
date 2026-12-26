# Folders on other machines (SSH)

[← README](../README.md)

```bash
hashtrail scan ssh://nas/volume1/photos --root nas-photos
hashtrail scan ssh://me@nas:2222/volume1/photos --remote-python /usr/local/bin/python3
```

In the window: "Add remote folder…".

hashtrail runs `ssh` and sends a small helper program ([`remote/helper.py`](../src/hashtrail/remote/helper.py)) to the other machine's
`python3` (version 3.6 or newer). Nothing gets installed there. The helper lists the folders and hashes the files hashtrail asks for, so
file contents never cross the network: a first scan reads the disks at full local speed, instead of pulling every byte over the network. The
catalog stays on this computer.

- The other machine needs SSH access and `python3`. Anything you set up in `~/.ssh/config` (host aliases, users, ports, keys) is used.
- The window can't type passwords into ssh, so for it the machine needs an SSH key. There, the `ssh://` can be left out:
  `admin@nas/volume1/photos` is enough.
- Roots on another machine are shown as `ssh://HOST/PATH`. A folder belongs to a root only if both are on the same machine.
- hashtrail can't look at the files on another machine while it answers a question. So copies there only count "according to the last scans":
  scan the root again right before you rely on it.
- If you scanned a share as a network disk before (e.g. `/Volumes/pool`), switch that root to SSH with
  `hashtrail scan ssh://nas/... --root pool --moved`. Files whose modification times differ between the two ways of access are read once more;
  their content counts as unchanged.
- If the app can't reach a machine in your own network, but `ssh` in the terminal can: see
  [What macOS asks](installation.md#what-macos-asks).
