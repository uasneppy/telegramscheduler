"""The bot's time zone is configured by its current name, Europe/Kyiv.

"Europe/Kiev" is the deprecated alias; both name the same zone. A pytz too old to know
"Europe/Kyiv" (before 2022b) falls back to the old name instead of failing at startup.
"""

from datetime import datetime, timedelta

import pytz

import config
from bot import utils


def test_configured_zone_is_europe_kyiv():
    assert config.TIMEZONE == "Europe/Kyiv"
    assert utils.get_kyiv_timezone().zone == "Europe/Kyiv"


def test_kyiv_and_kiev_are_the_same_clock():
    kyiv, kiev = pytz.timezone("Europe/Kyiv"), pytz.timezone("Europe/Kiev")
    for month in (1, 4, 7, 10):
        naive = datetime(2030, month, 15, 10, 0)
        assert kyiv.localize(naive).utcoffset() == kiev.localize(naive).utcoffset()
    assert kyiv.localize(datetime(2030, 1, 15, 10)).utcoffset() == timedelta(hours=2)
    assert kyiv.localize(datetime(2030, 7, 15, 10)).utcoffset() == timedelta(hours=3)


def test_pytz_without_europe_kyiv_falls_back_to_the_old_name(monkeypatch):
    real = pytz.timezone

    def old_pytz(name):
        if name == "Europe/Kyiv":
            raise pytz.UnknownTimeZoneError(name)
        return real(name)

    monkeypatch.setattr(utils.pytz, "timezone", old_pytz)
    assert utils.get_kyiv_timezone().zone == "Europe/Kiev"


def test_an_unknown_configured_zone_is_not_hidden(monkeypatch):
    monkeypatch.setattr(utils, "TIMEZONE", "Mars/Olympus_Mons")
    try:
        utils.get_kyiv_timezone()
    except pytz.UnknownTimeZoneError:
        pass
    else:
        raise AssertionError("an unknown zone name must raise")
