from datetime import date, datetime, timezone

import pytest

from mystock2.core import calendars as cal


def test_us_known_closures_and_sessions():
    assert not cal.is_session("US", "2025-07-04")      # 独立日
    assert not cal.is_session("US", "2025-11-27")      # 感恩节
    assert cal.is_session("US", "2025-07-03")
    assert not cal.is_session("US", "2025-07-05")      # 周六


def test_us_half_day_after_thanksgiving():
    s = cal.session("US", "2025-11-28")
    assert s.is_half_day
    assert s.close_utc == datetime(2025, 11, 28, 18, 0, tzinfo=timezone.utc)   # 13:00 ET = 18:00Z
    assert not cal.session("US", "2025-11-26").is_half_day


def test_us_dst_open_time_shifts():
    assert cal.session("US", "2026-01-15").open_utc.hour == 14 and cal.session("US", "2026-01-15").open_utc.minute == 30
    assert cal.session("US", "2026-07-15").open_utc.hour == 13 and cal.session("US", "2026-07-15").open_utc.minute == 30


def test_hk_lunch_break_and_new_year_closure():
    assert not cal.is_session("HK", "2025-01-29")      # 农历新年
    s = cal.session("HK", "2025-03-10")
    assert (s.break_start_utc.hour, s.break_start_utc.minute) == (4, 0) and (s.break_end_utc.hour, s.break_end_utc.minute) == (5, 0)   # 本地 12:00–13:00
    assert not s.is_half_day


def test_hk_half_day_new_year_eve():
    assert cal.session("HK", "2027-12-31").is_half_day


def test_hk_typhoon_closure_removed():
    assert not cal.is_session("HK", "2023-09-08")      # V1 记录的黑雨休市
    assert not cal.is_session("HK", "2023-09-01")


def test_next_and_prev_session_skip_weekend_and_holiday():
    assert cal.next_session("US", "2025-07-03") == date(2025, 7, 7)   # 7/4 休市 + 周末
    assert cal.prev_session("US", "2025-07-07") == date(2025, 7, 3)
    assert cal.next_session("US", "2025-07-04") == date(2025, 7, 7)   # 从非交易日出发也可


def test_out_of_coverage_fails_closed():
    with pytest.raises(cal.CalendarError):
        cal.is_session("US", "2028-01-03")
    with pytest.raises(cal.CalendarError):
        cal.is_session("HK", "2019-12-31")
    with pytest.raises(cal.CalendarError):
        cal.next_session("US", "2027-12-31")
    with pytest.raises(cal.CalendarError):
        cal.session("US", "2025-07-04")   # 非交易日取 session
    with pytest.raises(cal.CalendarError):
        cal.is_session("JP", "2025-01-01")


def test_project_deadline_uses_local_time_and_dst():
    d_winter = cal.project_deadline("US", "2026-01-15")
    d_summer = cal.project_deadline("US", "2026-07-15")
    assert (d_winter.hour, d_summer.hour) == (14, 13)
    hk = cal.project_deadline("HK", "2025-03-10")
    assert (hk.hour, hk.minute) == (0, 30)
    with pytest.raises(cal.CalendarError):
        cal.project_deadline("US", "2025-07-04")   # 休市日没有截止


def test_session_days_range_and_warnings():
    days = cal.session_days("US", "2025-12-22", "2025-12-26")
    assert date(2025, 12, 25) not in days and date(2025, 12, 24) in days
    assert cal.calendar_warnings(datetime(2026, 1, 1, tzinfo=timezone.utc)) == []
    w = cal.calendar_warnings(datetime(2027, 12, 1, tzinfo=timezone.utc))
    assert w and w[0]["status"] == "calendar_expiring"
    assert cal.calendar_warnings(datetime(2028, 2, 1, tzinfo=timezone.utc))[0]["status"] == "calendar_expired"


def test_trade_date_us_overnight_session_belongs_to_next_trade_date():
    """美股 23×5：20:00 ET 切换交易日；夜盘 21:00–04:00 ET 属下一交易日（冬令 ET＝UTC−5）。"""
    td = cal.trade_date
    assert td("2026-12-07T18:00:00Z", "US") == date(2026, 12, 7)      # 周一 13:00 ET 常规时段
    assert td("2026-12-08T00:59:00Z", "US") == date(2026, 12, 7)      # 周一 19:59 ET 盘后，仍是周一
    assert td("2026-12-08T01:00:00Z", "US") == date(2026, 12, 8)      # 周一 20:00 ET 起算周二
    assert td("2026-12-08T02:30:00Z", "US") == date(2026, 12, 8)      # 周一 21:30 ET 夜盘 → 周二
    assert td("2026-12-08T07:00:00Z", "US") == date(2026, 12, 8)      # 周二 02:00 ET 夜盘后半段：本地日期已是周二
    assert td("2026-12-07T02:30:00Z", "US") == date(2026, 12, 7)      # 周日 21:30 ET 夜盘 → 周一（周日不在日历，取下一交易日）
    assert td("2026-12-05T02:00:00Z", "US") == date(2026, 12, 7)      # 周五 21:00 ET（周六 UTC）→ 下一个交易日周一
    assert td("2026-07-15T00:30:00Z", "US") == date(2026, 7, 15)      # 夏令（ET＝UTC−4）：7/14 周二 20:30 EDT → 7/15 周三


def test_trade_date_hk_is_local_date():
    assert cal.trade_date("2026-12-07T10:00:00Z", "HK") == date(2026, 12, 7)     # 18:00 HKT
    assert cal.trade_date("2026-12-07T17:00:00Z", "HK") == date(2026, 12, 8)     # 周二 01:00 HKT：本地日期，不挪


def test_trade_date_holiday_eve_and_coverage_fail_closed():
    # 圣诞前夜 12-24（周四）20:30 ET → 12-25 休市 → 下一个交易日 12-28（周一）
    assert cal.trade_date("2026-12-25T01:30:00Z", "US") == date(2026, 12, 28)
    # 超出已核验日历：白天也失败关闭，而不是返回未核验的日期
    for market, ts in (("US", "2028-01-03T15:00:00Z"), ("HK", "2028-01-03T03:00:00Z"), ("US", "2019-12-31T15:00:00Z")):
        with pytest.raises(cal.CalendarError):
            cal.trade_date(ts, market)
