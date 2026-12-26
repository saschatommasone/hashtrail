# The recipe for hashtrail.app, for PyInstaller. build_mac_app.sh uses it.
# (PyInstaller runs this file as Python code, and brings names such as Analysis and SPECPATH.)

import platform
import re
import runpy
from pathlib import Path

packaging = Path(SPECPATH)
source = packaging.parent / "src"
version = re.search(r'__version__ = "(.+?)"', (source / "hashtrail/__init__.py").read_text()).group(1)

# It contains parts of the system it was built on, so it is not promised to run on an older one.
oldest_macos = platform.mac_ver()[0].split(".")[0] + ".0"

# macOS shows this when it asks whether hashtrail may read a folder.
why_folders = "hashtrail reads the folders that you add, to compare their files. It never changes or deletes them."

analysis = Analysis(
    [str(packaging / "start.py")],
    pathex=[str(source)],
    # Files that hashtrail looks for next to its modules. PyInstaller only finds modules by itself.
    datas=[
        (str(source / "hashtrail/gui/icons"), "hashtrail/gui/icons"),
        (str(source / "hashtrail/remote/helper.py"), "hashtrail/remote"),  # its text is sent to other machines
        (str(packaging.parent / "LICENSE"), "."),  # the GPL demands that it comes with the app
    ],
    excludes=["tkinter"],
)
# Only now is it known which packages are in the app. (Importing licenses.py would leave a folder __pycache__ here.)
license_files = runpy.run_path(str(packaging / "licenses.py"))["license_files"]
analysis.datas += [(place, str(file), "DATA") for place, file in license_files(name for name, *_ in analysis.pure).items()]
program = EXE(
    PYZ(analysis.pure),
    analysis.scripts,
    exclude_binaries=True,  # they are files of their own in the app, so it starts faster
    name="hashtrail",
    console=False,
)
app = BUNDLE(
    COLLECT(program, analysis.binaries, analysis.datas, name="hashtrail"),
    name="hashtrail.app",
    icon=str(packaging / "hashtrail.icns"),
    bundle_identifier="com.hashtrail.hashtrail",  # as the file with the settings of the window
    version=version,
    info_plist={
        "LSMinimumSystemVersion": oldest_macos,
        "LSApplicationCategoryType": "public.app-category.utilities",
        "NSDesktopFolderUsageDescription": why_folders,
        "NSDocumentsFolderUsageDescription": why_folders,
        "NSDownloadsFolderUsageDescription": why_folders,
        "NSFileProviderDomainUsageDescription": why_folders,  # iCloud Drive, Dropbox and the like
        "NSNetworkVolumesUsageDescription": why_folders,
        "NSRemovableVolumesUsageDescription": why_folders,
        "NSLocalNetworkUsageDescription": "hashtrail connects to another machine only if you add a folder there.",
    },
)
