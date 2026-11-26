"""日次メールの数値表示：NaN を「+nan%」と出さない・ROE の小数を「0%」と出さない。"""
import math

import alert_notifier as an
import earnings_surprise as es


def test_finite_rejects_nan_and_none():
    assert es._finite(1.5) and es._finite(0)
    assert not es._finite(float("nan")) and not es._finite(None) and not es._finite("x") and not es._finite(math.inf)


def test_roe_pct_unifies_fraction_and_percent():
    assert round(an.roe_pct(0.155), 1) == 15.5      # 小数（0.155）→ 15.5%
    assert an.roe_pct(9.9) == 9.9                   # 百分率はそのまま
    assert an.roe_pct(-0.05) == -5.0
    assert an.roe_pct(None) is None and an.roe_pct(float("nan")) is None and an.roe_pct("N/A") is None
