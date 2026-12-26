"""Small building blocks for SQL queries."""

from collections.abc import Sequence


def within_folder(path_column: str) -> str:
    """Condition: the path in `path_column` is the folder :folder, or lies below it.

    Uses plain string comparison instead of LIKE, whose wildcards (% and _) can be part
    of folder names. The folder "" (a root's top folder) contains everything.
    """
    return (
        f"(:folder = '' OR {path_column} = :folder"
        f" OR substr({path_column}, 1, length(:folder) + 1) = :folder || '/')"
    )


def to_sqlite_integer(number: int) -> int:
    """The number as one that fits into SQLite's integers: 64 bits, one of them for the sign.

    Some disks have bigger ones: inode numbers can use all 64 bits (exFAT, network shares), and a
    modification time can be in 1601 (the zero of Windows) or in 2500. Such a number becomes another
    one, always the same, and a different one for each. As they are only compared, that is enough.
    """
    return (number + 2**63) % 2**64 - 2**63


def named_list(prefix: str, values: Sequence) -> tuple[str, dict]:
    """Named parameters for a list: (":root_0, :root_1", {"root_0": ..., "root_1": ...})."""
    names = [f"{prefix}_{index}" for index in range(len(values))]
    return ", ".join(f":{name}" for name in names), dict(zip(names, values))
