# 週次レポートの重みの注記が、実際に使った重みから作られることの検査
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import signal_aggregator as SA  # noqa: E402


def test_footer_reflects_actual_weights():
    text = "\n".join(SA.format_weights_footer(SA.DEFAULT_WEIGHTS))
    assert "セクター(21%)" in text and "マクロ(13%)" in text and "テクニカル(15%)" in text
    assert "セクター(30%)" not in text               # 古い固定文言が残っていない


def test_footer_groups_tail_as_others_and_sums_to_100():
    w = {"a": 0.5, "b": 0.3, "c": 0.1, "d": 0.1}
    lines = SA.format_weights_footer(w, top_n=2)
    assert "a(50%)/b(30%)/その他2種(20%)" in lines[0]


def test_footer_empty_weights():
    assert SA.format_weights_footer({}) == []


def test_report_uses_weights_used_from_result():
    res = {"market_regime": "中立", "weights_used": {"sector_score": 0.6, "macro_signals": 0.4}}
    md = SA.format_aggregator_report(res, {})
    assert "セクター(60%)/マクロ(40%)" in md


def test_technical_score_uses_screener_passers_of_the_sector():
    res = {
        "sectors": {"1016": {}},
        "screener": {"candidates": [
            {"ticker": "6835.T", "sector_code": "1016", "technical_score": 70},
            {"ticker": "6864.T", "sector_code": "1016"},
            {"ticker": "7203.T", "sector_code": "1017", "technical_score": 20},
        ]},
        "technical_scorer": {"results": {"6864.T": {"score": 80}}},
    }
    assert SA._extract_technical_score(res, "1016") == 75.0
    assert SA._extract_technical_score(res, "1017") == 20.0
    assert SA._extract_technical_score(res, "1004") is None
