"""日次メールの数値表示：NaN を「+nan%」と出さない・ROE の小数を「0%」と出さない。"""
import math

import alert_notifier as an
import earnings_surprise as es


def test_finite_rejects_nan_and_none():
    assert es._finite(1.5) and es._finite(0)
    assert not es._finite(float("nan")) and not es._finite(None) and not es._finite("x") and not es._finite(math.inf)


def test_roe_pct_converts_fraction():
    assert round(an.roe_pct(0.155), 1) == 15.5      # 候補の roe は小数（0.155）→ 15.5%
    assert round(an.roe_pct(1.2), 1) == 120.0        # ROE 100% 超も小数として扱う
    assert an.roe_pct(-0.05) == -5.0
    assert an.roe_pct(None) is None and an.roe_pct(float("nan")) is None and an.roe_pct("N/A") is None


def test_screener_candidate_roe_is_fraction_like_data():
    # 候補の辞書は "roe" のあとに **scores を展開し、scores には data の roe（小数）が混ざる。
    # 書き手が百分率で入れると、テクニカルの有無で単位が割れる（ROE 15% が「ROE:0%」表示になっていた）
    import ast
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1].joinpath("stock_screener.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Dict):
            keys = [k.value if isinstance(k, ast.Constant) else None for k in node.keys]
            if "roe" in keys and "pass_filters" in keys:
                v = node.values[keys.index("roe")]
                assert "* 100" not in ast.unparse(v) and "*100" not in ast.unparse(v)
                break
    else:
        raise AssertionError("候補の辞書が見つからない")
