# テクニカル採点のキャッシュが銘柄ごとに期限切れになることの検査
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import technical_scorer as T  # noqa: E402

NOW = datetime(2026, 12, 14, 9, 0)   # 月曜の朝


def _rec(hours_ago):
    return {"score": 60.0, "scored_at": (NOW - timedelta(hours=hours_ago)).isoformat()}


def test_entries_expire_individually_even_if_file_was_saved_now():
    res = {"A": _rec(2), "B": _rec(200)}
    out = T.fresh_entries(res, NOW, NOW, 96)            # ファイルは今保存された
    assert set(out) == {"A"}


def test_saturday_score_is_still_usable_on_monday():
    res = {"A": _rec(48)}                               # 土曜の朝に採点
    assert "A" in T.fresh_entries(res, NOW, NOW, T.CACHE_HOURS)


def test_refresh_window_selects_stale_entries_for_refetch():
    res = {"fresh": _rec(5), "stale": _rec(30), "legacy": {"score": 55.0}}
    recent = T.fresh_entries(res, datetime(2000, 1, 1), NOW, T.REFRESH_HOURS)
    assert set(recent) == {"fresh"}                     # 30時間前と時刻の無い古い形式は取り直す


def test_legacy_entry_uses_file_time():
    res = {"legacy": {"score": 55.0}}
    assert "legacy" in T.fresh_entries(res, NOW - timedelta(hours=1), NOW, 96)
    assert "legacy" not in T.fresh_entries(res, NOW - timedelta(hours=100), NOW, 96)
