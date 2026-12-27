"""Entries for files and folders in the menu that the Finder shows after a right-click, e.g. "Where else is this file?".

macOS calls them Quick Actions. Each one is a folder in ~/Library/Services, as the program Automator makes them, with a line
for the shell that starts hashtrail. An open window answers then, or a new one (see gui/requests.py). They are only there if
the user wants them, and hashtrail never touches one that isn't its own.
"""

import plistlib
import shlex
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

import structlog

from hashtrail.errors import HashtrailError
from hashtrail.installation import command_for_window, is_in_temporary_place

SERVICES_FOLDER = Path.home() / "Library" / "Services"
_OWN_IDENTIFIER = "hashtrail.finder."  # how the identifier of an action begins, to recognise one

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class FinderAction:
    """An entry in the menu of the Finder."""

    title: str
    request: str  # what the window is asked to do, see gui/requests.py
    kinds: tuple[str, ...]  # what it can be chosen for, in the words of macOS

    @property
    def folder(self) -> Path:
        return SERVICES_FOLDER / f"{self.title}.workflow"


_FOLDERS = ("public.folder", "public.volume")
ACTIONS = (
    FinderAction("Where else is this file?", "where", ("public.data",)),
    FinderAction("Can this folder be deleted?", "check", _FOLDERS),
    FinderAction("Compare folders in hashtrail", "compare", _FOLDERS),
    FinderAction("Add to hashtrail", "add", _FOLDERS),
)


def is_possible() -> bool:
    return sys.platform == "darwin"


def are_on() -> bool:
    return is_possible() and all(_is_own(action.folder) for action in ACTIONS)


def switch_on(catalog: Path) -> None:
    """Add the entries. They are about this catalog from now on."""
    if is_in_temporary_place():
        raise HashtrailError(
            "Please move hashtrail to the folder “Applications” first, and open it from there. Where it is now, the Finder "
            "wouldn't find it anymore later."
        )
    for action in ACTIONS:
        if action.folder.exists() and not _is_own(action.folder):
            raise HashtrailError(f"There is a Quick Action “{action.title}” already, which isn't from hashtrail. It isn't replaced.")
    try:
        SERVICES_FOLDER.mkdir(parents=True, exist_ok=True)
        for action in ACTIONS:
            _write(action, catalog)
    except OSError as error:
        raise HashtrailError(f"The entries for the Finder can't be written to {SERVICES_FOLDER}: {error.strerror}.") from error
    _tell_macos()
    log.info("finder.switched_on", catalog=str(catalog), folder=str(SERVICES_FOLDER))


def switch_off() -> None:
    """Remove the entries."""
    for action in ACTIONS:
        if _is_own(action.folder):
            shutil.rmtree(action.folder)
    _tell_macos()
    log.info("finder.switched_off")


def update_if_needed() -> None:
    """Write them anew if hashtrail or its Python are somewhere else now. Else, the Finder would not find them."""
    if not are_on() or is_in_temporary_place():
        return
    catalog = _catalog_of(ACTIONS[0])
    if catalog is not None and any(_files_of(action, catalog) != _files_there(action) for action in ACTIONS):
        switch_on(catalog)


def _write(action: FinderAction, catalog: Path) -> None:
    unfinished = SERVICES_FOLDER / f"hashtrail-{uuid.uuid4().hex}.unfinished"
    try:
        for place, content in _files_of(action, catalog).items():
            file = unfinished / place
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)
        if action.folder.exists():
            shutil.rmtree(action.folder)
        unfinished.rename(action.folder)
    finally:
        shutil.rmtree(unfinished, ignore_errors=True)


def _files_there(action: FinderAction) -> dict[str, bytes]:
    return {file.relative_to(action.folder).as_posix(): file.read_bytes() for file in action.folder.rglob("*") if file.is_file()}


def _files_of(action: FinderAction, catalog: Path) -> dict[str, bytes]:
    """What such a folder consists of: {place in it: content}. The keys are those that Apple's own actions have."""
    identifier = _OWN_IDENTIFIER + action.request
    information = {
        "CFBundleDevelopmentRegion": "en_US",
        "CFBundleIdentifier": identifier,
        "CFBundleName": action.title,
        "CFBundleShortVersionString": "1.0",
        "NSServices": [
            {
                "NSMenuItem": {"default": action.title},
                "NSMessage": "runWorkflowAsService",
                "NSRequiredContext": {"NSApplicationIdentifier": "com.apple.finder"},
                "NSSendFileTypes": list(action.kinds),
            }
        ],
        "HashtrailCatalog": str(catalog.absolute()),
    }
    command = [*command_for_window(), "--catalog", str(catalog.absolute()), "gui", "--do", action.request]
    shell_action = {
        "AMAccepts": {"Container": "List", "Optional": True, "Types": ["com.apple.cocoa.string"]},
        "AMActionVersion": "2.0.3",
        "AMApplication": ["Automator"],
        "AMParameterProperties": {name: {} for name in ("COMMAND_STRING", "CheckedForUserDefaultShell", "inputMethod", "shell", "source")},
        "AMProvides": {"Container": "List", "Types": ["com.apple.cocoa.string"]},
        "ActionBundlePath": "/System/Library/Automator/Run Shell Script.action",
        "ActionName": "Run Shell Script",
        "ActionParameters": {
            # In the background: the Finder doesn't have to wait until the window is closed.
            "COMMAND_STRING": f'{shlex.join(command)} "$@" >/dev/null 2>&1 &',
            "CheckedForUserDefaultShell": True,
            "inputMethod": 1,  # the files are arguments, so no name can become a command
            "shell": "/bin/sh",
            "source": "",
        },
        "BundleIdentifier": "com.apple.RunShellScript",
        "CFBundleVersion": "2.0.3",
        "CanShowSelectedItemsWhenRun": False,
        "CanShowWhenRun": True,
        "Category": ["AMCategoryUtilities"],
        "Class Name": "RunShellScriptAction",
        "InputUUID": _fixed_uuid(identifier, "input"),
        "OutputUUID": _fixed_uuid(identifier, "output"),
        "UUID": _fixed_uuid(identifier, "action"),
        "UnlocalizedApplications": ["Automator"],
        "arguments": {},
    }
    workflow = {
        "AMApplicationBuild": "523",
        "AMApplicationVersion": "2.10",
        "AMDocumentVersion": "2",
        "actions": [{"action": shell_action, "isViewVisible": 1}],
        "connectors": {},
        "workflowMetaData": {
            "serviceApplicationBundleID": "com.apple.finder",
            "serviceInputTypeIdentifier": "com.apple.Automator.fileSystemObject",
            "serviceOutputTypeIdentifier": "com.apple.Automator.nothing",
            "serviceProcessesInput": 0,
            "workflowTypeIdentifier": "com.apple.Automator.servicesMenu",
        },
    }
    return {"Contents/Info.plist": plistlib.dumps(information), "Contents/Resources/document.wflow": plistlib.dumps(workflow)}


def _fixed_uuid(identifier: str, part: str) -> str:
    """The same one every time, so that it can be seen whether anything has changed."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{identifier}.{part}")).upper()


def _information_of(folder: Path) -> dict:
    try:
        return plistlib.loads((folder / "Contents/Info.plist").read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}


def _is_own(folder: Path) -> bool:
    return str(_information_of(folder).get("CFBundleIdentifier", "")).startswith(_OWN_IDENTIFIER)


def _catalog_of(action: FinderAction) -> Path | None:
    catalog = _information_of(action.folder).get("HashtrailCatalog")
    return Path(catalog) if catalog else None


def _tell_macos() -> None:
    """Let macOS look at the folder right now. Otherwise, it can take until the next login."""
    try:
        subprocess.run(["/System/Library/CoreServices/pbs", "-update"], capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        log.info("finder.macos_not_told", reason=str(error))
