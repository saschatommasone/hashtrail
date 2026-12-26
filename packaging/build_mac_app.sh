#!/bin/zsh
# Builds hashtrail.app, and a disk image (.dmg) to give it to others. Both are in the folder dist/ then.
#
#   packaging/build_mac_app.sh             build them
#   packaging/build_mac_app.sh --install   also put the app in the folder "Applications"
#
# Needs the internet, and Python 3.11 or newer. It takes the newest one it finds, or the one you name:
#   PYTHON=/path/to/python3 packaging/build_mac_app.sh
# Apart from the app in "Applications", it only writes to the folders build/ and dist/.

set -euo pipefail
cd "${0:A:h}/.."  # the folder of the project

fail() {
  print -u2 -- "$1"
  exit 1
}

is_new_enough() {
  "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null
}

find_python() {
  local candidate candidates=(python3.15 python3.14 python3.13 python3.12 python3.11 python3)
  [[ -n ${PYTHON:-} ]] && candidates=($PYTHON)
  path+=(/opt/homebrew/bin /usr/local/bin)
  for candidate in $candidates; do
    if is_new_enough "$candidate"; then
      print -- "$candidate"
      return
    fi
  done
  fail "hashtrail needs Python 3.11 or newer: https://www.python.org/downloads/ or: brew install python"
}

[[ $(uname) == Darwin ]] || fail "This only works on a Mac."
[[ $# == 0 || $* == --install ]] || fail "Usage: packaging/build_mac_app.sh [--install]"

python=$(find_python)
print "Building with $("$python" --version)…"
"$python" -m venv --clear build/app-venv
build/app-venv/bin/python -m pip install --quiet --disable-pip-version-check '.[gui]' 'pyinstaller>=6.21'
export PYINSTALLER_CONFIG_DIR=$PWD/build/pyinstaller  # its cache. Normally, that is in ~/Library.
build/app-venv/bin/python -m PyInstaller --noconfirm --log-level ERROR \
  --distpath build/app --workpath build/pyinstaller packaging/hashtrail.spec

mkdir -p dist
rm -rf dist/hashtrail.app
mv build/app/hashtrail.app dist/

# The image shows the app next to a link to "Applications", so that it can be dragged there. The license has to be with it.
version=$(plutil -extract CFBundleShortVersionString raw dist/hashtrail.app/Contents/Info.plist)
[[ $(uname -m) == arm64 ]] && chip=apple-silicon || chip=intel
rm -rf build/image
mkdir build/image
cp -R dist/hashtrail.app LICENSE build/image/
ln -s /Applications build/image/Applications
image=dist/hashtrail-$version-$chip.dmg
make_image() {
  # (macOS 27 warns that there is a newer command for this. But older systems don't have that one.)
  hdiutil create -ov -format UDZO -fs HFS+ -volname hashtrail -srcfolder build/image "$image" \
    >/dev/null 2> >(grep -v deprecated >&2)
}
make_image || { sleep 5; make_image; }  # sometimes macOS is still busy with the new files, e.g. checking them
print "Done: dist/hashtrail.app and $image"

if [[ ${1:-} == --install ]]; then
  installed=/Applications/hashtrail.app
  if pgrep -qf "^$installed/"; then
    fail "hashtrail is running, maybe a scan with a closed window. Please close it or wait, then try again."
  fi
  rm -rf "$installed.new"
  cp -R dist/hashtrail.app "$installed.new"  # first the whole copy, so that there is always one that works
  rm -rf "$installed"
  mv "$installed.new" "$installed"
  print "Installed: $installed"
fi
