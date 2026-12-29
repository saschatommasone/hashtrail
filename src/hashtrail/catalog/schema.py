"""The catalog's database schema.

How versions are stored
-----------------------
Each row of `file_version` is one version of one file: a content (hash) at a path. It is
valid from the scan that first saw it until the scan that no longer saw it:

    added_in_scan_id    the first scan in which this version was seen
    removed_in_scan_id  the first scan in which it was gone (deleted, or replaced by a
                        newer version); NULL while it is still current

So a rescan only writes rows for files that changed, and the state of a root after any
scan S can still be read back:

    added_in_scan_id <= S AND (removed_in_scan_id IS NULL OR removed_in_scan_id > S)

This works because scan ids grow with every scan.
"""

SCHEMA_VERSION = 8

_DISCARDS = """
CREATE TABLE discard (
    id             INTEGER PRIMARY KEY,
    discarded_at   TEXT NOT NULL,
    what           TEXT NOT NULL,        -- where it was ("usb:Old/2019"), or the hash
    note           TEXT,
    taken_back_at  TEXT                  -- NULL as long as the mark counts
);

-- The contents that it stands for. Not as ids of `content`: that forgets a content when its last root is removed.
CREATE TABLE discarded_content (
    discard_id  INTEGER NOT NULL REFERENCES discard (id),
    sha256      BLOB NOT NULL,
    size        INTEGER,                 -- NULL if unknown
    place       TEXT NOT NULL,           -- where the file was ("usb:Old/2019/a.jpg"); '' if only its hash was known
    PRIMARY KEY (discard_id, sha256)
) WITHOUT ROWID;
CREATE INDEX discarded_content_sha256 ON discarded_content (sha256);
"""

# Changes for catalogs made by an older version, by the version they lead to. Each step is
# applied completely or not at all (see database.py). SCHEMA below already contains all of
# them, for new catalogs. nfc() brings names into the form used by paths.catalog_name.
MIGRATIONS = {
    2: "CREATE INDEX file_version_path ON file_version (folder_id, name);",
    3: """
        ALTER TABLE root ADD COLUMN excludes TEXT;
        ALTER TABLE file_version ADD COLUMN links INTEGER;
        CREATE TABLE unreadable (
            root_id  INTEGER NOT NULL REFERENCES root (id),
            path     TEXT NOT NULL,
            reason   TEXT NOT NULL,
            PRIMARY KEY (root_id, path)
        ) WITHOUT ROWID;
        UPDATE OR IGNORE folder SET path = nfc(path) WHERE path != nfc(path);
        UPDATE file_version SET name = nfc(name) WHERE name != nfc(name);
        -- Two scans at the same time could record a file twice: keep the newer record.
        DELETE FROM file_version
         WHERE removed_in_scan_id IS NULL
           AND id NOT IN (SELECT MAX(id) FROM file_version
                          WHERE removed_in_scan_id IS NULL GROUP BY folder_id, name);
        DROP INDEX file_version_current;
        CREATE UNIQUE INDEX file_version_current ON file_version (folder_id, name)
            WHERE removed_in_scan_id IS NULL;
    """,
    4: "ALTER TABLE root ADD COLUMN schedule TEXT;",
    5: """
        CREATE TABLE used_scan_ids (highest INTEGER NOT NULL);
        INSERT INTO used_scan_ids SELECT COALESCE(MAX(id), 0) FROM scan;
    """,
    6: "ALTER TABLE root ADD COLUMN note TEXT;",
    7: "ALTER TABLE root ADD COLUMN is_backup INTEGER NOT NULL DEFAULT 0;",
    8: _DISCARDS,
}

SCHEMA = f"""
CREATE TABLE root (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,  -- short name used in commands, e.g. "pool"
    path        TEXT NOT NULL,         -- folder the root was last scanned at
    host        TEXT,                  -- machine it was scanned on; NULL if imported
    created_at  TEXT NOT NULL,         -- ISO 8601 in UTC, like all times in the catalog
    excludes    TEXT,                  -- which names to skip, see scan/excludes.py; NULL = defaults
    schedule    TEXT,                  -- how often to scan it, see scan/schedule.py; NULL = only when asked to
    note        TEXT,                  -- what the user has written about it, e.g. where its disk is
    is_backup   INTEGER NOT NULL DEFAULT 0  -- 1: copies in here are wanted, so they are no waste
);

CREATE TABLE scan (
    id           INTEGER PRIMARY KEY,
    root_id      INTEGER NOT NULL REFERENCES root (id),
    subtree      TEXT NOT NULL,        -- scanned part of the root ('' = all of it)
    kind         TEXT NOT NULL,        -- 'scan' or 'verify' (read from disk), or 'import' (from a manifest)
    source       TEXT NOT NULL,        -- scanned folder or imported file
    status       TEXT NOT NULL,        -- 'running', 'complete' or 'aborted'
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    stats        TEXT                  -- JSON with counters: added, modified, removed, ...
);

-- The highest id that a scan ever had (one row). If a root is removed, the ids of its scans aren't used again:
-- the log and the copies of the catalog still refer to them.
CREATE TABLE used_scan_ids (highest INTEGER NOT NULL);
INSERT INTO used_scan_ids VALUES (0);

CREATE TABLE content (
    id      INTEGER PRIMARY KEY,
    sha256  BLOB NOT NULL UNIQUE,      -- 32 raw bytes: half the space of the hex text
    size    INTEGER                    -- in bytes; NULL until known (imported manifests)
);

CREATE TABLE folder (
    id       INTEGER PRIMARY KEY,
    root_id  INTEGER NOT NULL REFERENCES root (id),
    path     TEXT NOT NULL,            -- relative to the root, '/'-separated; '' = the root
    UNIQUE (root_id, path)
);

CREATE TABLE file_version (
    id                  INTEGER PRIMARY KEY,
    folder_id           INTEGER NOT NULL REFERENCES folder (id),
    name                TEXT NOT NULL,
    content_id          INTEGER NOT NULL REFERENCES content (id),
    mtime_ns            INTEGER,       -- modification time in nanoseconds; NULL if imported
    inode               INTEGER,       -- NULL if imported; both only to compare (see catalog/sql.py,
                                       -- and InodeNumbers in remote/helper.py)
    links               INTEGER,       -- number of names (hard links) the file has; NULL if unknown
    added_in_scan_id    INTEGER NOT NULL REFERENCES scan (id),
    removed_in_scan_id  INTEGER REFERENCES scan (id)
);

-- Files and folders that exist, but that the last scan couldn't read (or not completely).
CREATE TABLE unreadable (
    root_id  INTEGER NOT NULL REFERENCES root (id),
    path     TEXT NOT NULL,            -- relative to the root
    reason   TEXT NOT NULL,
    PRIMARY KEY (root_id, path)
) WITHOUT ROWID;

-- The current files of a folder: looked up for every folder during a scan. Unique, because
-- a path can only have one current version.
CREATE UNIQUE INDEX file_version_current ON file_version (folder_id, name)
    WHERE removed_in_scan_id IS NULL;
-- All versions of a file, current or not: for its history, and to tell deleted from changed.
CREATE INDEX file_version_path ON file_version (folder_id, name);
-- All places where a content occurs: used to find duplicates.
CREATE INDEX file_version_content ON file_version (content_id);
-- Files with the same inode: lets a scan recognise moved files without reading them.
CREATE INDEX file_version_inode ON file_version (inode);
CREATE INDEX scan_root ON scan (root_id);

-- What the user has discarded on purpose, see catalog/discards.py: a file, a folder with all that was in it, or a hash.
{_DISCARDS}
"""
