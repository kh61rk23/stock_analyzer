"""日次・週次メールの誤表示（無配を増配と数える・為替の小さな動きを政策金利変化とする・業種コードのまま出す）の回帰テスト。"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

import edinet_gov_xbrl as eg
import inference_engine
import latent_pearl_manager as lpm
import policy_tracker as pt
import tdnet_monitor as tm
from alert_store import section_key


@pytest.mark.parametrize("title,expected", [
    ("2027年３月期の期末配当予想の修正（無配）に関するお知らせ", "DIV_REVISION"),
    ("業績予想及び配当予想の修正に関するお知らせ", "DIV_REVISION"),
    ("配当予想の修正（減配）に関するお知らせ", "DIV_REVISION"),
    ("特別配当の見送りに関するお知らせ", None),
    ("配当予想の修正（増配）に関するお知らせ", "DIV_UP"),
    ("創立50周年記念配当の実施に関するお知らせ", "DIV_UP"),
    ("期末配当予想の修正（復配）に関するお知らせ", "DIV_UP"),
])
def test_dividend_titles(title, expected):
    assert tm._classify_event(title) == expected


def test_div_revision_is_monitored_but_not_priority():
    import config
    from screener_candidate_builder import TDNET_PRIORITY_CATEGORIES
    assert "DIV_REVISION" in config.TDNET_MONITOR_CATEGORIES
    assert "DIV_REVISION" not in TDNET_PRIORITY_CATEGORIES


def test_latent_catalyst_counts_div_up(tmp_path, monkeypatch):
    day = datetime.now().strftime("%Y-%m-%d")
    old = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    monkeypatch.setattr(lpm, "DIV_UP_RELIABLE_FROM", day)
    (tmp_path / "tdnet_notified.json").write_text(json.dumps({"notified": [
        f"1111.T_{day}_DIV_UP", f"2222.T_{day}_DIV_REVISION", f"3333.T_{old}_DIV_UP"]}), encoding="utf-8")
    cfg = SimpleNamespace(DATA_DIR=str(tmp_path), CACHE_DIR=str(tmp_path))
    assert lpm._get_live_catalysts("1111.T", cfg) == (3.0, [f"増配({day})"])
    assert lpm._get_live_catalysts("2222.T", cfg)[0] == 0
    assert lpm._get_live_catalysts("3333.T", cfg)[0] == 0


def _prices(irx, jpy):
    return pd.DataFrame({"^IRX": [irx], "JPY=X": [jpy]}, index=pd.to_datetime(["2026-12-22"]))


def test_fx_uses_its_own_threshold():
    def cache():
        return {"^IRX": {"date": "2026-12-15", "value": 4.27}, "JPY=X": {"date": "2026-12-15", "value": 161.5}}
    assert pt.detect_changes(_prices(4.28, 161.7), cache(), 0.05, {}, 1.0) == []
    ev = pt.detect_changes(_prices(4.33, 162.6), cache(), 0.05, {}, 1.0)
    assert [e["ticker"] for e in ev] == ["^IRX", "JPY=X"]
    assert "利上げ）" not in ev[0]["direction"] and "FFレート(" not in ev[0]["label"]


def test_section_keys_stay_stable():
    assert section_key("⚡ 金利・為替の変化 1件検出") == "policy_rate_change"
    assert section_key("📝 配当予想の修正 3社（本日・増減は開示本文で確認）") == "dividend_revision"


def test_inference_report_shows_sector_names():
    text = inference_engine.format_inference_report({"sector_priorities": ["1016", "1028"]})
    assert "電気機器 → 銀行業" in text and "1016" not in text


def test_fair_value_model_uses_book_value():
    t = ("有形固定資産からの振替 － － 在外営業活動体の外貨換算差額 △27 153 公正価値の変動による利得又は損失 △99 △13 "
         "その他 － － 期末残高 3,991 4,136 投資不動産の公正価値は、独立の鑑定人による評価に基づいており、")
    assert eg.fair_value_from_text(t, [3991.0, 4136.0]) == [3991.0, 4136.0]
    assert eg.fair_value_from_text(t.replace("公正価値の変動による利得又は損失", "減価償却費"), [3991.0, 4136.0]) is None
