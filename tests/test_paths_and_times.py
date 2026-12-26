"""Tests for the small helpers for catalog paths and timestamps."""

from datetime import datetime

import pytest

from hashtrail.errors import HashtrailError
from hashtrail.paths import catalog_name, is_within, join, location, parse_location, path_inside, put_into, split
from hashtrail.timestamps import format_local, parse_moment, to_utc_text


def test_join_and_split():
    assert join("", "a.txt") == "a.txt"
    assert join("a/b", "c.txt") == "a/b/c.txt"
    assert split("a/b/c.txt") == ("a/b", "c.txt")
    assert split("c.txt") == ("", "c.txt")


def test_is_within():
    assert is_within("a/b", "")
    assert is_within("a/b", "a")
    assert is_within("a", "a")
    assert not is_within("ab", "a")  # a sibling whose name starts the same is not inside
    assert not is_within("a", "a/b")


def test_put_into_and_path_inside():
    for folder, path, longer_path in (("a", "b/c", "a/b/c"), ("a", "", "a"), ("", "b", "b"), ("", "", ""), ("a/b", "a", "a/b/a")):
        assert put_into(folder, path) == longer_path
        assert path_inside(folder, longer_path) == path
    assert path_inside("a", "ab/c") is None and path_inside("a/b", "a") is None


def test_locations_are_shown_and_read_back():
    assert location("pool", "Photos/a.jpg") == "pool:Photos/a.jpg"
    assert location("pool", "") == "pool:/"  # the root's top folder
    assert parse_location("pool:Photos/2019/") == ("pool", "Photos/2019")
    assert parse_location("pool:/") == ("pool", "")
    with pytest.raises(HashtrailError):
        parse_location("no colon here")


def test_catalog_name_keeps_normal_names():
    assert catalog_name("Fotos 2019 – Ünïcödé.jpg") == "Fotos 2019 – Ünïcödé.jpg"


def test_catalog_name_escapes_undecodable_bytes():
    # How Python sees a Latin-1 encoded name ("café.txt") on Linux.
    undecodable = b"caf\xe9.txt".decode("utf-8", "surrogateescape")
    stored = catalog_name(undecodable)
    stored.encode("utf-8")  # must be storable as text now
    assert stored == catalog_name(undecodable)  # and the same every time
    assert stored.startswith("caf") and stored.endswith(".txt")


def test_parse_moment():
    end_of_day = parse_moment("2026-01-31")
    assert (end_of_day.day, end_of_day.hour, end_of_day.minute) == (31, 23, 59)
    assert parse_moment("2026-01-31T14:30").hour == 14
    with pytest.raises(HashtrailError):
        parse_moment("yesterday")


def test_catalog_times_are_utc_and_shown_in_local_time():
    local_noon = datetime(2026, 1, 31, 12, 0).astimezone()
    text = to_utc_text(local_noon)
    assert text.endswith("+00:00")
    assert format_local(text) == "2026-01-31 12:00"
