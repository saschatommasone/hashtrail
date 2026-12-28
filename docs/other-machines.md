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
  `admin@nas/volume1/photos` is enough. If it doesn't accept yours, see [below](#ssh-works-in-the-terminal-but-hashtrail-says-permission-denied).
- Roots on another machine are shown as `ssh://HOST/PATH`. A folder belongs to a root only if both are on the same machine.
- hashtrail can't look at the files on another machine while it answers a question. So copies there only count "according to the last scans":
  scan the root again right before you rely on it.
- If you scanned a share as a network disk before (e.g. `/Volumes/pool`), switch that root to SSH with
  `hashtrail scan ssh://nas/... --root pool --moved`. Files whose modification times differ between the two ways of access are read once more;
  their content counts as unchanged.
- If the app can't reach a machine in your own network, but `ssh` in the terminal can: see
  [What macOS asks](installation.md#what-macos-asks).

## `ssh` works in the terminal, but hashtrail says "Permission denied"

If `ssh` asks for a password there, the other machine needs your SSH key first. If it doesn't ask, your key probably comes from an SSH agent:
a program that keeps keys for `ssh`, such as gpg-agent. Often, a line such as `export SSH_AUTH_SOCK=…` in `~/.zshrc` says which one. Only
programs that you start in a terminal know this line. The app doesn't, nor do scans with a closed window, so their `ssh` doesn't find your key.

1. Ask the terminal where its agent is:

   ```bash
   echo $SSH_AUTH_SOCK
   ```

   If the answer is empty, or contains `com.apple.launchd` (the agent of macOS itself), the reason is another one.

2. Write this place into the file `~/.ssh/config`, which every `ssh` reads. After `Host` comes the machine's name or IP address, exactly as in
   the address of the root, but without the user and the port:

   ```
   Host nas
       IdentityAgent ~/.gnupg/S.gpg-agent.ssh
   ```

   A place with spaces in it needs quotes: `IdentityAgent "~/some folder/agent.sock"`.

3. Try it the way the app does it, without the line in `~/.zshrc` and without a password:

   ```bash
   env -u SSH_AUTH_SOCK /usr/bin/ssh -o BatchMode=yes me@nas python3 --version
   ```

   If you see a version of Python, scan again. hashtrail doesn't have to be opened again for that.

The agent has to be running, also after a restart of the computer. If only `~/.zshrc` starts it, open a terminal once before the first scan.
It may also ask for the passphrase of your key during a scan.
