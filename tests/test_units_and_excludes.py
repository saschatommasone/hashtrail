"""Tests for size formatting and exclude patterns."""

import unicodedata

import pytest

from hashtrail.errors import HashtrailError
from hashtrail.scan.excludes import ExcludeRules, why_not_only_clutter
from hashtrail.units import format_count, format_share, format_size, parse_size, plural


def test_format_size():
    assert format_size(None) == ""
    assert format_size(999) == "999 B"
    assert format_size(1_234_567) == "1.2 MB"
    assert format_size(5 * 10**12) == "5.0 TB"
    assert format_size(999_999) == "1.0 MB"  # not "1000.0 KB"


def test_format_count():
    assert format_count(1234567) == "1,234,567"
    assert format_count(None) == ""


def test_plural():
    assert plural(1, "place") == "1 place"
    assert plural(0, "place") == "0 places"
    assert plural(1200, "file") == "1,200 files"


def test_format_share_shows_100_percent_only_for_all():
    assert format_share(1.0) == "100%"
    assert format_share(0.9996) == "99.9%"
    assert format_share(0.5) == "50.0%"


def test_parse_size():
    assert parse_size("500") == 500
    assert parse_size("1MB") == 1_000_000
    assert parse_size("2.5 gb") == 2_500_000_000
    assert parse_size("4KiB") == 4096
    with pytest.raises(HashtrailError):
        parse_size("big")


def test_default_excludes_ignore_case_and_use_wildcards():
    rules = ExcludeRules()
    assert rules.matches("thumbs.db")
    assert rules.matches("._IMG_0001.JPG")
    assert rules.matches(".@__thumb")
    assert not rules.matches("IMG_0001.JPG")
    assert rules.matches_any_part("Photos/.@__thumb/IMG_0001.JPG")


def test_without_patterns_nothing_is_excluded():
    assert not ExcludeRules([]).matches("anything")
    assert not ExcludeRules(use_defaults=False).matches(".DS_Store")
    assert ExcludeRules(["*.tmp"], use_defaults=False).matches("x.TMP")


def test_rules_can_be_changed_and_stored_as_text():
    assert ExcludeRules().to_text() is None  # just the defaults: nothing to remember
    rules = ExcludeRules().changed(["*.tmp"]).changed(["cache", "*.tmp"])
    restored = ExcludeRules.from_text(rules.to_text())
    assert restored.own_patterns == ("*.tmp", "cache") and restored.matches("Thumbs.db")
    assert not ExcludeRules.from_text(rules.changed(use_defaults=False).to_text()).matches("Thumbs.db")
    assert not ExcludeRules.from_text(ExcludeRules(use_defaults=False).to_text()).matches("Thumbs.db")  # also without own patterns


def test_patterns_match_however_umlauts_are_written():
    composed, decomposed = (unicodedata.normalize(form, "Müll") for form in ("NFC", "NFD"))
    for pattern in (composed, decomposed):
        assert ExcludeRules([pattern]).matches(composed) and ExcludeRules([pattern]).matches(decomposed)


def test_folders_that_are_not_only_clutter(tmp_path):
    for name in (".hashtrail", "Lost+Found", ".DS_Store"):
        (tmp_path / name).mkdir()
        assert why_not_only_clutter(str(tmp_path / name), ()) == ""  # there is nothing in it
        (tmp_path / name / "x").touch()
    assert "another hashtrail" in why_not_only_clutter(str(tmp_path / ".hashtrail"), {str(tmp_path / ".hashtrail2/x")})
    assert why_not_only_clutter(str(tmp_path / ".hashtrail"), {str(tmp_path / ".hashtrail/x")}) == ""  # it is the one of this hashtrail
    assert "after a crash" in why_not_only_clutter(str(tmp_path / "Lost+Found"), ()) and why_not_only_clutter(str(tmp_path / ".DS_Store"), ()) == ""
