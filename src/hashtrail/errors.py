"""Errors that are shown to the user as a short message instead of a traceback."""


class HashtrailError(Exception):
    """A problem we expected and can explain, such as bad input or an unsafe situation.

    `message` says what is wrong. `command_hint` adds what to do about it on the command
    line; the GUI leaves that out, because it has buttons instead of options.
    """

    def __init__(self, message: str, command_hint: str = ""):
        super().__init__(f"{message} {command_hint}".rstrip())
        self.message = message
