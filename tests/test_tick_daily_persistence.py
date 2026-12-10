"""persistence/tick_daily — 逐笔成交持久化 + 日期策略闸门。

spec 2026-10-12 §3/§5/§10：
- ① before_archive 纯字符串闸门（不依赖日历、不触上游/DB）；
- ② 日历闸门：空表先暖化一次，仍空 → 抛错（绝不伪报 non_trading_day）；
- ③ 当天 leg 不读不写；④ 历史 leg miss→fetch→落盘→命中；
- 损坏 payload / row_count 不符 → 按 miss 自愈；
- fetch 失败绝不落盘。

today 固定在 2026-10-12（周一）；2026-10-09 为归档内历史交易日；
2026-10-10/11 为非交易日。
"""

import json
import zlib

import pytest

from stock_data.data_provider.base import DataFetchError
from stock_data.data_provider.persistence import tick_daily, trade_calendar
from stock_data.data_provider.persistence.db import get_connection

TODAY = "2026-10-12"
HIST = "2026-10-09"
SAT = "2026-10-10"
BEFORE_ARCH = "2026-01-05"

_CAL_DAYS = [HIST, "2026-10-08", TODAY, "2026-10-06", "2026-10-07"]

_SAMPLE_TICKS = [
    {"time": "09:15:03", "price": 9.7, "volume": 18100, "side": "neutral"},
    {"time": "09:15:06", "price": 9.7, "volume": 19100, "side": "buy"},
    {"time": "15:00:00", "price": 9.67, "volume": 668800, "side": "sell"},
]


class _StubManager:
    def __init__(self, rows=_SAMPLE_TICKS, raises=False, cal_rows=None, cal_raises=False):
        self._rows = rows
        self._raises = raises
        self._cal_rows = cal_rows
        self._cal_raises = cal_raises
        self.tick_calls: list[tuple[str, str]] = []
        self.cal_calls = 0

    def get_tick_trades(self, code, trade_date, market_date):
        self.tick_calls.append((code, trade_date))
        if self._raises:
            raise DataFetchError("upstream down")
        # 真实 manager 语义: 非空结果 tuple source = fetcher.name；
        # 合法空日走 ([], "") 成功路径（L436-441）
        rows = list(self._rows)
        return rows, ("ZhituFetcher" if rows else "")

    def get_trade_calendar(self):
        self.cal_calls += 1
        if self._cal_raises:
            raise DataFetchError("no calendar provider")
        if self._cal_rows is not None:
            trade_calendar.update_cached_calendar(self._cal_rows)
        return (self._cal_rows or [], "stub")


@pytest.fixture
def pinned_today(monkeypatch):
    monkeypatch.setattr(tick_daily, "shanghai_today", lambda: TODAY)


@pytest.fixture
def seeded_cal():
    trade_calendar.update_cached_calendar(_CAL_DAYS)


class TestGates:
    def test_before_archive_no_upstream_no_db(self, tmp_db, pinned_today, seeded_cal):
        stub = _StubManager()
        res = tick_daily.get_ticks("600000", BEFORE_ARCH, stub)
        assert res.status == "before_archive"
        assert res.ticks == []
        assert res.source is None
        assert res.finalized is None
        assert stub.tick_calls == []

    def test_before_archive_works_with_empty_calendar(self, tmp_db, pinned_today):
        """① 纯字符串比较，排在日历之前——空日历也正确（spec §3）。"""
        stub = _StubManager()
        res = tick_daily.get_ticks("600000", BEFORE_ARCH, stub)
        assert res.status == "before_archive"
        assert stub.cal_calls == 0 and stub.tick_calls == []

    def test_non_trading_day_gate(self, tmp_db, pinned_today, seeded_cal):
        stub = _StubManager()
        res = tick_daily.get_ticks("600000", SAT, stub)
        assert res.status == "non_trading_day"
        assert res.ticks == []
        assert res.source is None and res.finalized is None
        assert stub.tick_calls == []


class TestCalendarCold:
    def test_warm_then_still_empty_raises(self, tmp_db, pinned_today):
        """空日历 → 先暖化一次；失败则抛，绝不伪报 non_trading_day（D8）。"""
        stub = _StubManager(cal_raises=True)
        with pytest.raises(DataFetchError, match="calendar"):
            tick_daily.get_ticks("600000", HIST, stub)
        assert stub.cal_calls == 1

    def test_warm_success_proceeds(self, tmp_db, pinned_today):
        stub = _StubManager(cal_rows=_CAL_DAYS)
        res = tick_daily.get_ticks("600000", HIST, stub)
        assert res.status == "ok"
        assert stub.cal_calls == 1 and len(stub.tick_calls) == 1


class TestTodayLeg:
    def test_today_live_no_db_read_or_write(self, tmp_db, pinned_today, seeded_cal):
        stub = _StubManager()
        res = tick_daily.get_ticks("600000", TODAY, stub)
        assert res.status == "ok"
        assert res.finalized is False
        assert res.source == "ZhituFetcher"
        assert stub.tick_calls == [("600000", TODAY)]
        conn = get_connection()
        n = conn.execute("SELECT COUNT(*) FROM tick_daily").fetchone()[0]
        assert n == 0


class TestHistoryLeg:
    def test_miss_fetch_persist_then_hit(self, tmp_db, pinned_today, seeded_cal):
        stub = _StubManager()
        res = tick_daily.get_ticks("600000", HIST, stub)
        assert res.status == "ok"
        assert res.source == "ZhituFetcher"
        assert res.finalized is True
        assert res.ticks == _SAMPLE_TICKS

        res2 = tick_daily.get_ticks("600000", HIST, stub)
        assert res2.source == "persistence"
        assert res2.ticks == _SAMPLE_TICKS
        assert len(stub.tick_calls) == 1  # 第二次不再打上游

    def test_empty_legitimate_day_persisted(self, tmp_db, pinned_today, seeded_cal):
        stub = _StubManager(rows=[])
        res = tick_daily.get_ticks("600588", HIST, stub)  # 停牌示例
        assert res.status == "ok" and res.ticks == [] and res.source == "ZhituFetcher"
        res2 = tick_daily.get_ticks("600588", HIST, stub)
        assert res2.source == "persistence"
        assert len(stub.tick_calls) == 1
        conn = get_connection()
        row = conn.execute(
            "SELECT row_count FROM tick_daily WHERE stock_code=? AND trade_date=?",
            ("600588", HIST),
        ).fetchone()
        assert row[0] == 0

    def test_fetch_failure_never_persists(self, tmp_db, pinned_today, seeded_cal):
        stub = _StubManager(raises=True)
        with pytest.raises(DataFetchError):
            tick_daily.get_ticks("600000", HIST, stub)
        assert tick_daily._read("600000", HIST) is None


class TestCorruptedBlobSelfHealing:
    def _seed_row(self, stub):
        tick_daily.get_ticks("600000", HIST, stub)

    def test_unparseable_payload_is_miss(self, tmp_db, pinned_today, seeded_cal):
        stub = _StubManager()
        self._seed_row(stub)
        conn = get_connection()
        with conn:
            conn.execute(
                "UPDATE tick_daily SET payload=? WHERE stock_code=? AND trade_date=?",
                (zlib.compress(b"not json"), "600000", HIST),
            )
        res = tick_daily.get_ticks("600000", HIST, stub)
        assert res.source == "ZhituFetcher"  # 重取覆盖，自愈
        assert len(stub.tick_calls) == 2

    def test_row_count_mismatch_is_miss(self, tmp_db, pinned_today, seeded_cal):
        stub = _StubManager()
        self._seed_row(stub)
        conn = get_connection()
        with conn:
            conn.execute(
                "UPDATE tick_daily SET row_count=999 WHERE stock_code=? AND trade_date=?",
                ("600000", HIST),
            )
        res = tick_daily.get_ticks("600000", HIST, stub)
        assert res.source == "ZhituFetcher"
        assert len(stub.tick_calls) == 2
        # 自愈后 row_count 归真
        conn = get_connection()
        row = conn.execute(
            "SELECT row_count FROM tick_daily WHERE stock_code=? AND trade_date=?",
            ("600000", HIST),
        ).fetchone()
        assert row[0] == len(_SAMPLE_TICKS)

    def test_zlib_roundtrip_preserves_types(self, tmp_db, pinned_today, seeded_cal):
        stub = _StubManager()
        tick_daily.get_ticks("600000", HIST, stub)
        conn = get_connection()
        payload = conn.execute(
            "SELECT payload FROM tick_daily WHERE stock_code=? AND trade_date=?",
            ("600000", HIST),
        ).fetchone()[0]
        raw = json.loads(zlib.decompress(bytes(payload)).decode("utf-8"))
        assert raw == _SAMPLE_TICKS
        assert isinstance(raw[0]["volume"], int) and isinstance(raw[0]["price"], float)


class TestDefaultDateResolution:
    def test_none_resolves_to_latest_trade_date(self, tmp_db, monkeypatch, seeded_cal):
        """缺省 date → ≤today 最近交易日（周日解析到周五 10-09，历史 leg）。"""

        monkeypatch.setattr(tick_daily, "shanghai_today", lambda: "2026-10-11")
        stub = _StubManager()
        res = tick_daily.get_ticks("600000", None, stub)
        assert res.status == "ok"
        assert stub.tick_calls == [("600000", HIST)]
        # 解析后的日期必须回传（响应契约要求回显解析结果）
        assert res.date == HIST

    def test_none_with_unwarmable_calendar_raises(self, tmp_db, pinned_today):
        stub = _StubManager(cal_raises=True)
        with pytest.raises(DataFetchError, match="calendar"):
            tick_daily.get_ticks("600000", None, stub)


class TestCalendarStaleCoverage:
    """评审 P1：非空但陈旧的日历不得伪报 non_trading_day。

    日历是"覆盖至 latest 的完整交易日清单"：latest 之内查无此日 = 真事实
    （非交易日）；查询日落在覆盖之外 = unknown → 暖化 → 仍不覆盖则 503。
    """

    def test_stale_but_nonempty_calendar_warms_and_proceeds(self, tmp_db, pinned_today):
        trade_calendar.update_cached_calendar(["2026-10-01"])  # latest < HIST
        stub = _StubManager(cal_rows=_CAL_DAYS)
        res = tick_daily.get_ticks("600000", HIST, stub)
        assert res.status == "ok"
        assert stub.cal_calls == 1 and len(stub.tick_calls) == 1

    def test_stale_calendar_warm_fail_raises_not_fake_gate(self, tmp_db, pinned_today):
        trade_calendar.update_cached_calendar(["2026-10-01"])
        stub = _StubManager(cal_raises=True)
        with pytest.raises(DataFetchError, match="calendar"):
            tick_daily.get_ticks("600000", HIST, stub)
        assert stub.tick_calls == []

    def test_default_date_with_stale_calendar_resolves_after_warm(self, tmp_db, pinned_today):
        # 缺省解析必须覆盖到今天，否则会解析出过期日
        trade_calendar.update_cached_calendar(["2026-10-01"])
        stub = _StubManager(cal_rows=_CAL_DAYS)
        res = tick_daily.get_ticks("600000", None, stub)
        assert res.date == TODAY and stub.cal_calls == 1

    def test_within_coverage_absent_day_stays_fact_no_warm(self, tmp_db, pinned_today, seeded_cal):
        """日历 latest=TODAY 覆盖 SAT：查无 → non_trading_day 真事实，不暖化。"""
        stub = _StubManager()
        res = tick_daily.get_ticks("600000", SAT, stub)
        assert res.status == "non_trading_day"
        assert stub.cal_calls == 0

    def test_before_coverage_refreshes_instead_of_implying_holiday(self, tmp_db, pinned_today):
        trade_calendar.update_cached_calendar([TODAY])
        stub = _StubManager(cal_rows=_CAL_DAYS)
        res = tick_daily.get_ticks("600000", HIST, stub)
        assert res.status == "ok"
        assert stub.cal_calls == 1

    def test_weekend_immediately_after_last_friday_is_covered(self, tmp_db, pinned_today):
        trade_calendar.update_cached_calendar([HIST])
        stub = _StubManager()
        res = tick_daily.get_ticks("600000", SAT, stub)
        assert res.status == "non_trading_day"
        assert stub.cal_calls == 0


class TestArchiveBoundaryRow9Matrix:
    def test_first_archive_day_without_upstream_data_raises_503_not_gate(
        self, tmp_db, pinned_today, seeded_cal
    ):
        """spec §9：date == 2026-08-13 严格不落在 ①（< 判定），上游缺数据
        如实走 DataFetchError→503，不降级 before_archive。"""
        trade_calendar.update_cached_calendar(_CAL_DAYS + ["2026-08-13"])
        stub = _StubManager(raises=True)
        with pytest.raises(DataFetchError):
            tick_daily.get_ticks("600000", "2026-08-13", stub)


class TestBlobSchemaSelfHealing:
    def test_old_row_shape_treated_as_miss(self, tmp_db, pinned_today, seeded_cal):
        """P2-3：blob 结构合法但行内键漂移（未来 fetcher 形制变更）→ 按 miss
        自愈，绝不让 TickTrade(**t) 在路由层炸成永久 500 毒行。"""
        stub = _StubManager()
        tick_daily.get_ticks("600000", HIST, stub)
        conn = get_connection()
        legacy = [{"t": "09:30:00", "p": 9.9, "v": 100, "ts": 1}]  # 旧上游键形制
        with conn:
            conn.execute(
                "UPDATE tick_daily SET payload=?, row_count=? "
                "WHERE stock_code=? AND trade_date=?",
                (zlib.compress(json.dumps(legacy).encode("utf-8")), 1, "600000", HIST),
            )
        res = tick_daily.get_ticks("600000", HIST, stub)
        assert res.source == "ZhituFetcher"  # 重取覆盖
        assert res.ticks == _SAMPLE_TICKS
        assert len(stub.tick_calls) == 2

    @pytest.mark.parametrize(
        "field,value", [("price", "bad"), ("price", float("inf")), ("side", "other"), ("time", "bad")]
    )
    def test_invalid_blob_field_is_refetched(self, tmp_db, pinned_today, seeded_cal, field, value):
        stub = _StubManager()
        tick_daily._write("600000", HIST, [{**_SAMPLE_TICKS[0], field: value}])

        res = tick_daily.get_ticks("600000", HIST, stub)

        assert res.ticks == _SAMPLE_TICKS
        assert tick_daily.get_ticks("600000", HIST, stub).source == "persistence"
        assert stub.tick_calls == [("600000", HIST)]


class TestRegistration:
    def test_reset_all_recreates_tick_daily(self, tmp_db, pinned_today, seeded_cal):
        """P1-4 回归：reset_all DROP 后 tick_daily 必须被重建（双处注册合同）。"""
        from stock_data.data_provider import persistence

        stub = _StubManager(cal_rows=_CAL_DAYS)  # 暖化时重灌日历（reset 会清空它）
        tick_daily.get_ticks("600000", HIST, stub)
        persistence.reset_all()
        # 表存在且可读写（reset 后为空 → 重新 fetch 落盘；日历冷态经暖化恢复）
        res = tick_daily.get_ticks("600000", HIST, stub)
        assert res.status == "ok" and res.source == "ZhituFetcher"
        res = tick_daily.get_ticks("600001", HIST, stub)
        assert res.status == "ok"
