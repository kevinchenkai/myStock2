import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from mystock2.collectors.quotes import collect_daily, collect_fx, collect_hourly
from mystock2.core import calendars as cal
from mystock2.market.bars import (
    BarError,
    DailyBar,
    HourlyBar,
    get_daily,
    hourly_archive_gaps,
    missing_sessions,
    put_daily,
    put_hourly,
)
from mystock2.market.evidence import EvidenceError, snapshot, snapshot_daily_bars, verify_inputs
from mystock2.market.fx import FxUnavailable, convert, get_rate, put_rate
from tests.unit.market_helpers import after_close, synth_bars, writers

UTC = timezone.utc
CODE = "US.NVDA"


@pytest.fixture()
def mk(tmp_path):
    m, f, i, p = writers(tmp_path)
    return m


def bar(d="2026-03-03", o="10", h="11", lo="9", c="10.5", adj="10.5"):
    return DailyBar(CODE, date.fromisoformat(d), o, h, lo, c, adj, "100")


# ------------------------------------------------------------ 日线存储
def test_put_daily_idempotent_and_versioned(mk):
    assert put_daily(mk, [bar()], source="s1") == {"inserted": 1, "new_version": 0, "duplicate": 0, "suspect_rescale": 0, "kept_nonzero_volume": 0}
    assert put_daily(mk, [bar()], source="s1") == {"inserted": 0, "new_version": 0, "duplicate": 1, "suspect_rescale": 0, "kept_nonzero_volume": 0}
    assert put_daily(mk, [bar(c="10.6", h="11.5")], source="s1")["new_version"] == 1      # 修订追加新版本
    rows = mk.execute("SELECT version FROM quote_daily ORDER BY version").fetchall()
    assert [r["version"] for r in rows] == [1, 2]                                         # 旧版本保留
    got = get_daily(mk, CODE, date(2026, 3, 1), date(2026, 3, 31))
    assert len(got) == 1 and got[0]["close"] == "10.6"
    with pytest.raises(sqlite3.DatabaseError, match="只追加"):
        mk.execute("UPDATE quote_daily SET close='1'")


def test_point_in_time_read_ignores_later_revisions(mk):
    t1, t2 = datetime(2026, 3, 3, 22, 0, tzinfo=UTC), datetime(2026, 3, 4, 9, 0, tzinfo=UTC)
    put_daily(mk, [bar()], source="s1", received_at=t1)
    put_daily(mk, [bar(c="10.9", h="11.5")], source="s1", received_at=t2)
    old = get_daily(mk, CODE, date(2026, 3, 3), date(2026, 3, 3), received_by=t1 + timedelta(minutes=1))
    assert old[0]["close"] == "10.5"                      # 当时可得的版本
    assert get_daily(mk, CODE, date(2026, 3, 3), date(2026, 3, 3))[0]["close"] == "10.9"


def test_invalid_bars_rejected(mk):
    with pytest.raises(BarError):
        put_daily(mk, [bar(h="9.5")], source="s1")                         # high < open/close
    with pytest.raises(BarError):
        put_daily(mk, [bar(o="0")], source="s1")
    with pytest.raises(BarError, match="非交易日"):
        put_daily(mk, [bar(d="2025-07-04")], source="s1")                  # 美股休市日
    assert mk.execute("SELECT COUNT(*) c FROM quote_daily").fetchone()["c"] == 0   # 整批回滚


def test_missing_sessions_listed_not_filled(mk):
    put_daily(mk, [bar("2026-03-02"), bar("2026-03-04")], source="s1")
    assert missing_sessions(mk, CODE, date(2026, 3, 2), date(2026, 3, 6)) == [date(2026, 3, 3), date(2026, 3, 5), date(2026, 3, 6)]


# ------------------------------------------------------------ 采集（T-10）
class FakeSource:
    def __init__(self, name, bars=None, exc=None):
        self.name, self._bars, self._exc = name, bars or [], exc

    def daily(self, code, start, end):
        if self._exc:
            raise self._exc
        return self._bars

    def hourly(self, code, start, end):
        if self._exc:
            raise self._exc
        return self._bars

    def fx_daily(self, pair, start, end):
        if self._exc:
            raise self._exc
        return self._bars


def logs(mk):
    return [dict(r) for r in mk.execute("SELECT source, kind, status, rows FROM collection_log ORDER BY rowid")]


def test_t10_primary_error_falls_back_to_backup_and_failures_are_kept(mk):
    now = after_close(date(2026, 3, 4))
    res = collect_daily(mk, [FakeSource("primary", exc=ConnectionError("boom")), FakeSource("backup", [bar("2026-03-03")])],
                        CODE, date(2026, 3, 2), date(2026, 3, 4), run_id="r1", now=now)
    assert res["status"] == "ok" and res["source"] == "backup" and res["attempts"] == [("primary", "error"), ("backup", "ok")]
    assert [(x["source"], x["status"]) for x in logs(mk)] == [("primary", "error"), ("backup", "ok")]
    assert get_daily(mk, CODE, date(2026, 3, 3), date(2026, 3, 3), source="backup")


def test_t10_empty_and_all_sources_failed_write_nothing_and_never_zero_fill(mk):
    res = collect_daily(mk, [FakeSource("a", []), FakeSource("b", exc=TimeoutError())], CODE, date(2026, 3, 2), date(2026, 3, 4), now=after_close(date(2026, 3, 4)))
    assert res["status"] == "failed" and res["rows"] == 0
    assert mk.execute("SELECT COUNT(*) c FROM quote_daily").fetchone()["c"] == 0
    assert [x["status"] for x in logs(mk)] == ["empty", "error"]


def test_current_session_bar_before_final_buffer_is_partial_not_ok(mk):
    d = date(2026, 3, 4)
    close = cal.session("US", d).close_utc
    res = collect_daily(mk, [FakeSource("a", [bar("2026-03-03"), bar("2026-03-04")])], CODE, date(2026, 3, 3), d, now=close + timedelta(minutes=5))
    assert res["status"] == "partial"
    q = {r["session_date"]: r["quality"] for r in mk.execute("SELECT session_date, quality FROM quote_daily")}
    assert q == {"2026-03-03": "ok", "2026-03-04": "partial"}


def test_non_session_rows_from_vendor_are_dropped(mk):
    res = collect_daily(mk, [FakeSource("a", [bar("2026-03-07"), bar("2026-03-03")])], CODE, date(2026, 3, 2), date(2026, 3, 8), now=after_close(date(2026, 3, 9)))
    assert res["rows"] == 1                                                  # 周六被丢弃
    assert [r["session_date"] for r in mk.execute("SELECT session_date FROM quote_daily")] == ["2026-03-03"]


def test_hourly_and_fx_collection_with_fallback(mk):
    hb = HourlyBar(CODE, datetime(2026, 3, 3, 14, 30, tzinfo=UTC), datetime(2026, 3, 3, 15, 30, tzinfo=UTC), "10", "11", "9", "10", "5", True)
    assert collect_hourly(mk, [FakeSource("x", exc=OSError()), FakeSource("y", [hb])], CODE, date(2026, 3, 3), date(2026, 3, 3))["source"] == "y"
    r = collect_fx(mk, [FakeSource("fx1", [(date(2026, 3, 3), "7.8")])], "USDHKD", date(2026, 3, 3), date(2026, 3, 3))
    assert r["status"] == "ok" and get_rate(mk, "USDHKD", date(2026, 3, 3))[0] == Decimal("7.8")


def test_hourly_archive_gaps(mk):
    s = cal.session("US", date(2026, 3, 3))
    put_hourly(mk, [HourlyBar(CODE, s.open_utc, s.open_utc + timedelta(hours=1), "10", "11", "9", "10", "5", True)], source="x")
    assert hourly_archive_gaps(mk, CODE, date(2026, 3, 3), date(2026, 3, 4)) == [{"session": "2026-03-04", "problem": "no_bars"}]
    put_hourly(mk, [HourlyBar(CODE, s.close_utc - timedelta(minutes=30), s.close_utc + timedelta(minutes=30), "10", "11", "9", "10", "5", True)], source="x")
    assert {"session": "2026-03-03", "problem": "bar_after_close"} in [{k: v for k, v in p.items() if k != "bar_start"} for p in hourly_archive_gaps(mk, CODE, date(2026, 3, 3), date(2026, 3, 3))]


# ------------------------------------------------------------ 汇率
def test_fx_direct_inverse_stale_and_unavailable(mk):
    put_rate(mk, "USDHKD", date(2026, 3, 3), "7.8", source="s", event_at=datetime(2026, 3, 3, 21, tzinfo=UTC))
    rate, info = get_rate(mk, "USDHKD", date(2026, 3, 3))
    assert str(rate) == "7.8" and info["source"] == "s" and not info["inverse"]
    inv, info = get_rate(mk, "HKDUSD", date(2026, 3, 3))
    assert info["inverse"] and abs(inv * Decimal("7.8") - 1) < Decimal("1e-20")
    with pytest.raises(FxUnavailable):
        get_rate(mk, "USDHKD", date(2026, 3, 4))                         # 默认必须当日，不拿昨日冒充
    assert get_rate(mk, "USDHKD", date(2026, 3, 4), max_stale_days=1)[1]["stale_days"] == 1
    with pytest.raises(FxUnavailable):
        get_rate(mk, "USDCNY", date(2026, 3, 3))                         # 缺汇率：不可用
    amt, _ = convert(mk, "100", "USD", "HKD", date(2026, 3, 3))
    assert str(amt) == "780.0"
    assert convert(mk, "5", "USD", "USD", date(2026, 3, 3))[0] == 5
    assert put_rate(mk, "USDHKD", date(2026, 3, 3), "7.8", source="s", event_at=datetime(2026, 3, 3, tzinfo=UTC)) == "duplicate"
    with pytest.raises(ValueError):
        put_rate(mk, "USDUSD", date(2026, 3, 3), "1", source="s", event_at=datetime(2026, 3, 3, tzinfo=UTC))


# ------------------------------------------------------------ 证据快照（T-24/T-38）
def test_snapshot_idempotent_immutable_and_trust(mk):
    s1 = snapshot(mk, "note", "US.NVDA", {"a": 1}, received_at=datetime(2026, 3, 3, tzinfo=UTC))
    assert snapshot(mk, "note", "US.NVDA", {"a": 1}) == s1
    assert snapshot(mk, "note", "US.NVDA", {"a": 2}) != s1
    with pytest.raises(sqlite3.DatabaseError, match="不可变"):
        mk.execute("DELETE FROM evidence_snapshot")
    with pytest.raises(EvidenceError):
        snapshot(mk, "note", "x", {}, time_trust="made_up")


def test_t24_revision_creates_new_snapshot_old_one_still_verifiable(mk):
    t1, t2 = datetime(2026, 3, 3, 22, tzinfo=UTC), datetime(2026, 3, 4, 10, tzinfo=UTC)
    put_daily(mk, [bar()], source="s1", received_at=t1)
    s_old = snapshot_daily_bars(mk, CODE, date(2026, 3, 3), date(2026, 3, 3), received_by=t1 + timedelta(hours=1))
    put_daily(mk, [bar(c="10.9", h="11.5")], source="s1", received_at=t2)
    s_new = snapshot_daily_bars(mk, CODE, date(2026, 3, 3), date(2026, 3, 3))
    assert s_old != s_new
    # 截止在 t1 之后、t2 之前：旧快照合规，新快照（晚于截止才收到）违规
    cutoff = t1 + timedelta(hours=2)
    assert verify_inputs(mk, [s_old], cutoff) == []
    assert verify_inputs(mk, [s_new], cutoff) == [f"received_after_input_cutoff:{s_new}"]
    assert verify_inputs(mk, ["nope"], cutoff) == ["missing_snapshot:nope"]
    with pytest.raises(EvidenceError):
        snapshot_daily_bars(mk, CODE, date(2026, 4, 1), date(2026, 4, 2))


def test_synth_helper_produces_calendar_days():
    bs = synth_bars(CODE, 30, date(2026, 3, 4))
    assert len(bs) == 30 and all(cal.is_session("US", b.session_date) for b in bs)


def test_get_daily_prefers_ok_over_later_partial(mk):
    t1, t2 = datetime(2026, 3, 3, 22, 0, tzinfo=UTC), datetime(2026, 3, 4, 9, 0, tzinfo=UTC)
    put_daily(mk, [bar()], source="s1", received_at=t1)
    put_daily(mk, [bar(c="10.9", h="11.5")], source="s1", received_at=t2, quality="partial")
    got = get_daily(mk, CODE, date(2026, 3, 3), date(2026, 3, 3))
    assert got[0]["close"] == "10.5" and got[0]["quality"] == "ok"      # 终值不被更晚的残缺行覆盖


def test_vendor_row_with_inconsistent_ohlc_is_rejected_alone_and_leaves_a_gap(mk):
    now = after_close(date(2026, 3, 5))
    bad = bar("2026-03-04", o="10", h="11", lo="10.2", c="10.8")            # 开盘价低于最低价：供应商自相矛盾（真实首跑出现过）
    res = collect_daily(mk, [FakeSource("v", [bar("2026-03-03"), bad, bar("2026-03-05")])], CODE, date(2026, 3, 2), date(2026, 3, 5), run_id="r1", now=now)
    assert res["status"] == "partial" and res["rejected_invalid_ohlc"] == ["2026-03-04"]
    assert [r["session_date"] for r in get_daily(mk, CODE, date(2026, 3, 1), date(2026, 3, 31))] == ["2026-03-03", "2026-03-05"]   # 好行入库，坏行是缺口


def test_nan_rows_from_vendor_are_dropped_not_fatal(mk):
    now = after_close(date(2026, 3, 5))
    nan_bar = DailyBar(CODE, date(2026, 3, 4), "nan", "nan", "nan", "nan", "nan", "0")
    res = collect_daily(mk, [FakeSource("v", [bar("2026-03-03"), nan_bar, bar("2026-03-05")])], CODE, date(2026, 3, 2), date(2026, 3, 5), run_id="r1", now=now)
    assert res["status"] == "partial" and res["rejected_invalid_ohlc"] == ["2026-03-04"]


def test_fx_bad_rows_are_dropped_not_the_whole_pair(mk):
    """审核 C-05：汇率有一行 NaN/非正：丢该行（留缺口），其余照常入库并留回执。"""
    rows = [(date(2026, 3, 2), "7.8"), (date(2026, 3, 3), "nan"), (date(2026, 3, 4), "0"), (date(2026, 3, 5), "7.81")]
    r = collect_fx(mk, [FakeSource("fx1", rows)], "USDHKD", date(2026, 3, 2), date(2026, 3, 5))
    assert r["status"] == "ok" and r["rows"] == 2
    assert [x["rate_date"] for x in mk.execute("SELECT rate_date FROM fx_rate ORDER BY rate_date")] == ["2026-03-02", "2026-03-05"]
    assert "dropped_invalid=2" in mk.execute("SELECT detail FROM collection_log WHERE kind='fx'").fetchone()["detail"]


def test_read_only_uri_escapes_question_marks_and_hashes(tmp_path):
    """审核 P3：库路径含 ? 或 # 时，只读连接仍是只读，且不会另建文件。"""
    import sqlite3

    from mystock2.core import db as dbmod
    d = tmp_path / "a?b#c"
    d.mkdir()
    p = d / "x.db"
    sqlite3.connect(p).execute("CREATE TABLE t(x)")
    ro = dbmod.connect_ro(p)
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("CREATE TABLE u(x)")
    assert sorted(x.name for x in tmp_path.iterdir()) == ["a?b#c"]



def test_vendor_retroactive_split_rescale_is_flagged_not_silently_accepted(mk):
    """审核 Q1（负责人选「先加检测告警」）：同一交易日的新版本收盘价恰为旧版本的整数倍分之一（如拆股后供应商回溯把历史价减半）：
    照常追加新版本（只追加），但计数并在采集回执里标 partial＋说明，数据状态页会列为问题；普通修订不误报。"""
    from decimal import Decimal as D

    from mystock2.market.bars import rescale_factor

    assert rescale_factor(D("200"), D("100.2")) == 2 and rescale_factor(D("90"), D("30")) == 3
    assert rescale_factor(D("100"), D("101")) is None and rescale_factor(D("100"), D("140")) is None
    c = put_daily(mk, [bar(c="10.6", h="11.5")], source="s1")
    assert c["suspect_rescale"] == 0
    halved = DailyBar(CODE, date(2026, 3, 3), "5", "5.5", "4.5", "5.3", "5.3", "2000")
    c = put_daily(mk, [halved], source="s1")
    assert c["new_version"] == 1 and c["suspect_rescale"] == 1 and c["suspect_dates"] == ["2026-03-03"]
    r = collect_daily(mk, [FakeSource("yf", [DailyBar(CODE, date(2026, 3, 3), "10", "11", "9", "10.6", "10.6", "1000")])], CODE,
                      date(2026, 3, 3), date(2026, 3, 3), now=datetime(2026, 3, 10, tzinfo=timezone.utc))
    assert r["status"] == "ok"
    log = mk.execute("SELECT status, detail FROM collection_log WHERE kind='daily' ORDER BY attempted_at DESC LIMIT 1").fetchone()
    assert log["status"] == "partial" and "回溯拆股调整" in log["detail"]


# ------------------------------------------------------------ 成交量补源（FC-1：半日市 yfinance 成交量为 0）
class FakeVolume:
    name = "futu"

    def __init__(self, vols=None, exc=None):
        self.vols, self.exc, self.calls = vols or {}, exc, 0

    def bars(self, code, start, end):
        self.calls += 1
        if self.exc:
            raise self.exc
        return {d: (v if isinstance(v, dict) else {"open": "9.8", "high": "10.4", "low": "9.6", "close": "10.2", "volume": v})
                for d, v in self.vols.items() if start <= d <= end}


def zero_bar(d):
    return DailyBar(CODE, date.fromisoformat(d), "10", "11", "9", "10.5", "10.5", "0")


def flat_bar(d):                                                  # yfinance 对半日市的占位：开=高=低=收、成交量 0
    return DailyBar(CODE, date.fromisoformat(d), "10", "10", "10", "10", "9.5", "0")


def test_collect_daily_fills_zero_volume_from_volume_source_and_leaves_prices_alone(mk):
    now = after_close(date(2026, 3, 5))
    vs = FakeVolume({date(2026, 3, 3): "777"})
    res = collect_daily(mk, [FakeSource("yf", [zero_bar("2026-03-03"), bar("2026-03-04")])], CODE, date(2026, 3, 3), date(2026, 3, 4), run_id="r1", now=now, volume_source=vs)
    assert res["status"] == "ok"
    got = {r["session_date"]: r for r in get_daily(mk, CODE, date(2026, 3, 1), date(2026, 3, 31))}
    assert got["2026-03-03"]["volume"] == "777" and got["2026-03-03"]["close"] == "10.5" and got["2026-03-03"]["source"] == "yf"
    assert got["2026-03-04"]["volume"] == "100"
    assert "volume_filled_by_futu=['2026-03-03']" in mk.execute("SELECT detail FROM collection_log WHERE kind='daily'").fetchone()["detail"]
    # 之后同样的采集（补源照常给值）：与已入库内容相同 → 不新增版本
    collect_daily(mk, [FakeSource("yf", [zero_bar("2026-03-03"), bar("2026-03-04")])], CODE, date(2026, 3, 3), date(2026, 3, 4), run_id="r2", now=now, volume_source=vs)
    assert mk.execute("SELECT count(*) FROM quote_daily").fetchone()[0] == 2


def test_collect_daily_volume_source_failure_keeps_zero_and_does_not_break_prices(mk):
    now = after_close(date(2026, 3, 5))
    ok = FakeVolume()
    collect_daily(mk, [FakeSource("yf", [bar("2026-03-04")])], CODE, date(2026, 3, 4), date(2026, 3, 4), now=now, volume_source=ok)
    assert ok.calls == 0                                                      # 没有 0 成交量：根本不连补源
    res = collect_daily(mk, [FakeSource("yf", [zero_bar("2026-03-03")])], CODE, date(2026, 3, 3), date(2026, 3, 3), run_id="r1", now=now,
                        volume_source=FakeVolume(exc=ConnectionError("OpenD 未开")))
    assert res["status"] == "ok"
    r = get_daily(mk, CODE, date(2026, 3, 3), date(2026, 3, 3))[0]
    assert r["volume"] == "0" and "volume_source_error=ConnectionError" in mk.execute("SELECT detail FROM collection_log WHERE kind='daily' ORDER BY rowid DESC").fetchone()["detail"]
    res = collect_daily(mk, [FakeSource("yf", [zero_bar("2026-03-03")])], CODE, date(2026, 3, 3), date(2026, 3, 3), now=now, volume_source=FakeVolume())      # 补源没有该日
    assert get_daily(mk, CODE, date(2026, 3, 3), date(2026, 3, 3))[0]["volume"] == "0"                        # 补不到：保持 0，不编造


def test_repair_zero_volume_appends_new_versions_only_where_available(mk):
    from mystock2.collectors.quotes import repair_zero_volume
    t0 = after_close(date(2026, 3, 5))
    put_daily(mk, [zero_bar("2026-03-03"), zero_bar("2026-03-04"), bar("2026-03-05")], source="yf", received_at=t0, quality="ok")
    none = FakeVolume()
    assert repair_zero_volume(mk, none, ["US.NVDA"], date(2026, 3, 1), date(2026, 3, 31), now=t0 + timedelta(hours=1))["US.NVDA"]["repaired"] == 0
    res = repair_zero_volume(mk, FakeVolume({date(2026, 3, 3): "555"}), [CODE], date(2026, 3, 1), date(2026, 3, 31), run_id="r9", now=t0 + timedelta(hours=2))[CODE]
    assert res["repaired"] == 1 and res["unavailable"] == ["2026-03-04"]
    got = {r["session_date"]: r for r in get_daily(mk, CODE, date(2026, 3, 1), date(2026, 3, 31))}
    assert got["2026-03-03"]["volume"] == "555" and got["2026-03-03"]["version"] == 2 and got["2026-03-04"]["volume"] == "0"
    assert mk.execute("SELECT count(*) FROM quote_daily WHERE session_date='2026-03-03'").fetchone()[0] == 2        # 旧版本保留
    again = repair_zero_volume(mk, FakeVolume({date(2026, 3, 3): "555"}), [CODE], date(2026, 3, 1), date(2026, 3, 31), now=t0 + timedelta(hours=3))[CODE]
    assert again["need"] == 1 and mk.execute("SELECT count(*) FROM quote_daily WHERE session_date='2026-03-03'").fetchone()[0] == 2     # 幂等
    broken = repair_zero_volume(mk, FakeVolume(exc=OSError("down")), [CODE], date(2026, 3, 1), date(2026, 3, 31), now=t0 + timedelta(hours=4))[CODE]
    assert broken["status"] == "failed"


def test_flat_zero_volume_bar_takes_prices_from_volume_source_with_adj_ratio_kept(mk):
    now = after_close(date(2026, 3, 5))
    vs = FakeVolume({date(2026, 3, 3): "555", date(2026, 3, 4): "444"})
    collect_daily(mk, [FakeSource("yf", [flat_bar("2026-03-03"), zero_bar("2026-03-04")])], CODE, date(2026, 3, 3), date(2026, 3, 4), run_id="r1", now=now, volume_source=vs)
    got = {r["session_date"]: r for r in get_daily(mk, CODE, date(2026, 3, 1), date(2026, 3, 31))}
    flat = got["2026-03-03"]
    assert (flat["open"], flat["high"], flat["low"], flat["close"], flat["volume"]) == ("9.8", "10.4", "9.6", "10.2", "555")
    assert Decimal(flat["adj_close"]) == Decimal("9.69")                                   # 复权比例 9.5/10 不变
    nonflat = got["2026-03-04"]
    assert (nonflat["open"], nonflat["close"], nonflat["volume"]) == ("10", "10.5", "444")  # 价格不是平的：只补成交量，不动价格
    detail = mk.execute("SELECT detail FROM collection_log WHERE kind='daily'").fetchone()["detail"]
    assert "price_replaced_by_futu=['2026-03-03']" in detail
    collect_daily(mk, [FakeSource("yf", [flat_bar("2026-03-03"), zero_bar("2026-03-04")])], CODE, date(2026, 3, 3), date(2026, 3, 4), run_id="r2", now=now, volume_source=vs)
    assert mk.execute("SELECT count(*) FROM quote_daily").fetchone()[0] == 2                # 重复采集：同内容不新增版本
    bad = FakeVolume({date(2026, 3, 5): {"open": "9", "high": "8", "low": "9", "close": "9", "volume": "1"}})   # 补源价格自相矛盾：只取成交量
    collect_daily(mk, [FakeSource("yf", [flat_bar("2026-03-05")])], CODE, date(2026, 3, 5), date(2026, 3, 5), now=after_close(date(2026, 3, 6)), volume_source=bad)
    r = get_daily(mk, CODE, date(2026, 3, 5), date(2026, 3, 5))[0]
    assert (r["close"], r["volume"]) == ("10", "1")


def test_repair_replaces_flat_prices_too_and_keeps_old_versions(mk):
    from mystock2.collectors.quotes import repair_zero_volume
    t0 = after_close(date(2026, 3, 5))
    put_daily(mk, [flat_bar("2026-03-03")], source="yf", received_at=t0, quality="ok")
    res = repair_zero_volume(mk, FakeVolume({date(2026, 3, 3): "555"}), [CODE], date(2026, 3, 1), date(2026, 3, 31), now=t0 + timedelta(hours=1))[CODE]
    assert res["repaired"] == 1 and res["priced"] == ["2026-03-03"]
    r = get_daily(mk, CODE, date(2026, 3, 3), date(2026, 3, 3))[0]
    assert (r["version"], r["close"], r["volume"], r["source"]) == (2, "10.2", "555", "yf")
    assert mk.execute("SELECT close FROM quote_daily WHERE version=1").fetchone()["close"] == "10"        # 旧版本不改


def test_later_collection_without_volume_source_does_not_regress_repaired_bar(mk):
    """审核 R-3：日线步骤用富途补好的版本，不得被随后不带补源的采集（旧版小时线步骤、手动采集）用零量平价占位行盖住。"""
    now = after_close(date(2026, 3, 5))
    vs = FakeVolume({date(2026, 3, 3): "555"})
    yf = FakeSource("yf", [flat_bar("2026-03-03"), bar("2026-03-04")])
    collect_daily(mk, [yf], CODE, date(2026, 3, 3), date(2026, 3, 4), run_id="daily", now=now, volume_source=vs)
    collect_daily(mk, [yf], CODE, date(2026, 3, 3), date(2026, 3, 4), run_id="no-futu", now=now + timedelta(minutes=5))
    got = {r["session_date"]: r for r in get_daily(mk, CODE, date(2026, 3, 1), date(2026, 3, 31))}
    assert (got["2026-03-03"]["close"], got["2026-03-03"]["volume"]) == ("10.2", "555")
    assert mk.execute("SELECT count(*) FROM quote_daily").fetchone()[0] == 2
    assert "'kept_nonzero_volume': 1" in mk.execute("SELECT detail FROM collection_log WHERE kind='daily' ORDER BY rowid DESC").fetchone()["detail"]
    # 零量行仍可写入「没有更好版本」的日子；更晚的非零量修订照常追加
    assert put_daily(mk, [zero_bar("2026-03-05")], source="yf")["inserted"] == 1
    assert put_daily(mk, [DailyBar(CODE, date(2026, 3, 3), "9.8", "10.4", "9.6", "10.3", "10.3", "600")], source="yf")["new_version"] == 1


def test_repair_also_fixes_flat_bars_whose_volume_was_already_filled(mk):
    """FC-2：成交量已补（非 0）但价格仍是平的占位价 → 仍按占位日线修补；成交量保留原值。"""
    from mystock2.collectors.quotes import repair_zero_volume
    t0 = after_close(date(2026, 3, 5))
    put_daily(mk, [DailyBar(CODE, date(2026, 3, 3), "10", "10", "10", "10", "9.5", "321")], source="yf", received_at=t0, quality="ok")
    res = repair_zero_volume(mk, FakeVolume({date(2026, 3, 3): "999"}), [CODE], date(2026, 3, 1), date(2026, 3, 31), now=t0 + timedelta(hours=1))[CODE]
    assert res["repaired"] == 1 and res["priced"] == ["2026-03-03"]
    r = get_daily(mk, CODE, date(2026, 3, 3), date(2026, 3, 3))[0]
    assert (r["close"], r["volume"], r["version"]) == ("10.2", "321", 2)
    assert repair_zero_volume(mk, FakeVolume({date(2026, 3, 3): "999"}), [CODE], date(2026, 3, 1), date(2026, 3, 31), now=t0 + timedelta(hours=2))[CODE]["need"] == 0   # 修好后不再是占位


# ------------------------------------------------------------ 供应商缺收盘价（NaN）：补源整行兜底
def nan_bar(d):
    return DailyBar(CODE, date.fromisoformat(d), "10", "11", "9", "nan", "nan", "100")


def test_invalid_ohlc_bar_is_rescued_from_fallback_source_with_adj_ratio_of_the_next_valid_bar(mk):
    now = after_close(date(2026, 3, 6))
    src = [FakeSource("yf", [nan_bar("2026-03-03"), DailyBar(CODE, date(2026, 3, 4), "10", "11", "9", "10", "9.5", "100"), nan_bar("2026-03-05")])]
    vs = FakeVolume({date(2026, 3, 3): {"open": "9.8", "high": "10.4", "low": "9.6", "close": "10.2", "volume": "555"},
                     date(2026, 3, 5): {"open": "10", "high": "10.9", "low": "9.9", "close": "10.8", "volume": "666"}})
    res = collect_daily(mk, src, CODE, date(2026, 3, 3), date(2026, 3, 5), run_id="r1", now=now, volume_source=vs)
    assert res["rejected_invalid_ohlc"] == [] and res["status"] == "ok"
    got = {r["session_date"]: r for r in get_daily(mk, CODE, date(2026, 3, 1), date(2026, 3, 31))}
    assert (got["2026-03-03"]["close"], got["2026-03-03"]["volume"], got["2026-03-03"]["quality"]) == ("10.2", "555", "ok")
    assert Decimal(got["2026-03-03"]["adj_close"]) == Decimal("9.69")           # 紧随其后的 03-04 比例 9.5/10
    assert Decimal(got["2026-03-05"]["adj_close"]) == Decimal("10.8")           # 其后没有有效日线：比例取 1（最新一根）
    assert "rescued_by_futu=['2026-03-03', '2026-03-05']" in mk.execute("SELECT detail FROM collection_log WHERE kind='daily'").fetchone()["detail"]
    collect_daily(mk, src, CODE, date(2026, 3, 3), date(2026, 3, 5), run_id="r2", now=now, volume_source=vs)
    assert mk.execute("SELECT count(*) FROM quote_daily").fetchone()[0] == 3     # 重复采集：同内容不新增版本


def test_invalid_bar_stays_a_gap_without_fallback_or_when_fallback_lacks_it_or_is_down_or_day_not_closed(mk):
    now = after_close(date(2026, 3, 6))
    res = collect_daily(mk, [FakeSource("yf", [bar("2026-03-03"), nan_bar("2026-03-04")])], CODE, date(2026, 3, 3), date(2026, 3, 4), now=now)
    assert res["rejected_invalid_ohlc"] == ["2026-03-04"]                         # 没给补源：与以前一致
    res = collect_daily(mk, [FakeSource("yf", [nan_bar("2026-03-04")])], CODE, date(2026, 3, 4), date(2026, 3, 4), now=now, volume_source=FakeVolume())
    assert res["status"] == "failed" and not get_daily(mk, CODE, date(2026, 3, 4), date(2026, 3, 4))      # 补源没有该日
    res = collect_daily(mk, [FakeSource("yf", [bar("2026-03-03"), nan_bar("2026-03-04")])], CODE, date(2026, 3, 3), date(2026, 3, 4), now=now,
                        volume_source=FakeVolume(exc=ConnectionError("OpenD 未开")))
    assert res["rejected_invalid_ohlc"] == ["2026-03-04"] and res["status"] == "partial"           # 补源不可用：仍是缺口，不影响其他行
    bad_fb = FakeVolume({date(2026, 3, 4): {"open": "9", "high": "8", "low": "9", "close": "9", "volume": "1"}})
    res = collect_daily(mk, [FakeSource("yf", [nan_bar("2026-03-04")])], CODE, date(2026, 3, 4), date(2026, 3, 4), now=now, volume_source=bad_fb)
    assert res["status"] == "failed" and not get_daily(mk, CODE, date(2026, 3, 4), date(2026, 3, 4))      # 补源的 OHLC 也无效
    early = cal.session("US", date(2026, 3, 4)).close_utc.replace(tzinfo=UTC) - timedelta(hours=2)
    res = collect_daily(mk, [FakeSource("yf", [nan_bar("2026-03-04")])], CODE, date(2026, 3, 4), date(2026, 3, 4), now=early,
                        volume_source=FakeVolume({date(2026, 3, 4): {"open": "9", "high": "10", "low": "8", "close": "9.5", "volume": "1"}}))
    assert res["status"] == "failed" and not get_daily(mk, CODE, date(2026, 3, 4), date(2026, 3, 4))      # 当日还没收盘：不兜底
