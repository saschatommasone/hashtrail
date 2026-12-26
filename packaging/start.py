"""What hashtrail.app starts: the window. With arguments, it is the command line, as `hashtrail` in the terminal."""

import sys

from hashtrail.cli import run

if __name__ == "__main__":
    if len(sys.argv) == 1:  # opened with a click
        sys.argv.append("gui")
    run()
