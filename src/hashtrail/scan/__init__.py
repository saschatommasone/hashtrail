"""Scanning: walking folders, hashing files and recording the changes in the catalog.

    listing.py      what a scan sees: the files of one folder
    excludes.py     which names are skipped
    walker.py       lists the folders of a tree on disk
    compare.py      compares a folder listing with the catalog (pure logic, no database)
    known_files.py  recognises files that the catalog knows under another name
    hashing.py      computes SHA-256 hashes
    workers.py      threads for both, which never keep the program from ending
    recorder.py     stores the differences as a new scan (also used for imports)
    progress.py     how far a scan is
    results.py      what came of a scan, and why it may have stopped
    targets.py      decides which root a scanned folder belongs to
    scanner.py      ties walker and recorder together for `hashtrail scan`
    schedule.py     how often a root is scanned automatically, and whether that is due
"""
