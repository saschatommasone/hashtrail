"""The command that starts the desktop GUI."""

from enum import Enum
from typing import Annotated, Optional

import typer

from hashtrail import finder_actions
from hashtrail.cli.app import WINDOW, app, catalog_connection
from hashtrail.errors import HashtrailError
from hashtrail.output import say


class WindowAction(str, Enum):
    """What the window can be asked to do at once."""

    where = "where"
    check = "check"
    compare = "compare"
    add = "add"


class Finder(str, Enum):
    """What `hashtrail finder` can be told to do."""

    on = "on"
    off = "off"


@app.command(rich_help_panel=WINDOW)
def gui(
    ctx: typer.Context,
    paths: Annotated[
        Optional[list[str]], typer.Argument(metavar="[PATHS]", help="Files or folders, as if you dropped them onto the window.")
    ] = None,
    do: Annotated[
        Optional[WindowAction],
        typer.Option(
            help="What to do with them. where: where else is this file? check: can this folder be deleted? compare: two folders. "
            "add: scan a folder."
        ),
    ] = None,
) -> None:
    """Do all of this in a window. Needs PyQt6, the optional "gui" dependency.

    With PATHS, a window that is open already does it.
    """
    if do is not None and not paths:
        raise HashtrailError("Say which file or folder that is about.")
    try:
        from hashtrail.gui.requests import OPEN, make_request  # imported here, because PyQt6 is optional
        from hashtrail.gui.app import main as run_gui
    except ModuleNotFoundError as error:
        if error.name and error.name.startswith("PyQt6"):
            # (Not "pip install hashtrail[gui]": nobody has registered that name at PyPI, so it could be anybody's program.)
            raise HashtrailError(
                "The window needs PyQt6, which isn't installed.", "In the folder with the code: pip install '.[gui]'"
            ) from error
        raise
    request = make_request(do.value if do else OPEN, paths) if paths else None
    raise typer.Exit(run_gui(ctx.obj.catalog_path, request))


@app.command(rich_help_panel=WINDOW)
def finder(
    ctx: typer.Context,
    what: Annotated[Optional[Finder], typer.Argument(metavar="[on|off]", help="Add the entries, or remove them.")] = None,
) -> None:
    """Show or change whether the Finder has entries for hashtrail in the menu of files and folders (only on a Mac).

    "Where else is this file?", "Can this folder be deleted?", "Compare folders in hashtrail" and "Add to hashtrail": after a
    right-click, under Quick Actions.
    """
    if not finder_actions.is_possible():
        raise HashtrailError("Only a Mac can do that.")
    if what is Finder.on:
        with catalog_connection(ctx):  # it has to be there
            finder_actions.switch_on(ctx.obj.catalog_path)
    elif what is Finder.off:
        finder_actions.switch_off()
    if finder_actions.are_on():
        titles = ", ".join(f"“{action.title}”" for action in finder_actions.ACTIONS)
        say(f"The Finder has entries for hashtrail. Right-click a file or folder, then Quick Actions: {titles}.")
        if what is Finder.on:
            say("If they aren't there: System Settings > Keyboard > Keyboard Shortcuts > Services > Files and Folders.", style="dim")
    else:
        say("The Finder has no entries for hashtrail. To add them: hashtrail finder on")
