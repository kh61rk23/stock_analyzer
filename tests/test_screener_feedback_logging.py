"""screener_feedback の失敗が実行ログ（RunLogger）に error として残ることを固定する。"""
import ast
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _sfl_try_node():
    # 外側の大きな try も本文に呼び出しを含むので、いちばん内側（開始行が最も後ろ）を選ぶ
    tree = ast.parse((REPO / "stock_analyzer_main.py").read_text(encoding="utf-8"))
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            body_src = ast.unparse(ast.Module(body=node.body, type_ignores=[]))
            if "run_screener_feedback_loop" in body_src:
                hits.append(node)
    assert hits, "screener_feedback の try が見つからない"
    return max(hits, key=lambda n: n.lineno)


def _logger_calls(nodes, status):
    found = []
    for n in nodes:
        for sub in ast.walk(n):
            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "add"
                    and isinstance(sub.func.value, ast.Name) and sub.func.value.id == "logger"
                    and len(sub.args) >= 2
                    and isinstance(sub.args[0], ast.Constant) and sub.args[0].value == "screener_feedback"
                    and isinstance(sub.args[1], ast.Constant) and sub.args[1].value == status):
                found.append(sub)
    return found


def test_screener_feedback_error_is_logged():
    node = _sfl_try_node()
    assert node.handlers, "except 節が無い"
    assert _logger_calls(node.handlers, "error"), "except で logger.add(..., 'error', ...) を呼んでいない"


def test_screener_feedback_success_is_logged():
    node = _sfl_try_node()
    assert _logger_calls(node.body, "success")
