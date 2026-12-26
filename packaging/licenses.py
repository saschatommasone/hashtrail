"""Finds the license texts of the software that is in hashtrail.app besides hashtrail itself.

All of it may be passed on, but most licenses demand that their text comes with it.
"""

import re
import sysconfig
from collections.abc import Iterable
from importlib import metadata
from pathlib import Path

# Where a package keeps them, e.g. rich-15.0.0.dist-info/licenses/LICENSE, or mdurl-0.1.2.dist-info/LICENSE.
_LICENSE_FILE = re.compile(
    r"[^/]+\.dist-info/(licenses/(?P<path>.+)|(?P<name>(licen[cs]e|copying|notice|authors)[^/]*))", re.IGNORECASE
)


def license_files(modules: Iterable[str]) -> dict[str, Path]:
    """{place in the app: license text} for Python, and for every package that one of these modules belongs to."""
    files = {"licenses/Python/LICENSE.txt": Path(sysconfig.get_path("stdlib")) / "LICENSE.txt"}
    packages_by_module = metadata.packages_distributions()  # "PyQt6" also belongs to a package with Qt itself
    packages = {package for module in modules for package in packages_by_module.get(module.split(".")[0], ())}
    for package in sorted(packages):
        for file in metadata.files(package) or ():
            match = _LICENSE_FILE.fullmatch(file.as_posix())
            if match:
                files[f"licenses/{package}/{match['path'] or match['name']}"] = Path(file.locate())
    return files
