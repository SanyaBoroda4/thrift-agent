"""WO73 — her own Poshmark listings imported to Depop, Vinted and eBay: thrift-api's 9 PM "Today:" line says how many
went live on their first new site that day (" · 4 imported"), from the Mac's heartbeat (`imports`)."""
import pytest
from apitools import utc
from thrift_api import core, watch

NINE = utc(2026, 12, 2, 2, 0)                    # Tue Dec 1, 9:00 PM in New York


def mac_beat(db, at, **parts):
    core.heartbeat(db, "mac", {"quiet": {"enabled": False}, **parts}, at)


@pytest.mark.parametrize("imports, said", [
    ({"day": "2026-12-01", "today": 4, "total": 44, "live": 4, "waiting": 40}, " · 4 imported"),
    ({"day": "2026-12-01", "today": 0, "total": 44}, ""),
    ({"day": "2026-11-30", "today": 9}, ""),                    # yesterday's count says nothing of today
    ({"day": "2026-12-01", "today": True}, ""),
    ({"error": "OperationalError"}, ""),
    (None, ""),
])
def test_imported_is_said_only_for_todays_count(db, imports, said):
    mac_beat(db, NINE, **({} if imports is None else {"imports": imports}))
    assert watch.imported_line(db, "2026-12-01") == said


def test_the_evening_line_carries_it(db):
    mac_beat(db, NINE, imports={"day": "2026-12-01", "today": 12, "total": 44, "live": 12, "waiting": 32})
    line = watch.evening_line(db, NINE, "live")
    assert line is not None and line.startswith("📊 Today: 0 shares → 0 items, 0 live on all 3 sites with all photos "
                                                "· 12 imported.")
