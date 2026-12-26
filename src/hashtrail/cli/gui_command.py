"""The command that starts the desktop GUI."""

import typer

from hashtrail.cli.app import WINDOW, app
from hashtrail.errors import HashtrailError


@app.command(rich_help_panel=WINDOW)
def gui(ctx: typer.Context) -> None:
    """Do all of this in a window. Needs PyQt6, the optional "gui" dependency."""
    try:
        from hashtrail.gui.app import main as run_gui  # imported here, because PyQt6 is optional
    except ModuleNotFoundError as error:
        if error.name and error.name.startswith("PyQt6"):
            # (Not "pip install hashtrail[gui]": nobody has registered that name at PyPI, so it could be anybody's program.)
            raise HashtrailError(
                "The window needs PyQt6, which isn't installed.", "In the folder with the code: pip install '.[gui]'"
            ) from error
        raise
    raise typer.Exit(run_gui(ctx.obj.catalog_path))
