"""pick_outcomes: 成績表の集計・月の扱い・MERGE 文の形と、月1回だけ出すこと。"""
import json
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pick_outcomes as po


def _r(source="jp_screener", rank=1, new=True, r5=0.02, e5=0.01, r20=None, e20=None):
    return {"source": source, "ticker": "X", "name": "X社", "rank": rank, "is_new": new,
            "ret_5d": r5, "ex_5d": e5, "ret_20d": r20, "ex_20d": e20, "ret_60d": None, "ex_60d": None}


def test_band_of():
    assert po.band_of(1) == "上位10" and po.band_of(10) == "上位10"
    assert po.band_of(11) == "11〜25位" and po.band_of(26) == "26位〜" and po.band_of(500) == "26位〜"


def test_summarize_counts_bands_new_and_hits():
    rows = [_r(rank=1, e5=0.02), _r(rank=2, new=False, e5=-0.01), _r(rank=30, e5=0.03, r20=0.1, e20=0.05)]
    s = po.summarize(rows)
    top_all = s[("jp_screener", "上位10", False)][5]
    assert top_all["n"] == 2 and abs(top_all["ex"] - 0.005) < 1e-9 and top_all["hit"] == 0.5
    assert s[("jp_screener", "上位10", True)][5]["n"] == 1             # 新しく選ばれた日だけ
    assert s[("jp_screener", "全体", False)][5]["n"] == 3
    assert s[("jp_screener", "上位10", False)][20]["n"] == 0            # 20日後はまだ
    assert s[("jp_screener", "26位〜", False)][20]["avg"] == 0.1


def test_report_lines_mentions_sources_and_pending():
    s = po.summarize([_r(), _r(source="us_screener", rank=12)])
    text = "\n".join(po.report_lines("2026-10", s, [], []))
    assert "日本株（二次評価の通過）" in text and "米国株（スクリーナーの通過）" in text
    assert "5日 +2.0%（超過 +1.0%・勝ち 100%・1件）" in text
    assert "全上場" not in text                                        # 記録の無い選び方は出さない


def test_previous_month():
    assert po.previous_month(date(2026, 11, 2)) == (date(2026, 10, 1), date(2026, 11, 1), "2026-10")
    assert po.previous_month(date(2027, 1, 5))[2] == "2026-12"


def test_merge_sql_has_every_column_and_keys():
    sql = po.build_merge_sql("p")
    for name, _t, _m in po.SCHEMA:
        assert f"S.{name}" in sql
    assert "ON T.pick_date = S.pick_date AND T.source = S.source AND T.ticker = S.ticker" in sql
    for h in po.HORIZONS:
        assert f"e.ei + {h}" in sql and f"e.bi + {h}" in sql
    assert "price_daily_latest" in sql and "stock_snapshot" in sql and "screener_universe_daily" in sql


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def result(self):
        return [_Row(r) for r in self.rows]


class _Row(dict):
    pass


class _Client:
    project = "p"

    def __init__(self, rows):
        self.rows, self.calls = rows, 0

    def query(self, *a, **k):
        self.calls += 1
        return _Rows(self.rows)


def test_monthly_report_once_per_month(tmp_path, monkeypatch):
    client = _Client([_r(), _r(rank=40, new=False)])
    monkeypatch.setattr(po, "_client", lambda cfg: client)

    class Cfg:
        DATA_DIR = str(tmp_path)
        ENABLE_PICK_OUTCOMES = True

    a = po.monthly_report(Cfg, date(2026, 11, 2))
    assert a["trigger"] == "pick_outcomes_monthly" and "2026-10" in a["title"]
    assert json.loads((tmp_path / "pick_outcomes_state.json").read_text())["last_report_month"] == "2026-10"
    assert po.monthly_report(Cfg, date(2026, 11, 3)) is None and client.calls == 1
    assert po.monthly_report(Cfg, date(2026, 12, 1))["title"].endswith("（2026-11 の成績表）")


def test_monthly_report_off():
    class Off:
        ENABLE_PICK_OUTCOMES = False
    assert po.monthly_report(Off, date(2026, 11, 2)) is None
    assert po.update(Off)["skipped"]


def test_price_universe_always_fetches_benchmarks():
    import price_universe as pu
    assert "1306.T" in pu.BENCHMARKS["jp"] and "SPY" in pu.BENCHMARKS["us"]


def test_deliberation_lines():
    rows = [{"d": "2026-09-27", "name": "SUMCO", "ticker": "3436.T", "verdict": "Avoid", "conviction": 3,
             "approval": "承認", "c0": 100.0, "c1": 80.0, "b0": 50.0, "b1": 51.0},
            {"d": "2026-08-04", "name": "", "ticker": "SOXL", "verdict": "Avoid", "conviction": 3,
             "approval": "承認待ち", "c0": None, "c1": None, "b0": None, "b1": None}]
    lines = po.deliberation_lines(rows)
    assert lines[0] == "    2026-09-27 SUMCO（3436.T）: Avoid・確信度 3・承認 → その後 -20.0%（超過 -22.0%）"
    assert lines[1].endswith("株価なし")


def test_deliberation_sql_has_no_correlated_subquery():
    sql = po.DELIB_SQL.format(p="p")
    assert "(SELECT close FROM px WHERE" not in sql and "QUALIFY" in sql


def test_invest_queue_defaults_follow_config():
    import config
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
    import invest_queue as iq
    assert config.DELIBERATION_INTERVAL_DAYS == 6 and config.DELIBERATION_CLAIM_LIMIT == 5
    assert iq._cfg_int("DELIBERATION_INTERVAL_DAYS", 14) == 6
    assert iq._cfg_int("NO_SUCH_SETTING", 9) == 9


def test_display_name_drops_ticker_and_note():
    import pick_outcomes as po
    # 台帳の社名に銘柄コードと注記が混ざっていても、括弧が開いたまま残らない
    assert po.display_name("6418.T 日本金銭機械（社名はパケット（6418.T 日本金銭機械）の記載）", "6418.T") == "日本金銭機械"
    assert po.display_name("5697.T サンユウ（社名はパケット", "5697.T") == "サンユウ"
    assert po.display_name("スクロール", "8005.T") == "スクロール"
    assert po.display_name("SUMCO", "3436.T") == "SUMCO"
    assert po.display_name(None, "IONQ") == ""
    assert "（" not in po.display_name("Allied Telesis（6835.T アライドテレシス）", "6835.T")
