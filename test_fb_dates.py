"""Tests for the Facebook date handling in fb_scraper.py.

Run either with:   python tests/test_fb_dates.py
           or:     python -m pytest tests/test_fb_dates.py
"""
import os
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fb_scraper import LAGOS, latest_post_ts, last_post_days_ago, post_in_range


def _ts(y, m, d, hh=0, mm=0):
    """Build a data-utime-style Unix timestamp for a Lagos wall-clock time."""
    return int(datetime(y, m, d, hh, mm, tzinfo=LAGOS).timestamp())


# ---------- post_in_range: inclusive range, Africa/Lagos boundaries ----------

def test_start_boundary_is_inclusive():
    assert post_in_range(_ts(2026, 10, 1, 0, 0), date(2026, 10, 1), date(2026, 10, 7)) is True

def test_end_boundary_end_of_day_is_inclusive():
    assert post_in_range(_ts(2026, 10, 7, 23, 59), date(2026, 10, 1), date(2026, 10, 7)) is True

def test_midnight_after_end_is_excluded():
    # spec: exclude midnight at the beginning of the following day
    assert post_in_range(_ts(2026, 10, 8, 0, 0), date(2026, 10, 1), date(2026, 10, 7)) is False

def test_day_before_start_is_excluded():
    assert post_in_range(_ts(2026, 9, 30, 23, 59), date(2026, 10, 1), date(2026, 10, 7)) is False

def test_single_day_range():
    assert post_in_range(_ts(2026, 10, 5, 12, 0), date(2026, 10, 5), date(2026, 10, 5)) is True
    assert post_in_range(_ts(2026, 10, 6, 0, 0), date(2026, 10, 5), date(2026, 10, 5)) is False

def test_open_ended_range():
    assert post_in_range(_ts(2026, 10, 5, 12, 0), date(2026, 10, 1), None) is True
    assert post_in_range(_ts(2026, 9, 1, 12, 0), date(2026, 10, 1), None) is False
    assert post_in_range(_ts(2026, 10, 5, 12, 0), None, date(2026, 10, 7)) is True
    assert post_in_range(_ts(2026, 10, 9, 12, 0), None, date(2026, 10, 7)) is False

def test_no_range_keeps_everything():
    assert post_in_range(_ts(2020, 1, 1), None, None) is True

def test_missing_timestamp_is_not_a_verified_match():
    # spec: exclude posts with unverified dates from verified matches
    assert post_in_range(None, date(2026, 10, 1), date(2026, 10, 7)) is False
    assert post_in_range(0, date(2026, 10, 1), date(2026, 10, 7)) is False
    assert post_in_range(None, None, None) is True

def test_lagos_timezone_conversion():
    # 2026-10-07 23:30 UTC == 2026-10-08 00:30 Lagos -> AFTER the end day
    from datetime import timezone
    ts = int(datetime(2026, 10, 7, 23, 30, tzinfo=timezone.utc).timestamp())
    assert post_in_range(ts, date(2026, 10, 1), date(2026, 10, 7)) is False


# ---------- latest_post_ts: relative + absolute labels ----------

def test_just_now():
    ts = latest_post_ts("John posted something just now")
    assert ts is not None
    assert abs((datetime.now(LAGOS) - ts).total_seconds()) < 5

def test_hours_ago():
    ts = latest_post_ts("posted 5h")
    assert ts is not None
    assert 4.9 < (datetime.now(LAGOS) - ts).total_seconds() / 3600 < 5.1

def test_yesterday():
    ts = latest_post_ts("Yesterday at 14:00")
    assert ts is not None
    assert 0.9 < (datetime.now(LAGOS) - ts).days or (datetime.now(LAGOS) - ts).total_seconds() < 2 * 86400

def test_weeks():
    ts = latest_post_ts("2 weeks ago")
    assert ts is not None
    assert 13 <= (datetime.now(LAGOS) - ts).days <= 15

def test_absolute_this_year():
    now = datetime.now(LAGOS)
    ts = latest_post_ts(f"posted on March 14 at 09:15")
    assert ts is not None
    assert ts.month == 3 and ts.day == 14 and ts.hour == 9
    # must not be in the future
    assert ts <= now

def test_absolute_with_year():
    ts = latest_post_ts("November 3, 2026 at 14:32")
    assert ts is not None
    assert (ts.year, ts.month, ts.day, ts.hour, ts.minute) == (2026, 11, 3, 14, 32)

def test_future_month_without_year_rolls_back():
    now = datetime.now(LAGOS)
    # pick a month/day guaranteed in the future (or far past) -> must roll to last year
    future = (now.month % 12) + 1
    name = [n for n, i in __import__("fb_scraper").MONTH_INDEX.items() if i == future][0]
    ts = latest_post_ts(f"posted {name} 28")
    assert ts is not None
    assert ts.year == now.year - 1 or ts <= now

def test_garbage_returns_none():
    assert latest_post_ts("no dates here at all") is None
    assert latest_post_ts("") is None
    # arbitrary years that are NOT post labels must not count as activity
    assert last_post_days_ago("copyright 2019. est. 2020. all rights reserved.") is None


if __name__ == "__main__":
    fns = [(name, obj) for name, obj in list(globals().items())
           if name.startswith("test_") and callable(obj)]
    failed = 0
    for name, fn in fns:
        try:
            fn()
            print(f"PASS  {name}")
        except Exception as e:
            failed += 1
            print(f"FAIL  {name}: {e}")
    print(f"\n{len(fns) - failed}/{len(fns)} tests passed")
    sys.exit(1 if failed else 0)
